"""transfer key 的摘要口径 —— 与 `agent_comm_service/app/core/keyhash.py` 必须完全一致。

库里不再保存可直接使用的 `ptk_…` 明文，只保存 `key_hash = digest(key)`：

* 验证只需要“能判断相等”，不需要“能还原原文”——与存密码摘要同理；
* 明文只在签发响应里返回**一次**（`created.key`），服务端事后无从还原；
* 拖库 / 只读副本 / 备份泄露时，攻击者拿到的只是 64 位十六进制串。

两种模式（由 `TRANSFER_KEY_PEPPER` 是否存在决定，**网关侧必须同配置**）：

  * 未设 pepper：`SHA-256("ptk-key-v1|<key>")`
  * 已设 pepper：`HMAC-SHA256(pepper, "ptk-key-v1|<key>")`

key 本身是 `secrets.token_urlsafe(32)`（256 bit CSPRNG），不存在字典/彩虹表攻击面；
pepper 的作用只是让摘要不能跨部署复用，属于纵深防御，**不是"解密密钥"**。
"""
from __future__ import annotations

import hashlib
import hmac
import os

#: 域分离前缀（与网关侧 KEY_DOMAIN 一致）
KEY_DOMAIN = "ptk-key-v1"

#: `transfer_keys` 数组元素里保存摘要的字段名
KEY_HASH_FIELD = "key_hash"


def _pepper() -> bytes:
    return (os.getenv("TRANSFER_KEY_PEPPER") or "").strip().encode()


def key_digest(key: str) -> str:
    """`ptk_…` → 64 位十六进制摘要（不可逆）；空串返回空串，便于直接判空。"""
    token = (key or "").strip()
    if not token:
        return ""
    raw = f"{KEY_DOMAIN}|{token}".encode()
    pepper = _pepper()
    if pepper:
        return hmac.new(pepper, raw, hashlib.sha256).hexdigest()
    return hashlib.sha256(raw).hexdigest()


def key_masked(key: str) -> str:
    """给人看的打码串（`ptk_a****wxyz`），与 `settings.mask_key` 同口径。"""
    token = (key or "").strip()
    if not token:
        return ""
    if len(token) <= 10:
        return token[0] + "****"
    return f"{token[:4]}****{token[-4:]}"


def digest_mode() -> str:
    """当前生效的摘要模式（日志用，便于确认与网关侧一致）。"""
    return "hmac-sha256(pepper)" if _pepper() else "sha256"
