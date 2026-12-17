"""文献核验技能（`agents/skills/ref_verify.py`）：LLM 提取元数据 + 学术库工具检索。

覆盖：
* Agent 路径：模型按批提取标题/作者/年份 → 调用 `verify_references` 工具 →
  检索层（OpenAlex / Crossref / arXiv / 网页搜索）收到模型抽取的元数据；
* 模型漏条目 / 不调工具时，用机械解析补齐全部条目；
* LLM 未配置 / 测试不连通 / Agent 运行失败 → 回退 `ref_verify.verify_references()`；
* `start_verify(verify_runner=..., mode="agent")` 的后台编排与状态标记。
"""
import json
import threading
import time
import unittest
from unittest import mock

from backend.agents.skills import ref_verify as skill
from backend.notes_out import ref_verify as rv
from backend.notes_out import refs_search as rs


class _FakeStore:
    """只实现核验结果存取两个方法（与 records.Store / MongoStore 同签名）。"""

    def __init__(self):
        self.data = {}

    def get_refverify(self, doc_id):
        return self.data.get(doc_id)

    def set_refverify(self, doc_id, data):
        self.data[doc_id] = json.loads(json.dumps(data))


class _FakeLlm:
    ready = True
    base = "https://llm.example/v1"
    key = "test-key"
    model = "test-model"

    def __init__(self, references=None, *, call_tool=True):
        self.references = references or []
        self.call_tool = call_tool
        self.calls = []

    def chat_completion(self, system, messages, *, tools=None, temperature=0.3):
        self.calls.append({"system": system, "messages": messages,
                           "tools": tools, "temperature": temperature})
        if not self.call_tool:
            return {"content": "已处理"}
        return {
            "content": "",
            "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {
                    "name": "verify_references",
                    "arguments": json.dumps({"references": self.references},
                                            ensure_ascii=False),
                },
            }],
        }


_ENTRIES_TEXT = [
    {"i": 0, "n": 1, "text": "[1] Vaswani, A. et al. Attention Is All You Need. "
                             "NeurIPS, 2017."},
    {"i": 1, "n": 2, "text": "[2] Doe, J. Some Totally Fake Paper. 2020."},
]


def _entries():
    return rv.entries_from_refs(_ENTRIES_TEXT)


def _fake_verify(statuses):
    seen = []

    def verify(reference_id, **kwargs):
        seen.append({"reference_id": reference_id, **kwargs})
        return statuses[reference_id]

    return verify, seen


