"""参考文献核验：Agent 学术库检索 → 文献链接 / 信任程度 / 核验状态。

数据从 `pdf_refs.build_refs(doc)` 来（就是引用卡片里那张 `entries` 列表），
逐条交给 `agents/skills/note_out.py` 里现成的检索工具链（Crossref / OpenAlex /
Semantic Scholar / arXiv：先按 DOI / arXiv 精确查，再用「标题 + 作者 + 年份」分级检索），
把「查到的文献链接 + 匹配度」和「核验状态」整理成前端卡片能直接用的结构。

**三种状态**（前端只用图标展示，`STATUS_LABELS` 是图标旁的 title 文案）：

| status | 含义 | 判定 |
| --- | --- | --- |
| `pending` | 待核验 | 还没查过 / 网络不可用 / 被限流（`unverified`） |
| `passed` | 核验通过 | 学术库检索到且信息对得上（`verified` / `likely`） |
| `failed` | 核验不通过 | 学术库里没有检索到匹配的文献（`not_found`） |

**信任程度**（`confidence`，0~1）来自命中那条文献的标题相似度，并按状态做保守收敛：
`passed` 至少 0.9（DOI / arXiv 精确命中直接 1.0）、`failed` 最高 0.4、`pending` 无值。

**存储**跟论文数据一样按 `doc_id` 落在存储后端（`store.get_refverify` /
`set_refverify`：MongoDB 一个集合，JSON 回退模式一个文件），所以刷新页面、换浏览器、
隔天再看都还在；同一篇论文重复核验只补查没有结论的条目（`passed` 一直复用，
`failed` 复用 `REF_VERIFY_FAILED_TTL`（默认 7 天），`pending` 下次重查）。

设计上不依赖 LLM：这里的“Agent”指学术库检索工具链（确定性、可缓存、可审计）。
对外接口：`verify_references()`（跑一轮核验）、`attach_verify()`（把已存结果并进
`GET /api/doc/{id}/refs` 的响应）、`load_state()`（只读缓存，不联网）。
"""
from __future__ import annotations

import hashlib
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Any

log = logging.getLogger("uvicorn.error")

__all__ = [
    "STATUS_PENDING", "STATUS_PASSED", "STATUS_FAILED", "STATUS_LABELS",
    "VERIFY_VERSION", "verify_references", "attach_verify", "load_state",
]

STATUS_PENDING = "pending"      # 待核验
STATUS_PASSED = "passed"        # 核验通过
STATUS_FAILED = "failed"        # 核验不通过

STATUS_LABELS = {
    STATUS_PENDING: "待核验",
    STATUS_PASSED: "核验通过",
    STATUS_FAILED: "核验不通过",
}

VERIFY_VERSION = 1
MAX_ENTRIES = 120          # 单篇最多核验这么多条（与导出侧的上限一致）
WORKERS = 3                # 并发核验的条数（每条内部还会并发查多个库）
DEADLINE = 150.0           # 一轮核验的总时长上限（秒），超时剩下的记 pending
REF_VERIFY_FAILED_TTL = 7 * 86400      # “核验不通过”结论的复用期（秒）

# 同一篇论文的核验在进程内串行：并发点击只让一个请求联网，其余等它写完缓存。
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock(key: str) -> threading.Lock:
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = _LOCKS[key] = threading.Lock()
        return lock


# =====================================================================
#  指纹 / 缓存
# =====================================================================
def _cfg_sig(cfg: dict | None) -> str:
    """学术库配置指纹：换了 Key（或第一次配 Key）后旧结论失效、重新核验。

    只看「有没有 Key / 邮箱」，**不看** Semantic Scholar 的服务地址：那个地址永远有
    默认值（走兼容代理），把它算进指纹会让“没配 Key 但有默认地址”和“完全没配置”
    被当成两套配置，白白把整篇的结论作废一次。
    """
    cfg = cfg or {}
    return ",".join(
        f"{name}={1 if str(cfg.get(name) or '').strip() else 0}"
        for name in ("OPENALEX_API_KEY", "SEMANTIC_SCHOLAR_API_KEY", "SCHOLARLY_MAILTO"))


