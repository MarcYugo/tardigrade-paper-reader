"""索引创建容错：同一 key 模式、不同索引名（MongoDB code 85）不该让服务起不来。

背景：`transfer_keys` 由应用与网关（`agent_comm_service`）共用。网关显式用
`name="keys_key_hash"` 建索引，应用早期版本用自动命名 `keys.key_hash_1`；两种
命名同时存在时，再按另一个名字建会抛 `IndexOptionsConflict`（code 85）。
"""
import unittest

from pymongo.errors import OperationFailure

from backend.mongo_store import _ensure_index


class _FakeCollection:
    """只实现 `_ensure_index` 用到的两个方法。"""

    def __init__(self, existing: dict | None = None, fail_with: OperationFailure | None = None):
        self._existing = existing or {}
        self._fail_with = fail_with
        self.calls: list[tuple] = []

    def create_index(self, keys, **kwargs):
        self.calls.append((keys, kwargs))
        if self._fail_with is not None:
            raise self._fail_with
        self._existing[kwargs.get("name") or "auto"] = {"key": list(keys)}
        return kwargs.get("name") or "auto"

    def index_information(self):
        return dict(self._existing)


def _conflict() -> OperationFailure:
    return OperationFailure("Index already exists with a different name: keys_key_hash",
                            code=85, details={})


class EnsureIndexTest(unittest.TestCase):
    def test_accepts_existing_equivalent_index_with_other_name(self):
        # 库里已有网关建好的 keys_key_hash，应用按自动命名去建 → code 85，应放行
        coll = _FakeCollection(
            existing={"keys_key_hash": {"key": [("keys.key_hash", 1)]}},
            fail_with=_conflict())
        _ensure_index(coll, [("keys.key_hash", 1)])
        self.assertEqual(len(coll.calls), 1)

    def test_raises_when_no_equivalent_index(self):
        coll = _FakeCollection(
            existing={"other": {"key": [("keys.key", 1)]}},
            fail_with=_conflict())
        with self.assertRaises(OperationFailure):
            _ensure_index(coll, [("keys.key_hash", 1)])

    def test_other_errors_are_not_swallowed(self):
        coll = _FakeCollection(fail_with=OperationFailure("boom", code=13, details={}))
        with self.assertRaises(OperationFailure):
            _ensure_index(coll, [("keys.key_hash", 1)])

    def test_success_path_creates_index(self):
        coll = _FakeCollection()
        _ensure_index(coll, [("keys.key_hash", 1)], name="keys_key_hash")
        self.assertEqual(coll.calls[0][1], {"name": "keys_key_hash"})


if __name__ == "__main__":
    unittest.main()