class AgentVerifyTest(unittest.TestCase):
    def test_llm_extracts_metadata_and_tool_searches(self):
        entries = _entries()
        llm = _FakeLlm([
            {"reference_id": 1, "title": "Attention Is All You Need",
             "authors": "Vaswani et al.", "year": 2017},
            {"reference_id": 2, "title": "Some Totally Fake Paper",
             "authors": "Doe, J.", "year": 2020},
        ])
        statuses = {
            1: {"ok": True, "reference_id": 1, "status": "verified",
                "message": "已确认这条文献存在", "sources": ["openalex"],
                "best": {"title": "Attention Is All You Need", "year": 2017,
                         "url": "https://example.org/a", "similarity": 0.99},
                "candidates": [], "errors": []},
            2: {"ok": True, "reference_id": 2, "status": "not_found",
                "message": "学术库里没有检索到匹配的文献", "sources": [],
                "best": None, "candidates": [], "errors": []},
        }
        verify, seen = _fake_verify(statuses)
        store = _FakeStore()
        progress = []

        with mock.patch.object(rv, "collect_entries", lambda doc: entries), \
                mock.patch.object(rs, "verify_reference", verify):
            out = skill.run_ref_verify_agent(
                llm, doc={"id": "doc"}, store=store, doc_id="doc",
                cfg={}, refresh=True,
                progress=lambda *args: progress.append(args))

        self.assertEqual(out["mode"], "agent")
        self.assertEqual(out["counts"],
                         {"passed": 1, "failed": 1, "pending": 0, "total": 2})
        self.assertEqual(out["done"], 2)
        self.assertEqual(len(seen), 2)
        by_id = {row["reference_id"]: row for row in seen}
        # 研究层收到的是 LLM 提取出来的元数据（不是机械猜的）
        self.assertEqual(by_id[1]["title"], "Attention Is All You Need")
        self.assertEqual(by_id[1]["authors"], "Vaswani et al.")
        self.assertEqual(by_id[1]["year"], 2017)
        self.assertEqual(by_id[1]["engine"], "auto")
        self.assertEqual(by_id[2]["title"], "Some Totally Fake Paper")
        # 模型确实拿到了工具声明，并按批只需一次调用
        self.assertEqual(len(llm.calls), 1)
        tool_names = [t["function"]["name"] for t in llm.calls[0]["tools"]]
        self.assertEqual(tool_names, ["verify_references"])
        # 结果写回统一存储（schema 2、可按原文哈希复用）
        cached = store.get_refverify("doc")
        self.assertEqual(cached["schema"], 2)
        self.assertEqual(len(cached["entries"]), 2)
        self.assertTrue(progress)
        self.assertEqual(progress[-1][1], 2)

    def test_model_without_tool_call_still_verifies_with_mechanical_meta(self):
        entries = _entries()
        llm = _FakeLlm(call_tool=False)
        statuses = {
            1: {"ok": True, "reference_id": 1, "status": "verified",
                "message": "", "sources": ["crossref"],
                "best": {"title": "Attention Is All You Need", "year": 2017,
                         "similarity": 0.95}, "candidates": [], "errors": []},
            2: {"ok": True, "reference_id": 2, "status": "not_found",
                "message": "", "sources": [], "best": None,
                "candidates": [], "errors": []},
        }
        verify, seen = _fake_verify(statuses)
        store = _FakeStore()
        with mock.patch.object(rv, "collect_entries", lambda doc: entries), \
                mock.patch.object(rs, "verify_reference", verify):
            out = skill.run_ref_verify_agent(
                llm, doc={"id": "doc"}, store=store, doc_id="doc",
                cfg={}, refresh=True)
        self.assertEqual(out["counts"]["passed"], 1)
        self.assertEqual(len(seen), 2)       # 模型没调工具，机械解析仍补齐
        self.assertTrue(all(row["title"] for row in seen))

    def test_reuses_existing_records_unless_refresh(self):
        entries = _entries()
        store = _FakeStore()
        store.set_refverify("doc", {
            "schema": 2,
            "entries": {
                entries[0]["key"]: rv._record(entries[0], {
                    "ok": True, "status": "verified", "message": "",
                    "best": {"title": "Attention", "similarity": 0.99},
                    "candidates": [], "errors": [],
                }),
            },
        })
        llm = _FakeLlm([{"reference_id": 2, "title": "Some Totally Fake Paper"}])
        statuses = {
            2: {"ok": True, "reference_id": 2, "status": "not_found",
                "message": "", "sources": [], "best": None,
                "candidates": [], "errors": []},
        }
        verify, seen = _fake_verify(statuses)
        with mock.patch.object(rv, "collect_entries", lambda doc: entries), \
                mock.patch.object(rs, "verify_reference", verify):
            out = skill.run_ref_verify_agent(
                llm, doc={"id": "doc"}, store=store, doc_id="doc",
                cfg={}, refresh=False)
        self.assertEqual(out["reused"], 1)
        self.assertEqual([row["reference_id"] for row in seen], [2])

    def test_only_failed_rechecks_not_found_entries(self):
        entries = _entries()
        store = _FakeStore()
        store.set_refverify("doc", {
            "schema": 2,
            "entries": {
                entries[0]["key"]: rv._record(entries[0], {
                    "ok": True, "status": "verified", "message": "",
                    "best": {"title": "Attention", "similarity": 0.99},
                    "candidates": [], "errors": [],
                }),
                entries[1]["key"]: rv._record(entries[1], {
                    "ok": True, "status": "not_found", "message": "",
                    "best": None, "candidates": [], "errors": [],
                }),
            },
        })
        llm = _FakeLlm([{"reference_id": 2,
                         "title": "Some Totally Fake Paper"}])
        statuses = {
            2: {"ok": True, "reference_id": 2, "status": "verified",
                "message": "", "sources": ["crossref"],
                "best": {"title": "Some Totally Fake Paper", "year": 2020,
                         "similarity": 0.97}, "candidates": [], "errors": []},
        }
        verify, seen = _fake_verify(statuses)
        with mock.patch.object(rv, "collect_entries", lambda doc: entries), \
                mock.patch.object(rs, "verify_reference", verify):
            out = skill.run_ref_verify_agent(
                llm, doc={"id": "doc"}, store=store, doc_id="doc",
                cfg={}, only_failed=True)
        self.assertEqual(out["reused"], 1)     # 已通过的保留
        self.assertEqual([row["reference_id"] for row in seen], [2])
        self.assertEqual(out["counts"]["passed"], 2)


