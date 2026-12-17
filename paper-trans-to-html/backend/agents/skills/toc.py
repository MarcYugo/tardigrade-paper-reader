"""技能 · 目录提取：从论文全文识别章节标题并保存为侧栏目录。

触发：前端展开侧栏发现 PDF 没有自带书签时调 `POST /api/doc/{id}/toc`
（`server/api/toc.py`），接口把论文正文压成「按页给出候选标题行」后交给
本技能的 Agent：**每 10 页一批**送入模型（避免超长文档单次上下文过大），
逐批识别章节标题并调用 `save_toc` 工具提交，最后合并去重、清洗 / 夹紧页码
并写回记录（`toc` / `toc_source="llm"` / `toc_at`）。

对外接口：

| 函数 | 作用 |
| --- | --- |
| `SKILL` | 技能声明（`name="toc"`，提示词 + `save_toc` 工具） |
| `build_outline_context()` | 把正文压成按页的候选标题行文本（喂给模型，控制 token） |
| `normalize_outline()` | 清洗模型给的目录条目（标题 / 页码 / 层级，页码夹到 1~总页数） |
| `run_toc_agent_async()` | 跑 Agent 提取目录并写库，返回 `[{level, title, page}]` |
| `run_toc_agent()` | 同步包装（`run_coro_sync`） |
"""
from __future__ import annotations

import asyncio
import datetime
import logging

from ..agent import (Skill, async_completion, run_coro_sync,
                     run_tool_loop_async)
from ..llm import LlmUnavailable
from ..tools.toc import TOC_TOOLS

log = logging.getLogger("uvicorn.error")

# 每批交给模型的页数：避免超长论文一次塞进上下文（也避免单次输出目录过长）
TOC_PAGE_CHUNK = 10

_SYSTEM = (
    "你是学术论文的排版助手，任务是从论文全文中**识别章节标题并整理成目录**。\n"
    "用户给你的文本按页给出：每一页以【第N页】开头，后面是该页的候选标题行。\n"
    "论文可能被分成多批（每次只给你其中几页），只输出**本批文本里出现**的标题，"
    "不要补全其它批次的章节，也不要猜测没给出的页面。\n"
    "规则：\n"
    "1. 只保留真正的章节/小节标题（如 Abstract、1 Introduction、2.1 Method、"
    "Experiments、References），**不要**保留正文句子、图表标题（Figure/Table 开头）、"
    "公式编号、页眉页脚、作者与单位、参考文献条目。\n"
    "2. 标题**保留原文语言与编号**，不要翻译、不要改写、不要加序号。\n"
    "3. `page` 取该标题所在页的页码（按【第N页】标记），`level` 从 1 开始、"
    "子标题更深（1~4）。\n"
    "4. 按文中出现顺序输出，宁少勿多；本批没有可识别的章节就传空数组。\n"
    "5. 调用 save_toc 工具一次提交本批全部条目；提交后不要输出分析或解释，立即结束。\n"
)

SKILL = Skill(
    name="toc",
    title="目录提取",
    description=("从论文全文中识别章节/小节标题并整理成侧栏目录，"
                 "调用 save_toc 工具保存（后端清洗标题、夹紧页码并写回记录）。"),
    system_prompt=_SYSTEM,
    tools=tuple(TOC_TOOLS),
    # 一次工具调用就够：模型识别后直接 save_toc 提交，不陪着多聊
    max_rounds=1,
    max_calls=2,
    max_per_round=0,
    temperature=0.1,
    final_reply=False,
)


