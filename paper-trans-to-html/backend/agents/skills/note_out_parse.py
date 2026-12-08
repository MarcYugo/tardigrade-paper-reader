"""笔记导出 · 参考文献条目的文本解析（纯函数，不联网）。

参考文献在导出 JSON 里只是一行行原文（`[3] A. Smith. Title. In NIPS, 2020.`），
全量核验需要从里面猜出**标题 / 作者 / 年份 / DOI / arXiv 号**再拿去检索。
这一层全是启发式规则，和「查哪个学术库」完全无关，所以单独拆出来：

* `_find_doi` / `_find_arxiv` / `_find_year`：强标识（正则）；
* `_guess_authors` / `_guess_title`：按 `作者. 标题. 出处, 年份` 的常见排版切分；
* `_norm_text` / `_title_key` / `_title_similarity`：标题归一化与相似度。

拆分原因：`note_out.py` 之前混着检索客户端、缓存、报告合成，这组规则被
`ref_verify.py` 与全量核验共用，单独放一处更好维护（也方便单测）。
"""
from __future__ import annotations

import difflib
import re


def _norm_text(value, limit: int = 1000) -> str:
    return " ".join(str(value or "").split())[:limit]


def _title_key(text: str) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", str(text or "").lower())


def _title_similarity(a: str, b: str) -> float:
    ka, kb = _title_key(a), _title_key(b)
    if not ka or not kb:
        return 0.0
    if ka == kb:
        return 1.0
    if len(ka) >= 20 and (ka in kb or kb in ka):
        return 0.94
    return difflib.SequenceMatcher(None, ka, kb).ratio()


_RE_DOI = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Z0-9]+\b", re.I)
_RE_ARXIV = re.compile(r"(?i)arxiv\s*:?\s*(\d{4}\.\d{4,5})(?:v\d+)?")
_RE_YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")


def _find_doi(text: str) -> str:
    m = _RE_DOI.search(str(text or ""))
    return m.group(0).rstrip(".,;") if m else ""


def _find_arxiv(text: str) -> str:
    m = _RE_ARXIV.search(str(text or ""))
    return m.group(1) if m else ""


def _find_year(text: str) -> int | None:
    years = [int(y) for y in _RE_YEAR.findall(str(text or ""))]
    return years[-1] if years else None


def _guess_authors(raw: str) -> str:
    """从条目原文里猜作者串：编号后的第一句（到句点/年份前）。"""
    text = re.sub(r"^\s*(?:\[\d{1,3}\]|\(\d{1,3}\)|\d{1,3}[.)])\s*", "", str(raw or ""))
    m = re.match(r"(.{2,160}?)(?:\.\s|\s\((?:19|20)\d{2}|,\s(?:19|20)\d{2})", text)
    return _norm_text(m.group(1), 200) if m else ""


_RE_NUMBERING = re.compile(r"^\s*(?:\[\d{1,3}\]|\(\d{1,3}\)|\d{1,3}[.)])\s*")
# 期刊 / 会议 / 预印本等“出处”开头的片段，不是标题
_VENUE_PREFIX = re.compile(
    r"(?i)^(?:in\s+|proceedings|proc\.|corr\b|arxiv\b|journal|transactions|advances\s+in\b|conference|nips\b|neurips\b|icml\b|iclr\b|acl\b|emnlp\b|naacl\b|cvpr\b|iccv\b|eccv\b|aaai\b|ijcai\b|ieee\b|acm\b|springer\b|mit\s+press\b|pmlr\b|adv\.\s+neural)")
# 出处 / 编者 / 页码 / 出版社这种片段，绝不能当标题
_VENUE_HINT = re.compile(
    r"(?i)\b(?:editors?|eds\.|pages?|pp\.|vol\.|volume|proceedings|press|publisher|"
    r"inc\.|ltd\b|corr\b|arxiv\b|advances\s+in\s+neural)\b")
