"""参考文献核验（`backend/notes_out/ref_verify.py`）：状态映射 / 信任程度 / 结果合并。

不联网：只测「学术库证据 → 前端记录」的归一化与 `attach_verify()` 的对齐规则。
真实检索能力见 `backend/notes_out/refs_search.py`（顺序检索 / 最高置信度兑底）。
"""
import unittest

from backend.notes_out import ref_verify as rv


class _FakeStore:
    """只实现核验结果存取的两个方法（与 records.Store / MongoStore 同签名）。"""

    def __init__(self):
        self.data = {}

    def get_refverify(self, doc_id):
        return self.data.get(doc_id)

    def set_refverify(self, doc_id, data):
        self.data[doc_id] = data


def _entry(i, text, n=None):
    return {"i": i, "n": n, "text": text, "blocks": [], "uri": "", "page": 0}


class NormalizeTest(unittest.TestCase):
    def _normalize(self, raw, status, *, sim=None, url="", doi="", title=""):
        best = None
        if sim is not None or url or doi or title:
            best = {"title": title or "A Paper", "year": 2025,
                    "doi": doi, "url": url, "similarity": sim}
        ev = {"status": status, "message": "说明", "sources": ["crossref"],
              "best": best}
        return rv._normalize(0, raw, ev, now_iso="2026-01-01T00:00:00")

    def test_doi_hit_is_full_confidence(self):
        rec = self._normalize("X et al. Some paper. doi:10.1000/xyz, 2024.",
                              "verified", title="Some paper", doi="10.1000/xyz")
        self.assertEqual(rec["status"], rv.STATUS_PASSED)
        self.assertEqual(rec["confidence"], 1.0)
        self.assertEqual(rec["url"], "https://doi.org/10.1000/xyz")

    def test_arxiv_hit_gets_abs_url(self):
        rec = self._normalize("Y. DeepSeek-v3. arXiv:2412.19437, 2024.", "verified")
        self.assertEqual(rec["status"], rv.STATUS_PASSED)
        self.assertEqual(rec["url"], "https://arxiv.org/abs/2412.19437")

    def test_likely_counts_as_passed_with_capped_confidence(self):
        rec = self._normalize("Z. Title. 2025.", "likely", sim=0.95)
        self.assertEqual(rec["status"], rv.STATUS_PASSED)
        self.assertLessEqual(rec["confidence"], 0.9)

    def test_not_found_is_failed_and_confidence_is_capped_low(self):
        rec = self._normalize("Z. Title. 2025.", "not_found", sim=0.7)
        self.assertEqual(rec["status"], rv.STATUS_FAILED)
        self.assertLessEqual(rec["confidence"], 0.4)

    def test_unverified_is_pending_without_confidence(self):
        rec = self._normalize("Z. Title. 2025.", "unverified")
        self.assertEqual(rec["status"], rv.STATUS_PENDING)
        self.assertIsNone(rec["confidence"])
        self.assertEqual(rec["status_label"], "待核验")


class AttachVerifyTest(unittest.TestCase):
    def setUp(self):
        self.store = _FakeStore()
        self.entries = [_entry(0, "[1] First paper. 2020."),
                        _entry(1, "[2] Second paper. 2021.")]
        self.store.set_refverify("doc", {
            "version": rv.VERIFY_VERSION,
            "at_iso": "2026-01-01T00:00:00",
            "entries": {
                "0": {"i": 0, "hash": rv._text_hash(self.entries[0]["text"]),
                      "status": rv.STATUS_PASSED, "confidence": 0.92,
                      "url": "https://example.org/a"},
                # 指纹对不上（条目原文变过）→ 不该挂上去
                "1": {"i": 1, "hash": "deadbeef",
                      "status": rv.STATUS_PASSED, "confidence": 0.9},
            },
        })

    def test_attaches_only_matching_entries(self):
        refs = {"ok": True, "entries": [dict(e) for e in self.entries], "links": []}
        out = rv.attach_verify(refs, self.store, "doc")
        self.assertTrue(out["entries"][0].get("verify"))
        self.assertIsNone(out["entries"][1].get("verify"))
        self.assertEqual(out["verify"]["counts"]["passed"], 1)
        self.assertEqual(out["verify"]["counts"]["total"], 2)   # 总数按条目算

    def test_no_cache_is_noop(self):
        refs = {"ok": True, "entries": [dict(e) for e in self.entries]}
        out = rv.attach_verify(refs, _FakeStore(), "doc")
        self.assertNotIn("verify", out)
        self.assertNotIn("verify", out["entries"][0])

    def test_cache_of_other_version_is_ignored(self):
        payload = self.store.get_refverify("doc")
        payload["version"] = rv.VERIFY_VERSION + 1
        self.store.set_refverify("doc", payload)
        refs = {"ok": True, "entries": [dict(e) for e in self.entries]}
        out = rv.attach_verify(refs, self.store, "doc")
        self.assertNotIn("verify", out["entries"][0])


