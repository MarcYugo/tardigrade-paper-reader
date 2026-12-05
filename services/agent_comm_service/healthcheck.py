"""容器 / 编排健康检查：按是否启用 TLS 自动选 `https` 或 `http`。

自签名证书不校验（只判断进程与路由是否活着，不判断身份）——身份验证在客户端
（SDK 的 `ca_file` / `verify`）完成，避免把“跳过校验”写进服务端。

    python healthcheck.py        # 退出码 0 = 健康
"""
from __future__ import annotations

import os
import ssl
import sys
import urllib.request


def _tls_on() -> bool:
    raw = (os.getenv("TLS_ENABLED") or "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    # 自动模式：以证书文件是否真实存在为准（env 里写了路径不代表文件就在）
    cert = os.getenv("TLS_CERTFILE") or ""
    key = os.getenv("TLS_KEYFILE") or ""
    return bool(cert and key and os.path.isfile(cert) and os.path.isfile(key))


def main() -> int:
    port = os.getenv("PORT") or "8090"
    tls_on = _tls_on()
    url = f"{'https' if tls_on else 'http'}://127.0.0.1:{port}/healthz"
    ctx = ssl._create_unverified_context() if tls_on else None  # noqa: SLF001
    try:
        with urllib.request.urlopen(url, timeout=4, context=ctx) as resp:  # noqa: S310
            return 0 if resp.status == 200 else 1
    except Exception as exc:  # noqa: BLE001
        print(f"[healthcheck] {url} 不可用：{exc}", flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