def _norm(text: Any, limit: int = 2000) -> str:
    return " ".join(str(text or "").split())[:limit]


def _text_hash(text: Any) -> str:
    """条目原文的短指纹：引用列表变了（重解析 / 换论文）就认不出旧结论。"""
    return hashlib.sha256(_norm(text, 2000).encode("utf-8")).hexdigest()[:16]


def _fingerprint(entries: list[dict], cfg: dict | None) -> str:
    parts = [f"v{VERIFY_VERSION}", "cfg:" + _cfg_sig(cfg)]
    for entry in entries:
        parts.append(f"{entry.get('i')}:{_text_hash(entry.get('text'))}")
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _read_cache(store, doc_id: str) -> dict | None:
    if store is None or not doc_id:
        return None
    getter = getattr(store, "get_refverify", None)
    if not callable(getter):
        return None
    try:
        data = getter(doc_id)
    except Exception:                     # 缓存读失败不能影响核验
        return None
    return data if isinstance(data, dict) else None


def load_state(store, doc_id: str, entries: list[dict] | None = None,
               *, cfg: dict | None = None, refresh: bool = False,
               reuse_failed_all: bool = False) -> dict[int, dict]:
    """读上次的核验结论，返回 `{条目下标: 记录}`（可直接复用，不联网）。

    复用规则（保守）：
      * `passed`：**一直复用** —— 文献是否真实存在不随时间变化；
      * `failed`：`REF_VERIFY_FAILED_TTL`（默认 7 天）内复用，过期后重查；
        传 `reuse_failed_all=True`（“只核验未核验的”）时**不论多久都复用**；
      * `pending`（网络不可用 / 限流）：**不复用**，下次再试。

    传了 `entries` 时还会校验整张列表的指纹（列表/配置一变就整体作废）；
    只传 `doc_id`（`attach_verify` 用）时按每条自带的 `hash` 逐条对，
    引用列表部分变化也能保住没变的那几条。
    """
    if refresh:
        return {}
    cached = _read_cache(store, doc_id)
    if not cached:
        return {}
    if int(cached.get("version") or 0) != VERIFY_VERSION:
        return {}
    if entries is not None and cached.get("fingerprint") != _fingerprint(entries, cfg):
        return {}
    try:
        at = float(cached.get("at") or 0)
    except (TypeError, ValueError):
        at = 0.0
    failed_ok = reuse_failed_all or (bool(at) and (time.time() - at) <= REF_VERIFY_FAILED_TTL)
    out: dict[int, dict] = {}
    for key, rec in (cached.get("entries") or {}).items():
        if not isinstance(rec, dict):
            continue
        try:
            idx = int(key)
        except (TypeError, ValueError):
            continue
        status = str(rec.get("status") or "")
        if status == STATUS_PASSED or (status == STATUS_FAILED and failed_ok):
            out[idx] = rec
    return out


def _save_state(store, doc_id: str, entries: list[dict], state: dict[int, dict],
                *, cfg: dict | None, started: float) -> bool:
    if store is None or not doc_id:
        return False
    setter = getattr(store, "set_refverify", None)
    if not callable(setter):
        return False
    payload = {
        "version": VERIFY_VERSION,
        "doc_id": doc_id,
        "fingerprint": _fingerprint(entries, cfg),
        "at": time.time(),
        "at_iso": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "started_at": started,
        "counts": _counts([state.get(e.get("i")) for e in entries]),
        "entries": {str(idx): rec for idx, rec in state.items() if isinstance(rec, dict)},
    }
    try:
        setter(doc_id, payload)
    except Exception:                     # 写缓存失败只是下次还要再查一遍
        log.warning("参考文献核验结果写入失败：%s", doc_id, exc_info=True)
        return False
    return True


# =====================================================================
#  单条核验 → 前端结构
# =====================================================================
def _similarity(ev: dict) -> float | None:
    best = ev.get("best") if isinstance(ev.get("best"), dict) else {}
    try:
        value = float(best.get("similarity"))
    except (TypeError, ValueError):
        return None
    if value != value:                    # NaN
        return None
    return max(0.0, min(1.0, value))


