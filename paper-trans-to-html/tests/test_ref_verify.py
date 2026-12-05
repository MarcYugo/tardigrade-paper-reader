"""参考文献核验（`backend/ref_verify.py`）：状态映射 / 信任程度 / 结果合并。

不联网：只测「学术库证据 → 前端记录」的归一化与 `attach_verify()` 的对齐规则。
真实检索能力沿用 `agents/skills/note_out.py` 的那套工具（在导出测试里已覆盖）。
"""
import unittest

from backend import ref_verify as rv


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
    def setUp(self):
        from backend.agents.skills import note_out as nz
        self.nz = nz

    def _normalize(self, raw, status, *, sim=None, url="", doi="", title=""):
        best = None
        if sim is not None or url or doi or title:
            best = {"title": title or "A Paper", "year": 2025,
                    "doi": doi, "url": url, "similarity": sim}
        ev = {"status": status, "message": "说明", "sources": ["crossref"],
              "best": best}
        return rv._normalize(0, raw, ev, nz=self.nz, now_iso="2026-01-01T00:00:00")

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

    def test_fingerprint_change_invalidates(self):
        store = _FakeStore()
        entries = [_entry(0, "[1] A. 2020.")]
        store.set_refverify("doc", {
            "version": rv.VERIFY_VERSION, "fingerprint": "other", "at": 0,
            "entries": {"0": {"i": 0, "status": rv.STATUS_PASSED}},
        })
        self.assertEqual(rv.load_state(store, "doc", entries), {})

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


if __name__ == "__main__":
    unittest.main()
