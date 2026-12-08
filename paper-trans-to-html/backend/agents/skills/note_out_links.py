"""笔记导出 · 代码仓库链接提取（纯函数，不联网）。

从论文正文 / 笔记里找出 GitHub / GitLab / Bitbucket / Hugging Face 的仓库地址。
机械导出用它列「论文提到的代码地址」，Agent 的 `find_code_repository` 也用它
做第一轮候选 —— 两边共用同一套裁剪规则，避免 `owner/repo/...` 后面的路径
或标点混进结果。

从 `note_out.py` 拆出来：这里没有任何状态与外部依赖，改动风险最低。
"""
from __future__ import annotations

import re

_RE_CODE_URL = re.compile(
    r"(?i)\bhttps?://(?:www\.)?(?:github\.com|gitlab\.com|bitbucket\.org|huggingface\.co)"
    r"/[^\s)\]}>\"'，。；、]+")
_RE_CODE_BARE = re.compile(
    r"(?i)(?<![\w@/])(?:github\.com|gitlab\.com|bitbucket\.org|huggingface\.co)"
    r"/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
# 这些不是“论文代码仓库”，是站点自身的功能页
_CODE_FALSE_OWNERS = {
    "about", "features", "pricing", "enterprise", "marketplace", "sponsors",
    "topics", "collections", "settings", "login", "join", "site", "security",
    "readme", "explore", "trending", "apps", "contact", "customer-stories",
    "solutions", "resources", "docs", "help", "support", "pulls", "issues",
}
_TRAILING = ".,;:!?)]}>'\"，。；：！？）】》」』"


def _clean_code_url(url: str) -> str:
    url = str(url or "").strip().rstrip(_TRAILING)
    if not re.match(r"(?i)^https?://", url):
        url = "https://" + url
    # 去掉末尾的 .git / 多余路径（保留 owner/repo 两层）
    m = re.match(
        r"(?i)^(https?://(?:www\.)?(?:github\.com|gitlab\.com|bitbucket\.org|"
        r"huggingface\.co)/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", url)
    if m:
        url = m.group(1)
    return url.rstrip(_TRAILING)


def extract_code_links(text: str) -> list[str]:
    """从任意文本里提取代码仓库地址（去重、补 `https://`、裁到 owner/repo）。

    这是**确定性**的：机械导出用它列出「论文里提到的代码地址」，
    Agent 的工具也用它做第一轮候选（再去联网确认）。
    """
    found: list[str] = []
    for m in _RE_CODE_URL.finditer(str(text or "")):
        url = _clean_code_url(m.group(0))
        if _valid_code_url(url):
            found.append(url)
    for m in _RE_CODE_BARE.finditer(str(text or "")):
        url = _clean_code_url(m.group(0))
        if _valid_code_url(url):
            found.append(url)
    out: list[str] = []
    seen: set[str] = set()
    for url in found:
        key = url.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(url)
    return out


def _valid_code_url(url: str) -> bool:
    m = re.match(
        r"(?i)^https?://(?:www\.)?(github\.com|gitlab\.com|bitbucket\.org|huggingface\.co)"
        r"/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)$", url)
    if not m:
        return False
    owner = m.group(2).lower()
    repo = m.group(3).lower()
    if owner in _CODE_FALSE_OWNERS or repo in (".", ".."):
        return False
    return True


__all__ = ["extract_code_links"]
