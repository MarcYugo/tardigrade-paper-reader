"""工具声明 · Agent 笔记图片（`note_out_image` 技能）：读成对笔记 / 沙盒执行绘图代码。"""
from __future__ import annotations

# 单次绘图代码上限：声明里的 `maxLength` 与技能执行时的校验共用这一份
MAX_CODE_CHARS = 64_000

NOTE_OUT_IMAGE_TOOLS = ({
    "type": "function",
    "function": {
        "name": "read_notes",
        "description": (
            "读取用户的笔记（已与原文**成对**）：每条含 label（如「P3 · 第 2 句」）、"
            "page、sentence（该条笔记对应的原句）、note（笔记正文）、kind"
            "（sentence / free）与 analysis（同一页的整理要点，可能为空）。"
            "画第二栏「笔记与原文」前先调一次；不传 page 返回全部。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "page": {
                    "type": "integer",
                    "description": "只取这一页的句子笔记（可空；独立笔记不带页码）",
                },
                "limit": {
                    "type": "integer",
                    "description": "最多返回几条，默认 40",
                },
            },
            "required": [],
            "additionalProperties": False,
        },
    },
}, {
    "type": "function",
    "function": {
        "name": "run_python",
        "description": (
            "在隔离的绘图沙盒中执行 Python 代码。工作目录包含完整导出数据 "
            "note_export.json；必须保存 PNG 文件 note.png。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "maxLength": MAX_CODE_CHARS,
                    "description": "完整 Python 绘图代码，读取 note_export.json 并保存 note.png",
                },
            },
            "required": ["code"],
            "additionalProperties": False,
        },
    },
},)

TOOLS = tuple(NOTE_OUT_IMAGE_TOOLS)

__all__ = ["NOTE_OUT_IMAGE_TOOLS", "MAX_CODE_CHARS", "TOOLS"]
