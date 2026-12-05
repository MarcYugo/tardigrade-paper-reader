"""传输层：TLS 1.3 + 后量子混合密钥交换（X25519MLKEM768）。

## 为什么不能只写一行 `set_ecdh_curve`

CPython 的 `SSLContext.set_ecdh_curve()` 最终等价于 `SSL_CTX_set1_groups(ctx, &nid, 1)`
—— 它按 **NID** 设置**一个**组。混合组 `X25519MLKEM768` 在 OpenSSL 里没有 NID，
所以在任何版本上调用都会抛 `ValueError: unknown elliptic curve name`（本机实测
OpenSSL 3.0.18 如此；OpenSSL 3.5 也没有该组的 NID，走的是 group name 而非 NID）。
另外 `set_ecdh_curve("X25519")` 这种“设一个经典组”的调用反而会**限制**组列表，
把混合组挤掉，所以这里刻意不碰组配置。

真正决定协商组的是 OpenSSL 自己的默认组列表：

* **OpenSSL >= 3.5**：默认组列表已把 `X25519MLKEM768` 放在最前，TLS 1.3 握手时
  客户端只要也支持，就会协商到混合组（经典 + ML-KEM 双保险，抗“先存后解”）；
* **OpenSSL 3.0 / 3.1 / 3.2 / 3.3 / 3.4**：完全没有 ML-KEM，只能协商 X25519 等经典组。

因此本模块的职责是：

1. 强制 **TLS 1.3-only**、ALPN=`http/1.1`、禁用压缩与重协商；
2. 启动时判定运行环境能不能协商混合组，把结论打成**明确的一行日志**（不猜、不含糊）；
3. `TLS_REQUIRE_PQ=1` 时，环境不支持就**拒绝启动**，绝不静默降级成纯经典密钥交换；
4. 回环自检，确认 TLS 1.3 真的生效（证书/私钥不匹配这类问题会在启动期暴露）。

要**只用**混合组（不允许回落到纯 X25519），用 OpenSSL 配置层限死组列表：把
`TLS_GROUPS` 那条 `system_default` 写进 `deploy/openssl-pq.cnf`，并以
`OPENSSL_CONF=/app/deploy/openssl-pq.cnf` 启动进程；验证方法见 README 的
`openssl s_client -groups X25519MLKEM768`。
"""
from __future__ import annotations

import os
import socket
import ssl
import threading

from env_load import (
    TLS_CERTFILE,
    TLS_ENABLED_RAW,
    TLS_KEY_PASSWORD,
    TLS_KEYFILE,
    TLS_MIN_VERSION,
    TLS_PQ_ASSUME_SUPPORTED,
    TLS_REQUIRE_PQ,
)

#: 目标混合组（IANA 名称，OpenSSL 3.5+ / BoringSSL / Go 1.24+ 均使用该拼写）
HYBRID_GROUP = "X25519MLKEM768"

_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")


def _as_bool(raw: str | None) -> bool | None:
    value = (raw or "").strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    return None


def enabled() -> bool:
    """是否启用 TLS：显式配置优先；未配置时“有证书+私钥”即视为要启用。"""
    explicit = _as_bool(TLS_ENABLED_RAW)
    if explicit is not None:
        return explicit
    return bool(TLS_CERTFILE and TLS_KEYFILE)


def openssl_info() -> tuple[int, int, int]:
    return tuple(ssl.OPENSSL_VERSION_INFO[:3])  # type: ignore[return-value]


def pq_supported() -> bool:
    """运行环境能否协商 X25519MLKEM768（OpenSSL >= 3.5，或显式声明外部已提供）。"""
    if TLS_PQ_ASSUME_SUPPORTED:
        return True
    major, minor, _patch = openssl_info()
    return (major, minor) >= (3, 5)


def _min_version() -> ssl.TLSVersion:
    raw = (TLS_MIN_VERSION or "TLSv1_3").strip().upper().replace(".", "_")
    if raw in ("TLSV1_2", "TLSV12", "1_2", "1.2"):
        return ssl.TLSVersion.TLSv1_2
    return ssl.TLSVersion.TLSv1_3


