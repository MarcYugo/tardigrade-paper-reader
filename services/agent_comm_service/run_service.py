"""启动 agent_comm_service（API + 深检消费者 + 回传分发消费者）。

TLS 由本进程自己终止（不依赖外部反向代理）：

* `TLS_ENABLED` 留空时自动判定：给了 `TLS_CERTFILE` + `TLS_KEYFILE` 就开，否则明文；
* 启用后强制 TLS 1.3-only，并在启动日志里明确报告能否协商后量子混合组；
* `TLS_REQUIRE_PQ=1` 时，环境不支持混合组就拒绝启动（不静默降级）。
"""
from __future__ import annotations

import inspect
import ssl

import uvicorn

from app import tls
from env_load import HOST, PORT


def _make_config(ssl_context: ssl.SSLContext | None) -> uvicorn.Config:
    """构造 uvicorn 配置，并把自定义 SSLContext 真正交给 uvicorn。

    uvicorn >= 0.5x 在 `Config.load()` 里按 `ssl_certfile` / `ssl_context_factory`
    **重新赋值** `config.ssl`，事后写 `config.ssl = ctx` 会被静默丢弃（表现为日志
    仍打印 `Uvicorn running on http://…`，TLS 实际没生效）。所以新版必须走
    `ssl_context_factory`；老版本没有这个参数，才退回直接写 `config.ssl`。
    """
    params = inspect.signature(uvicorn.Config.__init__).parameters
    kwargs: dict[str, object] = {
        "app": "app.main:app",
        "host": HOST,
        "port": PORT,
        "log_level": "info",
    }
    if ssl_context is not None and "ssl_context_factory" in params:
        kwargs["ssl_context_factory"] = lambda _config, _default: ssl_context
    config = uvicorn.Config(**kwargs)  # type: ignore[arg-type]
    if ssl_context is not None and "ssl_context_factory" not in params:
        config.ssl = ssl_context  # type: ignore[assignment]
    return config


def main() -> None:
    ssl_context = tls.prepare() if tls.enabled() else None
    if ssl_context is None:
        print("[warn] TLS_ENABLED=0：本服务在明文 HTTP 上监听，"
              "仅限本机 / 受信内网（生产请配 TLS_CERTFILE + TLS_KEYFILE）", flush=True)
    uvicorn.Server(_make_config(ssl_context)).run()


if __name__ == "__main__":
    main()
