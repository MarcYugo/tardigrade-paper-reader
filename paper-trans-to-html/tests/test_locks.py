"""跨进程锁 / 限速槽（`backend/locks.py`）。

有 Redis 时两个「进程」（两个锁实例共享同一个后端）必须互斥；没 Redis 时
要能安静地退回进程内锁，不能让导出因为连不上 Redis 而变慢或失败。
"""
import math
import threading
import time
import unittest
from unittest import mock

from backend import locks


class FakeRedis:
    """内存版：只实现 `locks.py` 用到的 `set` / `eval`。"""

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
            token = args[1]
            with self.guard:
                if self.data.get(key) == token:
                    del self.data[key]
                    return 1
                return 0
        if script == locks._RESERVE_SCRIPT:
            now, interval = float(args[1]), float(args[2])
            with self.guard:
                next_slot = float(self.data.get(key) or 0)
                wait = max(0.0, next_slot - now)
                self.data[key] = max(now, next_slot) + interval
                return int(math.ceil(wait * 1000))
        raise AssertionError("unknown script")


class LockTestBase(unittest.TestCase):
    def setUp(self):
        self.fake = FakeRedis()
        self._old = locks._TEST_CLIENT
        locks._TEST_CLIENT = self.fake
        locks.reset_client_cache()
        with locks._LOCAL_GUARD:
            locks._LOCAL_LOCKS.clear()

    def tearDown(self):
        locks._TEST_CLIENT = self._old
        locks.reset_client_cache()
        with locks._LOCAL_GUARD:
            locks._LOCAL_LOCKS.clear()


class RedisLockTest(LockTestBase):
    def test_two_instances_are_mutually_exclusive(self):
        events = []

        def worker(tag):
            with locks.named_lock("doc:1", timeout=3, ttl=5):
                events.append(("enter", tag))
                time.sleep(0.15)
                events.append(("exit", tag))

        threads = [threading.Thread(target=worker, args=(tag,))
                   for tag in ("a", "b")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertEqual(len(events), 4)
        self.assertEqual([e[0] for e in events], ["enter", "exit", "enter", "exit"])

    def test_wait_times_out_when_held(self):
        holder = locks.named_lock("k", timeout=1, ttl=5)
        holder.__enter__()
        try:
            with self.assertRaises(locks.LockTimeout):
                with locks.named_lock("k", timeout=0.1, ttl=5):
                    pass
        finally:
            holder.__exit__()

    def test_release_only_removes_own_token(self):
        key = locks.KEY_PREFIX + "k"
        first = locks.named_lock("k", timeout=1, ttl=5)
        first.__enter__()
        with self.fake.guard:                 # 模拟 TTL 到期（锁被删掉）
            del self.fake.data[key]
        second = locks.named_lock("k", timeout=1, ttl=5)
        second.__enter__()
        first.__exit__()                      # 不能删掉第二把锁
        self.assertIn(key, self.fake.data)
        second.__exit__()
        self.assertNotIn(key, self.fake.data)

    def test_reserve_slot_spaces_requests(self):
        first = locks.reserve_slot("s2", 1.0)
        second = locks.reserve_slot("s2", 1.0)
        self.assertIsNotNone(first)
        self.assertLess(first, 0.15)
        self.assertGreaterEqual(second, 0.8)
        self.assertLessEqual(second, 1.2)

    def test_shared_client_prefers_injected_client(self):
        self.assertIs(locks.shared_client(), self.fake)


class FallbackTest(LockTestBase):
    def test_no_redis_falls_back_to_process_local_lock(self):
        locks._TEST_CLIENT = None
        with mock.patch.object(locks, "env_value", side_effect=lambda name: ""):
            self.assertIsNone(locks.shared_client())
            self.assertIsNone(locks.reserve_slot("x", 1.0))

            events = []

            def worker(tag):
                with locks.named_lock("local", timeout=3, ttl=5):
                    events.append(("enter", tag))
                    time.sleep(0.1)
                    events.append(("exit", tag))

            threads = [threading.Thread(target=worker, args=(tag,))
                       for tag in ("a", "b")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)

        self.assertEqual([e[0] for e in events],
                         ["enter", "exit", "enter", "exit"])

    def test_switch_can_disable_distributed_lock(self):
        locks._TEST_CLIENT = None
        env = {"APP_REDIS_URL": "redis://127.0.0.1:1/0",
               "APP_DISTRIBUTED_LOCK": "0"}
        with mock.patch.object(locks, "env_value",
                               side_effect=lambda name: env.get(name, "")):
            self.assertIsNone(locks.shared_client())


if __name__ == "__main__":
    unittest.main()