def build_context() -> ssl.SSLContext:
    """构造服务端 SSLContext：TLS 1.3-only + ALPN + 证书链。"""
    for path, label in ((TLS_CERTFILE, "TLS_CERTFILE"), (TLS_KEYFILE, "TLS_KEYFILE")):
        if not path:
            raise RuntimeError(f"TLS 已启用但未配置 {label}（见 .env.example）")
        if not os.path.isfile(path):
            raise RuntimeError(
                f"{label} 指向的文件不存在：{path}。"
                "通常是证书目录没挂载 / 还没生成：本地可执行 `bash deploy/gen_dev_cert.sh` "
                "生成自签名证书（docker-compose 会把 ./certs 挂到 /run/certs）；"
                "只想明文调试则显式设 TLS_ENABLED=0")

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    minimum = _min_version()
    ctx.minimum_version = minimum
    if minimum is ssl.TLSVersion.TLSv1_3:
        # 封顶到 1.3：避免客户端/中间设备把它降级到 1.2
        ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    ctx.options |= ssl.OP_NO_COMPRESSION
    if hasattr(ssl, "OP_NO_RENEGOTIATION"):
        ctx.options |= ssl.OP_NO_RENEGOTIATION

    ctx.load_cert_chain(TLS_CERTFILE, TLS_KEYFILE, password=TLS_KEY_PASSWORD or None)
    ctx.set_alpn_protocols(["http/1.1"])
    # 组列表**故意不设置**：见模块文档。`set_ecdh_curve` 只认 NID 且会限制组列表，
    # 在 OpenSSL 3.5 上反而可能把 X25519MLKEM768 挤掉。
    return ctx


def selftest(ctx: ssl.SSLContext | None = None) -> dict[str, str]:
    """本地回环握手：确认 TLS 1.3 真能协商成功（不校验证书，仅测协议栈）。"""
    server_ctx = ctx or build_context()
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client_ctx.check_hostname = False
    client_ctx.verify_mode = ssl.CERT_NONE
    client_ctx.minimum_version = ssl.TLSVersion.TLSv1_3

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listener.settimeout(5.0)
    host, port = listener.getsockname()[:2]
    failures: list[BaseException] = []

    def serve() -> None:
        try:
            conn, _ = listener.accept()
            conn.settimeout(5.0)
            with server_ctx.wrap_socket(conn, server_side=True):
                pass          # 握手在 wrap_socket 里已完成，这里只负责干净关闭
        except BaseException as exc:  # noqa: BLE001 - 交给主线程报告
            failures.append(exc)

    worker = threading.Thread(target=serve, name="tls-selftest", daemon=True)
    worker.start()
    try:
        raw = socket.create_connection((host, port), timeout=5.0)
        raw.settimeout(5.0)
        with client_ctx.wrap_socket(raw, server_hostname="localhost") as tls:
            result = {
                "version": tls.version() or "",
                "cipher": (tls.cipher() or ("",))[0] or "",
                "alpn": tls.selected_alpn_protocol() or "",
            }
    finally:
        worker.join(timeout=5.0)
        listener.close()
    if failures:
        raise RuntimeError(f"TLS 自检失败：{failures[0]}") from failures[0]
    if result["version"] != "TLSv1.3":
        raise RuntimeError(f"TLS 自检未拿到 TLSv1.3（实际 {result['version']}）")
    return result


def prepare() -> ssl.SSLContext:
    """启动入口：构建上下文 → 打印诊断 → 自检，返回可直接交给 uvicorn 的上下文。"""
    ctx = build_context()
    major, minor, patch = openssl_info()
    print(f"[info] TLS 已启用：TLSv1.3-only · ALPN http/1.1 · 证书 {TLS_CERTFILE}", flush=True)
    print(f"[info] OpenSSL {major}.{minor}.{patch}", flush=True)

    if pq_supported():
        print(f"[ok]   混合密钥交换可用：{HYBRID_GROUP}（OpenSSL >= 3.5 默认首选组）", flush=True)
    else:
        print(f"[warn] 当前 OpenSSL {major}.{minor} 不含 ML-KEM，只能协商 X25519 等经典组；"
              f"要拿到 {HYBRID_GROUP} 请满足其一：\n"
              "        1) 换用 OpenSSL >= 3.5 的基础镜像（如 python:3.12-slim-trixie）；\n"
              "        2) OPENSSL_CONF=/app/deploy/openssl-pq.cnf（组列表在 OpenSSL 层限死）；\n"
              "        3) 由 nginx / Caddy 终止 TLS（Caddy 2.9+ 默认启用混合组）。\n"
              "       确认走外部方案时，可设 TLS_PQ_ASSUME_SUPPORTED=1 跳过本自检。",
              flush=True)
        if TLS_REQUIRE_PQ:
            raise RuntimeError(
                "TLS_REQUIRE_PQ=1 但当前运行环境无法协商 X25519MLKEM768："
                "拒绝以降级到纯经典密钥交换的方式启动（详见上面的处置建议）")

    result = selftest(ctx)
    print(f"[ok]   自检握手：{result['version']} / {result['cipher']} / "
          f"alpn={result['alpn'] or '-'}", flush=True)
    return ctx
