"""跨进程锁与限速槽：优先 Redis，未配置或连不上时回落到进程内。

为什么需要：

* `note_out` 的「同一篇论文只联网核验一次」原来是 `threading.Lock` ——
  uvicorn 起多个 worker（或部署多副本）时，每个进程各有一把锁，同一篇**共享论文**
  会被并发核验 N 次，`set_refcheck` 还会互相覆盖；
* 学术库 / 网页搜索的限速也是进程内变量，多 worker 会把请求放大 N 倍，
  更容易触发 429。

设计原则：

* **可选**：没配 Redis（或没装 `redis`、连不上）就完全退回原来的进程内行为，
  `note_out` 在单机/离线环境仍可用；连接失败会缓存 60s，避免每次导出都等超时。
* **不依赖具体部署**：Redis 地址依次读 `APP_REDIS_URL` → `REDIS_URL` →
  `AGENT_COMM_REDIS_URL`（项目里已有的那个 Redis），显式设 `APP_DISTRIBUTED_LOCK=0`
  可强制只用进程内锁。
* **可测**：`_TEST_CLIENT` 允许测试注入一个内存版 Redis 客户端，不需要真 Redis。

对外接口：

| 名字 | 作用 |
| --- | --- |
| `named_lock(name, timeout, ttl)` | `with` 用的锁（Redis `SET NX PX` + token 释放） |
| `reserve_slot(name, interval)` | 共享限速：登记下一个时间槽，返回需等待秒数（无后端返回 `None`） |
| `shared_client()` | 当前可用的 Redis 客户端（没有就 `None`） |
| `LockTimeout` | 等锁超时 |
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from typing import Any

from .envfile import env_value

log = logging.getLogger(__name__)

KEY_PREFIX = "app:lock:"
GATE_PREFIX = "app:gate:"

# 连接失败后的退避时间：期间直接走进程内锁，不再每次请求都等连接超时
FAIL_BACKOFF = 60.0
# 等锁的轮询间隔
POLL_INTERVAL = 0.05

_RELEASE_SCRIPT = """
if redis.call("get", KEYS[1]) == ARGV[1] then
  return redis.call("del", KEYS[1])
