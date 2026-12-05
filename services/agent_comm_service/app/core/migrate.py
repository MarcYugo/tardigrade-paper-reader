"""把 `transfer_keys` 里的明文 key 批量换成摘要（一次性运维脚本，可重复执行）。

背景：老记录的 `keys[]` 元素形如 `{id, name, key: "ptk_…"}`，`key` 是可复制的明文；
新口径只存 `key_hash`（见 `keyhash.py`），明文只在签发响应里出现一次。本脚本把
存量记录就地改写，幂等：已经是摘要的记录不会被重复处理。

用法（在 `agent_comm_service/` 目录下，需能连到 MONGO_URL 指向的库）：

    python -m app.core.migrate --dry-run     # 只统计，不写库
    python -m app.core.migrate               # 真正迁移
    python -m app.core.migrate --only-owner alice   # 只迁移某个账号（按 _id/用户名小写）

迁移完成、确认所有客户端已换用新 key 后，建议把
`ACCOUNT_KEY_ALLOW_LEGACY_PLAINTEXT=0` 打开，从此库里的 `keys.key` 一律拒收。
"""
from __future__ import annotations

import argparse
import sys

from pymongo import MongoClient

from env_load import ACCOUNT_KEY_COLLECTION, ACCOUNT_KEY_PREFIX, MONGO_DB, MONGO_URL
from . import keyhash


def migrate(
    *,
    url: str | None = None,
    db_name: str | None = None,
    collection: str | None = None,
    only_owner: str | None = None,
    dry_run: bool = False,
) -> dict[str, int]:
    """执行迁移，返回统计。`dry_run=True` 时只扫描不写库。"""
    client = MongoClient(url or MONGO_URL, serverSelectionTimeoutMS=5_000)
    col = client[db_name or MONGO_DB][collection or ACCOUNT_KEY_COLLECTION]
    query: dict = {"keys.key": {"$exists": True}}
    if only_owner:
        query["_id"] = only_owner.strip().lower()

    stats = {"owners": 0, "found": 0, "converted": 0, "skipped": 0}
    try:
        for doc in col.find(query).batch_size(200):
            stats["owners"] += 1
            for item in doc.get("keys") or []:
                raw = str(item.get("key") or "").strip()
                if not raw:
                    continue
                if ACCOUNT_KEY_PREFIX and not raw.startswith(ACCOUNT_KEY_PREFIX):
                    # 不是本系统的 key（手工塞进去的其它凭据）：不动它，只计数
                    stats["skipped"] += 1
                    continue
                stats["found"] += 1
                digest = keyhash.key_digest(raw)
                if dry_run:
                    stats["converted"] += 1
                    continue
                col.update_one(
                    {"_id": doc["_id"], "keys.key": raw},
                    {"$set": {"keys.$[k].key_hash": digest,
                              "keys.$[k].key_masked": keyhash.key_masked(raw)},
                     "$unset": {"keys.$[k].key": ""}},
                    array_filters=[{"k.key": raw}],
                )
                stats["converted"] += 1
    finally:
        client.close()
    return stats


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="transfer_keys 明文 → 摘要（幂等）")
    ap.add_argument("--dry-run", action="store_true", help="只统计，不写库")
    ap.add_argument("--only-owner", default="", help="只处理指定账号（_id = 用户名小写）")
    ap.add_argument("--collection", default="", help="覆盖集合名（默认取 ACCOUNT_KEY_COLLECTION）")
    args = ap.parse_args(argv)

    print(f"[info] 摘要模式：{keyhash.digest_mode()}（两侧 TRANSFER_KEY_PEPPER 必须一致）")
    stats = migrate(only_owner=args.only_owner or None,
                    collection=args.collection or None,
                    dry_run=args.dry_run)
    verb = "待迁移" if args.dry_run else "已迁移"
    print(f"[info] 扫描 {stats['owners']} 个账号文档，发现明文 key {stats['found']} 把，"
          f"{verb} {stats['converted']} 把，跳过 {stats['skipped']} 把")
    if args.dry_run:
        print("[info] --dry-run：以上只是预演，未写库")
        return 0
    if stats["found"]:
        print("[info] 建议随后设置 ACCOUNT_KEY_ALLOW_LEGACY_PLAINTEXT=0 并重启本服务")
    return 0


if __name__ == "__main__":
    sys.exit(main())
