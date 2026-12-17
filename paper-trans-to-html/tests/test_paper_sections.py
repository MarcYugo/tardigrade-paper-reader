import unittest

from backend.agents.skills.ai_read import reply_agent_stream
from backend.ai_read import chat_payload
from backend.paper_sections import (build_sections, outline_text, page_range_text,
                                    read_page, read_section)


def _doc(pages):
    return {"pages": pages}


class PaperSectionsTest(unittest.TestCase):
    def test_build_sections_uses_toc_hierarchy_and_page_ranges(self):
        doc = _doc([{"texts": [{"text": f"p{i}"}]} for i in range(1, 9)])
        toc = [
            {"level": 1, "title": "1 Intro", "page": 1},
            {"level": 1, "title": "2 Method", "page": 3},
            {"level": 2, "title": "2.1 Encoder", "page": 3},
            {"level": 2, "title": "2.2 Decoder", "page": 5},
            {"level": 1, "title": "3 Results", "page": 7},
        ]
        sections = build_sections(doc, toc)
        by_title = {s["title"]: (s["start_page"], s["end_page"]) for s in sections}
        self.assertEqual(by_title["1 Intro"], (1, 2))
        self.assertEqual(by_title["2 Method"], (3, 6))
        self.assertEqual(by_title["2.1 Encoder"], (3, 4))
        self.assertEqual(by_title["2.2 Decoder"], (5, 6))
        self.assertEqual(by_title["3 Results"], (7, 8))

    def test_build_sections_adds_front_matter_and_falls_back_to_headings(self):
        doc = _doc([
            {"texts": [{"kind": "heading", "text": "Paper title"}]},
            {"texts": [{"kind": "heading", "text": "1 Introduction"}]},
            {"texts": [{"text": "body"}]},
        ])
        sections = build_sections(doc, [{"level": 1, "title": "1 Introduction", "page": 2}])
        self.assertEqual(sections[0]["title"], "开头内容")
        self.assertEqual((sections[0]["start_page"], sections[0]["end_page"]), (1, 1))

        sections = build_sections(doc, [])
        self.assertEqual([s["title"] for s in sections],
                         ["Paper title", "1 Introduction"])

    def test_build_sections_without_toc_or_headings_uses_pages(self):
        doc = _doc([{"texts": [{"text": "a"}]}, {"texts": [{"text": "b"}]}])
        sections = build_sections(doc, None)
        self.assertEqual([s["title"] for s in sections], ["第 1 页", "第 2 页"])
        self.assertEqual([s["id"] for s in sections], ["S1", "S2"])

    def test_outline_text_and_section_read_include_page_marks_and_formulas(self):
        doc = _doc([
            {"texts": [{"text": "Alpha"}]},
            {"texts": [{"text": "Beta", "kind": "formula", "latex": "x^2"}]},
        ])
        sections = build_sections(doc, [{"level": 1, "title": "Intro", "page": 1}])
        self.assertIn("[S1] Intro · P1-2", outline_text(sections))
        result = read_section(doc, sections, "s1")
        self.assertTrue(result["ok"])
        self.assertIn("【第 1 页】", result["text"])
        self.assertIn("【第 2 页】", result["text"])
        self.assertIn("$x^2$", result["text"])
        self.assertFalse(result.get("truncated"))

    def test_read_section_supports_part_and_read_page(self):
        doc = _doc([{"texts": [{"text": "x" * 30}]}])
        sections = build_sections(doc, [{"level": 1, "title": "Intro", "page": 1}])
        first = read_section(doc, sections, "S1", part=1, max_chars=20)
        second = read_section(doc, sections, "S1", part=2, max_chars=20)
        self.assertTrue(first["truncated"])
        self.assertEqual(first["next_part"], 2)
        self.assertTrue(second["ok"])
        self.assertEqual(second["part"], 2)
        self.assertFalse(second.get("truncated"))

        page = read_page(doc, 1)
        self.assertTrue(page["ok"])
        self.assertIn("【第 1 页】", page["text"])
        self.assertFalse(read_page(doc, 9)["ok"])
        self.assertFalse(read_section(doc, sections, "S99")["ok"])

    def test_chat_payload_uses_outline_and_loaded_sections(self):
        system, msgs = chat_payload(
            title="Paper", notes=[], summary=None, history=[],
            message="这一节讲了什么？", outline="[S1] Intro · P1-2",
            loaded_sections=[{"id": "S1", "title": "Intro"}])
        self.assertIn("论文目录", system)
        self.assertIn("[S1] Intro · P1-2", system)
        self.assertIn("此前已读章节", system)
        self.assertIn("[S1] Intro", system)
        self.assertNotIn("本次没拿到论文正文", system)
        self.assertEqual(msgs[-1], {"role": "user", "content": "这一节讲了什么？"})

    def test_tool_executor_reads_section_and_records_loaded_ids(self):
        from backend.server.ai_chat import build_tool_executor

        doc = _doc([{"texts": [{"text": "Intro body"}]}])
        sections = build_sections(doc, [{"level": 1, "title": "Intro", "page": 1}])
        ai = {}
        execute = build_tool_executor(
            doc=doc, sections=sections, anno={}, ai=ai, doc_id="doc",
            pending_navigation=None, navigation_answer=None)

        result = execute("read_section", {"section_id": "S1"})
        self.assertTrue(result["ok"])
        self.assertIn("Intro body", result["text"])
        self.assertEqual(ai["chat_state"]["loaded_sections"], ["S1"])

        page = execute("read_page", {"page": 1})
        self.assertTrue(page["ok"])
        self.assertIn("Intro body", page["text"])

    def test_agent_reads_section_on_demand_from_outline(self):
        class FakeTranslator:
            def __init__(self):
                self.system = ""
                self.responses = iter([
                    {"content": None, "tool_calls": [{
                        "id": "read-1", "type": "function",
                        "function": {"name": "read_section",
                                     "arguments": '{"section_id":"S1"}'},
                    }]},
                    {"content": "这一节介绍了方法。"},
                ])

            def chat_completion_stream(self, system, *_args, **_kwargs):
                self.system = system
                response = next(self.responses)
                if response.get("content"):
                    yield {"type": "delta", "text": response["content"]}
                yield {"type": "completion", "message": response}

        from backend.server.ai_chat import build_tool_executor

        doc = _doc([{"texts": [{"text": "Method body"}]}])
        sections = build_sections(doc, [{"level": 1, "title": "Method", "page": 1}])
        translator = FakeTranslator()
        events = list(reply_agent_stream(
            translator, title="Paper", notes=[], summary=None, history=[],
            message="方法是什么？", outline=outline_text(sections),
            execute_tool=build_tool_executor(
                doc=doc, sections=sections, anno={}, ai={}, doc_id="doc",
                pending_navigation=None, navigation_answer=None)))

        self.assertIn("论文目录", translator.system)
        self.assertIn("[S1] Method · P1", translator.system)
        self.assertEqual("".join(e.get("text", "") for e in events),
                         "这一节介绍了方法。")
        self.assertTrue(any(e["type"] == "tool" and e["name"] == "read_section"
                            for e in events))

    def test_page_range_text_handles_empty_and_out_of_range(self):
        doc = _doc([{"texts": [{"text": "a"}]}, {"texts": []}])
        self.assertEqual(page_range_text(doc, 1, 2), "【第 1 页】\na")
        self.assertEqual(page_range_text(doc, 9, 10), "")


if __name__ == "__main__":
    unittest.main()