def _normalize(index: int, raw: str, ev: dict, *, nz, now_iso: str) -> dict:
    """学术库证据（`note_out._verify_reference` 的返回）→ 前端记录。"""
    best = ev.get("best") if isinstance(ev.get("best"), dict) else {}
    raw_status = str(ev.get("status") or "unverified").strip().lower()
    sim = _similarity(ev)
    strong = bool(nz._find_doi(raw) or nz._find_arxiv(raw))

    if raw_status == "verified":
        status = STATUS_PASSED
        confidence = 1.0 if strong else max(sim or 0.0, 0.9)
    elif raw_status == "likely":
        status = STATUS_PASSED
        confidence = min(max(sim or 0.0, 0.68), 0.9)
    elif raw_status == "not_found":
        status = STATUS_FAILED
        confidence = min(sim, 0.4) if sim is not None else None
    else:                                 # unverified：网络不可用 / 限流 / 缺检索词
        status = STATUS_PENDING
        confidence = None

    doi = _norm(best.get("doi"), 120)
    url = _norm(best.get("url"), 400)
    if not url and doi:
        url = "https://doi.org/" + doi
    if not url and raw_status == "verified":
        arxiv = nz._find_arxiv(raw)
        if arxiv:
            url = "https://arxiv.org/abs/" + arxiv

    return {
        "i": int(index),
        "hash": _text_hash(raw),
        "status": status,
        "status_label": STATUS_LABELS.get(status, ""),
        "confidence": (round(float(confidence), 3)
                       if isinstance(confidence, (int, float)) else None),
        "url": url,
        "doi": doi,
        "title": _norm(best.get("title"), 300),
        "year": best.get("year") if isinstance(best.get("year"), int) else None,
        "venue": _norm(best.get("venue"), 160),
        "source": _norm(ev.get("sources", [""])[-1] if ev.get("sources") else "", 40),
        "raw_status": raw_status,
        "message": _norm(ev.get("message"), 200),
        "checked_at": now_iso,
    }


def _pending_record(index: int, raw: str, message: str, now_iso: str) -> dict:
    return {
        "i": int(index), "hash": _text_hash(raw), "status": STATUS_PENDING,
        "status_label": STATUS_LABELS[STATUS_PENDING], "confidence": None,
        "url": "", "doi": "", "title": "", "year": None, "venue": "",
        "source": "", "raw_status": "unverified",
        "message": message[:200], "checked_at": now_iso,
    }


def _counts(records) -> dict:
    counts = {STATUS_PASSED: 0, STATUS_FAILED: 0, STATUS_PENDING: 0}
    for rec in records:
        status = str((rec or {}).get("status") or STATUS_PENDING)
        counts[status if status in counts else STATUS_PENDING] += 1
    counts["total"] = sum(counts.values())
    return counts


