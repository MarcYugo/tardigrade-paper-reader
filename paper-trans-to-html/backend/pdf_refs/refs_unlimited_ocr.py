"""Unlimited-OCR 专用参考文献抽取（独立实现，不走 PyMuPDF 的通用文本启发式）。

为什么要单独实现
----------------
Unlimited-OCR 的模型输出里**每个块都带 `kind`**（`title/text/ref_text/table/…`，
见 `pdf_parser/backend/backend_unlimited_ocr.py` 的 `_KIND_BY_TYPE`），而且块的
bbox 互不重叠。通用管线（`refs._build_standard_refs`）是为 PyMuPDF 那种“一块一句、
没有类型信息”的数据写的：从 `References` 标题一路扫到下一个大节标题，再靠文本形状
猜条目。两件事放在一起就会出问题：

    [110] Tianyuan Zhang, … arXiv:2505.23884, 2025. Params. | Model configurations
    | Pre-training recipe | … Table 3. Our basic recipe … A Recipe for the Toy Example

—— 参考文献后面的**附表**是独立的 `kind="table"` 块（`text` 由 `_table_text()`
用 ` | ` 拼出单元格），它既不是标题也不是编号条目，于是被当成最后一条的续行，
整张表连同后面的附录正文一起吞进条目（截到 1500 字）。

这里的做法
----------
1. **参考文献区 = `kind == "reference"` 的块**（模型自己标的 `ref_text`）。
   附表 / 插图 / 公式 / 图表说明是别的 kind，天然不在区里；
2. 老数据或模型没标 `reference` 时，退回“标题 → 大节标题”扫描，但**遇到表格 /
   插图 / 公式 / 图表说明块就结束**（这类块与文献文本框不重叠，是可靠边界），
   同样不会把附表并进最后一条；
3. 条目化：块内按 `[n]` / `(n)` / `n.` 或 `[Author, Year]` 标签切分（模型可能把整段
   bibliography 放在一个 `reference` 块里，也可能一条一块），跨块续写并进上一条；
4. 引用链接沿用 `refs.py` 的 goto / 数字令牌 / 作者-年份令牌映射，保证 canonical
   口径与前端一致。

输出结构与 `refs.build_refs()` 相同（见 `refs.py` 模块文档）。
"""
from __future__ import annotations

import re

from .refs import (
    _RE_AY_LABEL,
    _RE_AY_START,
    _attach_uris,
    _author_words,
    _canonical,
    _clean,
    _derive_labels,
    _entry_left_edge,
    _find_references_start,
    _first_author_surname,
    _map_links,
    _map_numeric_citations,
    _map_superscript_citations,
    _merge_links,
    _region_blocks,
    _scan_author_year_citations,
)

__all__ = ["build_unlimited_ocr_refs"]

# 参考文献区里不该算条目的块类型：表格 / 插图 / 公式 / 图表说明 / 页眉页脚
_NON_REF_KINDS = frozenset({"table", "figure", "formula", "caption",
                            "header", "footer"})

# 块内条目开头：`[12]` / `(12)` / `12.` / `12)`（行首；一个块可能含多条）
_RE_ENTRY_LINE = re.compile(
    r"(?m)^[ \t]*(?:\[(\d{1,3})\]|\((\d{1,3})\)|(\d{1,3})\s*[.)])[ \t]*"
)
# 作者-年份制条目开头：`[Smith et al., 2020] 正文…`（行首）
_RE_ENTRY_LINE_AY = re.compile(
    r"(?m)^[ \t]*\[([A-Z][^\[\]\n]{1,120}?,\s*(?:19|20)\d{2}[a-z]?)\][ \t]*(?=\S)"
)


def _kind_of(block: dict) -> str:
    return str(block.get("kind") or "")


def _reference_region(pages):
    """`(区块列表, 起始页下标)`：参考文献区的块 `(页, 块下标, 块数据)`。

    优先用模型标的 `kind == "reference"`；没有时退回标题扫描，并在第一个
    表格 / 插图 / 公式 / 图表说明块处结束（它们不是参考文献的内容）。
    """
    blocks = [(pi, bi, t)
              for pi, page in enumerate(pages)
              for bi, t in enumerate(page.get("texts") or [])
              if _kind_of(t) == "reference"]
    if blocks:
        return blocks, blocks[0][0]

    start = _find_references_start(pages)
    region: list[tuple] = []
    for pi, bi, t in _region_blocks(pages, start):
        if _kind_of(t) in _NON_REF_KINDS:
            if region:
                break           # 附表/插图之后就是附录正文，参考文献区到此结束
            continue            # 区首就是图表块：跳过，不当条目
        region.append((pi, bi, t))
    if start is not None:
        return region, start[0]
    return region, (region[0][0] if region else None)


def _entry_segments(text: str):
    """块内每条文献的 `(start, end, number)`；认不出条目开头时返回 `[]`。

    编号优先：一个 `reference` 块里可能有 `[1] …\\n[2] …` 多条；没有编号时按
    `[Author, Year]` 标签切。两者都没有 → 整块交给调用方（单条或跨块续写）。
    """
    starts = [(match.start(), int(next(g for g in match.groups() if g)))
              for match in _RE_ENTRY_LINE.finditer(text)]
    if not starts:
        starts = [(match.start(), None)
                  for match in _RE_ENTRY_LINE_AY.finditer(text)]
    if not starts:
        return []
    starts.sort(key=lambda item: item[0])
    return [
        (start, starts[i + 1][0] if i + 1 < len(starts) else len(text), number)
        for i, (start, number) in enumerate(starts)
    ]


