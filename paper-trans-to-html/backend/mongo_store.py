r"""模块七 · MongoDB 存储实现

把「论文阅读记录 / 版式文档 / 高亮 / 笔记 / 译文缓存」以及「账号 / 会话 / 设置」
落到 MongoDB；接口与 `records.Store`（本地 JSON 版）保持一致，所以上层代码不用分叉。

集合设计（`doc_id` 用论文 id，`block_id` 是前端文字块 id）：

| 集合 | `_id` | 说明 |
| --- | --- | --- |
| `records` | `doc_id` | 论文元数据/状态（对应原来的 records.json）；`owner` 字段 = 归属账号，**论文按账号隔离** |
| `reading` | `"<doc_id>\|<用户名>"` | **阅读进度（一篇 × 一人一条）**：`last_page` / `progress` / `status` / `last_read_at` / `last_pos`。升级前存在 `records.reading.<用户名>`（所有者还在记录顶层），首次读取时懒迁移 |
| `documents` | `doc_id` | **论文卡片**：版式元信息（`meta`，原 doc.json 除 pages 外的字段）+ 高亮（`highlights = {block_id: {color, at}}`）；页本体在 `doc_pages`，`schema=2` 起 |
| `doc_pages` | `"<doc_id>\|<pi:05d>"` | **一页一条**：`page` = 单页版式（w/h/texts/images/...），`tr` = 该页译文（`{语言: {block_id: {v, h}}}`，`h` 是「语言+文本」的缓存键，用来校验文本是否变过） |
| `notes` | 随机 id | 笔记，`(doc, block_id)` 唯一（同一句重复添加=更新，与原逻辑一致）——**只对带 `block_id` 的文内笔记生效**，自由笔记（`kind=free`）不参与约束，所以 partial 唯一索引；`by` = 写它的账号，共享论文里前端据此标识作者（回退到 JSON 实现时同一个字段落在 annotations.json） |
| `images.files` / `images.chunks` | `"<doc_id>/<fname>"` | **插图本体**（GridFS 桶）：解析出来的 PNG 也进库，服务重启/换容器/换机器都不会再丢图 |
| `users` | 用户名(小写) | 账号，口令为 PBKDF2 加盐哈希 |
| `transfer_keys` | 用户名(小写) | **转交 Key**：`keys = [{id, name, key_hash, key_masked, created_at, last_used_at, uses}]`，一个账号一把或多把；库里**只存摘要**（无明文，见 `keydigest.py`），其它 Agent 持 key（`Authorization: Bearer`）读取该账号论文数据 |
| `sessions` | 会话 token | 登录会话，带 TTL 索引自动过期 |
| `settings` | `"llm"` | LLM 服务配置（对应原来的 llm.json） |

> **已废弃的两个集合**（只为兼容老数据保留，读到就懒迁移，不再写入）：
> `highlights`（→ `documents.highlights`）、`translations`（→ `doc_pages.tr`）。
> 两者的迁移都在首次读取时完成（`_highlights_of()` / `_migrate_translations()`），
> 不需要停机跑脚本；迁移后旧集合里的那篇数据会删掉。

插图与版式数据同在库里（`images` 是 GridFS 桶，`_id = "<doc_id>/<fname>"`），
所以 `mongodump` 一把就能把论文连图一起备走；磁盘上的 `data/docs/<id>/images/`
只在 JSON 回退模式下使用（读取时仍兼容老数据，见 `get_image()`）。

**版式文档的内存缓存带跨进程自动失效**：`documents` 每条记录带 `rev`
（写入版本号，见 `save_doc`），`read_doc` 每次先用**轻查询**比对 rev，
一致才用缓存 —— 重解析、迁移脚本、另一个 worker/实例写了库，本进程下次
读取会自动重读新数据，**不需要重启服务或手动清缓存**。

> 注意：`rev` 只随**版式内容**（`save_doc`）变化。加高亮、写译文不算
> （它们分别改 `documents.highlights` 和 `doc_pages.tr`），所以不会把整篇
> 版式缓存刷掉；而 `read_doc` 拼出来的 doc 也不含这两样，两边互不干扰。
"""
from __future__ import annotations

import hashlib
import json
import shutil
import threading
import time
import uuid
from collections import OrderedDict
from datetime import datetime
from pathlib import Path

import gridfs
from bson import ObjectId
from pymongo import ReturnDocument, UpdateOne
from pymongo.errors import DuplicateKeyError, OperationFailure

from . import keydigest
from .db import mongo as default_mongo
from .records import (_fill_reading, _has_reading, READING_KEYS,
                      doc_needs_math, doc_page_sizes, reading_key, reading_of)
from .translate import (TARGET_LANGS, block_copy_text, cache_key,
                        normalize_lang, page_formula_copies)

#: “同一 key 模式、不同索引名”时 MongoDB 返回的错误码：
#: 85 = IndexOptionsConflict，86 = IndexKeySpecsConflict
_INDEX_CONFLICT_CODES = (85, 86)

#: 会改变索引**语义**的选项。同 key 但选项不同不能放行，否则新约束永远不生效。
#: （例如 notes 的唯一索引要从「全局唯一」换成「只对 block_id 存在的行唯一」）
_INDEX_OPTION_KEYS = ("unique", "sparse", "partialFilterExpression")


def _index_opts(info: dict) -> dict:
    """从 `index_information()` 的条目里取语义选项（只留比较需要的键）。"""
    return {k: info[k] for k in _INDEX_OPTION_KEYS if k in info}


def _ensure_index(collection, keys, **kwargs) -> None:
    """建索引；等价索引（同 key + 同选项，名字无所谓）算成功，选项不同则重建。

    `transfer_keys` 是应用与网关（`agent_comm_service/app/core/accounts.py`）共用的
    集合：网关显式用 `name="keys_key_hash"` 建索引，应用早期版本用的是 MongoDB
    自动命名（`keys.key_hash_1`）。同一 key 模式换个名字再建，MongoDB 会报
    code 85（IndexOptionsConflict），直接抛出去会让**整个服务起不来**——索引只影响
    查询速度，已有等价索引就该当作成功。

    但 `unique` / `sparse` / `partialFilterExpression` 是**约束型**选项，不能这么
    放行：老索引继续存在时，代码以为加上了新约束，实际什么都没变。这里对「同 key
    不同选项」的旧索引先 drop 再重建。
    """
    try:
        collection.create_index(keys, **kwargs)
        return
    except OperationFailure as exc:
        if exc.code not in _INDEX_CONFLICT_CODES:
            raise
        conflict = exc
    if isinstance(keys, str):
        wanted_keys = [(keys, 1)]
    else:
        wanted_keys = [(field, direction) for field, direction in keys]
    wanted_opts = {k: kwargs[k] for k in _INDEX_OPTION_KEYS if k in kwargs}
    for name, info in collection.index_information().items():
        existing = [(field, direction) for field, direction in (info.get("key") or [])]
        if existing != wanted_keys:
            continue
        if _index_opts(info) == wanted_opts:
            return                      # 完全等价（只是名字不同），直接用
        try:
            collection.drop_index(name)
        except OperationFailure:
            raise conflict              # 删不掉就把原始冲突抛出去，别掩盖
        try:
            collection.create_index(keys, **kwargs)
        except OperationFailure as exc:
            if exc.code not in _INDEX_CONFLICT_CODES:
                raise
            # 极端情况：库里同 key 的「不同选项」索引有两条，删掉一条后又被另一条
            # 拦住。再比一次选项，真有等价索引就算了。
            for _n, _info in collection.index_information().items():
                _keys = [(f, d) for f, d in (_info.get("key") or [])]
                if _keys == wanted_keys and _index_opts(_info) == wanted_opts:
                    return
            raise
        return
    raise conflict


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _uid(n: int = 8) -> str:
    return uuid.uuid4().hex[:n]


