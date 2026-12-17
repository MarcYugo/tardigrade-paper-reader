"""工具声明 · 辅助阅读（`ai_read` 技能）：读章节 / 写整理卡片 / 定位页面·笔记。"""
from __future__ import annotations

AI_READ_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read_section",
            "description": (
                "按论文目录中的章节 ID 读取该节正文（含每页公式 LaTeX）；"
                "长章节会按 part 分段，返回 truncated=true 时用 next_part 继续读。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "section_id": {"type": "string",
                                   "description": "论文目录中的章节 ID，如 S4"},
                    "part": {"type": "integer", "minimum": 1,
                             "description": "长章节的分段序号，默认 1"},
                },
                "required": ["section_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_page",
            "description": (
                "读取论文指定页的正文（含该页公式 LaTeX）；用于目录未覆盖的页面或按页查看。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "page": {"type": "integer", "minimum": 1},
                },
                "required": ["page"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_note_to_summary",
            "description": (
                "把内容写进右侧的「笔记整理」卡片：按 section 追加到总览 / 主题梳理 / "
                "关联 / 待想清楚 / 下一步，不新建笔记。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "section": {"type": "string",
                                "enum": ["overview", "themes", "connections",
                                         "questions", "next"],
                                "description": "写到卡片的哪个分区"},
                    "text": {"type": "string", "maxLength": 1200,
                             "description": "要写进卡片的内容（一句话或一条要点，可含 Markdown；"
                                            "公式用 LaTeX $…$（行内）/ $$…$$（独立成行），不要用反引号代码）"},
                    "title": {"type": "string", "maxLength": 200,
                              "description": "section=themes 时的主题标题；同名主题会追加要点"},
                },
                "required": ["section", "text"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "navigate_to_content",
            "description": "将阅读器定位到论文页、某条笔记，或打开右侧笔记栏。",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "enum": ["paper", "note", "notes_panel"]},
                    "page": {"type": "integer", "minimum": 1},
                    "query": {"type": "string",
                              "description": "论文中相关的原文短语或主题；定位后用于点亮对应文本框"},
                    "note_id": {"type": "string", "description": "笔记上下文中的笔记 ID"},
                },
                "required": ["target"],
                "additionalProperties": False,
            },
        },
    },
]

TOOLS = tuple(AI_READ_TOOLS)

__all__ = ["AI_READ_TOOLS", "TOOLS"]
