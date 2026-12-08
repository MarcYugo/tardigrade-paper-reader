"""通信桥 · 协议层（配置 / 网关盖章 / Redis 与服务探测）。

这一层只回答「连哪里、怎么鉴权、现在通不通」，不涉及「收到消息做什么」：

* 流名与键名（`agent:req:{rid}` / `agent:result:{rid}`）；
* `CommConfig`：全部可用环境变量覆盖；
* 网关盖章校验：与 `agent_comm_service` 的 `app/core/stamp.py` 完全一致；
* `service_status()`：HTTP `/healthz` + Redis 连通性 / 积压体检。

从 `agent_comm.py` 拆出来的原因：那个文件同时装着协议、Redis 消费、六种动作、
导出组装与 LLM 编排，改一处要读完 1700 行。这里的代码对 `CommWorker` 没有依赖，
可以单独读、单独测；`agent_comm` 仍然 re-export 这些名字，外部 import 不受影响。
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import time
from dataclasses import dataclass
from typing import Any

import httpx

from ...envfile import env_value

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #
ACTIONS = ("export_notes", "list_notes", "answer", "status")
ACTION_BY_INTENT = {
    "paper.note.export": "export_notes",
    "paper.note.list": "list_notes",
    "paper.section.query": "answer",
    "paper.insight.validate": "answer",
}
REPLY_KINDS = ("ack", "progress", "final", "error", "cancelled")

# 通信服务的默认端口：`run_service.py` 本地跑是 8090，docker compose 映射到宿主 9500。
# 通信服务默认会自己终止 TLS（`certs/` 有证书就启用），所以 https 也要探一遍。
DEFAULT_SERVICE_URLS = (
    "http://127.0.0.1:8090",
    "http://127.0.0.1:9500",
    "https://127.0.0.1:8090",
    "https://127.0.0.1:9500",
)

# 通信服务 dispatcher 的硬上限是 64KB（MAX_INLINE_KB），这里留一点余量
DEFAULT_INLINE_KB = 60


# --------------------------------------------------------------------------- #
# 完整结果：与通信服务 `app/core/streams.py` 用同一套键名（同一个 Redis）
# --------------------------------------------------------------------------- #
def request_key(rid: str) -> str:
    return f"agent:req:{rid}"


def result_key(rid: str) -> str:
    return f"agent:result:{rid}"


class CommUnavailable(RuntimeError):
    """通信链路不可用（没装 redis / 连不上 / 服务没起）。"""


class CommActionError(ValueError):
    """消息内容不满足动作要求（论文不存在、缺参数等），以 `error` 回包。"""


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
def _int_env(name: str, default: int) -> int:
    raw = env_value(name)
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def _bool_env(name: str, default: bool = False) -> bool:
    raw = (env_value(name) or "").lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def _float_env(name: str, default: float) -> float:
    raw = env_value(name)
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def _str_env(name: str, default: str) -> str:
    return (env_value(name) or "").strip() or default


def _tls_verify_env(name: str) -> bool | str:
    """`AGENT_COMM_TLS_VERIFY`：`0/false` → 不校验；`1/true` → 校验证书链；
    其它值当作**CA / 证书文件路径**（自签名证书就填 server.crt 的路径）。
    不设 = 默认校验（https 地址才会用到）。
    """
    raw = (env_value(name) or "").strip()
    if not raw:
        return True
    low = raw.lower()
    if low in ("0", "false", "no", "off"):
        return False
    if low in ("1", "true", "yes", "on"):
        return True
    return raw


def mask_url(url: str) -> str:
    """`redis://user:pw@host` → `redis://***@host`（日志/状态里不泄露口令）。"""
    return re.sub(r"://[^@/\s]+@", "://***@", str(url or ""))


# --------------------------------------------------------------------------- #
# 网关盖章校验（与通信服务 `app/core/stamp.py` 的 slot / HMAC 完全一致）
# --------------------------------------------------------------------------- #
STAMP_META_ID = "auth_stamp"


def _meta_collection() -> str:
    return os.environ.get("AGENT_COMM_META_COLLECTION") or "agent_gateway_meta"


def _stamp_slot(request_id: Any, from_agent: Any, owner: Any, key_id: Any,
                intent: Any, stamped_at: Any) -> str:
    return "\n".join([str(request_id or ""), str(from_agent or ""), str(owner or ""),
                      str(key_id or ""), str(intent or ""), str(int(stamped_at or 0))])


def stamp_mac(secret: str, *, request_id: Any, from_agent: Any, owner: Any,
              key_id: Any, intent: Any, stamped_at: Any) -> str:
    slot = _stamp_slot(request_id, from_agent, owner, key_id, intent, stamped_at)
    return hmac.new(secret.encode(), slot.encode(), hashlib.sha256).hexdigest()


def reply_sig(secret: str, *, request_id: Any, kind: Any, owner: Any, data: str) -> str:
    """回包签名：与通信服务 `stamp.sign_reply()` 完全一致。

    slot = "reply" | request_id | kind | owner | sha256(data) —— 绑定到具体请求与正文，
    这样光能写 Redis 的人没法伪造/篡改 `final`。
    """
    body_hash = hashlib.sha256((data or "").encode()).hexdigest()
    slot = "\n".join(["reply", str(request_id or ""), str(kind or ""),
                      str(owner or ""), body_hash])
    return hmac.new(secret.encode(), slot.encode(), hashlib.sha256).hexdigest()


def verify_gateway_stamp(env: dict, secret: str,
                         window: int = 3600) -> tuple[str | None, str]:
    """校验通信服务的盖章，返回 `(owner, 失败原因)`；成功时原因为空字符串。

    这是 reader 侧**唯一**的账号来源：不再从 payload / 配置里"猜"归属。
    """
    env = env if isinstance(env, dict) else {}
    payload = env.get("payload") if isinstance(env.get("payload"), dict) else {}
    auth = env.get("auth")
    if not isinstance(auth, dict):
        return None, "unstamped"
    owner = str(env.get("owner") or "").strip()
    stamped_owner = str(auth.get("owner") or "").strip()
    if not owner or not stamped_owner or owner != stamped_owner:
        return None, "stamp_owner_mismatch"
    if str(auth.get("from_agent") or "") != str(env.get("from_agent") or ""):
        return None, "stamp_agent_mismatch"
    if not secret:
        return None, "no_stamp_secret"
    try:
        stamped_at = int(auth.get("stamped_at") or 0)
    except (TypeError, ValueError):
        return None, "stale_stamp"
    if not stamped_at or abs(int(time.time()) - stamped_at) > max(60, int(window)):
        return None, "stale_stamp"
    expected = stamp_mac(
        secret,
        request_id=env.get("request_id"),
        from_agent=auth.get("from_agent"),
        owner=stamped_owner,
        key_id=auth.get("key_id"),
        intent=env.get("intent"),
        stamped_at=stamped_at,
    )
    if not hmac.compare_digest(expected, str(auth.get("mac") or "")):
        return None, "bad_stamp_mac"
    # 网关会把 payload 归一化：明文 key 已抹掉、user 固定为归档账号
    if "transfer_key" in payload:
        return None, "payload_key_not_stripped"
    claimed = str(payload.get("user") or "").strip()
    if claimed and claimed != stamped_owner:
        return None, "payload_owner_mismatch"
    return stamped_owner, ""


@dataclass
class CommConfig:
    """通信桥的连接与行为参数（全部可用环境变量覆盖）。"""

    service_url: str = ""                 # AGENT_COMM_URL；空 = 依次探测 8090 / 9500（http + https）
    tls_verify: bool | str = True         # AGENT_COMM_TLS_VERIFY：0 / CA 证书路径；仅在 https 用
    redis_url: str = "redis://127.0.0.1:6379/0"
    stream_in: str = "outside-in-stream"
    stream_out: str = "inside-out-stream"
    group: str = "outside-in-workers"
    consumer: str = "paper-reader-agent"
    user: str = ""                        # 旧模型的兑底账号（仅 AGENT_COMM_ALLOW_UNSTAMPED=1 时生效）
    block_ms: int = 5000                  # XREADGROUP 阻塞时长
    batch: int = 8                        # 一次取几条（= 一批并发处理的条数）
    workers: int = 8                      # 同时处理几条（导出/回答都是网络等待，可并行）
    stale_after_s: int = 60               # 消息比调用方等待时间超过这么多秒 → 直接跳过
    probe_s: float = 15.0                 # 多久探一次通信服务（存在才轮询）
    inline_kb: int = DEFAULT_INLINE_KB    # 单条回包上限（dispatcher 是 64KB）
    result_blob: bool = True              # 超限时完整结果落 Redis，只回摘要 + 引用
    result_ttl: int = 3600                # 完整结果 TTL（与通信服务 RESULT_TTL 对齐）
    result_max_mb: int = 16               # 单条完整结果上限
    stream_maxlen: int = 10_000
    max_papers: int = 50                  # list_notes 最多扫多少篇
    max_notes: int = 200                  # list_notes 最多回多少条笔记
    # ---- 网关盖章（新信任模型）----
    # 密钥优先 AGENT_COMM_STAMP_SECRET，否则从同一个 MongoDB 的 agent_gateway_meta 读，
    # 与通信服务自动保持一致；两边不一致时 reader 会拒收（stamp 失败）。
    stamp_secret: str = ""                # AGENT_COMM_STAMP_SECRET
    stamp_window: int = 3600              # AGENT_COMM_STAMP_WINDOW：盖章有效期（秒）
    allow_unstamped: bool = False         # AGENT_COMM_ALLOW_UNSTAMPED：仅本地调试，回到旧行为

    @classmethod
    def from_env(cls) -> "CommConfig":
        """读环境变量 / `.env`（缺省值同上面的字段注释）。"""
        return cls(
            service_url=_str_env("AGENT_COMM_URL", ""),
            tls_verify=_tls_verify_env("AGENT_COMM_TLS_VERIFY"),
            redis_url=_str_env("AGENT_COMM_REDIS_URL", "redis://127.0.0.1:6379/0"),
            stream_in=_str_env("AGENT_COMM_STREAM_IN", "outside-in-stream"),
            stream_out=_str_env("AGENT_COMM_STREAM_OUT", "inside-out-stream"),
            group=_str_env("AGENT_COMM_GROUP", "outside-in-workers"),
            consumer=_str_env("AGENT_COMM_CONSUMER", "paper-reader-agent"),
            user=_str_env("AGENT_COMM_USER", ""),
            block_ms=_int_env("AGENT_COMM_BLOCK_MS", 5000),
            batch=_int_env("AGENT_COMM_BATCH", 8),
            workers=_int_env("AGENT_COMM_WORKERS", 8),
            stale_after_s=_int_env("AGENT_COMM_STALE_AFTER_S", 60),
            probe_s=_float_env("AGENT_COMM_PROBE_S", 15.0),
            inline_kb=_int_env("AGENT_COMM_INLINE_KB", DEFAULT_INLINE_KB),
            result_blob=_bool_env("AGENT_COMM_RESULT_BLOB", True),
            result_ttl=_int_env("AGENT_COMM_RESULT_TTL", 3600),
            result_max_mb=_int_env("AGENT_COMM_RESULT_MAX_MB", 16),
            stream_maxlen=_int_env("AGENT_COMM_STREAM_MAXLEN", 10_000),
            max_papers=_int_env("AGENT_COMM_MAX_PAPERS", 50),
            max_notes=_int_env("AGENT_COMM_MAX_NOTES", 200),
            stamp_secret=_str_env("AGENT_COMM_STAMP_SECRET", ""),
            stamp_window=_int_env("AGENT_COMM_STAMP_WINDOW", 3600),
            allow_unstamped=_bool_env("AGENT_COMM_ALLOW_UNSTAMPED", False),
        )

    @property
    def inline_bytes(self) -> int:
        return max(8, int(self.inline_kb)) * 1024

    def service_candidates(self) -> list[str]:
        if self.service_url:
            return [self.service_url]
        return list(DEFAULT_SERVICE_URLS)


# --------------------------------------------------------------------------- #
# Redis / 服务探测
# --------------------------------------------------------------------------- #
def connect(cfg: CommConfig):
    """建 Redis 客户端（同步）。没装 `redis` 时抛出可读的 `CommUnavailable`。"""
    try:
        import redis  # 延迟导入：没装依赖时其他功能仍可用
    except ImportError as exc:                       # pragma: no cover - 环境相关
        raise CommUnavailable("缺少 redis 依赖，请先 pip install redis") from exc
    try:
        return redis.Redis.from_url(
            cfg.redis_url,
            decode_responses=True,
            socket_connect_timeout=3,
            socket_timeout=max(10, cfg.block_ms / 1000 * 2 + 5),
            health_check_interval=30,
        )
    except Exception as exc:
        raise CommUnavailable(f"Redis 连接参数无效：{exc}") from exc


#: 最近一次探测成功的通信服务地址（进程内缓存，见 `_probe_service`）
_LAST_GOOD_SERVICE_URL: str | None = None


def _probe_service(cfg: CommConfig) -> dict:
    """通信服务 `/healthz`：按候选地址依次试，第一个应答的算数。

    上次成功的地址会优先重试：通信服务开了 TLS 时，就不会每轮都先撞一次明文端口
    （那会在服务端留下一行 “Invalid HTTP request received” 噪声）。
    """
    global _LAST_GOOD_SERVICE_URL

    entry: dict[str, Any] = {}
    urls = ([_LAST_GOOD_SERVICE_URL] if _LAST_GOOD_SERVICE_URL else [])
    urls += [u for u in cfg.service_candidates() if u != _LAST_GOOD_SERVICE_URL]
    for url in urls:
        try:
            resp = httpx.get(url.rstrip("/") + "/healthz", timeout=2.0,
                             verify=cfg.tls_verify)
        except Exception as exc:
            entry = {"url": url, "ok": False, "error": str(exc)}
            if "CERTIFICATE_VERIFY_FAILED" in str(exc) or "certificate verify failed" in str(exc):
                entry["hint"] = ("自签名证书：设 AGENT_COMM_TLS_VERIFY=<CA/证书路径>；"
                                 "仅在受信内网调试才用 0")
            continue
        entry = {"url": url, "ok": resp.status_code == 200,
                 "status_code": resp.status_code}
        try:
            entry["health"] = resp.json()
        except Exception:
            entry["body"] = (resp.text or "")[:300]
        if entry["ok"]:
            _LAST_GOOD_SERVICE_URL = url
        break
    return entry


def _probe_redis(cfg: CommConfig) -> dict:
    """Redis：PING + 两条流长度 + 消费组积压。"""
    conn = None
    try:
        conn = connect(cfg)
        conn.ping()
        info: dict[str, Any] = {"ok": True, "url": mask_url(cfg.redis_url)}
        for name in (cfg.stream_in, cfg.stream_out):
            try:
                info[name] = conn.xlen(name)
            except Exception:
                info[name] = 0
        try:
            group = next((g for g in conn.xinfo_groups(cfg.stream_in)
                          if str(g.get("name")) == cfg.group), None)
        except Exception:
            group = None
        if group:
            info["group"] = {"name": cfg.group, "pending": group.get("pending"),
                             "lag": group.get("lag"),
                             "consumers": group.get("consumers")}
        return info
    except Exception as exc:
        return {"ok": False, "url": mask_url(cfg.redis_url), "error": str(exc)}
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def service_status(cfg: CommConfig | None = None) -> dict:
    """体检：通信服务 HTTP `/healthz` + Redis 连通性 / 流长度 / 消费组积压。

    任何一侧不可用都只写进结果（`ok` 表示「至少一侧可用」），不抛异常 ——
    这个函数要能在前端 / 工具里随便调。
    """
    cfg = cfg or CommConfig.from_env()
    service, redis = _probe_service(cfg), _probe_redis(cfg)
    return {
        "ok": bool(service.get("ok") or redis.get("ok")),
        "config": {"redis_url": mask_url(cfg.redis_url),
                   "stream_in": cfg.stream_in,
                   "stream_out": cfg.stream_out,
                   "group": cfg.group,
                   "consumer": cfg.consumer,
                   "user": cfg.user or "(不参与准入)",
                   "owner_source": "legacy" if cfg.allow_unstamped else "gateway_stamp",
                   "stamp_window_s": cfg.stamp_window},
        "service": service,
        "redis": redis,
    }


__all__ = [
    "ACTIONS", "ACTION_BY_INTENT", "REPLY_KINDS", "DEFAULT_SERVICE_URLS",
    "DEFAULT_INLINE_KB", "request_key", "result_key", "CommUnavailable",
    "CommActionError", "CommConfig", "connect", "mask_url", "stamp_mac",
    "reply_sig", "verify_gateway_stamp", "service_status", "STAMP_META_ID",
]