def _has_explicit_starts(region) -> bool:
    """区里有没有**显式条目开头**（编号 `[1]` / `(1)` / `1.` 或 `[Author, Year]` 标签）。

    都没有时是无标签的作者-年份书目（ACL/arXiv 模板常见：
    `Victor Barres, Honghua Dong, …` 一条一块、整块齐左边缘），没有任何标签可切，
    只能靠“块首是不是作者姓名”判断 —— 见 `_RE_AY_START`。
    """
    for _pi, _bi, block in region:
        text = _canonical(block, True) or ""
        if _RE_ENTRY_LINE.search(text) or _RE_ENTRY_LINE_AY.search(text):
            return True
    return False


def _build_entries(region):
    """条目化 → `(entries, block2entries)`（块 id → 条目下标列表）。

    一个块可能贡献多条（整段 bibliography 一块）；反过来一条也可能跨块
    （模型把长条目拆成两个相邻块），后者并进上一条。

    三种书目形态：
    * 编号制 / `[Author, Year]` 标签制 → 按块内标签切分，无标签块并进上一条；
    * 无标签的作者-年份制 → 悬挂缩进（`_entry_left_edge`）优先，判不出缩进
      （整区天然齐左边缘）时退回文本规则 `_RE_AY_START`（块首像作者姓名）。
      ⚠️ 缺这一步时整张文献表会被并成**一条**（实测 doc 3dceaddc：37 块 → entries=1，
      卡片里显示一大坨拼接文本，正文引用全都映射不到）。
    """
    entries: list[dict] = []
    block_entries: dict[str, list[int]] = {}
    explicit = _has_explicit_starts(region)
    left_edge = None if explicit else _entry_left_edge(region)

    def _push(pi, block, text, number):
        text = " ".join(str(text or "").split())
        if len(text) < 4:
            return
        block_id = str(block.get("id") or f"p{pi}b{len(entries)}")
        label = f"[{number}]" if number is not None else ""
        if not label:
            match = _RE_AY_LABEL.match(text)
            if match:
                label = match.group(0).strip()
        entries.append({
            "i": len(entries),
            "n": number,
            "page": pi,
            "blocks": [block_id],
            "text": text[:1500],
            "uri": "",
            "label": label,
            # 与通用实现同口径：前端卡片徽标 / 作者-年份强匹配都靠它们
            "author_words": _author_words(text),
            "first_author": _first_author_surname(text),
        })
        block_entries.setdefault(block_id, []).append(entries[-1]["i"])

    def _append(pi, block, text):
        text = " ".join(str(text or "").split())
        if not entries or not text:
            return
        entry = entries[-1]
        block_id = str(block.get("id") or f"p{pi}b{len(entry['blocks'])}")
        if block_id not in entry["blocks"]:
            entry["blocks"].append(block_id)
        if len(entry["text"]) < 1500:
            entry["text"] = (entry["text"] + " " + text)[:1500]
        block_entries.setdefault(block_id, []).append(entry["i"])

    for pi, _bi, block in region:
        canonical = _canonical(block, True)
        if (not canonical.strip() or canonical.strip().isdigit()
                or len(canonical.strip()) < 4):
            continue
        segments = _entry_segments(canonical)
        if not segments:
            # 整块没有条目开头：要么是这条文献（新条目），要么是上一条的跨块续写
            if not entries:
                _push(pi, block, _clean(canonical), None)
                continue
            if explicit:
                starts_new = False          # 显式条目制：无开头 = 续写
            elif left_edge is not None:
                starts_new = float(block.get("x") or 0.0) <= left_edge + 3
            else:
                starts_new = bool(_RE_AY_START.match(canonical.strip()))
            if starts_new:
                _push(pi, block, _clean(canonical), None)
            else:
                _append(pi, block, _clean(canonical))
            continue
        head = canonical[:segments[0][0]]
        if head.strip():
            _append(pi, block, _clean(head))      # 上一条的结尾
        for start, end, number in segments:
            _push(pi, block, _clean(canonical[start:end]), number)
    return entries, block_entries


def build_unlimited_ocr_refs(doc: dict) -> dict:
    pages = doc.get("pages") or []
    info = {"ok": True, "scan": "ok", "section_page": None,
            "entries": [], "links": [], "counts": {}}
    if not isinstance((doc.get("parser_info") or {}).get("links_total"), int):
        info["scan"] = "no-links-data"        # 这篇还是“采集链接之前”的旧数据

    region, section_page = _reference_region(pages)
    if not region:
        info["counts"] = {"entries": 0, "links": 0, "skipped": 0}
        return info

    entries, block_entries = _build_entries(region)
    _derive_labels(entries)        # 无标签条目补 `[Agarwal, 2026]`
    info["section_page"] = (section_page if section_page is not None
                            else (entries[0]["page"] if entries else None))

    # 一个块“多对一”（整段 bibliography）时没法按几何判断链接归属：
    # goto 映射只用“块 → 唯一条目”的，数字/作者-年份令牌另行扫描。
    unique = {block_id: indices[0] for block_id, indices in block_entries.items()
              if len(set(indices)) == 1}
    region_ids = {str(t.get("id") or "") for _, _, t in region}

    linked, skipped = _map_links(pages, True, entries, unique,
                                 exclude_source_blocks=region_ids)
    numeric = [link for link in _map_numeric_citations(pages, True, entries, unique)
               if link["block"] not in region_ids]
    # 上标数字引用（`^{1,2}` / `^{4-8}`）：unlimited_ocr 的常见引用形态
    superscript = _map_superscript_citations(pages, True, entries, region_ids)
    author_year = _scan_author_year_citations(pages, True, entries, region_ids)
    links = _merge_links(linked, numeric, superscript, author_year)
    _attach_uris(pages, entries, unique)

    info["entries"] = entries
    info["links"] = links
    info["counts"] = {"entries": len(entries), "links": len(links),
                      "skipped": skipped}
    return info

