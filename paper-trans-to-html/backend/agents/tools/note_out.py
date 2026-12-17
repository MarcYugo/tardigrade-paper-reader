"""工具声明 · 笔记导出（`note_out` 技能）：核验参考文献 / 查找代码仓库。"""
from __future__ import annotations

NOTE_OUT_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "verify_reference",
            "description": (
                "核验一条参考文献是否真实存在：按标题/作者/年份/DOI/arXiv 号，"
                "依次检索 OpenAlex、Crossref、arXiv 与网页搜索（自动 DuckDuckGo，"
                "也可配 Bing/Serper/Brave/Tavily）。"
                "返回 verified（确认存在）/ likely（高度疑似）/ not_found（没查到）/ "
                "unverified（网络不可用，无法判断）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "reference_id": {
                        "type": "integer",
                        "description": "参考文献在导出列表里的编号（从 1 开始）",
                    },
                    "title": {
                        "type": "string",
                        "description": "文献标题；留空时按 reference_id 取导出列表里的原文",
                    },
                    "authors": {"type": "string", "description": "第一作者或作者串（可空）"},
                    "year": {"type": "integer", "description": "发表年份（可空）"},
                    "doi": {"type": "string", "description": "DOI（可空）"},
                    "arxiv": {"type": "string", "description": "arXiv 编号，如 2301.12345（可空）"},
                    "engine": {
                        "type": "string",
                        "enum": ["auto", "openalex", "crossref", "arxiv", "bing"],
                        "description": (
                            "用哪个检索源（可省略）。auto = OpenAlex→Crossref→arXiv→网页搜索，"
                            "命中即停；openalex 覆盖广；crossref 适合有 DOI 的期刊/会议；"
                            "arxiv 适合 CS/物理预印本；bing 用于技术报告/书籍/网页。"
                        ),
                    },
                },
                "required": ["reference_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_code_repository",
            "description": (
                "提取论文的代码仓库地址并确认可达：从正文/笔记里的 GitHub、GitLab、"
                "Bitbucket、Hugging Face 链接中找；也可以按标题搜索 GitHub 仓库。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "已知的仓库地址（可空）"},
                    "query": {
                        "type": "string",
                        "description": "搜索词（默认用论文标题；可空）",
                    },
                    "search_github": {
                        "type": "boolean",
                        "description": "正文里没找到时，是否按标题搜索 GitHub（默认 true）",
                    },
                },
                "additionalProperties": False,
            },
        },
    },
]

TOOLS = tuple(NOTE_OUT_TOOLS)

__all__ = ["NOTE_OUT_TOOLS", "TOOLS"]
