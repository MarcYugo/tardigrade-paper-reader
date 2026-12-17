"""目录提取技能（`agents/skills/toc.py`）：候选标题行 → Agent → `save_toc` 写回目录。"""
import json
import re
import unittest

from backend.agents.llm import LlmUnavailable
from backend.agents.skills import toc as skill


class _FakeStore:
    def __init__(self):
        self.updates = []

    def update_record(self, doc_id, **fields):
        self.updates.append({"doc_id": doc_id, **fields})
        return fields


class _FakeLlm:
    ready = True

    def __init__(self, items=None, *, call_tool=True):
        self.items = items or []
        self.call_tool = call_tool
        self.calls = []

    def chat_completion(self, system, messages, *, tools=None, temperature=0.3):
        self.calls.append({"system": system, "messages": messages,
                           "tools": tools, "temperature": temperature})
        if not self.call_tool:
            return {"content": "没有找到章节", "tool_calls": []}
        return {
            "content": "",
            "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {
                    "name": "save_toc",
                    "arguments": json.dumps({"items": self.items}, ensure_ascii=False),
                },
            }],
        }


def _doc():
    return {
        "num_pages": 2,
        "title": "Attention Is All You Need",
        "pages": [
            {"texts": [
                {"text": "1 Introduction", "label": "section_header"},
                {"text": "This is a long body sentence that ends with a period.",
                 "label": "text"},
                {"text": "  2   Method  ", "label": "section_header"},
            ]},
            {"texts": [
                {"text": "3 Experiments", "kind": "heading"},
            ]},
        ],
    }


class ContextTest(unittest.TestCase):
    def test_build_outline_context_keeps_candidate_headings(self):
        context = skill.build_outline_context(_doc())
        self.assertIn("【第1页】", context)
        self.assertIn("1 Introduction", context)
        self.assertIn("2 Method", context)          # 多余空白已归一化
        self.assertNotIn("long body sentence", context)
        self.assertIn("【第2页】", context)
        self.assertIn("3 Experiments", context)

    def test_build_outline_context_reports_omitted_pages(self):
        context = skill.build_outline_context(_doc(), max_chars=20)
        self.assertIn("已省略", context)

    def test_empty_doc_gives_empty_context(self):
        self.assertEqual(skill.build_outline_context({}), "")
        self.assertEqual(skill.build_outline_context({"pages": [{"texts": []}]}),
                         "")

    def test_page_range_keeps_real_page_numbers(self):
        context = skill.build_outline_context(_doc(), page_from=2, page_to=2)
        self.assertIn("【第2页】", context)
        self.assertIn("3 Experiments", context)
        self.assertNotIn("【第1页】", context)
        self.assertNotIn("1 Introduction", context)
        self.assertEqual(skill.build_outline_context(_doc(), page_from=3), "")


class NormalizeTest(unittest.TestCase):
    def test_cleans_and_clamps_items(self):
        rows = [
            {"title": " 1   Introduction ", "page": 1, "level": 0},
            {"title": "2 Method", "page": 999, "level": 9},
            {"title": "   ", "page": 1},
            "not-a-dict",
        ]
        out = skill.normalize_outline({"outline": rows}, total_pages=5)
        self.assertEqual(out, [
            {"level": 1, "title": "1 Introduction", "page": 1},
            {"level": 4, "title": "2 Method", "page": 5},
        ])

    def test_accepts_numeric_keyed_dict(self):
        data = {"0": {"title": "A", "page": 1},
                "1": {"title": "B", "page": 2, "level": 2}}
        out = skill.normalize_outline(data, total_pages=3)
        self.assertEqual([row["title"] for row in out], ["A", "B"])
        self.assertEqual(out[1]["level"], 2)

    def test_without_total_pages_keeps_zero_page(self):
        out = skill.normalize_outline([{"title": "Intro"}])
        self.assertEqual(out, [{"level": 1, "title": "Intro", "page": 0}])


