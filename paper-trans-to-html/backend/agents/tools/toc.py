"""工具声明 · 目录提取（`toc` 技能）：把识别出的章节标题保存为侧栏目录。"""
from __future__ import annotations

TOC_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "save_toc",
            "description": (
                "把本次从论文（或当前这批页面）中识别出的章节标题保存为侧栏目录。"
                "传入按文中出现顺序排列的条目（title / page / level）；"
                "后端会清洗标题、把页码夹到 1~总页数、level 限制在 1~4，"
                "各批结果会合并去重后写入这篇论文的共享记录。返回保存的条数。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "description": "按文中出现顺序排列的章节条目",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {
                                    "type": "string",
                                    "description": (
                                        "章节标题（保留原文语言与编号，不要翻译、"
                                        "改写或加序号）"
                                    ),
                                },
                                "page": {
                                    "type": "integer",
                                    "description": "该标题所在页码（按【第N页】标记）",
                                },
                                "level": {
                                    "type": "integer",
                                    "description": "层级，从 1 开始、子标题更深（1~4）",
                                },
                            },
                            "required": ["title", "page"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["items"],
                "additionalProperties": False,
            },
        },
    },
]

TOOLS = tuple(TOC_TOOLS)

__all__ = ["TOC_TOOLS", "TOOLS"]
