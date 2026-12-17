"""工具声明 · 文献核验（`ref_verify` 技能）：批量核验参考文献是否真实存在。"""
from __future__ import annotations

REF_VERIFY_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "verify_references",
            "description": (
                "用 OpenAlex、Crossref、arXiv 与网页搜索核验一批参考文献"
                "（OpenAlex → Crossref → arXiv → 网页搜索，命中即停）。"
                "传入从原文提取的标题/作者/年份/DOI/arXiv；空字段由后端兜底解析。"
                "返回每条的结论状态（verified / likely / not_found / unverified）"
                "与命中的文献信息。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "references": {
                        "type": "array",
                        "description": "要核验的文献列表（每条 reference_id 对应原文编号）",
                        "items": {
                            "type": "object",
                            "properties": {
                                "reference_id": {
                                    "type": "integer",
                                    "description": "文献原文编号（与提示里的 [n] 一致）",
                                },
                                "title": {"type": "string",
                                          "description": "文献标题（可空）"},
                                "authors": {"type": "string",
                                            "description": "作者串或第一作者（可空）"},
                                "year": {"type": "integer",
                                         "description": "发表年份（可空）"},
                                "doi": {"type": "string", "description": "DOI（可空）"},
                                "arxiv": {"type": "string",
                                          "description": "arXiv 编号，如 2301.12345（可空）"},
                                "engine": {
                                    "type": "string",
                                    "enum": ["auto", "openalex", "crossref",
                                             "arxiv", "bing"],
                                    "description": "检索源（默认 auto = 四家顺序检索）",
                                },
                            },
                            "required": ["reference_id"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["references"],
                "additionalProperties": False,
            },
        },
    },
]

TOOLS = tuple(REF_VERIFY_TOOLS)

__all__ = ["REF_VERIFY_TOOLS", "TOOLS"]
