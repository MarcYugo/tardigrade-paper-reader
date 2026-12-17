"""工具声明注册表：按组懒加载，且与技能声明的工具一致。

`import backend.agents.tools` 不应该把四组工具全拉起来；`get_skill("ai_read")`
只应该加载 `tools/ai_read.py`，其它工具组留给对应技能按需加载。
"""
import subprocess
import sys
import unittest
from pathlib import Path

from backend.agents.skills import SKILL_NAMES, get_skill
from backend.agents.tools import (TOOL_GROUP_NAMES, describe_tools,
                                  get_tool_group)

ROOT = Path(__file__).resolve().parents[1]


class ToolRegistryTest(unittest.TestCase):
    def test_groups_match_skills(self):
        self.assertEqual(TOOL_GROUP_NAMES, SKILL_NAMES)

    def test_tool_names_match_skills(self):
        for name in TOOL_GROUP_NAMES:
            names = {spec["function"]["name"] for spec in get_tool_group(name)}
            self.assertEqual(names, set(get_skill(name).tool_names))
            self.assertTrue(names)

    def test_describe_tools(self):
        rows = {row["group"]: row["tools"] for row in describe_tools()}
        self.assertEqual(set(rows), set(TOOL_GROUP_NAMES))
        for tools in rows.values():
            self.assertEqual(tools, sorted(tools))
            self.assertTrue(tools)

    def test_skill_modules_keep_legacy_tool_names(self):
        from backend.agents.skills import note_out
        from backend.agents.skills.ai_read import AGENT_TOOLS
        from backend.agents.skills.note_out_image import NOTE_OUT_IMAGE_TOOLS

        self.assertEqual(AGENT_TOOLS, list(get_tool_group("ai_read")))
        self.assertEqual(note_out.NOTE_OUT_TOOLS, list(get_tool_group("note_out")))
        self.assertEqual(list(NOTE_OUT_IMAGE_TOOLS),
                         list(get_tool_group("note_out_image")))

    def test_package_import_does_not_load_tool_modules(self):
        code = ("import sys\n"
                "import backend.agents.tools\n"
                "mods = [m for m in sys.modules\n"
                "        if m.startswith('backend.agents.tools.')]\n"
                "print(mods)\n"
                "print(any(m.startswith('backend.agents.skills.')\n"
                "          for m in sys.modules))\n")
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT,
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.splitlines(), ["[]", "False"])

    def test_loading_skill_loads_only_its_own_tool_group(self):
        code = ("import sys\n"
                "from backend.agents.skills import get_skill\n"
                "get_skill('ai_read')\n"
                "mods = sorted(m for m in sys.modules\n"
                "              if m.startswith('backend.agents.tools.'))\n"
                "print(mods)\n")
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT,
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "['backend.agents.tools.ai_read']")


if __name__ == "__main__":
    unittest.main()