class StartVerifyTest(unittest.TestCase):
    """后台核验：`start_verify()` 立刻返回、不重复启动，`run_status()` 能查进度。

    这里把 `verify_references` 换成假的，只测「任务编排」——真实检索能力由别的测试覆盖。
    """

    def tearDown(self):
        rv._RUNS.clear()
        rv._STOPS.clear()

    def test_start_verify_runs_in_background_and_reports_progress(self):
        import threading
        import time

        started = threading.Event()

        def fake(doc, *, progress=None, **kwargs):
            started.set()
            for i in range(3):                       # 模拟逐条完成，回报进度
                time.sleep(0.01)
                if progress is not None:
                    progress(i + 1, 3, 0,
                             {"passed": i + 1, "failed": 0, "pending": 0, "total": 3})
            return {"ok": True, "reused": 0, "elapsed_ms": 5, "message": "",
                    "counts": {"passed": 3, "failed": 0, "pending": 0, "total": 3}}

        orig = rv.verify_references
        rv.verify_references = fake
        try:
            st = rv.start_verify({"doc_id": "d1"}, doc_id="d1")
            self.assertTrue(st["running"])           # 不等核验跑完就返回
            self.assertTrue(started.wait(2))

            again = rv.start_verify({"doc_id": "d1"}, doc_id="d1")
            self.assertTrue(again["running"])        # 已在跑：不重复启动，返回当前进度

            for _ in range(300):
                cur = rv.run_status("d1")
                if not cur["running"]:
                    break
                time.sleep(0.01)
            self.assertFalse(cur["running"])
            self.assertEqual(cur["counts"]["passed"], 3)
            self.assertEqual(cur["done"], 3)
            self.assertTrue(cur["finished_at"])
        finally:
            rv.verify_references = orig

    def test_attach_verify_exposes_run_progress(self):
        """弹窗关掉/页面刷新后重新打开：`/refs` 里要能看到“还在跑”。"""
        import time
        rv._RUNS["doc"] = {"running": True, "started_at": "2026-01-01T00:00:00",
                           "finished_at": "", "elapsed_ms": 0, "done": 1, "total": 2,
                           "reused": 0, "counts": {"passed": 1, "failed": 0,
                                                   "pending": 1, "total": 2},
                           "error": "", "message": "", "started_ts": time.time()}
        try:
            refs = {"ok": True, "entries": [_entry(0, "[1] A. 2020.")]}
            out = rv.attach_verify(refs, _FakeStore(), "doc")
            self.assertTrue(out["verify"]["run"]["running"])
            self.assertEqual(out["verify"]["run"]["done"], 1)
            self.assertEqual(out["verify"]["run"]["counts"]["passed"], 1)
        finally:
            rv._RUNS.clear()


