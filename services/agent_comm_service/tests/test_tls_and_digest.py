"""传输层 TLS 1.3 + transfer key 摘要：`python tests/test_tls_and_digest.py` 或 pytest。

证书现场生成（`cryptography` 可用时），不依赖外部证书文件。
"""
from __future__ import annotations

import datetime
import pathlib
import socket
import ssl
import sys
import tempfile
import threading

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app import tls  # noqa: E402
from app.core import keyhash  # noqa: E402

#: 与 `paper-trans-to-html/tests/test_transfer_keys.py` 共用的固定向量：
#: 两侧算法一旦不同（改前缀 / 改 pepper 处理），这里会立刻红。
DIGEST_VECTOR = "ffcd2a169ea6b3431d9442d908b2091f042f1a23a2a8dd3d43b40b58bacc04ef"


# --------------------------- 摘要 --------------------------- #
def test_digest_vector_matches_app_side() -> None:
    assert keyhash.key_digest("ptk_test_vector") == DIGEST_VECTOR
    assert keyhash.key_digest(" ptk_test_vector ") == DIGEST_VECTOR   # 去空白后一致
    assert keyhash.key_digest("") == ""


def test_digest_is_irreversible_shape() -> None:
    digest = keyhash.key_digest("ptk_abcdef")
    assert len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)
    assert "ptk_" not in digest


def test_masked_keeps_only_head_and_tail() -> None:
    assert keyhash.key_masked("ptk_abcdefghijklmnop") == "ptk_****mnop"
    assert keyhash.key_masked("short") == "s****"


# --------------------------- TLS --------------------------- #
def test_pq_capability_matches_openssl() -> None:
    major, minor, _patch = tls.openssl_info()
    assert tls.pq_supported() == ((major, minor) >= (3, 5) or tls.TLS_PQ_ASSUME_SUPPORTED)


def _self_signed(tmp: pathlib.Path) -> tuple[str, str]:
    """用 cryptography 生成一张 localhost 自签名证书。"""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]),
                       critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = tmp / "server.crt", tmp / "server.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ))
    return str(cert_path), str(key_path)


def _with_cert(fn):
    """临时把 tls 模块的证书路径指到自生成证书上跑 fn(ctx)。"""
    with tempfile.TemporaryDirectory() as tmp:
        cert, key = _self_signed(pathlib.Path(tmp))
        old = (tls.TLS_CERTFILE, tls.TLS_KEYFILE, tls.TLS_KEY_PASSWORD)
        tls.TLS_CERTFILE, tls.TLS_KEYFILE, tls.TLS_KEY_PASSWORD = cert, key, ""
        try:
            return fn(tls.build_context())
        finally:
            tls.TLS_CERTFILE, tls.TLS_KEYFILE, tls.TLS_KEY_PASSWORD = old


def test_context_is_tls13_only() -> None:
    def check(ctx: ssl.SSLContext) -> None:
        assert ctx.minimum_version is ssl.TLSVersion.TLSv1_3
        assert ctx.maximum_version is ssl.TLSVersion.TLSv1_3

    _with_cert(check)


def test_handshake_negotiates_tls13() -> None:
    result = _with_cert(lambda ctx: tls.selftest(ctx))
    assert result["version"] == "TLSv1.3"
    assert result["cipher"], "必须拿到具体套件名"


def _handshake(server_ctx: ssl.SSLContext, client_ctx: ssl.SSLContext) -> None:
    """一次性回环握手；客户端侧的异常向上抛。"""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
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
                pass
        except BaseException as exc:  # noqa: BLE001
            failures.append(exc)

    worker = threading.Thread(target=serve, daemon=True)
    worker.start()
    try:
        raw = socket.create_connection((host, port), timeout=5.0)
        raw.settimeout(5.0)
        with client_ctx.wrap_socket(raw, server_hostname="localhost"):
            pass
    finally:
        worker.join(timeout=5.0)
        listener.close()


def test_tls12_client_is_refused() -> None:
    """服务端只开 1.3：客户端封顶 1.2 必须握手失败（证明没有静默降级）。"""

    def check(ctx: ssl.SSLContext) -> None:
        client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        client.check_hostname = False
        client.verify_mode = ssl.CERT_NONE
        client.minimum_version = ssl.TLSVersion.TLSv1_2
        client.maximum_version = ssl.TLSVersion.TLSv1_2
        try:
            _handshake(ctx, client)
        except (ssl.SSLError, ConnectionError, OSError):
            return
        raise AssertionError("TLS 1.2 客户端竟然握手成功：TLS 1.3-only 没生效")

    _with_cert(check)


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok  {name}")
    print("tls + digest ok")