class MechanicalOnlyFailedTest(unittest.TestCase):
    def test_only_failed_rechecks_failed_and_keeps_passed(self):
        entries = _entries()
        store = _FakeStore()
        store.set_refverify("doc", {
            "schema": 2,
            "entries": {
                entries[0]["key"]: rv._record(entries[0], {
                    "ok": True, "status": "verified", "message": "",
                    "best": {"title": "Attention", "similarity": 0.99},
                    "candidates": [], "errors": [],
                }),
                entries[1]["key"]: rv._record(entries[1], {
                    "ok": True, "status": "not_found", "message": "",
                    "best": None, "candidates": [], "errors": [],
                }),
            },
        })
        calls = []

        def fake_verify(reference_id, **kwargs):
            calls.append(reference_id)
            return {"ok": True, "reference_id": reference_id,
                    "status": "verified", "message": "",
                    "sources": ["crossref"],
                    "best": {"title": "Some Totally Fake Paper", "year": 2020,
                             "similarity": 0.97}, "candidates": [], "errors": []}

        with mock.patch.object(rv, "collect_entries", lambda doc: entries), \
                mock.patch.object(rv, "verify_reference", fake_verify), \
                mock.patch.object(rv, "reset_sources", lambda: None):
            out = rv.verify_references(
                {"id": "doc"}, store=store, doc_id="doc", only_failed=True)
        self.assertEqual(out["reused"], 1)
        self.assertEqual(calls, [2])
        self.assertEqual(out["counts"]["passed"], 2)


class FallbackTest(unittest.TestCase):
    def test_llm_not_ready_falls_back_to_mechanical(self):
        calls = []

        def mechanical(*args, **kwargs):
            calls.append((args, kwargs))
            return {"ok": True, "reused": 0, "elapsed_ms": 1, "message": "",
                    "counts": {"passed": 0, "failed": 0, "pending": 0,
                               "total": 0}}

        class _NoLlm:
            ready = False

        with mock.patch.object(rv, "verify_references", mechanical):
            out = skill.run_ref_verify_or_fallback(
                _NoLlm(), doc={}, store=None, doc_id="doc")
        self.assertEqual(out["mode"], "mechanical")
        self.assertEqual(len(calls), 1)

    def test_probe_failure_falls_back_to_mechanical(self):
        calls = []

        def mechanical(*args, **kwargs):
            calls.append((args, kwargs))
            return {"ok": True, "counts": {"passed": 0, "failed": 0,
                                           "pending": 0, "total": 0}}

        with mock.patch.object(skill, "probe_llm",
                               side_effect=skill.LlmUnavailable("连不上")), \
                mock.patch.object(rv, "verify_references", mechanical):
            out = skill.run_ref_verify_or_fallback(
                _FakeLlm(), doc={}, store=None, doc_id="doc")
        self.assertEqual(out["mode"], "mechanical")
        self.assertEqual(len(calls), 1)

    def test_agent_llm_error_falls_back_to_mechanical(self):
        calls = []

        def mechanical(*args, **kwargs):
            calls.append((args, kwargs))
            return {"ok": True, "counts": {"passed": 0, "failed": 0,
                                           "pending": 0, "total": 0}}

        with mock.patch.object(skill, "probe_llm", lambda *a, **k: "ok"), \
                mock.patch.object(skill, "run_ref_verify_agent",
                                  side_effect=skill.LlmUnavailable("上游断开")), \
                mock.patch.object(rv, "verify_references", mechanical):
            out = skill.run_ref_verify_or_fallback(
                _FakeLlm(), doc={}, store=None, doc_id="doc")
        self.assertEqual(out["mode"], "mechanical")
        self.assertEqual(len(calls), 1)


class StartVerifyRunnerTest(unittest.TestCase):
    """`start_verify(verify_runner=..., mode="agent")` 的后台编排与状态。"""

    def tearDown(self):
        rv._RUNS.clear()
        rv._STOPS.clear()

    def test_custom_runner_runs_in_background_and_sets_mode(self):
        started = threading.Event()
        release = threading.Event()

        def runner(*, doc, store, doc_id, cfg, refresh, only_pending,
                   only_failed, progress, should_stop):
            started.set()
            progress(2, 2, 0, {"passed": 2, "failed": 0, "pending": 0,
                               "total": 2})
            release.wait(2)
            return {"ok": True, "reused": 0, "elapsed_ms": 3, "message": "完成",
                    "counts": {"passed": 2, "failed": 0, "pending": 0,
                               "total": 2}, "done": 2, "mode": "agent"}

        st = rv.start_verify({"id": "d"}, doc_id="d", verify_runner=runner,
                             mode="agent")
        self.assertTrue(st["running"])
        self.assertEqual(st["mode"], "agent")
        self.assertTrue(started.wait(2))
        release.set()
        cur = None
        for _ in range(300):
            cur = rv.run_status("d")
            if cur and not cur["running"]:
                break
            time.sleep(0.01)
        self.assertFalse(cur["running"])
        self.assertEqual(cur["mode"], "agent")
        self.assertEqual(cur["counts"]["passed"], 2)
        self.assertEqual(cur["done"], 2)


if __name__ == "__main__":
    unittest.main()
