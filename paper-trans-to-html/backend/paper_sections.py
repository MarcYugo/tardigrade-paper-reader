"""论文章节索引：把目录变成可按需读取的章节（阅读 Agent 的目录式上下文）。

目录来自 `records.toc`（PDF 书签或 LLM 提取）；没有目录时先用标题块兜底，
再没有就按页切片。章节只保存页码区间，正文在 `read_section` / `read_page`
被调用时才拼进上下文 —— 对话不再每轮携带整篇论文。
"""
from __future__ import annotations

from .ai_read import page_text

MAX_SECTION_CHARS = 6000  # 单次 read_section 返回的正文上限（按字符分段）

_HEADING_LABELS = {
    "title", "heading", "section", "section_header", "sectionheader",
    "paragraph_title", "doc_title", "sub_title",
}


def _norm_id(value) -> str:
    text = str(value or "").strip().upper()
    return "S" + text if text.isdigit() else text


def _int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _heading_like(block: dict) -> bool:
    kind = str(block.get("kind") or "").lower()
    label = str(block.get("label") or "").lower()
    return kind == "heading" or label in _HEADING_LABELS


def _toc_entries(toc, total: int) -> list[dict]:
    entries: list[dict] = []
    for row in toc if isinstance(toc, list) else []:
        if not isinstance(row, dict):
            continue
        title = " ".join(str(row.get("title") or "").split())[:160]
        page = _int(row.get("page"), 0)
        if not title or page < 1 or page > total:
            continue
        entries.append({"level": max(1, _int(row.get("level"), 1)),
                        "title": title, "page": page})
    return entries


def _heading_entries(pages: list, total: int) -> list[dict]:
    entries: list[dict] = []
    for pi, page in enumerate(pages, start=1):
        if not isinstance(page, dict):
            continue
        for block in page.get("texts") or []:
            if not isinstance(block, dict) or not _heading_like(block):
                continue
            title = " ".join(str(block.get("text") or "").split())[:160]
            if not title:
                continue
            if entries and entries[-1]["title"] == title and entries[-1]["page"] == pi:
                continue
            entries.append({"level": max(1, _int(block.get("level"), 1)),
                            "title": title, "page": pi})
    return entries if entries else []


def build_sections(doc: dict, toc=None) -> list[dict]:
    """把目录（或标题块 / 页码）转成 `[{id, level, title, start_page, end_page}]`。

    父章节的结束页 = 下一个同级或更高级目录项的前一页；因此一级章节会覆盖其
    下属小节。目录完全不依赖正文内容匹配，只做结构划分。
    """
    pages = (doc or {}).get("pages") or []
    total = len(pages)
    if total <= 0:
        return []

    entries = _toc_entries(toc, total) or _heading_entries(pages, total)
    if not entries:
        entries = [{"level": 1, "title": f"第 {pi} 页", "page": pi}
                   for pi in range(1, total + 1)]

    rows: list[dict] = []
    if entries[0]["page"] > 1:
        rows.append({"level": 1, "title": "开头内容",
                     "start_page": 1, "end_page": entries[0]["page"] - 1})
    for i, item in enumerate(entries):
        start = max(1, min(total, item["page"]))
        end = total
        for nxt in entries[i + 1:]:
            if nxt["level"] <= item["level"]:
                end = max(start, min(total, nxt["page"]) - 1)
                break
        rows.append({"level": item["level"], "title": item["title"],
                     "start_page": start, "end_page": end})
    for i, row in enumerate(rows, start=1):
        row["id"] = f"S{i}"
    return [{"id": row["id"], "level": row["level"], "title": row["title"],
             "start_page": row["start_page"], "end_page": row["end_page"]}
            for row in rows]


def _page_span(sec: dict) -> str:
    start, end = sec["start_page"], sec["end_page"]
    return f"P{start}" if start == end else f"P{start}-{end}"


