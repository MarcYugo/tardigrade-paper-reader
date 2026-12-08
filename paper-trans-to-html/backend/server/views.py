"""给前端的视图拼装：论文行、共享状态、按页切片、transfer key 列表。"""
from __future__ import annotations

from .. import auth as auth_mod, keydigest, records
from . import runtime


def share_state(rec: dict, me: str) -> dict:
    """给前端的共享状态：所有者是谁、我的权限、完整名单。"""
    return {
        "owner": records.owner_of(rec),
        "perm": records.perm_of(rec, me),
        "items": records.shared_entries(rec),
    }


def doc_view(rec: dict, me: str, reading: dict | None = None) -> dict:
    """论文列表里的一行：附上**我的**权限、我的阅读进度与共享信息。

    `reading` 由调用方批量取好传进来（`store.readings_for_user()`），避免每篇查一次；
    不传时退回老结构（记录顶层 / `reading.<用户名>`），保证升级前的数据照旧能读。
    **别人的进度一律不下发**（以前 `dict(rec)` 会把整块 `reading` 带给所有共享者）。
    """
    row = dict(rec)
    row.pop("ai", None)                 # 列表不需要 AI 整理正文，减体积
    row.pop("reading", None)            # 阅读进度按人分开存，别人那份不下发
    rd = reading if isinstance(reading, dict) else records.reading_of(rec, me)
    row.update({k: rd.get(k) for k in records.READING_KEYS})
    row["perm"] = records.perm_of(rec, me)
    row["owner"] = records.owner_of(rec)
    row["shared"] = records.shared_entries(rec)
    row["shared_count"] = len(row["shared"])
    row["mine"] = row["perm"] == "owner"
    return row


def transfer_view(username: str) -> dict:
    """给前端/接口用的 key 列表。

    新记录库里只有 `key_hash`：完整 Key 只在**生成时的响应**里出现过一次，
    服务端事后无从还原，所以这里 `key` 恒为空、`key_available=False`；
    老记录（库里仍是明文）在迁移前还能正常显示，`key_available=True`。
    """
    rows = []
    for k in runtime.auth.list_transfer_keys(username):
        raw = str(k.get("key") or "")
        muted = str(k.get("key_masked") or "") or (keydigest.key_masked(raw) if raw else "")
        rows.append({
            "id": k.get("id") or "",
            "name": k.get("name") or "",
            "key": raw,
            "key_masked": muted,
            "key_available": bool(raw),
            "created_at": k.get("created_at"),
            "last_used_at": k.get("last_used_at"),
            "uses": int(k.get("uses") or 0),
        })
    rows.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    return {"owner": username, "keys": rows, "limit": auth_mod.TRANSFER_MAX,
            "prefix": auth_mod.TRANSFER_PREFIX}


def doc_slice(doc: dict, page_from: int | None, page_to: int | None,
              meta: dict | None = None) -> dict:
    """把版式文档按页切片返回（阅读页逐页加载用）。

    除 `pages` 之外的原字段（title / parser / parser_info / audit …）全部照旧下发，
    另外补上：
      · `page_total`  总页数（前端据此给还没到数据的页留占位高度）
      · `page_from` / `page_to`  本次切片的半开区间 `[page_from, page_to)`
      · `page_sizes`  所有页的 `{w, h}`（很轻，用来给占位页算宽高）
      · `needs_math`  全文是否需要 KaTeX（只看首页会漏判，见 `records.doc_needs_math`）
    `page_from` 可以是负数，表示“从倒数第 |page_from| 页开始”（停在文末时用）。

    `meta` 是 `store.doc_slice_meta()` 预存/回填的 `page_sizes` / `needs_math`：
    逐页请求不再把全篇页数据扫一遍（老数据缺失时仍会现算，行为不变）。
    """
    pages = doc.get("pages") or []
    total = len(pages)
    if page_from is None:
        start = 0
    elif page_from < 0:
        start = max(0, total + page_from)
    else:
        start = min(page_from, max(0, total - 1)) if total else 0
    if page_to is None:
        end = total
    elif page_to < 0:
        end = max(0, total + page_to)
    else:
        end = min(page_to, total)
    end = max(start, end)
    out = {k: v for k, v in doc.items() if k != "pages"}
    out["pages"] = pages[start:end]
    out["page_total"] = total
    out["page_from"] = start
    out["page_to"] = end
    meta = meta or {}
    sizes = meta.get("page_sizes")
    out["page_sizes"] = sizes if isinstance(sizes, list) else \
        records.doc_page_sizes(doc)
    needs = meta.get("needs_math")
    out["needs_math"] = records.doc_needs_math(doc) if needs is None else bool(needs)
    return out