# =====================================================================
#  对外：跑一轮核验
# =====================================================================
def verify_references(doc: dict, *, store=None, doc_id: str = "",
                      cfg: dict | None = None, refresh: bool = False,
                      only_pending: bool = False,
                      workers: int = WORKERS, deadline: float = DEADLINE) -> dict:
    """把这篇论文的**整张参考文献列表**核验一遍（阻塞，调用方放进线程池）。

    `cfg` 是当前账号的学术库配置（`OPENALEX_API_KEY` / `SEMANTIC_SCHOLAR_API_KEY` /
    `SEMANTIC_SCHOLAR_BASE_URL` / `SCHOLARLY_MAILTO`，见
    `server/api/settings.scholar_agent_config`），不传就回落到环境变量 / `.env`。
    `store` / `doc_id` 是结果落库的位置。

    三种入口：
      * 默认：复用 `passed`（永远）与 `failed`（7 天内），只补查没有结论的条目；
      * `only_pending=True`（「重新核验」按钮）：连过期的 `failed` 也复用，
        **只查还没结论的条目**（超时 / 限流的那几条）；
      * `refresh=True`（「强制重新联网核验」）：全部重查。
    """
    from .pdf_refs import build_refs
    from .agents.skills import note_out as nz      # 延迟导入：启动时不拉重依赖

    started = time.time()
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%S")
    entries = [e for e in ((build_refs(doc) or {}).get("entries") or [])
               if isinstance(e, dict)][:MAX_ENTRIES]
    if not entries:
        return {"ok": True, "doc_id": doc_id, "entries": [],
                "counts": _counts([]), "reused": 0, "elapsed_ms": 0,
                "checked_at": now_iso, "message": "这篇论文没有识别到参考文献"}

    lock = _lock(f"ref-verify:{doc_id or id(doc)}")
    with lock:
        state = load_state(store, doc_id, entries, cfg=cfg, refresh=refresh,
                           reuse_failed_all=only_pending and not refresh)
        reused = len(state)
        todo = [e for e in entries if e.get("i") not in state]

        def work(entry: dict) -> tuple[int, dict]:
            idx = int(entry.get("i") or 0)
            raw = str(entry.get("text") or "")
            try:
                ev = nz._verify_reference(
                    idx + 1, title=nz._guess_title(raw), authors=nz._guess_authors(raw),
                    year=nz._find_year(raw), doi=nz._find_doi(raw),
                    arxiv=nz._find_arxiv(raw), query=raw, cfg=cfg)
                return idx, _normalize(idx, raw, ev, nz=nz, now_iso=now_iso)
            except Exception as exc:          # 单条失败不影响整批
                return idx, _pending_record(idx, raw, f"核验失败：{exc}", now_iso)

        if todo:
            budget = max(5.0, float(deadline))
            with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
                futures = {pool.submit(work, e): e for e in todo}
                done, pending = wait(futures, timeout=budget * 0.75)
                for future in done:
                    idx, rec = future.result()
                    state[idx] = rec
                for future in pending:        # 超时：剩下的先记「待核验」
                    future.cancel()
                    entry = futures[future]
                    state[int(entry.get("i") or 0)] = _pending_record(
                        int(entry.get("i") or 0), str(entry.get("text") or ""),
                        "核验超时，未能完成检索", now_iso)

        _save_state(store, doc_id, entries, state, cfg=cfg, started=started)

    ordered = [state[e.get("i")] for e in entries if e.get("i") in state]
    counts = _counts(ordered)
    elapsed = int((time.time() - started) * 1000)
    log.info("参考文献核验 %s：共 %d 条，通过 %d / 不通过 %d / 待核验 %d（复用 %d，%dms）",
             doc_id or "-", counts["total"], counts[STATUS_PASSED],
             counts[STATUS_FAILED], counts[STATUS_PENDING], reused, elapsed)
    return {
        "ok": True,
        "doc_id": doc_id,
        "entries": ordered,
        "counts": counts,
        "reused": reused,
        "checked": counts["total"] - reused,
        "elapsed_ms": elapsed,
        "checked_at": now_iso,
    }


def attach_verify(refs: dict, store, doc_id: str) -> dict:
    """把已存的核验结果并进 `build_refs()` 的响应（`GET /api/doc/{id}/refs` 用）。

    只读缓存、不联网；条目原文指纹对不上（引用列表变过）的那条不挂。
    """
    if not isinstance(refs, dict):
        return refs
    entries = [e for e in (refs.get("entries") or []) if isinstance(e, dict)]
    if not entries:
        return refs
    cached = _read_cache(store, doc_id) or {}
    if int(cached.get("version") or 0) != VERIFY_VERSION:
        return refs
    state = cached.get("entries") or {}
    attached: list[dict] = []
    for entry in entries:
        rec = state.get(str(entry.get("i")))
        if not isinstance(rec, dict):
            continue
        if rec.get("hash") and rec.get("hash") != _text_hash(entry.get("text")):
            continue                      # 条目变了：旧结论不再适用
        entry["verify"] = rec
        attached.append(rec)
    if attached:
        counts = _counts(attached)
        counts["total"] = len(entries)     # 总数按论文里的条目算（未核验的也算待核验）
        refs["verify"] = {
            "counts": counts,
            "checked_at": cached.get("at_iso") or "",
        }
    return refs