def outline_text(sections: list[dict]) -> str:
    """给模型看的紧凑目录：`[S3] 标题 · P4-5`，按层级缩进。"""
    lines = []
    for sec in sections or []:
        pad = "  " * max(0, int(sec.get("level") or 1) - 1)
        lines.append(f"{pad}[{sec['id']}] {sec['title']} · {_page_span(sec)}")
    return "\n".join(lines)


def find_section(sections: list[dict], section_id) -> dict | None:
    key = _norm_id(section_id)
    return next((sec for sec in sections or [] if sec["id"] == key), None)


def section_refs(sections: list[dict], ids) -> list[dict]:
    """把已读 section_id 转成 `[{id, title}]`（供下一轮提示模型可重读）。"""
    by_id = {sec["id"]: sec for sec in sections or []}
    out: list[dict] = []
    seen: set[str] = set()
    for raw in ids if isinstance(ids, list) else []:
        key = _norm_id(raw)
        sec = by_id.get(key)
        if sec and key not in seen:
            seen.add(key)
            out.append({"id": sec["id"], "title": sec["title"]})
    return out


def page_range_text(doc: dict, start: int, end: int) -> str:
    pages = (doc or {}).get("pages") or []
    start = max(1, int(start))
    end = min(len(pages), int(end))
    chunks = [page_text(pages[pi - 1], pi) for pi in range(start, end + 1)]
    return "\n\n".join(chunk for chunk in chunks if chunk)


def read_section(doc: dict, sections: list[dict], section_id, *, part=1,
                 max_chars: int = MAX_SECTION_CHARS) -> dict:
    """读取一个章节；超长时按 `max_chars` 分段，返回 `part` / `parts`。"""
    sec = find_section(sections, section_id)
    if not sec:
        return {"ok": False,
                "message": f"没有找到章节 {section_id}；请使用目录中的 section_id"}
    full = page_range_text(doc, sec["start_page"], sec["end_page"])
    if not full:
        return {"ok": False, "message": f"「{sec['title']}」没有可读正文"}

    chunk = max(1, int(max_chars or MAX_SECTION_CHARS))
    part = max(1, _int(part, 1))
    parts = max(1, (len(full) + chunk - 1) // chunk)
    if part > parts:
        return {"ok": False, "message": f"「{sec['title']}」只有 {parts} 段"}
    text = full[(part - 1) * chunk: part * chunk]
    span = (f"第 {sec['start_page']} 页" if sec["start_page"] == sec["end_page"]
            else f"第 {sec['start_page']}~{sec['end_page']} 页")
    message = f"已读取 [{sec['id']}] {sec['title']}（{span}）"
    out = {
        "ok": True,
        "message": message,
        "section": {"id": sec["id"], "title": sec["title"],
                    "start_page": sec["start_page"], "end_page": sec["end_page"]},
        "part": part,
        "parts": parts,
        "text": text,
    }
    if part < parts:
        out.update({"truncated": True, "next_part": part + 1,
                    "message": f"{message}（第 {part}/{parts} 段，未完可继续 read_section）"})
    return out


def read_page(doc: dict, page, *, max_chars: int = MAX_SECTION_CHARS) -> dict:
    """读取指定页的正文（目录未覆盖的页面 / 按页查看用）。"""
    pages = (doc or {}).get("pages") or []
    total = len(pages)
    if isinstance(page, bool) or not isinstance(page, int) or page < 1 or page > total:
        return {"ok": False, "message": f"页码无效，本文共 {total} 页"}
    text = page_text(pages[page - 1], page)
    if not text:
        return {"ok": False, "message": f"第 {page} 页没有可读文本"}
    truncated = len(text) > max_chars
    if truncated:
        text = text[:max_chars] + "…"
    out = {"ok": True, "message": f"已读取第 {page} 页", "page": page,
           "page_total": total, "text": text}
    if truncated:
        out["truncated"] = True
    return out


__all__ = ["MAX_SECTION_CHARS", "build_sections", "outline_text", "find_section",
           "section_refs", "page_range_text", "read_section", "read_page"]