def _key(doc_id: str, sub: str) -> str:
    return f"{doc_id}|{sub}"


def _page_id(doc_id: str, pi: int) -> str:
    """页文档 `_id`：`"<doc_id>|<pi:05d>"`。

    页码零填充，`_id` 的字典序就等于页序，按区间取页也不用再排序。
    """
    return f"{doc_id}|{pi:05d}"


def _page_hash(page) -> str:
    """单页内容指纹：`save_doc` 只重写内容真的变了的页（重解析时大多数页都不变）。"""
    raw = json.dumps(page, ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _parse_dt(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except Exception:
        return None


def _path_safe(name: str) -> bool:
    """这个字符串能不能安全地当 MongoDB 字段路径用（如 `highlights.<block_id>`）。

    `.` 是 MongoDB 的字段路径分隔符，`$` 开头的键会被当操作符；空串和 NUL
    同样不能作为字段名。只能用在“键本身就允许含点号”的地方（block_id）；
    阅读进度的用户名已经拆到独立集合，不再受这个限制。
    """
    return bool(name) and "." not in name and "$" not in name and "\0" not in name


def _approx_size(obj, depth: int = 0) -> int:
    """粗略估算一个文档的内存占用（只给版式文档缓存设上限用，不追求精确）。"""
    if depth > 8:
        return 0
    if isinstance(obj, str):
        return len(obj) + 49
    if isinstance(obj, (bytes, bytearray)):
        return len(obj) + 33
    if isinstance(obj, dict):
        return 64 + sum(len(str(k)) + _approx_size(v, depth + 1) for k, v in obj.items())
    if isinstance(obj, (list, tuple)):
        return 56 + sum(_approx_size(v, depth + 1) for v in obj)
    return 28


def _id_candidates(value: str) -> list:
    """笔记 id 可能是早期手工写入的 ObjectId：查询时两种都试，别让老笔记删不掉。"""
    out: list = [value]
    try:
        if ObjectId.is_valid(value):
            out.append(ObjectId(value))
    except Exception:
        pass
    return out


def _note_filter(doc_id: str, note_id: str, free: bool) -> dict:
    """按 id 定位一条笔记：兼容字符串 id 与老数据的 ObjectId，并区分自由笔记。"""
    return {"doc": doc_id, "_id": {"$in": _id_candidates(note_id)},
            "kind": "free" if free else {"$ne": "free"}}


class MongoStore:
    """MongoDB 版论文存储（接口对齐 `records.Store`）。"""

    backend_name = "mongo"
    images_in_db = True          # 插图存 GridFS，不再依赖磁盘目录
    IMG_BUCKET = "images"        # 集合：images.files / images.chunks
    #: 版式文档的存储结构版本：1 = 整篇在 `documents.doc`；2 = 拆到 `doc_pages`
    DOC_SCHEMA = 2
    _CACHE_MAX = 6               # 版式文档较大，缓存最近几篇就够
    _CACHE_MAX_BYTES = 256 * 1024 * 1024   # ...但也不能把内存吃爆（约 256MB）

    def __init__(self, data_dir: Path | str, mongo=None):
        self.root = Path(data_dir)
        self.root.mkdir(parents=True, exist_ok=True)
        self.m = mongo or default_mongo
        db = self.m.db()
        self.records = db["records"]
        self.documents = db["documents"]
        # 一页一条：`_id = "<doc_id>|<pi:05d>"`，见 `_page_id()`
        self.pages = db["doc_pages"]
        # 阅读进度：`_id = "<doc_id>|<用户名>"`，一篇 × 一人一条（见 `reading_key`）
        self.reading = db["reading"]
        # 已废弃（懒迁移）：读到这篇文章的数据会搬进 documents.highlights / doc_pages.tr
        self.highlights = db["highlights"]
        self.notes = db["notes"]
        self.translations = db["translations"]
        self.seltrans = db["seltrans"]
        # 旧版导出侧的核验缓存（只读迁移；新数据统一存 refverify）
        self.refcheck = db["refcheck"]
        # 参考文献核验结果（**唯一**一份：阅读页卡片 + 导出都读这里）
        self.refverify = db["refverify"]
        # 插图：GridFS 桶（images.files + images.chunks），_id = "<doc_id>/<fname>"
        self.fs = gridfs.GridFS(db, self.IMG_BUCKET)
        self.img_files = db[self.IMG_BUCKET + ".files"]
        self.img_chunks = db[self.IMG_BUCKET + ".chunks"]
        self._lock = threading.RLock()
        # {doc_id: (rev, doc, size)} —— rev 比对实现跨进程自动失效（见 save_doc/read_doc）
        self._doc_cache: OrderedDict[str, tuple] = OrderedDict()
        self.ensure_indexes()

    def ensure_indexes(self) -> None:
        self.records.create_index([("owner", 1), ("last_read_at", -1)])
        self.records.create_index([("owner", 1), ("created_at", -1)])
        # 共享列表：`list_for_user()` 用 `shared.user` 查「别人共享给我的论文」
        self.records.create_index([("shared.user", 1)])
        # 页：按篇顺序取（`read_doc` 拼装）/ 按区间取
        self.pages.create_index([("doc", 1), ("pi", 1)], unique=True)
        # 阅读进度：按篇 + 按人两种查询（列表只查自己那份）
        self.reading.create_index([("doc", 1), ("user", 1)], unique=True)
        self.reading.create_index([("user", 1)])
        # 已废弃的 highlights 集合不再建索引；老索引留着不影响写入
        # 文内笔记「一篇论文一句话只有一条」。注意**自由笔记没有 block_id**，
        # 而 MongoDB 的唯一索引把「字段缺失」一律当作 null —— 不加 partial 的话，
        # 同一篇论文的第二条自由笔记会撞 DuplicateKeyError（接口直接 500）。
        # `_ensure_index` 会顺手把早期的非 partial 索引重建掉。
        _ensure_index(self.notes, [("doc", 1), ("block_id", 1)], unique=True,
                      partialFilterExpression={"block_id": {"$type": "string"}})
        # 按论文取笔记并按时间排序（`get_annotations`）。前缀 `doc` 同时覆盖
        # 「按论文查全部笔记」，所以不再单独建 `(doc, 1)`。
        self.notes.create_index([("doc", 1), ("created_at", 1)])
        self.translations.create_index([("doc", 1)])
        self.seltrans.create_index([("doc", 1)])
        # GridFS 官方建议的分片索引（读图靠它），以及“按论文批量删图”用的索引
        self.img_chunks.create_index([("files_id", 1), ("n", 1)], unique=True)
        self.img_files.create_index([("metadata.doc_id", 1)])

    # ---------------- 路径（JSON 回退时代的图片目录，今日只用于兼容老数据） ----------------
    def doc_dir(self, doc_id: str) -> Path:
        return self.root / "docs" / doc_id

    def images_dir(self, doc_id: str) -> Path:
        return self.doc_dir(doc_id) / "images"

    # ---------------- 插图（GridFS） ----------------
    # _id 用 "<doc_id>/<fname>"：既能按论文前缀定位，又能精确取单张，
    # 而且重传同一张图不会积下旧分片（put 前先清一次同 id 的 files/chunks）。
    @staticmethod
    def img_key(doc_id: str, fname: str) -> str:
        return f"{doc_id}/{fname}"

    def put_image(self, doc_id: str, fname: str, data: bytes) -> int:
        key = self.img_key(doc_id, fname)
        self.img_files.delete_one({"_id": key})
        self.img_chunks.delete_many({"files_id": key})     # 清可能残留的孤儿分片
        self.fs.put(data, _id=key, filename=fname, metadata={"doc_id": doc_id})
        return len(data)

    def put_images(self, doc_id: str, src_dir: Path | str) -> int:
        """把 `src_dir` 里的图片批量存进 GridFS（返回张数）。"""
        src = Path(src_dir)
        if not src.exists():
            return 0
        n = 0
        for f in sorted(src.iterdir()):
            if f.is_file():
                self.put_image(doc_id, f.name, f.read_bytes())
                n += 1
        return n

    def get_image(self, doc_id: str, fname: str) -> bytes | None:
        """取插图字节；库里没有再回退磁盘（兼容还没迁移的老图片，见 images_dir）。"""
        try:
            return self.fs.get(self.img_key(doc_id, fname)).read()
        except Exception:
            pass
        f = self.images_dir(doc_id) / fname
        return f.read_bytes() if f.exists() else None

    def list_images(self, doc_id: str) -> list[str]:
        rows = self.img_files.find({"metadata.doc_id": doc_id}, {"filename": 1})
        names = {r.get("filename") for r in rows}
        d = self.images_dir(doc_id)
        if d.exists():
            names.update(p.name for p in d.iterdir() if p.is_file())
        return sorted(n for n in names if n)

    def delete_images(self, doc_id: str) -> int:
        keys = [r["_id"] for r in self.img_files.find({"metadata.doc_id": doc_id}, {"_id": 1})]
        if keys:
            self.img_files.delete_many({"_id": {"$in": keys}})
            self.img_chunks.delete_many({"files_id": {"$in": keys}})
        d = self.doc_dir(doc_id)
        if d.exists():                                   # 兼容：老图片还在磁盘的也一起清
            shutil.rmtree(d, ignore_errors=True)
        return len(keys)

    # ---------------- 阅读记录 ----------------
    def ensure_record(self, meta: dict) -> None:
        """新建阅读记录；**已存在则什么都不改**。

        早期用 `replace_one(upsert=True)` 整份覆盖：同一个 doc_id 重新上传或
        重解析时，会把 `shared` / 标注计数 / 升级后才有的新字段
        一律清掉（共享关系消失）。改用 `$setOnInsert` 后只有第一次
        插入生效，解析结果的变化由 `converter` 显式 `update_record` 去写。
        """
        doc_id = meta["id"]
        doc = {k: v for k, v in meta.items() if k != "id"}
        self.records.update_one(
            {"_id": doc_id},
            {"$setOnInsert": {"id": doc_id, **doc}},
            upsert=True)
        # 升级到“按账号隔离”之前的历史论文没有 owner：只补空值，不覆盖已有归属
        owner = (doc.get("owner") or "").strip()
        if owner:
            self.records.update_one(
                {"_id": doc_id,
                 "$or": [{"owner": {"$exists": False}}, {"owner": None}, {"owner": ""}]},
                {"$set": {"owner": owner}})

    def list_records(self) -> list[dict]:
        rows = list(self.records.find({}, {"_id": 0}))
        rows.sort(key=lambda r: r.get("last_read_at") or r.get("created_at") or "", reverse=True)
        return rows

    def list_by_owner(self, owner: str | None = None) -> list[dict]:
        """某个账号的论文列表（`owner=None` = 全部，管理/迁移用）。"""
        q: dict = {} if owner is None else {"owner": owner}
        rows = list(self.records.find(q, {"_id": 0}))
        rows.sort(key=lambda r: r.get("last_read_at") or r.get("created_at") or "", reverse=True)
        return rows

    def list_for_user(self, username: str) -> list[dict]:
        """某个账号**能看到的**论文：自己上传的 + 别人共享给他的。"""
        q = {"$or": [{"owner": username}, {"shared.user": username}]}
        rows = list(self.records.find(q, {"_id": 0}))
        readings = self._reading_map(username, rows)
        rows.sort(key=lambda r: ((readings.get(r.get("id")) or {}).get("last_read_at")
                                 or r.get("created_at") or ""), reverse=True)
        return rows

    def adopt_orphans(self, owner: str) -> int:
        """把没有 owner 的历史论文归给指定账号（升级到“按账号隔离”后跑一次）。"""
        res = self.records.update_many(
            {"$or": [{"owner": {"$exists": False}}, {"owner": None}, {"owner": ""}]},
            {"$set": {"owner": owner}})
        return res.modified_count

    def purge_owner(self, owner: str) -> int:
        """删掉某账号的全部论文（含版式数据/标注/笔记/译文/图片），返回篇数。"""
        ids = [d["_id"] for d in self.records.find({"owner": owner}, {"_id": 1})]
        if not ids:
            return 0
        # 按集合一次性批量删（原来是每篇调一次 delete()，N 篇要跑 10N 次往返）
        self.highlights.delete_many({"doc": {"$in": ids}})      # 残留老数据
        self.notes.delete_many({"doc": {"$in": ids}})
        self.translations.delete_many({"doc": {"$in": ids}})     # 残留老数据
        self.seltrans.delete_many({"doc": {"$in": ids}})
        self.reading.delete_many({"doc": {"$in": ids}})
        self.refcheck.delete_many({"_id": {"$in": ids}})
        self.refverify.delete_many({"_id": {"$in": ids}})
        self.pages.delete_many({"doc": {"$in": ids}})
        self.documents.delete_many({"_id": {"$in": ids}})
        keys = [r["_id"] for r in
                self.img_files.find({"metadata.doc_id": {"$in": ids}}, {"_id": 1})]
        if keys:
            self.img_chunks.delete_many({"files_id": {"$in": keys}})
            self.img_files.delete_many({"_id": {"$in": keys}})
        for doc_id in ids:                       # 兼容：老图片还在磁盘的也一起清
            d = self.doc_dir(doc_id)
            if d.exists():
                shutil.rmtree(d, ignore_errors=True)
        with self._lock:
            for doc_id in ids:
                self._doc_cache.pop(doc_id, None)
        self.records.delete_many({"_id": {"$in": ids}})
        return len(ids)

    def purge_user_links(self, username: str) -> int:
        """账号被删除后清掉它在**别人论文**上的残留：共享名单 + 阅读进度。

        删账号只删“自己名下”的论文；别人论文里的 `shared` 名单与阅读进度不会
        跟着消失 —— 同名新账号注册后会直接继承这些权限/进度。返回涉及的论文数。
        """
        name = (username or "").strip()
        if not name:
            return 0
        res = self.records.update_many(
            {"shared.user": name}, {"$pull": {"shared": {"user": name}}})
        self.reading.delete_many({"user": name})
        # 过渡期：老结构 `reading.<用户名>`。含点号的账号不能当字段路径，整份读改写
        if _path_safe(name):
            self.records.update_many({f"reading.{name}": {"$exists": True}},
                                     {"$unset": {f"reading.{name}": ""}})
        else:
            for rec in self.records.find({"reading": {"$exists": True}},
                                         {"reading": 1}):
                per = rec.get("reading")
                if isinstance(per, dict) and name in per:
                    per.pop(name, None)
                    self.records.update_one({"_id": rec["_id"]},
                                            {"$set": {"reading": per}})
        return res.modified_count

    def get_record(self, doc_id: str) -> dict | None:
        return self.records.find_one({"_id": doc_id}, {"_id": 0})

    def update_record(self, doc_id: str, **fields) -> dict | None:
        if not fields:
            return self.get_record(doc_id)
        return self.records.find_one_and_update(
            {"_id": doc_id}, {"$set": fields},
            return_document=ReturnDocument.AFTER, projection={"_id": 0})

    # ---------------- 阅读进度（reading 集合） ----------------
    # `_id = "<doc_id>|<用户名>"`：一篇论文 × 一个账号一条。
    # 以前存在 `records.reading.<用户名>`（所有者还在记录顶层），有三个毛病：
    #   * 用户名当字段路径用，含 `.` 的账号只能整份覆盖 → 会写回别人的进度；
    #   * 同一用户并发上报 progress / last_pos 会互相覆盖；
    #   * 每次翻页都写 records，和论文列表读的是同一批文档。
    # 拆出来以后只 `$set` 本次上报的字段，互不影响。
    def _reading_map(self, username: str,
                     recs: list[dict] | None = None) -> dict[str, dict]:
        """某个账号的 `{doc_id: reading}`；顺手把老结构迁进新集合。"""
        out = {row.get("doc"): _fill_reading(row)
               for row in self.reading.find({"user": username})}
        if recs is None:
            recs = list(self.records.find(
                {"$or": [{"owner": username}, {"shared.user": username}]},
                {"_id": 0}))
        for rec in recs:
            doc_id = rec.get("id")
            if not doc_id or doc_id in out:
                continue
            legacy = reading_of(rec, username)
            if _has_reading(legacy):
                out[doc_id] = legacy
                self.set_reading(doc_id, username,
                                 {k: v for k, v in legacy.items() if v is not None})
        return out

    def readings_for_user(self, username: str) -> dict[str, dict]:
        return self._reading_map(username)

    def get_reading(self, doc_id: str, username: str) -> dict:
        """某人在某篇上的阅读进度（没有就返回全 None；老数据顺手迁进新集合）。"""
        row = self.reading.find_one({"_id": reading_key(doc_id, username)})
        if row:
            return _fill_reading(row)
        rec = self.get_record(doc_id)
        legacy = reading_of(rec, username) if rec else _fill_reading(None)
        if _has_reading(legacy):
            self.set_reading(doc_id, username,
                             {k: v for k, v in legacy.items() if v is not None})
        return legacy

    def set_reading(self, doc_id: str, username: str, fields: dict) -> dict:
        """只写**本次上报的字段**（并发上报 progress 与 last_pos 不会互相覆盖）。"""
        patch = {k: v for k, v in (fields or {}).items() if k in READING_KEYS}
        key = reading_key(doc_id, username)
        if patch:
            self.reading.update_one(
                {"_id": key},
                {"$set": {"doc": doc_id, "user": username,
                          "updated_at": _now(), **patch}},
                upsert=True)
        row = self.reading.find_one({"_id": key})
        return _fill_reading(row) if row else self.get_reading(doc_id, username)

    def delete_reading(self, doc_id: str, username: str) -> None:
        self.reading.delete_one({"_id": reading_key(doc_id, username)})
        # 过渡期：老结构也清一下（含点号的用户名不能当字段路径，整份读改写）
        row = self.records.find_one({"_id": doc_id}, {"reading": 1})
        per = (row or {}).get("reading")
        if not isinstance(per, dict) or username not in per:
            return
        if _path_safe(username):
            self.records.update_one({"_id": doc_id},
                                    {"$unset": {f"reading.{username}": ""}})
        else:
            per.pop(username, None)
            self.records.update_one({"_id": doc_id}, {"$set": {"reading": per}})

    def delete_readings_for_doc(self, doc_id: str) -> None:
        self.reading.delete_many({"doc": doc_id})

    def delete(self, doc_id: str) -> None:
        """删一篇论文的全部数据。

        顺序是**先删页/子集合，再删 documents，最后删 records**：中途失败时记录
        还在，重试就能接着删完；反过来先删 records 会留下查不到、也没人再删的
        孤儿数据。
        """
        self.highlights.delete_many({"doc": doc_id})      # 残留老数据（新数据在 documents）
        self.notes.delete_many({"doc": doc_id})
        self.translations.delete_many({"doc": doc_id})     # 残留老数据（新数据在 doc_pages.tr）
        self.seltrans.delete_many({"doc": doc_id})
        self.refcheck.delete_one({"_id": doc_id})
        self.refverify.delete_one({"_id": doc_id})
        self.pages.delete_many({"doc": doc_id})            # 页文档
        self.reading.delete_many({"doc": doc_id})          # 阅读进度
        self.documents.delete_one({"_id": doc_id})         # 论文卡片（含高亮）
        self.delete_images(doc_id)          # 插图在 GridFS，别漏删
        with self._lock:
            self._doc_cache.pop(doc_id, None)
        self.records.delete_one({"_id": doc_id})       # 最后删（可重入）

    # ---------------- 版式文档 ----------------
    # 存储结构（schema 2）：
    #   documents  一篇一条：{schema:2, rev, meta:{除 pages 外全部字段}, page_count,
    #                          page_sizes, needs_math, highlights}
    #   doc_pages  一页一条：{_id:"<doc_id>|<pi:05d>", doc, pi, hash, rev, page, tr}
    # 读的时候在内存里拼回整篇（上层接口不变），写的时候只重写变了的页。
    # 缓存条目 = (rev, doc, size)：rev 是库里的写入版本号（save_doc 每次写入新值），
    # read_doc 先做一次轻查询比对它 —— 任何进程写了库（重解析/脚本/另一个 worker），
    # 这里都会**自动**发现并重读。
    def save_doc(self, doc_id: str, doc: dict) -> None:
        rev = time.time_ns()               # 每次写入一个新版本号
        pages = doc.get("pages") or []
        # 除 pages 外的字段全部进 meta（title/parser/parser_info/audit/warnings…）
        meta = {k: v for k, v in doc.items() if k != "pages"}
        # 逐页加载要用的两个轻量聚合：存一次，之后每个分批请求直接读
        page_sizes = doc_page_sizes(doc)
        needs_math = doc_needs_math(doc)

        # 1) 逐页 upsert：内容 fingerprint 没变的页直接跳过（重解析时大多数页都不变）。
        #    用 $set 而不是 replace_one —— 页文档里还有 `tr`（译文），不能被冲掉。
        old = {r["pi"]: r.get("hash") for r in
               self.pages.find({"doc": doc_id}, {"pi": 1, "hash": 1})}
        ops = []
        for pi, page in enumerate(pages):
            h = _page_hash(page)
            if old.get(pi) == h:
                continue
            ops.append(UpdateOne(
                {"_id": _page_id(doc_id, pi)},
                {"$set": {"doc": doc_id, "pi": pi, "hash": h,
                          "rev": time.time_ns(), "page": page}},
                upsert=True))
        for i in range(0, len(ops), 500):
            self.pages.bulk_write(ops[i:i + 500], ordered=False)

        # 2) 页数变少时删掉多出来的尾页
        self.pages.delete_many({"doc": doc_id, "pi": {"$gte": len(pages)}})

        # 3) 最后写元信息（`pages_rev` 就是提交点）。
        #    `$set` 只动版式相关字段：`highlights` 是同一条里的其它数据，不能被覆盖；
        #    `$unset doc` 顺手把 schema 1 的整篇旧数据清掉（同一个文档内原子）。
        self.documents.update_one(
            {"_id": doc_id},
            {"$set": {"schema": self.DOC_SCHEMA, "rev": rev, "meta": meta,
                      "page_count": len(pages), "page_sizes": page_sizes,
                      "needs_math": needs_math, "pages_rev": rev},
             "$unset": {"doc": ""}},
            upsert=True)
        self._cache_put(doc_id, doc, rev)

    def _cache_put(self, doc_id: str, doc: dict, rev: int | None) -> None:
        """写入版式缓存；同时按**篇数**与**内存字节数**淘汰。

        只限篇数不够：单篇版式含大量文字/公式时可能有几十 MB，6 篇就能把内存
        吃光。这里用 `_approx_size()` 估总占用，超过上限就从最旧的开始丢。
        """
        size = _approx_size(doc)
        with self._lock:
            self._doc_cache[doc_id] = (rev, doc, size)
            self._doc_cache.move_to_end(doc_id)
            total = sum(ent[2] for ent in self._doc_cache.values())
            while len(self._doc_cache) > 1 and (
                    len(self._doc_cache) > self._CACHE_MAX
                    or total > self._CACHE_MAX_BYTES):
                _old_id, (_rev, _doc, drop) = self._doc_cache.popitem(last=False)
                total -= drop

    def read_doc(self, doc_id: str) -> dict:
        """读版式文档（带跨进程自动失效的内存缓存）。

        文档在库里带 `rev`（写入版本号）：这里每次先做一次**轻查询只取 rev**，
        与缓存上的 rev 不一致（或没有缓存）才重读全量 —— 重解析、脚本工具、
        另一个 worker/实例写完库后，本进程的下一个请求就会自动拿到新数据，
        **不需要重启服务或手动清缓存**。

        schema 1 的老数据（整篇在 `documents.doc`）仍然能读；下一次 `save_doc`
        会自动拆页并清掉旧字段。
        """
        row = self.documents.find_one({"_id": doc_id}, {"rev": 1})
        if not row:
            raise FileNotFoundError(doc_id)
        rev = row.get("rev")
        with self._lock:
            ent = self._doc_cache.get(doc_id)
            if ent and ent[0] == rev:
                self._doc_cache.move_to_end(doc_id)
                return ent[1]
        row = self.documents.find_one(
            {"_id": doc_id},
            {"doc": 1, "meta": 1, "rev": 1, "schema": 1})
        if not row:
            raise FileNotFoundError(doc_id)
        if row.get("schema", 1) < 2:
            doc = row.get("doc")
            if not isinstance(doc, dict):
                raise FileNotFoundError(doc_id)
        else:
            meta = row.get("meta")
            if not isinstance(meta, dict):
                raise FileNotFoundError(doc_id)
            doc = dict(meta)
            doc["pages"] = [r["page"] for r in
                             self.pages.find({"doc": doc_id}, {"page": 1, "_id": 0})
                             .sort("pi", 1)]
        self._cache_put(doc_id, doc, row.get("rev"))
        return doc

    def clear_cache(self, doc_id: str | None = None) -> None:
        with self._lock:
            if doc_id:
                self._doc_cache.pop(doc_id, None)
            else:
                self._doc_cache.clear()

    def doc_slice_meta(self, doc_id: str) -> dict:
        """逐页加载要用的轻量元信息：`page_sizes` / `needs_math`。

        `save_doc` 写入这两个字段，逐页请求只查它们，不用把全篇页数据翻一遍；
        老数据没有就现算一次并回填（`$set` 不碰 `rev`，不会把版式缓存刷掉）。
        """
        row = self.documents.find_one(
            {"_id": doc_id}, {"page_sizes": 1, "needs_math": 1})
        if not row:
            raise FileNotFoundError(doc_id)
        if isinstance(row.get("page_sizes"), list) and row.get("needs_math") is not None:
            return {"page_sizes": row["page_sizes"],
                    "needs_math": bool(row["needs_math"])}
        doc = self.read_doc(doc_id)
        meta = {"page_sizes": doc_page_sizes(doc),
                "needs_math": doc_needs_math(doc)}
        self.documents.update_one({"_id": doc_id}, {"$set": meta})
        return meta

    # ---------------- 参考文献核验缓存 ----------------
    # Agent 导出会把整张参考文献列表联网核验一遍（很慢）。核验结果按
    # 「doc_id + 参考文献指纹」存一份，下次导出直接复用，不再重复打外部接口。
    def get_refcheck(self, doc_id: str) -> dict | None:
        """读该论文上次的参考文献核验结果；没有/损坏时返回 None。"""
        row = self.refcheck.find_one({"_id": doc_id})
        data = (row or {}).get("data")
        return data if isinstance(data, dict) else None

    def set_refcheck(self, doc_id: str, data: dict) -> None:
        self.refcheck.replace_one(
            {"_id": doc_id},
            {"data": data, "at": _now()}, upsert=True)

    def delete_refcheck(self, doc_id: str) -> None:
        self.refcheck.delete_one({"_id": doc_id})

    # ---------------- 参考文献核验结果 ----------------
    # 与 refcheck（导出侧的核验缓存）分开存：这里是阅读页卡片直接用的
    # 「链接 + 信任程度 + 三态状态」，按条目原文指纹逐条对齐（见 ref_verify.py）。
    def get_refverify(self, doc_id: str) -> dict | None:
        row = self.refverify.find_one({"_id": doc_id})
        data = (row or {}).get("data")
        return data if isinstance(data, dict) else None

    def set_refverify(self, doc_id: str, data: dict) -> None:
        self.refverify.replace_one(
            {"_id": doc_id},
            {"data": data, "at": _now()}, upsert=True)

    def delete_refverify(self, doc_id: str) -> None:
        self.refverify.delete_one({"_id": doc_id})

    # ---------------- 标注与笔记 ----------------
    def _highlights_of(self, doc_id: str) -> dict:
        """读一篇论文的高亮（存在 `documents.highlights`）。

        高亮和版式同属这篇论文，放在同一张「论文卡片」里：删论文时自然一起带走，
        不依赖 `highlights` 集合的一对前缀键。

        兼容：早期存在 `highlights` 集合里，这里首次读到会一次性搬进
        `documents.highlights` 并删掉旧数据（`documents` 里字段为 `None`/不存在
        就说明还没搬过；搬到空 dict 也算搬过，之后不再查旧集合）。
        """
        row = self.documents.find_one({"_id": doc_id}, {"highlights": 1})
        hl = (row or {}).get("highlights")
        if isinstance(hl, dict):
            return hl
        legacy = {d["block_id"]: {"color": d.get("color") or "yellow", "at": d.get("at")}
                  for d in self.highlights.find({"doc": doc_id}, {"_id": 0})
                  if d.get("block_id")}
        if row is not None:
            self.documents.update_one({"_id": doc_id}, {"$set": {"highlights": legacy}})
            if legacy:
                self.highlights.delete_many({"doc": doc_id})
        return legacy

    def get_annotations(self, doc_id: str) -> dict:
        hl = self._highlights_of(doc_id)
        # 笔记 id 统一转成字符串：早期/手工插入的文档 _id 可能是 ObjectId，
        # 直接返回会导致 JSON 序列化 500
        note_docs = list(self.notes.find({"doc": doc_id}).sort("created_at", 1))
        notes = [{"id": str(d.get("_id")), "block_id": d.get("block_id"),
                  "text": d.get("text") or "", "by": d.get("by") or "",
                  "created_at": d.get("created_at"), "updated_at": d.get("updated_at")}
                 for d in note_docs if d.get("kind") != "free" and d.get("block_id")]
        free_notes = [{"id": str(d.get("_id")), "title": d.get("title") or "",
                       "text": d.get("text") or "", "by": d.get("by") or "",
                       "created_at": d.get("created_at"), "updated_at": d.get("updated_at")}
                      for d in note_docs if d.get("kind") == "free"]
        return {"highlights": hl, "notes": notes, "free_notes": free_notes}

    def apply_anno(self, doc_id: str, action: str, block_id: str | None = None,
                   color: str | None = None, text: str | None = None,
                   note_id: str | None = None, by: str | None = None,
                   title: str | None = None) -> dict:
        """动作: add_highlight / remove_highlight / add_note / remove_note /
        add_free_note / update_free_note / remove_free_note。

        每个动作都是**单文档**的 upsert/delete（不再整份文件读改写），
        所以并发下不会互相覆盖。`by` = 写这条笔记的账号（共享论文标识作者用）。

        计数（`records.highlights` / `records.notes`）用 `$inc` 只加/减本次实际
        变化的量。原来是先把该篇全部标注读回来数一遍再整份写回：一篇几千条笔记
        时 O(n)，而且两个并发请求各自读到旧值再写回，计数会变成一个错的数字。

        高亮现在存在 `documents.highlights`（`{block_id: {color, at}}`），单个块是
        一个字段，`$set`/`$unset` 就是单字段原子写：不同块并发互不影响。
        """
        d_hl = d_note = 0
        if action == "add_highlight" and block_id:
            val = {"color": color or "yellow", "at": _now()}
            if not _path_safe(block_id):
                # 兜底：block_id 含点号时不能当字段路径，整份读改写
                hl = self._highlights_of(doc_id)
                existed = block_id in hl
                hl[block_id] = val
                self.documents.update_one({"_id": doc_id}, {"$set": {"highlights": hl}})
                if not existed:
                    d_hl = 1
            else:
                # 只在「这个块还没高亮」时才 +1（重复点同一句只算一次）
                res = self.documents.update_one(
                    {"_id": doc_id, f"highlights.{block_id}": {"$exists": False}},
                    {"$set": {f"highlights.{block_id}": val}})
                if res.matched_count:
                    d_hl = 1
                else:
                    self.documents.update_one(
                        {"_id": doc_id}, {"$set": {f"highlights.{block_id}": val}})
        elif action == "remove_highlight" and block_id:
            if not _path_safe(block_id):
                hl = self._highlights_of(doc_id)
                if hl.pop(block_id, None) is not None:
                    self.documents.update_one({"_id": doc_id}, {"$set": {"highlights": hl}})
                    d_hl = -1
            elif self.documents.update_one(
                    {"_id": doc_id}, {"$unset": {f"highlights.{block_id}": ""}}).modified_count:
                d_hl = -1
        elif action == "add_note" and block_id and text is not None:
            fields = {"text": text, "updated_at": _now()}
            if by:                     # 同一句只有一条笔记：改写后归最后写的人
                fields["by"] = by
            # 显式生成字符串 _id（让笔记 id 与本地 JSON 版一致、直接可返回给前端）
            try:
                res = self.notes.update_one(
                    {"doc": doc_id, "block_id": block_id},
                    {"$set": fields,
                     "$setOnInsert": {"_id": _uid(), "created_at": _now()}},
                    upsert=True)
                if res.upserted_id is not None:
                    d_note = 1
            except DuplicateKeyError:
                # 并发插入同一句笔记：退化成更新
                self.notes.update_one({"doc": doc_id, "block_id": block_id},
                                      {"$set": fields})
        elif action == "remove_note" and note_id:
            if self.notes.delete_one(_note_filter(doc_id, note_id, free=False)).deleted_count:
                d_note = -1
        elif action == "add_free_note" and text is not None:
            now = _now()
            note = {"_id": _uid(), "doc": doc_id, "kind": "free",
                    "title": (title or "").strip(), "text": text,
                    "created_at": now, "updated_at": now}
            if by:
                note["by"] = by
            self.notes.insert_one(note)
            d_note = 1
        elif action == "update_free_note" and note_id and text is not None:
            fields = {"title": (title or "").strip(), "text": text, "updated_at": _now()}
            if by:
                fields["by"] = by
            self.notes.update_one(_note_filter(doc_id, note_id, free=True),
                                  {"$set": fields})
        elif action == "remove_free_note" and note_id:
            if self.notes.delete_one(_note_filter(doc_id, note_id, free=True)).deleted_count:
                d_note = -1

        inc = {k: v for k, v in (("highlights", d_hl), ("notes", d_note)) if v}
        if inc:
            self.records.update_one({"_id": doc_id}, {"$inc": inc})
        return self.get_annotations(doc_id)

    # ---------------- 译文（跟着页走） ----------------
    # 译文不再是独立集合：每条挂在所属页的 `doc_pages.tr` 上，形如
    #   {"zh-CN": {"p3b2": {"v": "译文", "h": "<缓存键>"}}}
    # `h` 是「目标语言 + 文本」的哈希（`translate.cache_key`）：上层（`/zh_all`）
    # 仍然拿这个键去匹配块，同时能校验「块文本改过了 → 旧译文不该再用」。
    def get_translations(self, doc_id: str) -> dict:
        """返回 `{缓存键: 译文}`：把该篇所有页、所有语言的译文摊平成一层。"""
        out: dict[str, str] = {}
        for row in self.pages.find({"doc": doc_id}, {"tr": 1, "_id": 0}):
            for per_lang in (row.get("tr") or {}).values():
                for ent in (per_lang or {}).values():
                    if not isinstance(ent, dict):
                        continue
                    h, v = ent.get("h"), ent.get("v")
                    if h and v:
                        out[h] = v
        if out:
            return out
        return self._migrate_translations(doc_id)

    def _migrate_translations(self, doc_id: str) -> dict:
        """把早期 `translations` 集合里的译文搬进 `doc_pages.tr`（首次读时做一次）。

        旧数据只有「缓存键 -> 译文」，没有 block_id，所以只能拿（文本 + 语言）反算
        键去匹配块 —— 就是 `set_translations` 干的事。真的写进页里了才删旧数据，
        免得文档缺失时把唯一的副本丢掉。
        """
        legacy = {d["h"]: d["zh"] for d in
                  self.translations.find({"doc": doc_id}, {"h": 1, "zh": 1})
                  if d.get("h") and d.get("zh")}
        if not legacy:
            return {}
        written = self.set_translations(doc_id, legacy)
        if written:
            self.translations.delete_many({"doc": doc_id})
        return legacy

    def set_translations(self, doc_id: str, items: dict[str, str],
                         lang: str | None = None) -> int:
        """存译文，返回写进页里的条数。

        `items` 是 `{缓存键: 译文}`（与旧接口一致）。键里没有 block_id，所以这里
        读一遍这篇论文的块，按 `translate.cache_key(文本, 语言)` 反查出
        「第几页 + 哪个块」，再 `$set` 到那页的 `tr.<语言>.<block_id>` 上 ——
        单字段原子写，不用整页读改写。

        `lang` 给了就只算这门语言（调用方知道目标语言，比全语言扫描快一个量级）；
        没给就按 `TARGET_LANGS` 全扫一遍（迁移老数据时用，一次性）。
        """
        if not items:
            return 0
        langs = [normalize_lang(lang)] if lang else list(TARGET_LANGS)
        try:
            doc = self.read_doc(doc_id)
        except FileNotFoundError:
            return 0
        # {缓存键: [(语言, 页号, block_id), ...]} —— 同一段文可能出现在多个块上，都要写
        hits: dict[str, list[tuple]] = {}
        for pi, page in enumerate(doc.get("pages") or []):
            if not isinstance(page, dict):
                continue
            copies = page_formula_copies(page)
            for blk in page.get("texts") or []:
                if not isinstance(blk, dict):
                    continue
                bid = str(blk.get("id") or "")
                if not bid or not _path_safe(bid):
                    continue
                # ⚠️ 必须用「带公式」的文本取键：前端送翻译的也是这份（api/translate）
                text = block_copy_text(blk.get("text") or "", copies.get(bid))
                for lg in langs:
                    h = cache_key(text, lg)
                    if h in items:
                        hits.setdefault(h, []).append((lg, pi, bid))
        if not hits:
            return 0
        by_page: dict[tuple, dict] = {}
        for h, places in hits.items():
            for lg, pi, bid in places:
                by_page.setdefault((pi, lg), {})[bid] = {"v": items[h], "h": h}
        for (pi, lg), mapping in by_page.items():
            self.pages.update_one(
                {"_id": _page_id(doc_id, pi)},
                {"$set": {f"tr.{lg}.{bid}": ent for bid, ent in mapping.items()}})
        return len(hits)

    # ---------------- 所选句译文卡片（跨刷新/重新登录保留） ----------------
    def get_seltrans(self, doc_id: str) -> list[dict]:
        return [{"key": d.get("key"), "item_id": d.get("item_id"),
                 "si_from": d.get("si_from"), "text": d.get("text"),
                 "lang": d.get("lang"),
                 "created_at": d.get("created_at")}
                for d in self.seltrans.find({"doc": doc_id}).sort("created_at", 1)]

    def add_seltrans(self, doc_id: str, card: dict) -> list[dict]:
        key = card["key"]
        self.seltrans.replace_one(
            {"_id": _key(doc_id, key)},
            {"_id": _key(doc_id, key), "doc": doc_id, "key": key,
             "item_id": card.get("item_id"), "si_from": card.get("si_from") or 0,
             "text": card.get("text") or "",
             "lang": card.get("lang"),
             "created_at": card.get("created_at") or _now()},
            upsert=True)
        return self.get_seltrans(doc_id)

    def del_seltrans(self, doc_id: str, key: str) -> list[dict]:
        self.seltrans.delete_one({"_id": _key(doc_id, key)})
        return self.get_seltrans(doc_id)

    def clear_seltrans(self, doc_id: str) -> list[dict]:
        self.seltrans.delete_many({"doc": doc_id})
        return []

    # ---------------- 迁移用（tools/migrate_to_mongo.py） ----------------
    def import_annotations(self, doc_id: str, anno: dict) -> None:
        """整体导入本地 JSON 的 annotations 结构（注释 id 保留，前端链接不会失效）。"""
        self.notes.delete_many({"doc": doc_id})
        hl = {block_id: {"color": (h or {}).get("color") or "yellow",
                         "at": (h or {}).get("at")}
              for block_id, h in (anno.get("highlights") or {}).items() if block_id}
        self.documents.update_one({"_id": doc_id}, {"$set": {"highlights": hl}},
                                  upsert=True)
        self.highlights.delete_many({"doc": doc_id})      # 清掉老集合里同名论文的残留
        for n in (anno.get("notes") or []):
            if not n.get("block_id"):
                continue
            note_id = n.get("id") or _uid()
            self.notes.replace_one(
                {"_id": note_id},
                {"_id": note_id, "doc": doc_id, "block_id": n["block_id"],
                 "text": n.get("text") or "", "by": n.get("by") or "",
                 "created_at": n.get("created_at"),
                 "updated_at": n.get("updated_at")},
                upsert=True)
        for n in (anno.get("free_notes") or []):
            note_id = n.get("id") or _uid()
            self.notes.replace_one(
                {"_id": note_id},
                {"_id": note_id, "doc": doc_id, "kind": "free",
                 "title": n.get("title") or "", "text": n.get("text") or "",
                 "by": n.get("by") or "", "created_at": n.get("created_at"),
                 "updated_at": n.get("updated_at")},
                upsert=True)
        self.update_record(doc_id, highlights=len(anno.get("highlights") or {}),
                           notes=len(anno.get("notes") or []) + len(anno.get("free_notes") or []))


class MongoAuthBackend:
    """账号与会话的 MongoDB 后端（供 `auth.AuthStore` 使用）。"""

    name = "mongo"

    def __init__(self, mongo=None):
        self.m = mongo or default_mongo
        db = self.m.db()
        self.users = db["users"]
        self.sessions = db["sessions"]
        # transfer key：与账号集合同一时间建好（create_index 会让空集合也真实存在），
        # 文档结构：{_id: 用户名(小写), username, keys: [{id, name, key_hash,
        #            key_masked, created_at, last_used_at, uses}]} —— 只存摘要，不存明文。
        self.transfer = db["transfer_keys"]
        self.users.create_index([("username", 1)])
        # 索引名与网关（agent_comm_service）显式建的那条**保持一致**：同一 key 模式
        # 用不同名字再建会抛 code 85，老库里两种命名都可能存在，所以用 _ensure_index
        _ensure_index(self.transfer,
                      [(f"keys.{keydigest.KEY_HASH_FIELD}", 1)], name="keys_key_hash")
        # 旧索引保留：过渡期还要按明文 `keys.key` 查老记录（命中后懒迁移成摘要）
        _ensure_index(self.transfer, [("keys.key", 1)])
        # TTL：会话按 expires_at 自动清理（代码里也会显式校验过期）
        try:
            self.sessions.create_index("expire_at", expireAfterSeconds=0)
        except Exception:
            pass

    # ---------------- 账号 ----------------
    def users_count(self) -> int:
        return self.users.count_documents({})

    def users_all(self) -> list[dict]:
        return list(self.users.find({}, {"_id": 0}))

    def user_get(self, key: str) -> dict | None:
        return self.users.find_one({"_id": key}, {"_id": 0})

    def user_put(self, key: str, rec: dict) -> None:
        try:
            self.users.replace_one({"_id": key}, dict(rec), upsert=True)
        except DuplicateKeyError as exc:
            raise RuntimeError(f"用户名冲突：{key}") from exc

    def user_delete(self, key: str) -> bool:
        return self.users.delete_one({"_id": key}).deleted_count > 0

    # ---------------- transfer key（_id = 用户名小写） ----------------
    def transfer_list(self, username: str) -> list[dict]:
        doc = self.transfer.find_one({"_id": (username or "").strip().lower()}) or {}
        return [dict(k) for k in (doc.get("keys") or [])]

    def transfer_add(self, username: str, rec: dict) -> list[dict]:
        key = (username or "").strip().lower()
        self.transfer.update_one(
            {"_id": key},
            {"$setOnInsert": {"username": username},
             "$push": {"keys": dict(rec)}},
            upsert=True)
        return self.transfer_list(username)

    def transfer_remove(self, username: str, key_id: str) -> list[dict]:
        key = (username or "").strip().lower()
        self.transfer.update_one({"_id": key},
                                 {"$pull": {"keys": {"id": key_id}}})
        return self.transfer_list(username)

    def transfer_find(self, token: str) -> dict | None:
        token = (token or "").strip()
        digest = keydigest.key_digest(token)
        if not digest:
            return None
        doc = self.transfer.find_one({f"keys.{keydigest.KEY_HASH_FIELD}": digest},
                                     {"username": 1, "keys.$": 1})
        if not doc:
            # 过渡期：库里还有早期明文记录。命中后立刻就地改写成摘要。
            doc = self.transfer.find_one({"keys.key": token}, {"username": 1, "keys.$": 1})
            if not doc:
                return None
            self.transfer.update_one(
                {"_id": doc["_id"], "keys.key": token},
                {"$set": {"keys.$[k].key_hash": digest,
                          "keys.$[k].key_masked": keydigest.key_masked(token)},
                 "$unset": {"keys.$[k].key": ""}},
                array_filters=[{"k.key": token}],
            )
        one = {k: v for k, v in (doc.get("keys") or [{}])[0].items() if k != "key"}
        one["username"] = doc.get("username") or doc.get("_id") or ""
        return one

    def transfer_touch(self, token: str) -> None:
        """记一次使用（用途计数 + 最后使用时间）。

        拆成两次定向 update：`$or` 里的条件配合位置操作符 `$` 在不同 MongoDB
        版本上定位行为不一致（部分版本直接报错），而这里本来就能分开写。
        """
        token = (token or "").strip()
        if not token:
            return
        inc = {"$inc": {"keys.$.uses": 1}, "$set": {"keys.$.last_used_at": _now()}}
        digest = keydigest.key_digest(token)
        if digest and self.transfer.update_one(
                {f"keys.{keydigest.KEY_HASH_FIELD}": digest}, inc).matched_count:
            return
        # 过渡期：老记录存的还是明文 key
        self.transfer.update_one({"keys.key": token}, inc)

    def transfer_drop_user(self, username: str) -> None:
        self.transfer.delete_one({"_id": (username or "").strip().lower()})

    # ---------------- 会话 ----------------
    def session_get(self, token: str) -> dict | None:
        return self.sessions.find_one({"_id": token}, {"_id": 0})

    def session_put(self, token: str, rec: dict) -> None:
        doc = dict(rec)
        exp = _parse_dt(rec.get("expires_at"))
        if exp:
            doc["expire_at"] = exp        # TTL 索引用
        self.sessions.replace_one({"_id": token}, doc, upsert=True)

    def session_delete(self, token: str) -> None:
        self.sessions.delete_one({"_id": token})

    def sessions_prune(self, now_iso: str) -> None:
        now = _parse_dt(now_iso) or datetime.now()
        self.sessions.delete_many({"expire_at": {"$lte": now}})

    def sessions_delete_user(self, username: str, keep_token: str | None = None) -> None:
        """改密后清掉该用户的其它会话（`keep_token` 是当前这次请求的会话，保留）。"""
        q: dict = {"username": username}
        if keep_token:
            q["_id"] = {"$ne": keep_token}
        self.sessions.delete_many(q)


class MongoSettingsBackend:
    """**旧版**的“全局一份” LLM 配置（`settings` 集合 `_id="llm"`）。

    现在 LLM 配置按账号存在 `users.prefs.llm`，这个后端只用于升级时读一次旧值
    （见 `settings.SettingsStore.adopt_legacy()`），不再写入。
    """

    name = "mongo"
    _ID = "llm"

    def __init__(self, mongo=None):
        self.m = mongo or default_mongo
        self.col = self.m.db()["settings"]

    def load(self) -> dict:
        doc = self.col.find_one({"_id": self._ID}) or {}
        doc.pop("_id", None)
        return doc

    def save(self, data: dict) -> None:
        self.col.replace_one({"_id": self._ID}, dict(data), upsert=True)

    def exists(self) -> bool:
        return self.col.count_documents({"_id": self._ID}, limit=1) > 0
