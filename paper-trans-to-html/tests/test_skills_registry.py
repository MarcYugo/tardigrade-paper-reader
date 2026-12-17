"""技能注册表：懒加载 + 别名兼容。

`import backend.agents.skills` 不应该把四个技能模块全拉起来（否则只想用
ai_read 也会连带加载导出、Redis 客户端）。旧写法 `skills.AI_READ_SKILL`
仍然要能用。
"""
import subprocess
import sys
import unittest
from pathlib import Path

from backend.agents.skills import (SKILL_NAMES, describe_skills, get_skill)

ROOT = Path(__file__).resolve().parents[1]


class RegistryTest(unittest.TestCase):
    def test_known_skill_names(self):
        self.assertEqual(set(SKILL_NAMES),
                         {"ai_read", "note_out", "note_out_image", "agent_comm",
                          "ref_verify", "toc"})

    def test_get_skill_and_legacy_alias(self):
        import backend.agents.skills as registry

        skill = get_skill("ai_read")
        self.assertEqual(skill.name, "ai_read")
        self.assertIs(registry.AI_READ_SKILL, skill)          # 旧名字仍可用
        self.assertIn("ai_read", registry.SKILLS)
        with self.assertRaises(KeyError):
            get_skill("没有这个技能")

    def test_describe_skills_exposes_policy_tools(self):
        rows = {row["name"]: row for row in describe_skills()}
        self.assertEqual(len(rows), 6)
        self.assertIn("add_note_to_summary", rows["ai_read"]["tools"])
        self.assertIn("run_python", rows["note_out_image"]["tools"])
        self.assertIn("verify_references", rows["ref_verify"]["tools"])
        self.assertIn("save_toc", rows["toc"]["tools"])
        for row in rows.values():
            self.assertTrue(row["title"])
            self.assertTrue(row["description"])

    def test_skill_carries_loop_policy(self):
        # 循环策略应该声明在技能上，而不是散落在调用方
        self.assertEqual(get_skill("ai_read").max_calls, 6)
        self.assertTrue(get_skill("ai_read").final_reply)
        self.assertEqual(get_skill("note_out").max_calls, 12)
        self.assertEqual(get_skill("note_out_image").max_calls, 4)
        self.assertEqual(get_skill("ref_verify").max_calls, 8)
        self.assertEqual(get_skill("toc").max_calls, 2)

    def test_package_import_does_not_load_skills(self):
        code = ("import sys\n"
                "import backend.agents.skills\n"
                "print('backend.agents.skills.note_out' in sys.modules)\n"
                "print('backend.agents.skills.agent_comm' in sys.modules)\n")
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT,
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.split(), ["False", "False"])


if __name__ == "__main__":
    unittest.main()