# 卷 + 页码（`Science 307, 1121–1127`、`Annu. Rev. Neurosci. 43, 249-275`）：
# 只有「出处」才会这么写，标题里出现这种组合的概率极低
_RE_VOLUME_PAGES = re.compile(r"\b\d{1,4}\s*,\s*\d{1,6}\s*[-–—]\s*\d{1,6}\b")

# 标题后面紧跟的出处（`… attention? In Advances in Neural Information …`）
_RE_INLINE_VENUE = re.compile(
    r"(?i)\s+in\s+(?:advances|proceedings|proc\.|international|conference|"
    r"the\s+\d|nips|neurips|icml|iclr|aaai|cvpr|iccv|eccv|acl|emnlp|naacl|ieee|acm|"
    r"journal|corr|arxiv|transactions|mit\s+press|pmlr)\b")


def _strip_inline_venue(part: str) -> str:
    """把附在标题后面的 ` In <会议/期刊>` 切掉（标题本身不变）。"""
    text = str(part or "")
    m = _RE_INLINE_VENUE.search(text)
    if m and len(text[:m.start()].split()) >= 2:
        return text[:m.start()].strip(" .,;:")
    return text


def _is_venue_part(part: str) -> bool:
    """这一段是不是「出处 / 编者 / 页码」而不是标题。"""
    text = str(part or "")
    return bool(_VENUE_PREFIX.match(text) or _VENUE_HINT.search(text)
                or _RE_VOLUME_PAGES.search(text))


# ── 开头作者串的剥离 ───────────────────────────────────────────────
# 参考文献里作者与标题之间**不一定有句点**（`Chaudhuri, R & Fiete, I R
# Computational principles of memory`），只按 `.` 切段会把作者和标题粘在一起，
# 于是拿「作者+标题」甚至「期刊+卷页」去检索 → 真实存在的文献也被判 not_found。
# 这里在切段前先把开头的作者串整段剥掉。
_UPPER = r"[^\W\d_a-z]"                       # 任意大写字母（含 Á / Ł）
_NAME = rf"{_UPPER}[\w'’\-]*"                 # 一个姓 / 名
_INITIALS = (rf"(?:(?:{_UPPER}\.\s*){{1,3}}"  # J. / J. D. / J.D.
             rf"|(?:{_UPPER}\s+){{1,3}})")         # R / I R（OCR 丢了点的缩写）
_AUTHOR_ONE = (rf"(?:{_NAME}(?:\s+{_NAME})*\s*,\s*{_INITIALS}\.?"
               rf"|{_INITIALS}\s*{_NAME}(?:\s+{_NAME})*"
               rf"|{_NAME}(?:\s+{_NAME})*\s+(?:and|&)\s+{_NAME}(?:\s+{_NAME})*\.)")
_RE_AUTHOR_SEP = r"(?:\s*,\s*|\s*&\s*|\s+and\s+)"
# 必须带「句点缩写 / & / and / 多个逗号」才算作者串，避免把标题开头的
# `Attention Is All You Need`、`Robustness and Resilience …` 当成作者剥掉
_RE_AUTHOR_SIGNAL = re.compile(rf"&|\band\b|{_UPPER}\.|,.*,")
_RE_AUTHOR_LIST = re.compile(rf"^\s*(?:{_AUTHOR_ONE})(?:{_RE_AUTHOR_SEP}(?:{_AUTHOR_ONE}))*\s*")


def _strip_leading_authors(text: str) -> str:
    """把条目开头的作者串剪掉（认不出来就原样返回）。"""
    raw = str(text or "")
    m = _RE_AUTHOR_LIST.match(raw)
    if not m:
        return raw
    matched = m.group(0)
    rest = raw[m.end():]
    if not _RE_AUTHOR_SIGNAL.search(matched) or len(rest.split()) < 2:
        return raw
    return rest


_AUTHOR_PARTICLES = {"and", "&", "et", "al", "de", "van", "von", "der", "den",
                     "del", "la", "le", "da", "di", "bin", "ibn", "y", "e"}