class AgentTocTest(unittest.TestCase):
    def test_agent_calls_save_toc_and_persists(self):
        llm = _FakeLlm([
            {"title": "1 Introduction", "page": 1, "level": 1},
            {"title": "2 Method", "page": 2, "level": 1},
            {"title": "2.1 Encoder", "page": 99, "level": 2},
        ])
        store = _FakeStore()
        out = skill.run_toc_agent(
            llm, doc=_doc(), title="Attention Is All You Need",
            store=store, doc_id="doc-1")

        self.assertEqual(out, [
            {"level": 1, "title": "1 Introduction", "page": 1},
            {"level": 1, "title": "2 Method", "page": 2},
            {"level": 2, "title": "2.1 Encoder", "page": 2},
        ])
        # 模型拿到的是 toc 技能的工具声明，且只跑了一轮
        self.assertEqual(len(llm.calls), 1)
        tool_names = [t["function"]["name"] for t in llm.calls[0]["tools"]]
        self.assertEqual(tool_names, ["save_toc"])
        self.assertEqual(llm.calls[0]["temperature"], 0.1)
        user_text = llm.calls[0]["messages"][-1]["content"]
        self.assertIn("【第1页】", user_text)
        self.assertIn("论文标题：Attention Is All You Need", user_text)

        self.assertEqual(len(store.updates), 1)
        update = store.updates[0]
        self.assertEqual(update["doc_id"], "doc-1")
        self.assertEqual(update["toc"], out)
        self.assertEqual(update["toc_source"], "llm")
        self.assertTrue(update["toc_at"])

    def test_model_without_tool_call_returns_empty(self):
        llm = _FakeLlm(call_tool=False)
        store = _FakeStore()
        out = skill.run_toc_agent(llm, doc=_doc(), store=store, doc_id="doc-1")
        self.assertEqual(out, [])
        self.assertEqual(store.updates, [])

    def test_empty_context_does_not_call_llm(self):
        llm = _FakeLlm()
        out = skill.run_toc_agent(llm, doc={"pages": []})
        self.assertEqual(out, [])
        self.assertEqual(llm.calls, [])

    def test_llm_not_ready_raises(self):
        class _NotReady:
            ready = False

        with self.assertRaises(LlmUnavailable):
            skill.run_toc_agent(_NotReady(), doc=_doc())


class _ChunkFakeLlm:
    """按输入页标记返回每页一条标题的假模型（用来验证分批）。"""
    ready = True

    def __init__(self, *, duplicate=False):
        self.duplicate = duplicate
        self.calls = []

    def chat_completion(self, system, messages, *, tools=None, temperature=0.3):
        self.calls.append({"system": system, "messages": messages,
                           "tools": tools, "temperature": temperature})
        content = messages[-1]["content"]
        pages = [int(n) for n in re.findall(r"【第(\d+)页】", content)]
        items = [{"title": f"Section {p}", "page": p, "level": 1}
                 for p in pages]
        if self.duplicate:
            items.append({"title": "Duplicate", "page": 1, "level": 1})
        return {
            "content": "",
            "tool_calls": [{
                "id": f"call_{len(self.calls)}", "type": "function",
                "function": {
                    "name": "save_toc",
                    "arguments": json.dumps({"items": items}, ensure_ascii=False),
                },
            }],
        }


def _long_doc(num_pages=24):
    return {
        "num_pages": num_pages,
        "pages": [
            {"texts": [{"text": f"Section {i}", "kind": "heading"}]}
            for i in range(1, num_pages + 1)
        ],
    }


class ChunkedTocTest(unittest.TestCase):
    def test_agent_is_triggered_once_per_ten_pages(self):
        llm = _ChunkFakeLlm()
        store = _FakeStore()
        out = skill.run_toc_agent(
            llm, doc=_long_doc(24), title="Long Paper",
            store=store, doc_id="doc-long")

        # 24 页 -> 1~10 / 11~20 / 21~24 共 3 次 Agent 调用
        self.assertEqual(len(llm.calls), 3)
        first = llm.calls[0]["messages"][-1]["content"]
        self.assertIn("本批只包含第 1~10 页，全文共 24 页", first)
        self.assertIn("【第1页】", first)
        self.assertIn("【第10页】", first)
        self.assertNotIn("【第11页】", first)
        second = llm.calls[1]["messages"][-1]["content"]
        self.assertIn("本批只包含第 11~20 页，全文共 24 页", second)
        self.assertIn("【第11页】", second)
        self.assertNotIn("【第1页】", second)
        third = llm.calls[2]["messages"][-1]["content"]
        self.assertIn("本批只包含第 21~24 页，全文共 24 页", third)
        self.assertIn("【第21页】", third)
        self.assertIn("【第24页】", third)

        self.assertEqual([row["title"] for row in out],
                         [f"Section {i}" for i in range(1, 25)])
        self.assertEqual([row["page"] for row in out], list(range(1, 25)))
        # 合并后只落库一次
        self.assertEqual(len(store.updates), 1)
        self.assertEqual(store.updates[0]["toc"], out)

    def test_duplicates_across_chunks_are_merged(self):
        llm = _ChunkFakeLlm(duplicate=True)
        out = skill.run_toc_agent(llm, doc=_long_doc(24), store=_FakeStore(),
                                  doc_id="doc-long")
        self.assertEqual(len(out), 25)          # 24 页标题 + 1 条去重后的 Duplicate
        self.assertEqual(sum(1 for row in out if row["title"] == "Duplicate"), 1)

    def test_max_items_caps_total_and_stops_later_chunks(self):
        llm = _ChunkFakeLlm()
        out = skill.run_toc_agent(llm, doc=_long_doc(24), max_items=12)
        self.assertEqual(len(out), 12)
        self.assertEqual(len(llm.calls), 2)     # 拿到 12 条后不再请求后续批次


if __name__ == "__main__":
    unittest.main()