def build_outline_context(doc: dict, max_chars: int = 14000,
                          page_from: int = 1,
                          page_to: int | None = None) -> str:
    """把正文压成「按页给出候选标题行」的文本，喂给 LLM 排目录。

    标题几乎都短且不以句号结尾，所以只收短行（解析器标为 heading 的块优先保留），
    这样 token 花在刀刃上、正文长句不会淹没标题。
    `page_from` / `page_to`（1 起始、闭区间）用来按批截取页面，便于长论文分块提取；
    输出的页码标记仍是论文里的真实页码。
    """
    lines: list[str] = []
    used = 0
    all_pages = (doc or {}).get("pages") or []
    total = len(all_pages)
    if total <= 0:
        return ""
    start = max(1, int(page_from or 1))
    end = total if page_to is None else min(total, max(1, int(page_to)))
    if start > end:
        return ""
    for index in range(start - 1, end):
        pi = index + 1
        pg = all_pages[index]
        if not isinstance(pg, dict):
            continue
        picked: list[str] = []
        for blk in pg.get("texts") or []:
            if not isinstance(blk, dict):
                continue
            t = " ".join((blk.get("text") or "").split())
            if not t:
                continue
            label = (blk.get("label") or "").lower()
            # Surya 分支的块自带归一化 kind（"heading"）；其它后端的老口径按标签名猜
            heading_like = (blk.get("kind") == "heading"
                            or label in ("title", "heading", "section", "section_header",
                                         "sectionheader", "paragraph_title",
                                         "doc_title", "sub_title"))
            if not heading_like and (len(t) > 120 or t.endswith((".", "。", ";", "；", ","))):
                continue
            picked.append(t[:160])
            if len(picked) >= 40:          # 一页最多 40 行
                break
        if not picked:
            continue
        chunk = [f"【第{pi}页】", *picked]
        size = sum(len(x) + 1 for x in chunk)
        if used + size > max_chars:
            lines.append(f"…（后面还有 {end - pi + 1} 页，已省略）")
            break
        lines.extend(chunk)
        used += size
    return "\n".join(lines)


def _rows_of(data) -> list:
    """把模型给的目录结构摊平成条目列表（兼容 list / {items} / {outline} / {数字: {...}}）。"""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("items", "outline", "toc"):
            value = data.get(key)
            if isinstance(value, list):
                return value
            if isinstance(value, dict):
                return list(value.values())
        # 有的模型会包一层 {"0": {...}, "1": {...}}
        return list(data.values())
    return []


def normalize_outline(data, *, max_items: int = 120,
                      total_pages: int = 0) -> list[dict]:
    """清洗目录条目：去空白、跳过空标题、level 夹到 1~4、page 夹到 1~总页数。

    返回 `[{level, title, page}]`；`total_pages` 为 0 时不夹紧页码（保留旧口径）。
    """
    out: list[dict] = []
    for row in _rows_of(data)[:max_items]:
        if not isinstance(row, dict):
            continue
        title = " ".join(str(row.get("title") or "").split())
        if not title:
            continue
        try:
            page = int(row.get("page") or 0)
        except (TypeError, ValueError):
            page = 0
        try:
            level = int(row.get("level") or 1)
        except (TypeError, ValueError):
            level = 1
        if total_pages > 0:
            page = min(max(1, page or 1), total_pages)
        else:
            page = max(0, page)
        out.append({"level": max(1, min(level, 4)),
                    "title": title[:200], "page": page})
    return out


def _doc_total_pages(doc: dict) -> int:
    total = int((doc or {}).get("num_pages") or 0)
    if total <= 0:
        total = len((doc or {}).get("pages") or [])
    return max(1, total)


def outline_user_text(title: str, context: str, *, page_from: int | None = None,
                      page_to: int | None = None,
                      total_pages: int | None = None) -> str:
    scope = ""
    if page_from and page_to:
        scope = f"（本批只包含第 {page_from}~{page_to} 页"
        if total_pages:
            scope += f"，全文共 {total_pages} 页"
        scope += "；只输出本批出现的章节标题，没有就传空数组）\n\n"
    return (f"论文标题：{title or '（未知）'}\n\n{scope}"
            f"论文正文（按页给出候选标题行）：\n{context}\n\n"
            f"请识别章节标题并调用 save_toc 工具一次提交。")


