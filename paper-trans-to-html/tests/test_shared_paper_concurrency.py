"""共享论文的并发导出：同一篇只联网核验一次。

场景：所有者把论文共享给多人（只读也能导出），两个人同时点「Agent 导出」，
或多个 uvicorn worker 同时处理同一篇。核验锁如果是进程内的，每个进程都会
把整张参考文献列表重新联网查一遍、`set_refcheck` 互相覆盖。

这里用「两个锁实例 + 一份共享的内存 Redis」模拟两个进程：第一次导出真正
核验，第二次等锁、然后直接复用落库的缓存。
"""
import threading
import time
import tempfile
import unittest
from unittest import mock

from backend import locks, records
from backend.agents.skills import note_out as nz
from backend.notes_out import export_paper


def _block(block_id, text, kind="text"):
    return {"id": block_id, "text": text, "kind": kind}


def _sample_doc():
    return {
        "id": "doc1",
        "title": "A Sample Paper",
        "parser": "pymupdf",
        "pages": [
            {"texts": [
                _block("p0b0", "A Sample Paper", "title"),
                _block("p0b1", "Abstract", "heading"),
                _block("p0b2", "We propose a simple method for testing exports."),
                _block("p0b3", "1 Introduction", "heading"),
                _block("p0b4", "Main content starts here."),
            ]},
            {"texts": [
                _block("p1b0", "References", "heading"),
                _block("p1b1", "[1] A. Smith. First cited paper. 2020."),
                _block("p1b2", "[2] B. Jones. Second cited paper. 2021."),
            ]},
        ],
    }


class _QuietLlm:
    """不调工具、只给报告的假 LLM（同 tests/test_note_out.py）。"""

    def chat_completion(self, system, messages, *, tools=None, temperature=0.3):
        return {"content": "已完成核查。"}

    def chat_json(self, system, user, *, temperature=0.1):
        return {"summary": "报告", "conclusion": "结论",
                "references_review": [], "code_repositories": []}


class _FakeRedis:
    """最小内存版 Redis：两个锁实例共享同一份数据 = 两个进程共享一个 Redis。"""

    def __init__(self):
        self.data: dict[str, str] = {}
        self.guard = threading.Lock()

    def set(self, key, value, nx=False, px=None):
        with self.guard:
            if nx and key in self.data:
                return False
            self.data[key] = value
            return True

    def eval(self, script, numkeys, *args):
        key = args[0]
        if script == locks._RELEASE_SCRIPT:
            with self.guard:
                if self.data.get(key) == args[1]:
                    del self.data[key]
                    return 1
                return 0
        if script == locks._RESERVE_SCRIPT:
            now, interval = float(args[1]), float(args[2])
            with self.guard:
                next_slot = float(self.data.get(key) or 0)
                wait = max(0.0, next_slot - now)
                self.data[key] = max(now, next_slot) + interval
                return int(wait * 1000)
        raise AssertionError("unknown script")


class SharedPaperConcurrencyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = records.Store(self.tmp.name)
        self._old = locks._TEST_CLIENT
        locks._TEST_CLIENT = _FakeRedis()
        locks.reset_client_cache()
        with locks._LOCAL_GUARD:
            locks._LOCAL_LOCKS.clear()

    def tearDown(self):
        locks._TEST_CLIENT = self._old
        locks.reset_client_cache()
        with locks._LOCAL_GUARD:
            locks._LOCAL_LOCKS.clear()
        self.tmp.cleanup()

    def test_concurrent_exports_verify_each_reference_once(self):
        calls: list[int] = []
        guard = threading.Lock()

        def fake_verify(rid, **kwargs):
            with guard:
                calls.append(rid)
            time.sleep(0.15)                     # 拉长窗口，确保两个导出真的重叠
            return {"ok": True, "reference_id": rid, "status": "verified",
                    "message": "stub",
                    "best": {"title": kwargs.get("title") or "",
                             "similarity": 0.99},
                    "candidates": [], "errors": []}

        results: list[dict] = []

        def run_export():
            results.append(export_paper(
                doc=_sample_doc(),
                rec={"id": "doc1", "title": "A Sample Paper", "num_pages": 2},
                mode="agent", llm=_QuietLlm(),
                store=self.store, doc_id="doc1"))

        with mock.patch.object(nz, "_verify_reference", side_effect=fake_verify):
            threads = [threading.Thread(target=run_export) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)

        self.assertEqual(len(results), 2)
        # 每条文献只核验一次（跨进程锁生效；没有锁会变成 [1, 1, 2, 2]）
        self.assertEqual(sorted(calls), [1, 2])
        for out in results:
            stats = out["report"]["references_stats"]
            self.assertEqual(stats["matched"], 2)
            self.assertEqual(stats["checked"], 2)

    def test_second_export_reuses_cache(self):
        calls: list[int] = []

        def fake_verify(rid, **kwargs):
            calls.append(rid)
            return {"ok": True, "reference_id": rid, "status": "verified",
                    "message": "stub", "best": {"title": "t"},
                    "candidates": [], "errors": []}

        kwargs = dict(doc=_sample_doc(),
                      rec={"id": "doc1", "title": "A Sample Paper", "num_pages": 2},
                      mode="agent", llm=_QuietLlm(),
                      store=self.store, doc_id="doc1")

        with mock.patch.object(nz, "_verify_reference", side_effect=fake_verify):
            export_paper(**kwargs)
            self.assertEqual(sorted(calls), [1, 2])
            calls.clear()
            second = export_paper(**kwargs)

        self.assertEqual(calls, [])              # 第二次不再联网
        self.assertEqual(second["report"]["references_stats"]["reused"], 2)


if __name__ == "__main__":
    unittest.main()