end
return 0
"""

# 返回「需要等多少毫秒」，并把下一个时间槽写回去（所有进程共用一份）。
# 时间由调用方传入（同一主机/容器组内时钟一致；跨机器部署请保证 NTP）。
_RESERVE_SCRIPT = """
local next_slot = tonumber(redis.call("get", KEYS[1]) or "0")
local now = tonumber(ARGV[1])
local interval = tonumber(ARGV[2])
local wait = next_slot - now
if wait < 0 then wait = 0 end
local new_next = math.max(now, next_slot) + interval
redis.call("set", KEYS[1], tostring(new_next), "px", math.ceil((wait + interval) * 1000) + 1000)
return math.ceil(wait * 1000)
"""


class LockTimeout(TimeoutError):
    """等锁超时（另一个进程持有太久）。"""


# --------------------------------------------------------------------- #
#  客户端探测（带失败退避 + 测试注入）
# --------------------------------------------------------------------- #
_TEST_CLIENT: Any = None          # 测试注入；None = 按环境变量自动探测
_CLIENT: Any = None
_CLIENT_URL = ""
_FAILED_UNTIL = 0.0
_LOCAL_LOCKS: dict[str, threading.Lock] = {}
_LOCAL_GUARD = threading.Lock()


def _lock_url() -> str:
    for name in ("APP_REDIS_URL", "REDIS_URL", "AGENT_COMM_REDIS_URL"):
        value = (env_value(name) or "").strip()
        if value:
            return value
    return ""


def _disabled() -> bool:
    return (env_value("APP_DISTRIBUTED_LOCK") or "").strip().lower() in (
        "0", "false", "no", "off")


def shared_client():
    """当前可用的 Redis 客户端；没配置 / 没装包 / 连不上都返回 `None`。"""
    global _CLIENT, _CLIENT_URL, _FAILED_UNTIL

    if _TEST_CLIENT is not None:
        return _TEST_CLIENT
    if _disabled():
        return None
    url = _lock_url()
    if not url:
        return None
    now = time.monotonic()
    if _CLIENT is not None and _CLIENT_URL == url:
        return _CLIENT
    if _FAILED_UNTIL > now:
        return None
    try:
        import redis
    except ImportError:                       # pragma: no cover - 环境相关
        _FAILED_UNTIL = now + FAIL_BACKOFF
        log.info("未安装 redis：分布式锁回落到进程内锁")
        return None
    try:
        client = redis.Redis.from_url(url, decode_responses=True,
                                      socket_connect_timeout=1,
                                      socket_timeout=2)
        client.ping()
    except Exception as exc:                  # 连不上就退避，别拖慢每次导出
        _FAILED_UNTIL = now + FAIL_BACKOFF
        log.warning("Redis 不可用（%s）：分布式锁回落到进程内锁", exc)
        return None
    _CLIENT, _CLIENT_URL = client, url
    return client


def reset_client_cache() -> None:
    """忘掉探测结果（配置变更 / 测试用）。"""
    global _CLIENT, _CLIENT_URL, _FAILED_UNTIL
    _CLIENT, _CLIENT_URL, _FAILED_UNTIL = None, "", 0.0


def _local_lock(name: str) -> threading.Lock:
    with _LOCAL_GUARD:
        lock = _LOCAL_LOCKS.get(name)
        if lock is None:
            lock = _LOCAL_LOCKS[name] = threading.Lock()
        return lock


# --------------------------------------------------------------------- #
#  锁
# --------------------------------------------------------------------- #
class CrossProcessLock:
    """`with named_lock("doc:1"): …`

    有 Redis 时用 `SET key token NX PX ttl` 做跨进程互斥，释放时比对 token
    （避免锁过期后误删别人的锁）；没有 Redis 时退化为**同进程内**同名锁。
    """

    def __init__(self, name: str, *, timeout: float = 30.0, ttl: float = 120.0,
                 client=None):
        self.name = str(name)
        self.timeout = max(0.0, float(timeout))
        self.ttl_ms = max(1000, int(float(ttl) * 1000))
        self.client = client
        self._token = ""
        self._local: threading.Lock | None = None

    def __enter__(self) -> "CrossProcessLock":
        client = self.client if self.client is not None else shared_client()
        if client is None:
            self._local = _local_lock(self.name)
            if not self._local.acquire(timeout=self.timeout):
                raise LockTimeout(f"等待锁 {self.name} 超时（进程内）")
            return self

        self.client = client
        key = KEY_PREFIX + self.name
        token = uuid.uuid4().hex
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                locked = client.set(key, token, nx=True, px=self.ttl_ms)
            except Exception as exc:
                log.warning("加锁 %s 失败（%s）：本次回落到进程内锁", self.name, exc)
                self._local = _local_lock(self.name)
                if not self._local.acquire(timeout=max(0.0, deadline - time.monotonic())):
                    raise LockTimeout(f"等待锁 {self.name} 超时") from exc
                return self
            if locked:
                self._token = token
                return self
            if time.monotonic() >= deadline:
                raise LockTimeout(f"等待锁 {self.name} 超时（Redis）")
            time.sleep(POLL_INTERVAL)

    def __exit__(self, *_exc) -> bool:
        if self._local is not None:
            self._local.release()
            self._local = None
            return False
        if self._token and self.client is not None:
            try:
                self.client.eval(_RELEASE_SCRIPT, 1,
                                 KEY_PREFIX + self.name, self._token)
            except Exception as exc:          # 释放失败：等 TTL 自动过期
                log.warning("释放锁 %s 失败：%s", self.name, exc)
            self._token = ""
        return False


def named_lock(name: str, *, timeout: float = 30.0, ttl: float = 120.0,
               client=None) -> CrossProcessLock:
    return CrossProcessLock(name, timeout=timeout, ttl=ttl, client=client)


# --------------------------------------------------------------------- #
#  限速槽
# --------------------------------------------------------------------- #
def reserve_slot(name: str, interval: float) -> float | None:
    """登记下一个可用时间槽，返回需要等待的秒数。

    返回 `None` 表示没有可用的共享后端（调用方应回落到进程内限速）。
    """
    client = shared_client()
    if client is None:
        return None
    try:
        wait_ms = client.eval(_RESERVE_SCRIPT, 1, GATE_PREFIX + str(name),
                              time.time(), float(interval))
        return max(0.0, float(wait_ms) / 1000.0)
    except Exception as exc:
        log.warning("限速槽 %s 不可用（%s）：回落到进程内限速", name, exc)
        return None


__all__ = ["CrossProcessLock", "LockTimeout", "named_lock", "reserve_slot",
           "shared_client", "reset_client_cache"]