class StopVerifyTest(unittest.TestCase):
    """「停止核验」：置位后不再下发新任务，已完成的结果保留，剩余的留作待核验。"""

    def tearDown(self):
        rv._RUNS.clear()
        rv._STOPS.clear()

    def test_stop_keeps_finished_entries_and_leaves_the_rest_pending(self):
        import threading
        import time
        from unittest import mock
        from backend import pdf_refs

        entries = [{"i": i, "n": i + 1, "text": f"[{i + 1}] A{i}. 2020.",
                    "blocks": [], "uri": "", "page": 0} for i in range(20)]
        seen = []

        def slow_verify(num, **kw):
            seen.append(num)
            time.sleep(0.2)               # 模拟「联网查一条」的耗时（20 条 × 0.2s）
            return {"status": "verified", "sources": ["crossref"],
                    "best": {"title": "T", "url": "https://x", "similarity": 0.95}}

        store = _FakeStore()
        with mock.patch.object(pdf_refs, "build_refs",
                               lambda doc: {"entries": [dict(e) for e in entries]}), \
                mock.patch.object(rv, "verify_reference", slow_verify):
            st = rv.start_verify({"id": "doc"}, store=store, doc_id="doc", workers=1)
            self.assertTrue(st["running"])
            self.assertFalse(st["stopping"])
            deadline = time.time() + 3
            while len(seen) < 2 and time.time() < deadline:
                time.sleep(0.01)          # 等前两条开始/跑完，确保停止落在中途

            stopped = rv.stop_verify("doc")
            self.assertTrue(stopped["stopping"])      # 已收到停止请求

            cur = rv.run_status("doc")
            for _ in range(500):
                cur = rv.run_status("doc")
                if not cur["running"]:
                    break
                time.sleep(0.01)
            self.assertFalse(cur["running"])
            self.assertTrue(cur["stopped"])             # 标记成「已停止」
            self.assertFalse(cur["stopping"])
            self.assertGreater(cur["pending_left"], 0)  # 剩下的没被写成「超时」
            self.assertIn("停止", cur["message"])
            # 已查完的条目照常落库（下次点「核验未核验的」接着查）
            payload = store.get_refverify("doc") or {}
            self.assertTrue(payload.get("entries"))
            self.assertLess(len(payload["entries"]), len(entries))

    def test_stop_without_running_is_a_noop(self):
        out = rv.stop_verify("never-ran")
        self.assertFalse(out["running"])


class LoadStateTest(unittest.TestCase):
    def test_pending_is_not_reused_but_passed_and_failed_are(self):
        store = _FakeStore()
        entries = [_entry(0, "[1] A. 2020."), _entry(1, "[2] B. 2021."),
                   _entry(2, "[3] C. 2022.")]
        import time
        store.set_refverify("doc", {
            "version": rv.VERIFY_VERSION,
            "fingerprint": rv._fingerprint(entries, None),
            "at": time.time(),
            "entries": {
                "0": {"i": 0, "status": rv.STATUS_PASSED},
                "1": {"i": 1, "status": rv.STATUS_FAILED},
                "2": {"i": 2, "status": rv.STATUS_PENDING},
            },
        })
        state = rv.load_state(store, "doc", entries)
        self.assertEqual(sorted(state), [0, 1])

    def test_fingerprint_change_keeps_matching_entries(self):
        """整张列表指纹对不上（换解析后端 / 配置变了）时也不整篇作废：
        原文没变的条目照样复用，只重查真正变了的。"""
        store = _FakeStore()
        entries = [_entry(0, "[1] A. 2020.")]
        store.set_refverify("doc", {
            "version": rv.VERIFY_VERSION, "fingerprint": "other", "at": 0,
            "entries": {"0": {"i": 0, "hash": rv._text_hash("[1] A. 2020."),
                              "status": rv.STATUS_PASSED}},
        })
        self.assertEqual(sorted(rv.load_state(store, "doc", entries)), [0])

    def test_changed_entry_text_is_rechecked_alone(self):
        store = _FakeStore()
        store.set_refverify("doc", {
            "version": rv.VERIFY_VERSION, "at": 0,
            "entries": {"0": {"i": 0, "hash": rv._text_hash("[1] 旧标题. 2020."),
                              "status": rv.STATUS_PASSED}},
        })
        self.assertEqual(rv.load_state(store, "doc", [_entry(0, "[1] 新标题. 2020.")]), {})
        self.assertEqual(sorted(rv.load_state(
            store, "doc", [_entry(0, "[1] 旧标题. 2020.")])), [0])

    def test_only_pending_reuses_expired_failed(self):
        """「重新核验」只补查没有结论的：过期的 not_found 也不再重查。"""
        store = _FakeStore()
        entries = [_entry(0, "[1] A. 2020."), _entry(1, "[2] B. 2021.")]
        store.set_refverify("doc", {
            "version": rv.VERIFY_VERSION,
            "fingerprint": rv._fingerprint(entries, None),
            "at": 1.0,                      # 很久以前（超过 7 天）
            "entries": {
                "0": {"i": 0, "status": rv.STATUS_FAILED},
                "1": {"i": 1, "status": rv.STATUS_PENDING},
            },
        })
        # 默认规则：过期的不通过结论不复用
        self.assertEqual(sorted(rv.load_state(store, "doc", entries)), [])
        # only_pending：只把 pending 挑出来重查，failed 照样复用
        self.assertEqual(sorted(rv.load_state(store, "doc", entries,
                                              reuse_failed_all=True)), [0])


