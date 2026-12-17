"""工具声明注册表：OpenAI `tools` 结构按技能分组、按需加载。

| 工具组 | 模块 | 工具 |
| --- | --- | --- |
| `ai_read` | `tools/ai_read.py` | `read_section` / `read_page` / `add_note_to_summary` / `navigate_to_content` |
| `note_out` | `tools/note_out.py` | `verify_reference` / `find_code_repository` |
| `note_out_image` | `tools/note_out_image.py` | `read_notes` / `run_python` |
| `agent_comm` | `tools/agent_comm.py` | `comm_status` / `comm_poll` / `comm_reply` |
| `ref_verify` | `tools/ref_verify.py` | `verify_references` |
| `toc` | `tools/toc.py` | `save_toc` |

这里主要是**工具声明**（纯数据，不依赖业务对象）；`note_out_links.py` /
`note_out_parse.py` 是 `note_out` 工具用到的纯函数辅助模块（代码链接提取、
参考文献文本解析）。执行器仍在技能 / 调用方（`execute_tool` 由调用方注入），
与 `agents/skills/` 的懒加载策略一致。

**懒加载**：`import backend.agents.tools` 只加载本文件，不导入任何工具模块 ——
技能模块用 `from ..tools.<name> import …` 按需取自己的那一组，其它工具组不会被拉起。
"""
from __future__ import annotations

import importlib

_TOOL_MODULES = {
    "ai_read": ".ai_read",
    "note_out": ".note_out",
    "note_out_image": ".note_out_image",
    "agent_comm": ".agent_comm",
    "ref_verify": ".ref_verify",
    "toc": ".toc",
}
_ALIASES = {
    "AI_READ_TOOLS": "ai_read",
    "NOTE_OUT_TOOLS": "note_out",
    "NOTE_OUT_IMAGE_TOOLS": "note_out_image",
    "AGENT_COMM_TOOLS": "agent_comm",
    "REF_VERIFY_TOOLS": "ref_verify",
    "TOC_TOOLS": "toc",
}
TOOL_GROUP_NAMES = tuple(_TOOL_MODULES)


def get_tool_group(name: str) -> tuple[dict, ...]:
    """按组名取工具声明（只导入这一个工具模块）；没有就 KeyError。"""
    module = _TOOL_MODULES.get(str(name))
    if module is None:
        raise KeyError(f"没有这个工具组：{name!r}")
    return tuple(importlib.import_module(module, __name__).TOOLS)


def describe_tools() -> list[dict]:
    """工具组的公开描述（组名 / 工具名），给前端或调试用。"""
    out: list[dict] = []
    for name in TOOL_GROUP_NAMES:
        names: list[str] = []
        for spec in get_tool_group(name):
            fn = spec.get("function") if isinstance(spec, dict) else None
            fn_name = fn.get("name") if isinstance(fn, dict) else None
            if isinstance(fn_name, str) and fn_name:
                names.append(fn_name)
        out.append({"group": name, "tools": sorted(names)})
    return out


def __getattr__(name: str):
    """兼容写法：`tools.AI_READ_TOOLS` 等（用到才导入对应模块）。"""
    if name in _ALIASES:
        return get_tool_group(_ALIASES[name])
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(list(globals()) + list(_ALIASES)))


__all__ = ["TOOL_GROUP_NAMES", "get_tool_group", "describe_tools", *_ALIASES]
