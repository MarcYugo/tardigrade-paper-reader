"""参考文献核验：学术库顺序检索 → 文献链接 / 信任程度 / 核验状态。

数据从 `pdf_refs.build_refs(doc)` 来（就是引用卡片里那张 `entries` 列表），
逐条交给 `refs_search.verify_reference()`：
**OpenAlex → Crossref → arXiv → 网页搜索（Bing/Serper/Brave/Tavily）**，
前一个不通过就查下一个，命中即停；全都没通过时保留置信度最高的那一条。
（先按 DOI / arXiv 精确查是 `engine="auto"` 时的快速路径。）

**三种状态**（前端只用图标展示，`STATUS_LABELS` 是图标旁的 title 文案）：

| status | 含义 | 判定 |
| --- | --- | --- |
| `pending` | 待核验 | 还没查过 / 网络不可用 / 被限流（`unverified`） |
| `passed` | 核验通过 | 学术库检索到且信息对得上（`verified` / `likely`） |
| `failed` | 核验不通过 | 学术库里没有检索到匹配的文献（`not_found`） |

**信任程度**（`confidence`，0~1）来自命中那条文献的标题相似度，并按状态做保守收敛：
`passed` 至少 0.9（DOI / arXiv 精确命中直接 1.0）、`failed` 最高 0.4、`pending` 无值。

**存储只有一份**：阅读页（本模块）和导出（`agents/skills/note_out.py`）都读写
同一份结果（`store.get_refverify` / `set_refverify`，schema 2），所以「核验一次」
之后，**导出和阅读页都能直接复用**。每条结果按**原文哈希**对齐（重排/增删不受影响），
存原始证据（`verified` / `likely` / `not_found` / `unverified`），卡片字段由读取方派生。
旧版（按下标存的 `refverify`、以及导出侧的 `refcheck`）会在首次读取时懒迁移过来。

同一篇论文重复核验只补查没有结论的条目：`verified` / `likely` 一直复用，
`not_found` 复用 `REF_VERIFY_FAILED_TTL`（默认 7 天），`unverified` 下次重查。

设计上不依赖 LLM：这里的“Agent”指学术库检索工具链（确定性、可缓存、可审计）。
对外接口：
  * `start_verify()`（**后台**跑一轮核验，立刻返回进度；关弹窗/刷新页面都不打断）；
  * `run_status()`（当前/最近一次的进度，前端轮询用）；
  * `verify_references()`（同步跑一轮，`start_verify` 内部用）；
  * `attach_verify()`（把已存结果并进 `GET /api/doc/{id}/refs` 的响应）；
  * `load_state()`（只读缓存，不联网）。
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Any

from ..agents.tools.note_out_parse import (_find_arxiv, _find_doi,
                                           _find_year, _guess_authors,
                                           _guess_title)
from .refs_search import reset_sources, verify_reference

log = logging.getLogger("uvicorn.error")

__all__ = [
    "STATUS_PENDING", "STATUS_PASSED", "STATUS_FAILED", "STATUS_LABELS",
    "VERIFY_VERSION", "verify_references", "start_verify", "stop_verify",
    "run_status", "attach_verify", "load_state", "collect_entries",
    "entries_from_sections", "entries_from_refs", "load_records",
    "save_records", "load_evidence", "save_evidence",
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
WORKERS = 3                # 并发核验的条数（每条内部还会并发查多个库）
DEADLINE = 150.0           # 一轮核验的总时长下限（秒）；实际预算按条目数伸缩，见 verify_references
PER_ENTRY_BUDGET = 10.0    # 每条文献的平均时间预算（秒）：预算 = max(DEADLINE, 条数/并发 × 它)
REF_VERIFY_FAILED_TTL = 7 * 86400      # “核验不通过”结论的复用期（秒）
SAVE_EVERY = 3.0           # 核验进行中增量落库的间隔（秒）：跑一半刷新/重启也保得住已完成的条目
RUN_KEEP = 3600.0          # 跑完的状态再保留一小时（前端最后一轮轮询还能拿到结论）

# 同一篇论文的核验在进程内串行：并发点击只让一个请求联网，其余等它写完缓存。
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()

# 正在跑的核验（doc_id → 进度状态）。任务跑在独立线程里，跟 HTTP 请求的生死无关：
# 关弹窗、刷新页面、断开连接都不会打断它；前端靠 `run_status()` 轮询进度。
_RUNS: dict[str, dict] = {}
_RUNS_GUARD = threading.Lock()

# 「停止核验」的协作式信号（doc_id → Event）。只有 `verify_references` 的调度循环
# 会去看它：置位后不再发起新任务，已跑完的结果照常落库，未完成的留作「待核验」。
_STOPS: dict[str, threading.Event] = {}


def _lock(key: str) -> threading.Lock:
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = _LOCKS[key] = threading.Lock()
        return lock


def _prune_runs() -> None:
    """清掉跑完超过 `RUN_KEEP` 的状态（调用方需已持有 `_RUNS_GUARD`）。"""
    now = time.time()
    for key, status in list(_RUNS.items()):
        if (not status.get("running")
                and now - float(status.get("finished_ts") or 0) > RUN_KEEP):
            _RUNS.pop(key, None)
            _STOPS.pop(key, None)


def stop_verify(doc_id: str) -> dict:
    """请求停止这篇论文正在跑的核验（协作式：最多等一个调度轮询间隔）。

    置位 `_STOPS` 里的 Event 后，`verify_references` 的调度循环会立刻停止下发
    新任务；**已经查完的条目照常落库**，没跑完的留作「待核验」——下次点
    「核验未核验的（N 条）」接着查，不用从头再来。

    真正收尾（在飞的那几条请求结束）可能要 1~2 秒，所以返回的状态里
    `stopping=True`、`running` 仍是 `True`；前端继续轮询看到 `running=False` 才算完。
    """
    stop_ev = None
    with _RUNS_GUARD:
        status = _RUNS.get(doc_id) if doc_id else None
        stop_ev = _STOPS.get(doc_id) if doc_id else None
        if status and status.get("running"):
            status["stopping"] = True
        out = dict(status) if status else {"running": False, "doc_id": doc_id}
    if stop_ev is not None:
        stop_ev.set()
    return out


def run_status(doc_id: str) -> dict | None:
    """最近一次核验的进度快照（`running` / `done` / `total` / `counts` …）。

    没有在跑、也没跑过这篇论文时返回 `None`。前端轮询这个接口显示进度条。
    """
    if not doc_id:
        return None
    with _RUNS_GUARD:
        _prune_runs()
        status = _RUNS.get(doc_id)
        return dict(status) if status else None


# =====================================================================
#  指纹 / 缓存
# =====================================================================
def _cfg_sig(cfg: dict | None) -> str:
    """学术库配置指纹（只作为存档信息写入缓存，**不再**用它作废历史结论）。

    只看「有没有 Key / 邮箱 / 网页搜索」，**不看**具体服务地址：地址永远有默认值，
    把它算进指纹会让“没配 Key 但有默认地址”和“完全没配置”被当成两套配置。
    """
    cfg = cfg or {}
    return ",".join(
        f"{name}={1 if str(cfg.get(name) or '').strip() else 0}"
        for name in ("OPENALEX_API_KEY", "SCHOLARLY_MAILTO",
                     "WEB_SEARCH_PROVIDER", "WEB_SEARCH_API_KEY"))


def _norm(text: Any, limit: int = 2000) -> str:
    return " ".join(str(text or "").split())[:limit]


def _text_hash(text: Any) -> str:
    """条目原文的短指纹：重解析后这一条变了，就只重查这一条（见 `load_state`）。"""
    return hashlib.sha256(_norm(text, 2000).encode("utf-8")).hexdigest()[:16]


def _fingerprint(entries: list[dict], cfg: dict | None) -> str:
    """整张列表的指纹：**只写进缓存备查**，复用判断按每条自己的 `hash` 逐条对
    （见 `load_state`）—— 否则列表/配置一变就把整篇结论全作废、从头再查一遍。"""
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


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


#: 统一后的存储结构版本：2 = 按「原文哈希」存原始证据；1 = 旧的按下标存卡片字段
REF_VERIFY_SCHEMA = 2


def _write_cache(store, doc_id: str, payload: dict) -> bool:
    if store is None or not doc_id:
        return False
    setter = getattr(store, "set_refverify", None)
    if not callable(setter):
        return False
    try:
        setter(doc_id, payload)
        return True
    except Exception:                     # 写缓存失败只是下次还要再查一遍
        log.warning("参考文献核验结果写入失败：%s", doc_id, exc_info=True)
        return False


# =====================================================================
#  条目身份：按「原文」对齐，下标只当提示
# =====================================================================
def entries_from_refs(refs_entries: list[dict]) -> list[dict]:
    """把 `build_refs()` / 导出 sections 的条目统一成 `{key, hash, i, n, text}`。

    主键是原文哈希：引用列表增删/重排不会让结论失效；同一文献被列两遍时用
    `#2`、`#3` 区分（顺序稳定）。
    """
    out: list[dict] = []
    seen: dict[str, int] = {}
    for pos, entry in enumerate(refs_entries or []):
        if not isinstance(entry, dict):
            continue
        text = str(entry.get("text") or "")
        h = _text_hash(text)
        occ = seen.get(h, 0) + 1
        seen[h] = occ
        i = _as_int(entry.get("i"))
        n = _as_int(entry.get("n"))
        if i is None:
            i = pos
        if n is None or n <= 0:
            n = pos + 1
        out.append({"key": h if occ == 1 else f"{h}#{occ}",
                    "hash": h, "i": i, "n": n, "text": text})
    return out


def collect_entries(doc: dict) -> list[dict]:
    """论文 → 统一条目列表（阅读页与导出共用，避免两边的编号对不上）。"""
    from ..pdf_refs import build_refs
    raw = [e for e in ((build_refs(doc) or {}).get("entries") or [])
           if isinstance(e, dict)]
    return entries_from_refs(raw)


def entries_from_sections(sections: dict) -> list[dict]:
    """导出用的分节数据（`sections["references"]["entries"]`）→ 统一条目列表。"""
    refs = (sections or {}).get("references") or {}
    raw = [e for e in (refs.get("entries") or []) if isinstance(e, dict)]
    normalized = []
    for pos, entry in enumerate(raw, 1):
        n = _as_int(entry.get("index"))
        normalized.append({"i": pos - 1, "n": n if n and n > 0 else pos,
                           "text": str(entry.get("text") or "")})
    return entries_from_refs(normalized)


def _evidence_from_v1(rec: dict) -> dict:
    """旧 `refverify`（v1，按下标存归一化卡片）→ 原始证据（结构尽量对齐）。"""
    raw_status = str(rec.get("raw_status") or "").strip().lower()
    status = raw_status or {"passed": "verified",
                            "failed": "not_found"}.get(str(rec.get("status") or ""),
                                                       "unverified")
    source = str(rec.get("source") or "")
    return {
        "ok": True, "status": status, "message": rec.get("message") or "",
        "best": {"title": rec.get("title") or "", "year": rec.get("year"),
                 "doi": rec.get("doi") or "", "url": rec.get("url") or "",
                 "similarity": rec.get("confidence")},
        "candidates": [],
        "sources": [source] if source else [],
        "errors": [], "partial": True,
    }


def _record(entry: dict, evidence: dict, *, at: float | None = None,
            at_iso: str = "") -> dict:
    """一条统一结果：条目身份 + 原始证据 + 核验时间。"""
    ts = float(at if at else time.time())
    return {
        "key": entry["key"], "hash": entry["hash"],
        "i": entry["i"], "n": entry["n"], "text": entry["text"],
        "evidence": evidence,
        "checked_at": at_iso or time.strftime("%Y-%m-%dT%H:%M:%S",
                                              time.localtime(ts)),
        "checked_at_ts": ts,
    }


def _refcheck_records(store, doc_id: str, entries: list[dict]) -> dict[str, dict]:
    """把旧 `refcheck`（导出缓存，按引用编号存完整证据）搬进统一结构。"""
    if store is None or not doc_id:
        return {}
    getter = getattr(store, "get_refcheck", None)
    if not callable(getter):
        return {}
    try:
        legacy = getter(doc_id)
    except Exception:
        return {}
    refs = legacy.get("references") if isinstance(legacy, dict) else None
    if not isinstance(refs, dict) or not refs:
        return {}
    by_n = {e["n"]: e for e in entries}
    by_i = {e["i"]: e for e in entries}
    at = float(legacy.get("at") or 0)
    at_iso = str(legacy.get("at_iso") or "")
    out: dict[str, dict] = {}
    for rid, ev in refs.items():
        if not isinstance(ev, dict):
            continue
        rid_i = _as_int(rid)
        entry = by_n.get(rid_i)
        if entry is None and rid_i is not None:
            entry = by_i.get(rid_i - 1)
        if entry is None:
            continue
        out[entry["key"]] = _record(entry, ev, at=at, at_iso=at_iso)
    return out


def load_records(store, doc_id: str, entries: list[dict]) -> dict[str, dict]:
    """读这篇论文的**全部**已存结论（`{key: 记录}`），按当前条目过滤。

    兼容三种位置：v2（`refverify`，原文哈希）→ v1（`refverify`，下标）→
    `refcheck`（旧导出缓存）。读到老结构时**顺手迁成 v2 写回**——从此只有一份。
    """
    if not entries:
        return {}
    cached = _read_cache(store, doc_id)
    if isinstance(cached, dict) and int(cached.get("schema") or 0) >= REF_VERIFY_SCHEMA:
        by_key = {e["key"]: e for e in entries}
        out: dict[str, dict] = {}
        for key, rec in (cached.get("entries") or {}).items():
            if not isinstance(rec, dict) or key not in by_key:
                continue
            if rec.get("hash") and rec["hash"] != by_key[key]["hash"]:
                continue                  # 原文变了：只重查这一条
            out[key] = rec
        return out

    records: dict[str, dict] = {}
    if isinstance(cached, dict):
        by_i = {e["i"]: e for e in entries}
        for idx, rec in (cached.get("entries") or {}).items():
            if not isinstance(rec, dict):
                continue
            entry = by_i.get(_as_int(idx))
            if not entry:
                continue
            if rec.get("hash") and rec["hash"] != entry["hash"]:
                continue
            records[entry["key"]] = _record(
                entry, _evidence_from_v1(rec),
                at=float(cached.get("at") or 0),
                at_iso=str(cached.get("at_iso") or ""))
    if not records:
        records = _refcheck_records(store, doc_id, entries)
    if records:
        save_records(store, doc_id, records)      # 懒迁移：下次直接读 v2
    return records


def save_records(store, doc_id: str, records: dict[str, dict]) -> bool:
    """把统一结果整篇写回 `refverify`（schema 2）——**唯一**的写入位置。"""
    cards = [_normalize(int(r.get("i") or 0), r.get("text") or "",
                        r.get("evidence") or {},
                        now_iso=str(r.get("checked_at") or ""))
             for r in records.values() if isinstance(r, dict)]
    payload = {
        "schema": REF_VERIFY_SCHEMA,
        "doc_id": doc_id,
        "at": time.time(),
        "at_iso": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "counts": _counts(cards),
        "entries": {k: r for k, r in records.items() if isinstance(r, dict)},
    }
    return _write_cache(store, doc_id, payload)


def _reusable(record: dict, *, reuse_failed_all: bool = False) -> bool:
    """这条结论现在还能不能直接复用（不联网）。"""
    ev = record.get("evidence") if isinstance(record, dict) else {}
    status = str((ev or {}).get("status") or "").strip().lower()
    if status in ("verified", "likely"):
        return True
    if status == "not_found":
        return bool(reuse_failed_all) or (
            time.time() - float(record.get("checked_at_ts") or 0)
            <= REF_VERIFY_FAILED_TTL)
    return False


def load_evidence(store, doc_id: str, entries: list[dict], *,
                  reuse_failed_all: bool = False) -> dict[int, dict]:
    """导出口径：返回 `{引用编号: 证据}`（只含仍可复用的结论，不联网）。"""
    records = load_records(store, doc_id, entries)
    return {e["n"]: records[e["key"]]["evidence"]
            for e in entries
            if e["key"] in records
            and _reusable(records[e["key"]], reuse_failed_all=reuse_failed_all)}


def save_evidence(store, doc_id: str, entries: list[dict],
                  evidence_by_id: dict) -> bool:
    """导出口径：把 `{引用编号: 证据}` 合并进统一结果（与阅读页共用一份）。"""
    if not entries or not evidence_by_id:
        return False
    records = load_records(store, doc_id, entries)
    changed = False
    for entry in entries:
        ev = evidence_by_id.get(entry["n"])
        if not isinstance(ev, dict):
            ev = evidence_by_id.get(str(entry["n"]))
        if not isinstance(ev, dict):
            continue
        status = str(ev.get("status") or "").strip().lower()
        if status not in ("verified", "likely", "not_found", "unverified"):
            continue
        records[entry["key"]] = _record(entry, ev)
        changed = True
    if not changed:
        return False
    return save_records(store, doc_id, records)


def load_state(store, doc_id: str, entries: list[dict] | None = None,
               *, cfg: dict | None = None, refresh: bool = False,
               reuse_failed_all: bool = False) -> dict[int, dict]:
    """**兼容旧调用**：返回 `{条目下标: 归一化卡片}`（只含可复用的结论）。

    新代码请用 `load_records()` / `load_evidence()`。`cfg` 只为签名兼容保留。
    """
    if refresh or not entries:
        return {}
    normalized = entries_from_refs(
        [{"i": e.get("i"), "n": e.get("n"), "text": e.get("text")}
         for e in entries])
    records = load_records(store, doc_id, normalized)
    out: dict[int, dict] = {}
    for entry in normalized:
        rec = records.get(entry["key"])
        if rec and _reusable(rec, reuse_failed_all=reuse_failed_all):
            out[entry["i"]] = _normalize(entry["i"], entry["text"],
                                         rec["evidence"],
                                         now_iso=rec.get("checked_at") or "")
    return out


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


def _normalize(index: int, raw: str, ev: dict, *, now_iso: str) -> dict:
    """学术库证据（`refs_search.verify_reference` 的返回）→ 前端记录。"""
    best = ev.get("best") if isinstance(ev.get("best"), dict) else {}
    raw_status = str(ev.get("status") or "unverified").strip().lower()
    sim = _similarity(ev)
    strong = bool(_find_doi(raw) or _find_arxiv(raw))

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
        arxiv = _find_arxiv(raw)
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
                      only_pending: bool = False, only_failed: bool = False,
                      progress=None, workers: int = WORKERS,
                      deadline: float = DEADLINE, should_stop=None) -> dict:
    """把这篇论文的**整张参考文献列表**核验一遍（阻塞，调用方放进线程池）。

    `cfg` 是当前账号的学术库配置（`OPENALEX_API_KEY` / `SCHOLARLY_MAILTO` /
    `WEB_SEARCH_PROVIDER` 等，见 `server/api/settings.scholar_agent_config`），
    不传就回落到环境变量 / `.env`。
    `store` / `doc_id` 是结果落库的位置。

    `progress(done, total, reused, counts)` 是进度回调（可为 `None`）：每完成一批条目
    以及结束时各调一次，`start_verify()` 用它更新前端轮询看到的进度。
    `done` 只统计**真正查过**的条目；到了时间预算还没轮到的条目会记成 `pending`
    占位记录（`pending_left` / `message` 里能看到），不会把进度顶到 100%。

    三种入口：
      * 默认：复用 `passed`（永远）与 `failed`（7 天内），只补查没有结论的条目；
      * `only_pending=True`（「核验未核验的」按钮）：连过期的 `failed` 也复用，
        **只查还没结论的条目**（超时 / 限流的那几条）；
      * `only_failed=True`（「核验未通过的文献」按钮）：**只复用已通过的结论**，
        `failed` / `pending` 的条目重新联网核验；
      * `refresh=True`（「强制重新联网核验」）：全部重查。

    `should_stop` 是可选的「停止核验」回调（`threading.Event.is_set`）：每轮调度前
    调一次，返回真就停下 —— 已跑完的条目照常落库，未跑完的留作 `pending`，
    不在本轮写「核验超时」占位记录（否则下次会被当成已查过）。
    """
    started = time.time()
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%S")
    # 整张参考文献列表都核验：不按条数截断（截断会让多出来的条目永远没有结论）
    entries = collect_entries(doc)
    if not entries:
        return {"ok": True, "doc_id": doc_id, "entries": [],
                "counts": _counts([]), "reused": 0, "elapsed_ms": 0,
                "checked_at": now_iso, "message": "这篇论文没有识别到参考文献"}

    lock = _lock(f"ref-verify:{doc_id or id(doc)}")
    with lock:
        reset_sources()
        reuse_failed_all = only_pending and not refresh and not only_failed
        stored = {} if refresh else load_records(store, doc_id, entries)
        state = {key: rec for key, rec in stored.items()
                 if _reusable(rec, reuse_failed_all=reuse_failed_all)}
        if only_failed and not refresh:
            # 「核验未通过的文献」：只复用已通过的结论（verified / likely），
            # failed / unverified 的条目留给本轮重查。
            state = {
                key: rec for key, rec in state.items()
                if str((rec.get("evidence") or {}).get("status") or "")
                .strip().lower() in ("verified", "likely")
            }
        reused = len(state)
        total = len(entries)
        todo = [e for e in entries if e["key"] not in state]
        last_save = time.time()
        timed_out: set[str] = set()   # 本轮因超时没查成的条目（不算进进度）

        def cards(current: dict[str, dict]) -> list[dict]:
            out: list[dict] = []
            for entry in entries:
                rec = current.get(entry["key"])
                if isinstance(rec, dict):
                    out.append(_normalize(entry["i"], entry["text"],
                                          rec.get("evidence") or {},
                                          now_iso=str(rec.get("checked_at") or now_iso)))
                else:
                    out.append(_pending_record(entry["i"], entry["text"],
                                               "尚未核验", now_iso))
            return out

        def report(force_save: bool = False) -> None:
            """把当前进度报给调用方（前端轮询用），并按节流增量落库。

            增量落库很关键：跑到一半刷新页面 / 进程重启时，已经查完的条目
            下次打开就是现成的，不会白查一遍（也避免限流）。
            """
            nonlocal last_save
            if progress is not None:
                try:
                    # 进度只算「真正查过」的条目：超时占位记录不算完成，
                    # 否则会出现「进度 100% 但还有 N 条待核验」。
                    progress(len(state) - len(timed_out), total, reused,
                             _counts(cards(state)))
                except Exception:         # 进度回调失败不能影响核验
                    log.debug("核验进度回调失败", exc_info=True)
            now = time.time()
            if force_save or now - last_save >= SAVE_EVERY:
                if save_records(store, doc_id, state):
                    last_save = now

        def work(entry: dict) -> tuple[dict, dict]:
            raw = entry["text"]
            try:
                ev = verify_reference(
                    entry["n"], title=_guess_title(raw), authors=_guess_authors(raw),
                    year=_find_year(raw), doi=_find_doi(raw),
                    arxiv=_find_arxiv(raw), query=raw, cfg=cfg)
            except Exception as exc:          # 单条失败不影响整批
                ev = {"ok": False, "reference_id": entry["n"],
                      "status": "unverified",
                      "message": f"核验失败：{exc}"[:200],
                      "candidates": [], "errors": []}
            return entry, ev

        report()                              # 先报一次「复用 / 待查」的初始进度
        stopped = False
        stopped_left = 0
        if todo:
            # 预算随条目数伸缩：条目多时 150s 根本不够（3 并发 × 几十条），
            # 一到点就切一半剩「待核验」，看起来就像「跑完了却还有剩余」。
            budget = max(float(deadline),
                         (len(todo) / max(1, int(workers))) * PER_ENTRY_BUDGET)
            budget = max(budget, 1.0)
            deadline_at = time.time() + budget
            # 不用 `with`：用户可能中途点「停止核验」，需要能放弃还在跑的条目
            pool = ThreadPoolExecutor(max_workers=max(1, int(workers)))
            futures = {pool.submit(work, e): e for e in todo}
            try:
                while futures:                # 分小批等，边跑边报进度（并发 3 条，最多等 2s）
                    if should_stop is not None and should_stop():
                        stopped = True
                        log.info("参考文献核验 %s：收到停止请求，收尾中", doc_id or "-")
                        break
                    left = deadline_at - time.time()
                    if left <= 0:
                        break
                    done, _pending = wait(list(futures), timeout=min(1.0, left))
                    for future in done:
                        entry, ev = future.result()
                        futures.pop(future, None)
                        state[entry["key"]] = _record(entry, ev)
                    if done:
                        report()
                if not stopped and should_stop is not None and should_stop():
                    # 停止请求恰好在一批刚跑完时到达：也算「已停止」，只是没有剩余的
                    stopped = True
                    log.info("参考文献核验 %s：收到停止请求（本批刚好查完）",
                             doc_id or "-")
            finally:
                for future in list(futures):
                    future.cancel()
                # wait=False：停止时不等在飞的那几条请求（结果丢掉，条目留作「待核验」）
                pool.shutdown(wait=False, cancel_futures=True)
            # 收尾：把「已经跑完但还没来得及取回」的结果取回来（停止 / 超时都会走到这里）
            rest: list[tuple[Any, dict]] = []
            for future, entry in list(futures.items()):
                if future.done() and not future.cancelled():
                    try:
                        entry2, ev2 = future.result(timeout=0)
                        state[entry["key"]] = _record(entry2, ev2)
                        futures.pop(future, None)
                        continue
                    except Exception:         # 已取消 / 取结果失败：当作没查
                        pass
                rest.append((future, entry))
            if stopped:
                stopped_left = len(rest)     # 停止：不写占位记录，留作下次再查
                log.info("参考文献核验 %s：已停止，剩 %d 条未查", doc_id or "-",
                         stopped_left)
            else:
                for _future, entry in rest:   # 超时：剩下的先记「待核验」
                    timed_out.add(entry["key"])
                    state[entry["key"]] = _record(entry, {
                        "ok": False, "reference_id": entry["n"],
                        "status": "unverified",
                        "message": "核验超时，未能完成检索",
                        "candidates": [], "errors": []})

        save_records(store, doc_id, state)
        last_save = time.time()
        report()

    ordered = cards(state)
    counts = _counts(ordered)
    elapsed = int((time.time() - started) * 1000)
    done = len(state) - len(timed_out)
    log.info("参考文献核验 %s：共 %d 条，通过 %d / 不通过 %d / 待核验 %d"
             "（复用 %d，超时未查 %d，%dms）",
             doc_id or "-", counts["total"], counts[STATUS_PASSED],
             counts[STATUS_FAILED], counts[STATUS_PENDING], reused,
             len(timed_out), elapsed)
    message = (("已停止核验：已查完的 %d 条结果已保存，还剩 %d 条待核验，可稍后点「核验未核验的」接着查"
                % (done - reused, stopped_left)) if stopped and stopped_left else
               ("已停止核验：本轮条目都已查完，结果已保存") if stopped else
               (f"本轮有 {len(timed_out)} 条因超时未完成，可稍后点「核验未核验的」继续"
                if timed_out else ""))
    return {
        "ok": True,
        "doc_id": doc_id,
        "entries": ordered,
        "counts": counts,
        "reused": reused,
        "checked": counts["total"] - reused,
        "done": done,                 # 真正查过的条数（不含超时占位）
        "pending_left": stopped_left if stopped else len(timed_out),
        "stopped": stopped,
        "stopped_left": stopped_left,
        "elapsed_ms": elapsed,
        "checked_at": now_iso,
        "message": message,
    }


def start_verify(doc: dict, *, store=None, doc_id: str = "", cfg: dict | None = None,
                 refresh: bool = False, only_pending: bool = False,
                 only_failed: bool = False,
                 workers: int = WORKERS, deadline: float = DEADLINE,
                 verify_runner=None, mode: str = "mechanical") -> dict:
    """在**后台线程**里启动一轮核验，立刻返回进度（不阻塞 HTTP 请求）。

    为什么不用 `run_in_threadpool` 等结果：那样核验的寿命就跟这次请求绑在一起 ——
    用户关弹窗 / 刷新页面 / 断网都会让请求结束，前端再也拿不到结果，重新打开时
    只能看到旧数据、再点一次还得重查。放到独立线程后：

      * 关弹窗、刷新页面、关闭标签页都**不会中断**核验（只有进程退出才断）；
      * 前端按秒轮询 `run_status()`（或 `GET /refs/verify/status`）就能看到进度；
      * 同一篇论文已有一轮在跑时不重复启动，直接返回当前进度
        （避免重复联网 / 触发学术库或网页搜索限流）；
      * 想提前收工就调 `stop_verify()`（前端「停止核验」按钮）：它是**协作式**的，
        只停下发新任务，已在跑的几条会自然结束，已完成的结果照常落库。

    `verify_runner`：可选的核验实现（如 `agents/skills/ref_verify.py` 的 Agent 技能），
    签名为 `runner(*, doc, store, doc_id, cfg, refresh, only_pending, progress,
    should_stop)`，返回与 `verify_references()` 同形的结果；为空时走机械核验。
    `mode`：写进运行状态的来源标记（`mechanical` / `agent`），结束时以 runner 返回的
    `result["mode"]` 为准（Agent 不可用时 runner 内部会回退并改写它）。
    """
    key = doc_id or f"id:{id(doc)}"
    stop_ev = threading.Event()      # 本轮核验的「停止」信号（协作式，见 verify_references）
    with _RUNS_GUARD:
        _prune_runs()
        current = _RUNS.get(key)
        if current and current.get("running"):
            return dict(current)
        status: dict[str, Any] = {
            "running": True,
            "doc_id": doc_id,
            "started_ts": time.time(),
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "finished_at": "",
            "elapsed_ms": 0,
            "total": 0,
            "done": 0,
            "pending_left": 0,
            "reused": 0,
            "counts": {STATUS_PASSED: 0, STATUS_FAILED: 0,
                       STATUS_PENDING: 0, "total": 0},
            "refresh": bool(refresh),
            "only_pending": bool(only_pending),
            "only_failed": bool(only_failed),
            "stopping": False,
            "stopped": False,
            "error": "",
            "message": "",
            "mode": str(mode or "mechanical"),
        }
        _RUNS[key] = status
        _STOPS[key] = stop_ev

    def on_progress(done: int, total: int, reused: int, counts: dict) -> None:
        with _RUNS_GUARD:
            status.update({"done": int(done), "total": int(total),
                           "reused": int(reused), "counts": dict(counts)})

    def _run_verification() -> dict:
        kwargs = dict(doc=doc, store=store, doc_id=doc_id, cfg=cfg,
                      refresh=refresh, only_pending=only_pending,
                      only_failed=only_failed,
                      progress=on_progress, should_stop=stop_ev.is_set)
        if verify_runner is not None:
            return verify_runner(**kwargs)
        return verify_references(**kwargs, workers=workers, deadline=deadline)

    def runner() -> None:
        try:
            result = _run_verification()
            if inspect.isawaitable(result):      # 异步 runner：后台线程里跑一个事件循环
                async def _run_async():
                    try:
                        return await result
                    finally:
                        try:
                            from ..agents.llm import close_async_clients
                            await close_async_clients()
                        except Exception:
                            pass
                result = asyncio.run(_run_async())
        except Exception as exc:              # 后台线程里的异常只能记在状态里
            log.warning("参考文献核验异常：%s", doc_id or "-", exc_info=True)
            with _RUNS_GUARD:
                status.update({"error": f"核验失败：{exc}"})
        else:
            counts = result.get("counts") or {}
            total = int(counts.get("total") or status["total"])
            # 收尾时 done 用「真正查过的条数」：超时没查的留空，别把进度顶到 100%
            done = result.get("done")
            done = int(total if done is None else done)
            with _RUNS_GUARD:
                status.update({
                    "total": total,
                    "done": done,
                    "pending_left": int(result.get("pending_left") or 0),
                    "reused": int(result.get("reused") or 0),
                    "counts": dict(counts or status["counts"]),
                    "elapsed_ms": int(result.get("elapsed_ms") or 0),
                    "message": str(result.get("message") or ""),
                    "stopped": bool(result.get("stopped")),
                    "mode": str(result.get("mode") or status.get("mode")
                                or "mechanical"),
                })
        finally:
            with _RUNS_GUARD:
                status["running"] = False
                status["stopping"] = False
                status["finished_ts"] = time.time()
                status["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")

    threading.Thread(target=runner, name=f"ref-verify:{key}", daemon=True).start()
    return dict(status)


def attach_verify(refs: dict, store, doc_id: str) -> dict:
    """把已存的核验结果并进 `build_refs()` 的响应（`GET /api/doc/{id}/refs` 用）。

    只读缓存、不联网；条目原文指纹对不上（引用列表变过）的那条不挂。
    如果这篇论文的核验正在后台跑（或刚跑完），额外带一个 `verify.run` 进度，
    前端刷新页面 / 重新打开弹窗后就能接着显示进度。
    """
    if not isinstance(refs, dict):
        return refs
    raw_entries = [e for e in (refs.get("entries") or []) if isinstance(e, dict)]
    if not raw_entries:
        return refs
    entries = entries_from_refs(raw_entries)
    records = load_records(store, doc_id, entries)
    attached: list[dict] = []
    for raw, entry in zip(raw_entries, entries):
        rec = records.get(entry["key"])
        if not isinstance(rec, dict):
            continue                      # 这条从没核验过 / 原文变了
        card = _normalize(entry["i"], entry["text"], rec.get("evidence") or {},
                          now_iso=str(rec.get("checked_at") or ""))
        raw["verify"] = card
        attached.append(card)
    if attached:
        counts = _counts(attached)
        counts["total"] = len(entries)     # 总数按论文里的条目算（未核验的也算待核验）
        # 一条记录都没有的条目（从没核验过 / 上次没跑到）也必须算进 pending，
        # 否则「? 0」和按钮上的「核验未核验的（N 条）」会互相矛盾。
        counts[STATUS_PENDING] = max(
            0, counts["total"] - counts[STATUS_PASSED] - counts[STATUS_FAILED])
        refs["verify"] = {
            "counts": counts,
            "checked_at": max((c.get("checked_at") or "" for c in attached),
                              default=""),
        }
    status = run_status(doc_id)
    if status:
        info = refs.get("verify")
        if not isinstance(info, dict):
            # 还没任何结论（刚开跑）：计数直接取自进度，避免只能看到全「?」
            info = refs["verify"] = {
                "counts": dict(status.get("counts") or _counts([])),
                "checked_at": (status.get("finished_at")
                               or status.get("started_at") or ""),
            }
        info["run"] = {
            "running": bool(status.get("running")),
            "started_at": status.get("started_at") or "",
            "finished_at": status.get("finished_at") or "",
            "elapsed_ms": int(status.get("elapsed_ms") or 0),
            "done": int(status.get("done") or 0),
            "total": int(status.get("total") or 0),
            "pending_left": int(status.get("pending_left") or 0),
            "reused": int(status.get("reused") or 0),
            "counts": dict(status.get("counts") or {}),
            "error": status.get("error") or "",
            "message": status.get("message") or "",
            "mode": status.get("mode") or "",
        }
    return refs
