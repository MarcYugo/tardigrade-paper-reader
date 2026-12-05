"""transfer key 的摘要口径 —— 与 tardigrade 应用的 `backend/keydigest.py` 必须逐字一致。

为什么两边各放一份而不是共享包：网关（`agent_comm_service`）与应用（`paper-trans-to-html`）
是两套独立部署，网关不能 import 应用代码；靠同一套算法 + README 说明 + 两侧单测保证一致，
比引出一个共享依赖更可靠。改动这里必须同步改应用侧，否则两边的摘要对不上，key 全部失效。

摘要的两种模式（由 `TRANSFER_KEY_PEPPER` 是否存在决定，**两边必须同配置**）：

  * 未设 pepper：`SHA-256("ptk-key-v1|<key>")`
  * 已设 pepper：`HMAC-SHA256(pepper, "ptk-key-v1|<key>")`

key 本身是 `secrets.token_urlsafe(32)`（256 bit CSPRNG），不存在字典/彩虹表攻击面，
所以裸 SHA-256 就够；pepper 只是让摘要不能跨部署复用，属于纵深防御，
**不是"解密密钥"**——库里没有密文，也就无从解密。
"""
from __future__ import annotations

import hashlib
import hmac

from env_load import TRANSFER_KEY_PEPPER

#: 域分离前缀：同一个 key 在不同用途下算出的摘要互不相干
KEY_DOMAIN = "ptk-key-v1"

#: `transfer_keys` 数组元素里保存摘要的字段名
KEY_HASH_FIELD = "key_hash"


def key_digest(key: str) -> str:
    """`ptk_…` → 64 位十六进制摘要（不可逆）。空串返回空串，便于直接判空。"""
    token = (key or "").strip()
    if not token:
        return ""
    raw = f"{KEY_DOMAIN}|{token}".encode()
    pepper = (TRANSFER_KEY_PEPPER or "").strip()
    if pepper:
        return hmac.new(pepper.encode(), raw, hashlib.sha256).hexdigest()
    return hashlib.sha256(raw).hexdigest()


def key_masked(key: str) -> str:
    """给人看的打码串（`ptk_ab12****yz90`），落库只用于界面展示，不含凭据。

    口径与应用侧 `settings.mask_key` 一致（前 4 + `****` + 后 4），
    这样迁移过来的老记录与新记录的显示样式不会突然变样。
    """
    token = (key or "").strip()
    if not token:
        return ""
    if len(token) <= 10:
        return token[0] + "****"
    return f"{token[:4]}****{token[-4:]}"


def digest_mode() -> str:
    """当前生效的摘要模式（启动日志用，便于确认两边配置一致）。"""
    return "hmac-sha256(pepper)" if (TRANSFER_KEY_PEPPER or "").strip() else "sha256"