class VerifyReferencesTest(unittest.TestCase):
    """跑两轮：第二轮「只核验未核验的」不能把已核验过的条目再查一遍。"""

    def test_second_run_only_checks_remaining(self):
        from unittest import mock
        from backend import pdf_refs
        from backend.agents.skills import note_out as nz

        entries = [{"i": i, "n": i + 1, "text": f"[{i + 1}] A{i}. 2020.",
                    "blocks": [], "uri": "", "page": 0} for i in range(6)]
        calls = []

        def fake_verify(num, **kw):
            calls.append(num)
            if num == 3:
                return {"status": "not_found", "sources": ["crossref"], "best": None}
            return {"status": "verified", "sources": ["crossref"],
                    "best": {"title": "T", "url": "https://x", "similarity": 0.95}}

        store = _FakeStore()
        with mock.patch.object(pdf_refs, "build_refs",
                               lambda doc: {"entries": [dict(e) for e in entries]}), \
                mock.patch.object(rv, "verify_reference", fake_verify):
            first = rv.verify_references({"id": "doc"}, store=store, doc_id="doc")
            self.assertEqual(sorted(calls), [1, 2, 3, 4, 5, 6])
            self.assertEqual(first["counts"][rv.STATUS_PASSED], 5)
            self.assertEqual(first["counts"][rv.STATUS_FAILED], 1)

            # 模拟「超时 / 限流」：把其中一条改成待核验，再点「只核验未核验的」
            payload = store.get_refverify("doc")
            payload["entries"]["4"]["status"] = rv.STATUS_PENDING
            store.set_refverify("doc", payload)

            calls.clear()
            second = rv.verify_references({"id": "doc"}, store=store, doc_id="doc",
                                          only_pending=True)
            self.assertEqual(calls, [5])       # 只补查那一条
            self.assertEqual(second["reused"], 5)
            self.assertEqual(second["checked"], 1)

    def test_all_entries_are_verified_without_a_cap(self):
        """回归：原来只核验前 120 条，多出来的永远没有结论 →
        进度 100% 却一直显示「还有剩余」。现在整张列表都要查。"""
        from unittest import mock
        from backend import pdf_refs
        from backend.agents.skills import note_out as nz

        entries = [{"i": i, "n": i + 1, "text": f"[{i + 1}] A{i}. 2020.",
                    "blocks": [], "uri": "", "page": 0} for i in range(130)]
        calls = []

        def fake_verify(num, **kw):
            calls.append(num)
            return {"status": "verified", "sources": ["crossref"],
                    "best": {"title": "T", "url": "https://x", "similarity": 0.95}}

        with mock.patch.object(pdf_refs, "build_refs",
                               lambda doc: {"entries": [dict(e) for e in entries]}), \
                mock.patch.object(rv, "verify_reference", fake_verify):
            out = rv.verify_references({"id": "doc"}, store=_FakeStore(), doc_id="doc")

        self.assertEqual(len(calls), 130)
        self.assertEqual(out["counts"]["total"], 130)
        self.assertEqual(out["counts"][rv.STATUS_PASSED], 130)
        self.assertEqual(out["done"], 130)
        self.assertEqual(out["pending_left"], 0)

    def test_deadline_leaves_pending_without_reporting_full_progress(self):
        """回归：超时没查成的条目记 pending 占位，但进度不能算成 100%。"""
        import time as _t
        from unittest import mock
        from backend import pdf_refs
        from backend.agents.skills import note_out as nz

        entries = [{"i": i, "n": i + 1, "text": f"[{i + 1}] A{i}. 2020.",
                    "blocks": [], "uri": "", "page": 0} for i in range(3)]
        seen = []

        def slow_verify(num, **kw):
            _t.sleep(0.5)
            return {"status": "verified", "sources": ["crossref"], "best": None}

        with mock.patch.object(pdf_refs, "build_refs",
                               lambda doc: {"entries": [dict(e) for e in entries]}), \
                mock.patch.object(rv, "verify_reference", slow_verify), \
                mock.patch.object(rv, "PER_ENTRY_BUDGET", 0.0):
            out = rv.verify_references({"id": "doc"}, store=_FakeStore(), doc_id="doc",
                                       workers=1, deadline=0.2,
                                       progress=lambda d, t, r, c: seen.append((d, t)))

        self.assertLess(out["done"], out["counts"]["total"])       # 没有顶到 100%
        self.assertEqual(out["done"] + out["pending_left"], out["counts"]["total"])
        self.assertTrue(out["message"])                            # 有超时提示
        self.assertTrue(seen)
        self.assertLess(seen[-1][0], seen[-1][1])


