"""启动脚本的 TLS 接线：`python tests/test_run_service_tls.py` 或 pytest。

背景：uvicorn >= 0.55 在 `Config.load()` 里按 `ssl_certfile` / `ssl_context_factory`
**重算** `config.ssl`，所以“先建 Config 再写 config.ssl = ctx”会被静默丢弃——
进程照常起来、日志照常打 `Uvicorn running on http://…`，但实际监听的是明文 HTTP。
这里锁死“自建 SSLContext 真的交给了 uvicorn”。
"""
from __future__ import annotations

import inspect
import pathlib
import ssl
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import uvicorn  # noqa: E402

from run_service import _make_config  # noqa: E402


def _dummy_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    return ctx


def test_ssl_context_reaches_uvicorn() -> None:
    ctx = _dummy_context()
    config = _make_config(ctx)
    params = inspect.signature(uvicorn.Config.__init__).parameters
    if "ssl_context_factory" in params:
        # 新版：必须走工厂，且工厂返回的就是我们的上下文
        assert config.ssl_context_factory is not None
        assert config.ssl_context_factory(config, lambda: ctx) is ctx
        assert config.is_ssl is True
    else:
        # 老版：直接挂在 config.ssl 上
        assert config.ssl is ctx


def test_plain_http_when_no_context() -> None:
    config = _make_config(None)
    assert config.is_ssl is False
    assert getattr(config, "ssl", None) is None