def _executor(sink: list[dict], *, max_items: int, total_pages: int):
    """`save_toc` 执行器：清洗模型提交的条目并放进 `sink`（供循环结束后统一落库）。"""
    def execute_tool(name: str, args: dict) -> dict:
        if name != "save_toc":
            return {"ok": False, "message": "不支持的工具"}
        items = normalize_outline(args.get("items"), max_items=max_items,
                                  total_pages=total_pages)
        if not items:
            return {"ok": False,
                    "message": "items 里没有合法条目：每条需要非空的 title 与整数 page"}
        sink[:] = items
        return {"ok": True, "count": len(items),
                "message": f"已保存 {len(items)} 条目录"}
    return execute_tool


async def run_toc_agent_async(llm, *, doc: dict, title: str = "",
                              store=None, doc_id: str = "",
                              max_chars: int = 14000,
                              max_items: int = 120,
                              page_chunk: int = TOC_PAGE_CHUNK) -> list[dict]:
    """跑目录提取 Agent：**按每 10 页一批**交给模型识别章节 → 调 `save_toc` → 写回记录。

    `llm` 是 `agents/llm.py` 的 `AsyncLlmClient`（或同契约对象）；未配置 / 不可用时
    抛 `LlmUnavailable`。传入 `store` + `doc_id` 时把合并后的结果写进
    `toc` / `toc_source="llm"` / `toc_at`（与旧接口同一存储口径）。
    """
    if llm is None or not getattr(llm, "ready", False):
        raise LlmUnavailable(
            "当前 LLM 服务不可用，请到「⚙ 设置 → LLM 服务」配置 OpenAI 兼容服务与 API Key")

    all_pages = (doc or {}).get("pages") or []
    if not all_pages:
        return []

    total_pages = _doc_total_pages(doc)
    chunk_size = max(1, int(page_chunk or TOC_PAGE_CHUNK))
    collected: list[dict] = []
    seen: set[tuple] = set()

    for start in range(1, len(all_pages) + 1, chunk_size):
        if len(collected) >= max_items:
            break
        end = min(len(all_pages), start + chunk_size - 1)
        context = build_outline_context(doc, max_chars=max_chars,
                                        page_from=start, page_to=end)
        if not context.strip():
            continue
        sink: list[dict] = []
        execute_tool = _executor(sink, max_items=max_items - len(collected),
                                 total_pages=total_pages)
        messages = [{
            "role": "user",
            "content": outline_user_text(
                title, context, page_from=start, page_to=end,
                total_pages=total_pages),
        }]
        try:
            async for _event in run_tool_loop_async(
                    complete=async_completion(llm), system=SKILL.system_prompt,
                    messages=messages, skill=SKILL, execute_tool=execute_tool,
                    final_reply=False):
                pass
        except LlmUnavailable:
            if not collected:
                raise
            log.warning("目录提取在第 %d~%d 页中断，保留已提取的 %d 条",
                        start, end, len(collected))
            break

        for item in sink:
            key = (item["level"], item["title"], item["page"])
            if key in seen:
                continue
            seen.add(key)
            collected.append(item)
            if len(collected) >= max_items:
                break

    items = collected[:max_items]
    if items and store is not None and doc_id:
        await asyncio.to_thread(
            store.update_record, doc_id,
            toc=items, toc_source="llm",
            toc_at=datetime.datetime.now().isoformat(timespec="seconds"))
    if items:
        log.info("已用 LLM 为 %s 提取目录：%d 条（每 %d 页一批）",
                 doc_id or "-", len(items), chunk_size)
    return items


def run_toc_agent(llm, *, doc: dict, title: str = "", store=None,
                  doc_id: str = "", max_chars: int = 14000,
                  max_items: int = 120,
                  page_chunk: int = TOC_PAGE_CHUNK) -> list[dict]:
    """`run_toc_agent_async()` 的同步包装（后台线程 / 脚本 / 测试用）。"""
    return run_coro_sync(run_toc_agent_async(
        llm, doc=doc, title=title, store=store, doc_id=doc_id,
        max_chars=max_chars, max_items=max_items, page_chunk=page_chunk))


__all__ = ["SKILL", "TOC_TOOLS", "TOC_PAGE_CHUNK", "build_outline_context",
           "normalize_outline", "outline_user_text", "run_toc_agent",
           "run_toc_agent_async"]