class AttachPendingCountTest(unittest.TestCase):
    def test_entries_without_any_record_count_as_pending(self):
        """回归：有条目从没核验过（没有记录）时，`? 0` 会和
        按钮上的「核验未核验的（N 条）」互相矛盾。"""
        store = _FakeStore()
        entries = [_entry(0, "[1] A. 2020."), _entry(1, "[2] B. 2021."),
                   _entry(2, "[3] C. 2022.")]
        store.set_refverify("doc", {
            "version": rv.VERIFY_VERSION,
            "at_iso": "2026-01-01T00:00:00",
            "entries": {"0": {"i": 0, "hash": rv._text_hash(entries[0]["text"]),
                              "status": rv.STATUS_PASSED}},
        })
        refs = {"ok": True, "entries": [dict(e) for e in entries]}
        out = rv.attach_verify(refs, store, "doc")
        counts = out["verify"]["counts"]
        self.assertEqual(counts["total"], 3)
        self.assertEqual(counts["passed"], 1)
        self.assertEqual(counts["pending"], 2)      # 两条没记录 → 待核验


class TitleGuessTest(unittest.TestCase):
    """标题提取：核验的检索词就是它，取错了真实的文献也会被判「不通过」。

    回归的是真实论文（doc 13573b44…，62 条参考文献）里的排版：
    作者与标题之间**不一定有句点**，旧实现会把「作者+标题」甚至「期刊+卷页」
    当成标题（抽样 20 条里有 9 条因此误判 not_found，修好后 20/20 通过）。
    """

    def assertTitle(self, raw, expect):
        from backend.agents.tools.note_out_parse import _guess_title
        self.assertEqual(_guess_title(raw), expect)

    def test_authors_and_title_joined_without_period(self):
        # 作者缩写里只有 `S.` 一个点，旧实现抹掉后作者和标题粘成一段
        self.assertTitle(
            "Chaudhuri, R. & Fiete, I. R. Computational principles of memory. "
            "Nature Neuroscience 19, 394-403 (2016).",
            "Computational principles of memory")
        self.assertTitle(
            "Seung, H. S. & Hopfield, J. J. How the brain keeps the eyes still. "
            "Proceedings of the National Academy of Sciences 93, 13339-13344 (1996).",
            "How the brain keeps the eyes still")

    def test_journal_and_volume_must_not_be_taken_as_title(self):
        self.assertTitle(
            "Machens, C. K., Romo, R. & Brody, C. D. Flexible control of mutual "
            "inhibition: A neural model of two-interval discrimination. "
            "Science 307, 1121-1127 (2005).",
            "Flexible control of mutual inhibition: A neural model of "
            "two-interval discrimination")
        self.assertTitle(
            "Vyas, S., Golub, M. D., Sussillo, D. & Shenoy, K. V. Computation "
            "through neural population dynamics. Annual review of neuroscience "
            "43, 249-275 (2020).",
            "Computation through neural population dynamics")

    def test_full_names_with_and(self):
        self.assertTitle(
            "Sepp Hochreiter and Jürgen Schmidhuber. Long short-term memory. "
            "Neural computation 9, 1735-1780 (1997).",
            "Long short-term memory")

    def test_title_without_authors_is_kept(self):
        # 没有作者串时不能把标题开头的 `Robustness and …` 当作者剥掉
        self.assertTitle("Attention Is All You Need. In NIPS, 2017.",
                         "Attention Is All You Need")
        self.assertTitle("Robustness and Resilience. 2019.", "Robustness and Resilience")

    def test_long_author_list_with_ampersand(self):
        self.assertTitle(
            "Vaswani, A., Shazeer, N., Parmar, N., Uszkoreit, J., Jones, L., "
            "Gomez, A. N., Kaiser, L. & Polosukhin, I. Attention is all you need. "
            "In NIPS, 2017.",
            "Attention is all you need")


if __name__ == "__main__":
    unittest.main()