def _all_words_capitalized(part: str) -> bool:
    """所有实词都大写开头（允许 and / van / et al 这类姓名虚词）。"""
    tokens = [t for t in re.findall(r"[^\s,]+(?=\s|$)", part) if t.strip(".,;:()[]")]
    if not tokens or len(tokens) > 14:
        return False
    for token in tokens:
        word = token.strip(".,;:()[]")
        if word.lower() in _AUTHOR_PARTICLES:
            continue
        if not word[:1].isupper():
            return False
    return True


def _looks_like_authors(part: str, rest: list[str] | None = None) -> bool:
    """这一段是不是“作者串”。

    除了「多逗号 + and」/「多个首字母缩写」这些硬信号，还处理
    `Sepp Hochreiter and Jürgen Schmidhuber` 这种**只有两个作者、没有缩写**的写法：
    全大写开头 + 后面存在像标题的段（≥ 2 词且不是出处）才算作者 ——
    单独一个 Title Case 标题（如 `Attention Is All You Need`）后面跟的是 `In NIPS`，
    不会被误删。
    """
    text = str(part or "").strip()
    if not text:
        return False
    if text.count(",") >= 2 and re.search(r"(?i)\band\b|，", text):
        return True
    if len(re.findall(r"\b(?:[A-Z]\.\s*){1,3}", text)) >= 2:
        return True
    if text.count(",") >= 3 and len(text.split()) >= 8:
        return True
    if _all_words_capitalized(text):
        # 标题里可能带冒号（`Xception: Deep learning …`），所以看**后面所有段**
        return any(len(p.split()) >= 2 and not _is_venue_part(p)
                   for p in (rest or []))
    return False


def _guess_title(raw: str) -> str:
    """从条目原文里猜标题（全量核验的检索词就靠它）。

    参考文献条目基本都是 `作者. 标题. 出处, 年份`。旧实现在“年份前取最长片段”，
    而作者串/编者串往往比标题长得多，结果全量核验时把**作者当标题**去检索，
    真实存在的文献也会被判成 not_found。现在：

    1. 剔掉开头的编号、arXiv 号，在年份处截断；
    2. **先把开头的作者串整段剥掉**（作者→标题之间不一定有句点，见
       `_strip_leading_authors`）；
    3. 按 `.` 切段，丢掉“出处”段（`In …` / editors / pages / Press / 卷+页码）；
    4. 剩下的取**第一个**不是出处的段 —— 标题几乎总是紧跟在作者后面，
       比“取最长”可靠得多。
    """
    text = _RE_NUMBERING.sub("", str(raw or ""))
    text = re.sub(r"(?i)arxiv\s*:?\s*\d{4}\.\d{4,5}(?:v\d+)?", " ", text)
    m = re.search(r"((?:19|20)\d{2})", text)
    before = text[:m.start()] if m else text
    # ① 剥作者串（别再把 `N. D.` 的点统一抹掉 —— 那会把作者和标题粘成一段）
    before = _strip_leading_authors(before)
    # 只按句点切：“Xception: Deep learning …” 这种带冒号的标题不能被切开
    parts = [p.strip(" .;,(") for p in re.split(r"[.。]", before) if p.strip(" .;,(")]
    parts = [p for p in (_strip_inline_venue(p) for p in parts) if p]
    # ② 兜底：还有些排版认不出（作者串没被剥掉）时，再按“这一段像不像作者”丢一层
    if len(parts) > 1 and _looks_like_authors(parts[0], parts[1:]):
        if any(not _is_venue_part(p) for p in parts[1:]):
            parts = parts[1:]
    for part in parts:
        if not _is_venue_part(part) and len(part.split()) >= 2:
            return _norm_text(part, 400)
    for part in parts:
        if not _is_venue_part(part):
            return _norm_text(part, 400)
    return _norm_text(before, 400)


__all__ = ["_norm_text", "_title_key", "_title_similarity", "_find_doi",
           "_find_arxiv", "_find_year", "_guess_authors", "_guess_title",
           "_strip_inline_venue", "_is_venue_part", "_looks_like_authors",
           "_strip_leading_authors"]
