"""技能注册表：论文阅读能力都挂在同一套 Agent 运行时上。

| 技能 | 模块 | 形态 |
| --- | --- | --- |
| 辅助阅读 `ai_read` | `skills/ai_read.py` | 流式对话 + 受限工具（按需读章节 / 写整理卡片 / 定位页面·笔记） |
| 笔记导出 `note_out` | `skills/note_out.py` | 阻塞工具循环（核验文献 / 找代码仓库）+ 结构化报告 |
| Agent 笔记图片 `note_out_image` | `skills/note_out_image.py` | 生成绘图 Python 并在 draw-sandbox 中执行 |
| 通信桥 `agent_comm` | `skills/agent_comm.py` | 消费 `agent_comm_service` 的 Redis Streams，按消息导出笔记 / 列出问答 |
| 文献核验 `ref_verify` | `skills/ref_verify.py` | 阅读页「📚 文献核验」按钮触发：LLM 提取文献元数据 + 学术库检索（LLM 不可用时回退机械核验） |
| 目录提取 `toc` | `skills/toc.py` | 侧栏目录按钮触发：LLM 从全文候选标题行识别章节，调 `save_toc` 写回目录 |

循环、`tool_calls` 与 `tool` 消息成对、参数校验、正文截断、页面动作与待确认事件都在
`agents/agent.py` 实现一次；技能只声明「提示词 + 工具 + 循环策略 + 收尾」。
工具声明（OpenAI `tools` 结构）已抽到 `agents/tools/`，技能模块按需 import 自己的
那一组 —— 加载 skill 时同步加载对应 tool，其它工具组不会被拉起。

**懒加载**：`import backend.agents.skills` 只加载本文件，不导入任何技能模块 ——
否则「只想用 ai_read」也会把 note_out（导出、学术库客户端）和 agent_comm（Redis、
records）一并拉起来。`get_skill()` / `describe_skills()` 只在真正用到时才导入，
`AI_READ_SKILL` 这类旧名字通过模块级 `__getattr__` 兼容。
"""
from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:                       # 只为类型检查导入，运行时不触发技能加载
    from ..agent import Skill

_SKILL_MODULES = {
    "ai_read": ".ai_read",
    "note_out": ".note_out",
    "note_out_image": ".note_out_image",
    "agent_comm": ".agent_comm",
    "ref_verify": ".ref_verify",
    "toc": ".toc",
}
_ALIASES = {
    "AI_READ_SKILL": "ai_read",
    "NOTE_OUT_SKILL": "note_out",
    "NOTE_OUT_IMAGE_SKILL": "note_out_image",
    "AGENT_COMM_SKILL": "agent_comm",
    "REF_VERIFY_SKILL": "ref_verify",
    "TOC_SKILL": "toc",
}
SKILL_NAMES = tuple(_SKILL_MODULES)


def get_skill(name: str) -> "Skill":
    """按名字取技能；没有就 KeyError（调用方自己决定怎么报错）。"""
    module = _SKILL_MODULES.get(str(name))
    if module is None:
        raise KeyError(f"没有这个技能：{name!r}")
    return importlib.import_module(module, __name__).SKILL


def describe_skills() -> list[dict]:
    """技能的公开描述（名字 / 标题 / 说明 / 工具名），给前端或调试用。"""
    out: list[dict] = []
    for name in SKILL_NAMES:
        skill = get_skill(name)
        out.append({"name": skill.name, "title": skill.title,
                    "description": skill.description,
                    "tools": sorted(skill.tool_names)})
    return out


def __getattr__(name: str):
    """兼容旧写法：`skills.AI_READ_SKILL` / `skills.SKILLS`（用到才导入）。"""
    if name in _ALIASES:
        return get_skill(_ALIASES[name])
    if name == "SKILLS":
        return {skill_name: get_skill(skill_name) for skill_name in SKILL_NAMES}
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(list(globals()) + list(_ALIASES) + ["SKILLS"]))


__all__ = ["SKILL_NAMES", "SKILLS", "get_skill", "describe_skills",
           *_ALIASES]
