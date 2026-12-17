"""技能 · 文献核验：LLM 提取文献元数据 → 调用学术库工具核验 → 写回阅读页结果。

前端阅读页顶栏「📚 文献核验」按钮（`POST /api/doc/{id}/refs/verify`）触发：

* **LLM 已配置且测试连通** → 走本技能：按批把参考文献原文交给模型提取
  标题 / 作者 / 年份 / DOI / arXiv，再通过 `verify_references` 工具调用
  `refs_search.verify_reference`（OpenAlex → Crossref → arXiv → 网页搜索，命中即停），
  结果写回与阅读页共用的 `refverify` 存储；
* **LLM 未配置 / 测试不连通 / Agent 运行失败** → 自动回退 `notes_out/ref_verify.py`
  的机械核验（`_guess_title` / `_guess_authors` / `_find_year` 等 + 同一检索层）。

对外接口：

| 函数 | 作用 |
| --- | --- |
| `SKILL` | 技能声明（`name="ref_verify"`，提示词 + `verify_references` 工具） |
| `run_ref_verify_agent()` | 跑 Agent 核验（LLM 不可用时抛 `LlmUnavailable`） |
| `run_ref_verify_or_fallback()` | 后台任务入口：先试 Agent，不通/失败回退机械核验 |
| `REF_VERIFY_TOOLS` | 工具声明（调试/测试用） |

结果形态与 `ref_verify.verify_references()` 保持一致（`counts` / `reused` / `done` /
`pending_left` / `stopped` / `message` 等），前端继续用 `GET .../refs/verify/status`
轮询进度，不需要改接口契约。
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from ...notes_out import ref_verify as rv
from ...notes_out import refs_search as rs
from ..agent import (Skill, async_completion, blocking_completion,
                     run_coro_sync, run_tool_loop, run_tool_loop_async)
from ..llm import LlmUnavailable, probe_llm, probe_llm_async
from ..tools.note_out_parse import (_find_arxiv, _find_doi, _find_year,
                                    _guess_authors, _guess_title, _norm_text)
from ..tools.ref_verify import REF_VERIFY_TOOLS

log = logging.getLogger(__name__)

# 每批交给模型提取元数据的参考文献条数（太多会超上下文，太少 LLM 调用次数多）
_CHUNK_SIZE = 12
_MAX_REF_TEXT = 500        # 单条参考文献送进提示词的最大字符数
_SAVE_EVERY = 3.0          # 增量落库间隔（秒），停止/异常时已查完的结果不丢
_PROBE_TIMEOUT = 12.0      # 触发前测试 LLM 连通的超时（秒）

_SYSTEM = (
    "你是「论文文献核验 Agent」。任务是对给出的参考文献条目逐条提取元数据，"
    "并调用 verify_references 工具用学术库确认文献是否真实存在。\n"
    "规则：\n"
    "1. 从每条参考文献原文中提取：标题 title、作者 authors（第一作者或作者串）、"
    "发表年份 year、DOI、arXiv 编号；字段不确定就省略，不要猜测。\n"
    "2. 用 verify_references 一次性提交本批全部条目，reference_id 必须与提示里的 [n] 编号一致。\n"
    "3. 工具会按 OpenAlex → Crossref → arXiv → 网页搜索 顺序检索（命中即停）；"
    "只依据工具返回结果，不要自己编造文献信息。\n"
    "4. 不需要输出分析或解释，提交工具调用后立即结束。\n"
)

SKILL = Skill(
    name="ref_verify",
    title="文献核验",
    description=("从参考文献原文提取标题 / 作者 / 年份等信息，调用学术库检索工具"
                 "（OpenAlex → Crossref → arXiv → 网页搜索）核验文献真实性，"
                 "结果写回阅读页的文献核验状态。"),
    system_prompt=_SYSTEM,
    tools=tuple(REF_VERIFY_TOOLS),
    # 每批只让模型调用一次工具；执行器会兜底补齐模型没覆盖的条目
    max_rounds=1,
    max_calls=8,
    max_per_round=0,
    temperature=0.1,
    final_reply=False,
)


def _mechanical_meta(raw: str) -> dict:
    """机械解析（与 `ref_verify.verify_references` 同口径）的兜底元数据。"""
    return {
        "title": _guess_title(raw),
        "authors": _guess_authors(raw),
        "year": _find_year(raw),
        "doi": _find_doi(raw),
        "arxiv": _find_arxiv(raw),
    }


def _year_value(value: Any, fallback: int | None) -> int | None:
    if isinstance(value, bool):
        return fallback
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return fallback


def _meta_from_item(item: dict, raw: str) -> dict:
    """合并模型给的元数据与机械兜底：模型没给/给空的字段用机械解析补上。"""
    base = _mechanical_meta(raw)
    item = item if isinstance(item, dict) else {}

    def pick(name: str, limit: int) -> str:
        value = item.get(name)
        if isinstance(value, str) and value.strip():
            return _norm_text(value, limit)
        return base[name]

    engine = item.get("engine")
    if not isinstance(engine, str) or not engine.strip():
        engine = "auto"
    return {
        "title": pick("title", 600),
        "authors": pick("authors", 300),
        "year": _year_value(item.get("year"), base["year"]),
        "doi": pick("doi", 200),
        "arxiv": pick("arxiv", 80),
        "engine": engine.strip(),
    }


def _empty_counts(total: int = 0) -> dict:
    return {"passed": 0, "failed": 0, "pending": total, "total": total}


async def run_ref_verify_agent_async(llm, *, doc: dict, store=None, doc_id: str = "",
                                     cfg: dict | None = None, refresh: bool = False,
                                     only_pending: bool = False, only_failed: bool = False,
                                     progress=None, should_stop=None) -> dict:
    """`run_ref_verify_agent()` 的异步版（LLM 请求不占工作线程）。

    工具执行器（学术库检索，同步网络）由 `run_tool_loop_async` 自动放进线程池；
    进度落库等阻塞调用用 `asyncio.to_thread`。
    """
    if not getattr(llm, "ready", False):
        raise LlmUnavailable("当前 LLM 服务不可用，请到「⚙ 设置 → LLM 服务」配置")
    started = time.time()
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%S")

    entries = rv.collect_entries(doc)
    if not entries:
        return {
            "ok": True, "doc_id": doc_id, "counts": _empty_counts(0),
            "reused": 0, "checked": 0, "done": 0, "pending_left": 0,
            "stopped": False, "stopped_left": 0, "elapsed_ms": 0,
            "checked_at": now_iso, "message": "这篇论文没有识别到参考文献",
            "mode": "agent",
        }

    reuse_failed_all = only_pending and not refresh and not only_failed
    reused_evidence: dict[int, dict] = {}
    if not refresh:
        try:
            reused_evidence = await asyncio.to_thread(
                rv.load_evidence, store, doc_id, entries,
                reuse_failed_all=reuse_failed_all)
        except Exception:                    # 缓存读失败不能影响核验
            log.warning("读取文献核验缓存失败，按全部待核验处理", exc_info=True)
            reused_evidence = {}
    evidence: dict[int, dict] = {}
    for key, value in (reused_evidence or {}).items():
        try:
            evidence[int(key)] = value
        except (TypeError, ValueError):
            continue
    if only_failed and not refresh:
        # 「核验未通过的文献」：只复用已通过（verified / likely）的结论
        evidence = {
            key: value for key, value in evidence.items()
            if str((value or {}).get("status") or "").strip().lower()
            in ("verified", "likely")
        }
    new_evidence: dict[int, dict] = {}
    reused = len(evidence)
    total = len(entries)
    todo = [e for e in entries if e["n"] not in evidence]
    processed: set[int] = set()
    last_save = time.time()
    stopped = False

    def counts() -> dict:
        passed = failed = 0
        for entry in entries:
            ev = evidence.get(entry["n"]) or {}
            status = str(ev.get("status") or "").strip().lower()
            if status in ("verified", "likely"):
                passed += 1
            elif status == "not_found":
                failed += 1
        return {"passed": passed, "failed": failed,
                "pending": max(0, total - passed - failed), "total": total}

    def save(force: bool = False) -> None:
        nonlocal last_save
        if not new_evidence:
            return
        now = time.time()
        if not force and now - last_save < _SAVE_EVERY:
            return
        if rv.save_evidence(store, doc_id, entries, new_evidence):
            last_save = now

    def report(force_save: bool = False) -> None:
        if progress is not None:
            try:
                progress(reused + len(processed), total, reused, counts())
            except Exception:                # 进度回调失败不能影响核验
                log.debug("文献核验进度回调失败", exc_info=True)
        save(force_save)

    def verify_entry(entry: dict, meta: dict) -> dict:
        raw = str(entry.get("text") or "")
        try:
            ev = rs.verify_reference(
                entry["n"],
                title=meta.get("title") or _guess_title(raw),
                authors=meta.get("authors") or _guess_authors(raw),
                year=meta.get("year"),
                doi=meta.get("doi") or "",
                arxiv=meta.get("arxiv") or "",
                query=raw,
                cfg=cfg,
                engine=meta.get("engine") or "auto",
            )
        except Exception as exc:             # 单条失败不影响整批
            ev = {"ok": False, "reference_id": entry["n"],
                  "status": "unverified",
                  "message": f"核验失败：{exc}"[:200],
                  "candidates": [], "errors": []}
        evidence[entry["n"]] = ev
        new_evidence[entry["n"]] = ev
        processed.add(entry["n"])
        report()
        return ev

    def verify_remaining(chunk: list[dict]) -> bool:
        """本批剩下的用机械解析 + 同一检索层补齐（阻塞；异步路径放线程）。"""
        for entry in chunk:
            if should_stop is not None and should_stop():
                return True
            if entry["n"] in processed:
                continue
            meta = _meta_from_item({}, str(entry.get("text") or ""))
            verify_entry(entry, meta)
        return False

    await asyncio.to_thread(report)          # 先报一次「复用 / 待查」的初始进度
    for start in range(0, len(todo), _CHUNK_SIZE):
        if should_stop is not None and should_stop():
            stopped = True
            break
        chunk = todo[start:start + _CHUNK_SIZE]
        by_id = {e["n"]: e for e in chunk}

        def execute_tool(name: str, args: dict) -> dict:
            if name != "verify_references":
                return {"ok": False, "message": "不支持的工具"}
            items = args.get("references")
            if not isinstance(items, list) or not items:
                return {"ok": False, "message": "references 必须是非空数组"}
            rows: list[dict] = []
            for item in items:
                if should_stop is not None and should_stop():
                    break
                if not isinstance(item, dict):
                    continue
                try:
                    rid = int(item.get("reference_id"))
                except (TypeError, ValueError):
                    continue
                entry = by_id.get(rid)
                if entry is None or rid in processed:
                    continue
                meta = _meta_from_item(item, str(entry.get("text") or ""))
                ev = verify_entry(entry, meta)
                best = ev.get("best") if isinstance(ev.get("best"), dict) else {}
                rows.append({
                    "reference_id": rid,
                    "status": ev.get("status"),
                    "title": best.get("title"),
                    "year": best.get("year"),
                    "message": str(ev.get("message") or "")[:200],
                })
            return {"ok": True, "count": len(rows), "results": rows}

        lines = [f"[{e['n']}] {_norm_text(e.get('text'), _MAX_REF_TEXT)}"
                 for e in chunk]
        messages = [{
            "role": "user",
            "content": (
                f"请核验下面 {len(chunk)} 条参考文献：提取标题/作者/年份/DOI/arXiv，"
                "并调用 verify_references 工具一次提交。\n\n" + "\n".join(lines)),
        }]
        try:
            async for _event in run_tool_loop_async(
                    complete=async_completion(llm), system=SKILL.system_prompt,
                    messages=messages, skill=SKILL, execute_tool=execute_tool,
                    max_rounds=1, max_calls=max(4, len(chunk) + 2),
                    final_reply=False):
                pass
        except Exception:
            # 已有部分结果先落库，外层会回退机械核验接着补
            await asyncio.to_thread(report, True)
            raise

        if await asyncio.to_thread(verify_remaining, chunk):
            stopped = True
        if stopped:
            break

    await asyncio.to_thread(report, True)
    done = reused + len(processed)
    counts_now = counts()
    elapsed = int((time.time() - started) * 1000)
    stopped_left = max(0, total - done) if stopped else 0
    if stopped:
        message = ("已停止核验：已查完的 %d 条结果已保存，还剩 %d 条待核验，"
                   "可稍后点「核验未核验的」接着查"
                   % (len(processed), stopped_left)) if stopped_left else \
            "已停止核验：本轮条目都已查完，结果已保存"
    else:
        message = ""
    log.info("文献核验（Agent 技能）%s：共 %d 条，通过 %d / 不通过 %d / 待核验 %d"
             "（复用 %d，%dms）", doc_id or "-", counts_now["total"],
             counts_now["passed"], counts_now["failed"],
             counts_now["pending"], reused, elapsed)
    return {
        "ok": True,
        "doc_id": doc_id,
        "counts": counts_now,
        "reused": reused,
        "checked": counts_now["total"] - reused,
        "done": done,
        "pending_left": stopped_left,
        "stopped": stopped,
        "stopped_left": stopped_left,
        "elapsed_ms": elapsed,
        "checked_at": now_iso,
        "message": message,
        "mode": "agent",
    }


def run_ref_verify_agent(llm, *, doc: dict, store=None, doc_id: str = "",
                         cfg: dict | None = None, refresh: bool = False,
                         only_pending: bool = False, only_failed: bool = False,
                         progress=None, should_stop=None) -> dict:
    """跑 Agent 文献核验（同步包装，内部转调异步版）。

    `llm` 是 `agents/llm.py` 的 `LlmClient`（或同契约对象）；未配置 / 不可用时抛
    `LlmUnavailable`（由 `run_ref_verify_or_fallback` 回退机械核验）。
    进度回调 `progress(done, total, reused, counts)` 与结果字段与
    `ref_verify.verify_references()` 一致。
    """
    return run_coro_sync(run_ref_verify_agent_async(
        llm, doc=doc, store=store, doc_id=doc_id, cfg=cfg, refresh=refresh,
        only_pending=only_pending, only_failed=only_failed,
        progress=progress, should_stop=should_stop))


async def run_ref_verify_or_fallback_async(
        llm, *, doc: dict, store=None, doc_id: str = "",
        cfg: dict | None = None, refresh: bool = False,
        only_pending: bool = False, only_failed: bool = False,
        progress=None, should_stop=None) -> dict:
    """`run_ref_verify_or_fallback()` 的异步版（后台线程里用 `asyncio.run` 跑）。"""

    async def mechanical(reason: str) -> dict:
        log.info("文献核验：%s，回退机械核验", reason)
        out = await asyncio.to_thread(
            rv.verify_references, doc, store=store, doc_id=doc_id, cfg=cfg,
            refresh=refresh, only_pending=only_pending,
            only_failed=only_failed, progress=progress,
            should_stop=should_stop)
        if isinstance(out, dict):
            out["mode"] = "mechanical"
        return out

    if llm is None or not getattr(llm, "ready", False):
        return await mechanical("LLM 未配置")
    try:
        await probe_llm_async(getattr(llm, "base", ""), getattr(llm, "key", ""),
                              getattr(llm, "model", ""), timeout=_PROBE_TIMEOUT)
    except Exception as exc:                 # 连通性测试失败：不触发 Agent
        return await mechanical(f"LLM 测试连接失败（{exc}）")
    try:
        return await run_ref_verify_agent_async(
            llm, doc=doc, store=store, doc_id=doc_id, cfg=cfg,
            refresh=refresh, only_pending=only_pending,
            only_failed=only_failed,
            progress=progress, should_stop=should_stop)
    except LlmUnavailable as exc:
        return await mechanical(f"Agent 技能不可用（{exc}）")
    except Exception as exc:                 # 不让按钮因为 Agent 异常而失败
        log.warning("文献核验 Agent 执行失败，回退机械核验：%s", exc, exc_info=True)
        return await mechanical(f"Agent 执行失败（{type(exc).__name__}: {exc}）")


def run_ref_verify_or_fallback(llm, *, doc: dict, store=None, doc_id: str = "",
                               cfg: dict | None = None, refresh: bool = False,
                               only_pending: bool = False, only_failed: bool = False,
                               progress=None, should_stop=None) -> dict:
    """文献核验后台任务入口：LLM 已配置且测试连通 → Agent 技能；否则机械核验。

    「测试连通」在后台线程里用 `probe_llm()` 做一次极小请求：失败（超时 / 401 /
    连接错误等）直接回退 `ref_verify.verify_references()`（机械提取标题/作者/年份 +
    同一套 OpenAlex / Crossref / arXiv / 网页搜索）；Agent 运行中途抛
    `LlmUnavailable`（例如上游突然断开）也回退机械核验，已经查完并落库的条目会按
    复用规则直接跳过，不会重查。
    """

    def mechanical(reason: str) -> dict:
        log.info("文献核验：%s，回退机械核验", reason)
        out = rv.verify_references(
            doc, store=store, doc_id=doc_id, cfg=cfg, refresh=refresh,
            only_pending=only_pending, only_failed=only_failed,
            progress=progress, should_stop=should_stop)
        if isinstance(out, dict):
            out["mode"] = "mechanical"
        return out

    if llm is None or not getattr(llm, "ready", False):
        return mechanical("LLM 未配置")
    try:
        probe_llm(getattr(llm, "base", ""), getattr(llm, "key", ""),
                  getattr(llm, "model", ""), timeout=_PROBE_TIMEOUT)
    except Exception as exc:                 # 连通性测试失败：不触发 Agent
        return mechanical(f"LLM 测试连接失败（{exc}）")
    try:
        return run_ref_verify_agent(
            llm, doc=doc, store=store, doc_id=doc_id, cfg=cfg,
            refresh=refresh, only_pending=only_pending,
            only_failed=only_failed,
            progress=progress, should_stop=should_stop)
    except LlmUnavailable as exc:
        return mechanical(f"Agent 技能不可用（{exc}）")
    except Exception as exc:                 # 不让按钮因为 Agent 异常而失败
        log.warning("文献核验 Agent 执行失败，回退机械核验：%s", exc, exc_info=True)
        return mechanical(f"Agent 执行失败（{type(exc).__name__}: {exc}）")


__all__ = ["SKILL", "REF_VERIFY_TOOLS", "run_ref_verify_agent",
           "run_ref_verify_agent_async", "run_ref_verify_or_fallback",
           "run_ref_verify_or_fallback_async"]
