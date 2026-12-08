"""模块三 · 论文阅读记录

管理每篇论文的元数据/阅读进度/标注/笔记/译文缓存与插图。
全部以 JSON 落盘在 data/ 目录，轻量且易于查看（**回退模式**的布局）：
  data/records.json            论文阅读记录列表(元数据，带 owner 归属账号)
  data/reading.json            阅读进度(一篇论文 × 一个账号一条)
  data/docs/<id>/doc.json      版式文档数据
  data/docs/<id>/images/       抽取图片
  data/docs/<id>/annotations.json  标注(高亮+笔记)
  data/docs/<id>/translations.json 译文缓存(「目标语言+文本」哈希 -> 译文)
  data/docs/<id>/seltrans.json     “所选句译文”卡片(带目标语言 lang)

默认后端是 MongoDB（`mongo_store.py`）：那边插图与其它数据一样存库（GridFS），
只有回退到这个 JSON 实现时插图才落在 `images/` 目录里。

论文按 **owner（账号）隔离**：`list_by_owner()` 只返回该账号的论文；
标注/笔记/译文/图片都挂在 doc_id 下，所以只要卡住“论文能不能看”就自然隔离了。

记录里还有一个与多用户相关的字段：
  `shared`    共享名单 `[{user, perm, by, at}]`（perm = `read` 只读 / `write` 可写）

**阅读进度不再放在记录里**：`records` 顶层（所有者）与 `records.reading`
（被共享者）是升级前的老结构，现在按「一篇论文 × 一个账号」单独存
（MongoDB 是 `reading` 集合，JSON 回退是 `data/reading.json`），见
`Store.get_reading()` / `MongoStore.get_reading()`。`reading_of()` 只用来读老结构，
供首次读取时懒迁移。权限判定用本模块的 `perm_of()`，两个存储后端共用同一套规则。
笔记里带 `by`（写它的账号）；共享论文里前端据此标识「谁写的」，规则见
`anno_with_authors()` —— **没共享给别人时不下发 `by`**。
"""
from __future__ import annotations

import json
import re
import shutil
import threading
import uuid
from datetime import datetime
from pathlib import Path


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _uid(n: int = 8) -> str:
    return uuid.uuid4().hex[:n]


SHARE_PERMS = ("read", "write")        # 共享权限：只读 / 可写

# 阅读状态跟着**人**走：一篇论文 × 一个账号一条（见 `Store.get_reading()` /
# `MongoStore.get_reading()`）。
# `last_pos` 是**精确的阅读位置**（`{pi, ratio}` = 第几页 + 页内比例，
# `{pi:-1, fromBottom}` = 已经滚到文末 AI 面板），与 `last_page`（只记最远那一页）
# 互补：老数据没有它时前端退回按页码定位。
READING_KEYS = ("last_page", "progress", "status", "last_read_at", "last_pos")


def owner_of(rec: dict) -> str:
    """论文归属账号；历史数据没有 owner 时返回空串。"""
    return ((rec or {}).get("owner") or "").strip()


def shared_entries(rec: dict) -> list[dict]:
    """论文的共享名单（`[{user, perm, by, at}]`），顺手把脏数据滤掉。"""
    out: list[dict] = []
    for s in (rec or {}).get("shared") or []:
        if not isinstance(s, dict):
            continue
        name = str(s.get("user") or "").strip()
        if not name:
            continue
        out.append({"user": name,
                    "perm": "write" if str(s.get("perm") or "").lower() == "write" else "read",
                    "by": str(s.get("by") or "").strip(),
                    "at": s.get("at") or ""})
    return out


def perm_of(rec: dict, username: str) -> str:
    """`username` 对这篇论文的权限：`owner` / `write` / `read` / `""`（没有权限）。"""
    if not rec or not username:
        return ""
    if owner_of(rec) == username:
        return "owner"
    for s in shared_entries(rec):
        if s["user"] == username:
            return s["perm"]
    return ""


def reading_key(doc_id: str, username: str) -> str:
    """阅读进度文档的键（一篇论文 × 一个账号）。"""
    return f"{doc_id}|{username}"


def _fill_reading(row: dict | None) -> dict:
    """把一条阅读进度补齐成固定字段（没读过的项为 None）。"""
    base = row if isinstance(row, dict) else {}
    return {k: base.get(k) for k in READING_KEYS}


def _has_reading(reading: dict | None) -> bool:
    """这条进度有没有实际内容（全是 None 就等于没读过）。"""
    return any(v is not None for v in (reading or {}).values())


def reading_of(rec: dict, username: str) -> dict:
    """从**老结构**里读阅读状态（仅供懒迁移 / 回退，新数据请用 `store.get_reading`）。

    升级前：所有者的进度在记录顶层；被共享者的在 `reading.<用户名>` 里。
    """
    base = (rec or {}) if owner_of(rec) == username else \
        ((rec or {}).get("reading") or {}).get(username) or {}
    return _fill_reading(base)


_MATH_CMD_RE = re.compile(r"\\[A-Za-z]{2,}")


def doc_needs_math(doc: dict) -> bool:
    """全文有没有需要 KaTeX 排版的东西（与前端 `r2-math.js::docNeedsMath` 同口径）。

    逐页加载时前端只看得到首页那几页，靠它才知道要不要提前把 KaTeX 拉起来。
    宁可多判（多加载一次 KaTeX 只是慢一点），不能漏判（漏了后加载的页里公式
    会先显示成 LaTeX 源码，要等一次整篇重绘才出图）。

    结果由 `save_doc` 存进 `documents.needs_math`，逐页请求直接读，
    不用把全篇文本每个请求重扫一遍。
    """
    for pg in doc.get("pages") or []:
        if not isinstance(pg, dict):
            continue
        for box in pg.get("formula_boxes") or []:
            if isinstance(box, dict) and str(box.get("latex") or "").strip():
                return True
        for t in pg.get("texts") or []:
            if not isinstance(t, dict):
                continue
            if str(t.get("latex") or "").strip():
                return True
            if t.get("math"):
                return True
            html = t.get("html") or ""
            if "<math" in html:
                return True
            if "<table" in html and _MATH_CMD_RE.search(html):
                return True
            text = t.get("text") or ""
            if "\\(" in text or "$$" in text or "$" in text:
                return True
    return False


def doc_page_sizes(doc: dict) -> list[dict]:
    """所有页的 `{w, h}`（很轻，给前端占位页算宽高用）。"""
    return [{"w": p.get("w"), "h": p.get("h")}
            for p in doc.get("pages") or [] if isinstance(p, dict)]


def note_author(rec: dict, note: dict) -> str:
    """一条笔记是谁写的。

    老笔记（这条规则之前写的）没有 `by`，算**论文所有者**的：那时候要么只有所有者
    能写，要么还没共享给别人。有 `by` 就用它 —— 同一句只能存一条笔记，被共享的人
    改写后 `by` 跟着内容走（谁最后写就是谁写的）。
    """
    return str((note or {}).get("by") or "").strip() or owner_of(rec)


def anno_with_authors(anno: dict, rec: dict) -> dict:
    """把笔记的作者补上，供前端在**共享论文**里标识「这条笔记是谁写的」。

    规则只在服务端这一处：
      * 论文**有共享名单**时，每条笔记都带 `by`（无记录的算所有者的）；
      * **没共享**给别人时把 `by` 摘掉 —— 那种情况下只有自己能看，标了也没意义，
        前端见不到字段就自然不显示。
    """
    out = dict(anno or {})
    shared = bool(shared_entries(rec))
    for field in ("notes", "free_notes"):
        notes = out.get(field)
        if not isinstance(notes, list):
            continue
        if not shared:
            out[field] = [{k: v for k, v in n.items() if k != "by"}
                          if isinstance(n, dict) else n for n in notes]
        else:
            out[field] = [dict(n, by=note_author(rec, n)) if isinstance(n, dict) else n
                          for n in notes]
    return out


class Store:
    backend_name = "json"
    images_in_db = False          # 回退模式：图片依旧是磁盘文件（见 images_dir）

    def __init__(self, data_dir: Path | str):
        self.root = Path(data_dir)
        self.root.mkdir(parents=True, exist_ok=True)
        self.records_file = self.root / "records.json"
        # 阅读进度单独一份：高频写，不想和记录列表抢同一个文件
        self.reading_file = self.root / "reading.json"
        self._lock = threading.Lock()
        self._reading_lock = threading.RLock()
        # {doc_id: (mtime_ns, doc)} —— 按文件 mtime 自动失效（见 save_doc/read_doc）
        self._doc_cache: dict[str, tuple] = {}
        if not self.records_file.exists():
            self._write_records([])

    # ---------------- 路径 ----------------
    def doc_dir(self, doc_id: str) -> Path:
        return self.root / "docs" / doc_id

    def doc_file(self, doc_id: str) -> Path:
        return self.doc_dir(doc_id) / "doc.json"

    def images_dir(self, doc_id: str) -> Path:
        return self.doc_dir(doc_id) / "images"

    def anno_file(self, doc_id: str) -> Path:
        return self.doc_dir(doc_id) / "annotations.json"

    def trans_file(self, doc_id: str) -> Path:
        return self.doc_dir(doc_id) / "translations.json"

    def seltrans_file(self, doc_id: str) -> Path:
        return self.doc_dir(doc_id) / "seltrans.json"

    def refcheck_file(self, doc_id: str) -> Path:
        """**已废弃**：老版本导出侧的核验缓存（见 `agents/skills/note_out.py`）。

        现在阅读页与导出共用 `refverify` 一份结果；这个文件只在首次读到时作为
        迁移来源（`ref_verify.load_records`），不再写入。
        """
        return self.root / "refcheck" / f"{doc_id}.json"

    def refverify_file(self, doc_id: str) -> Path:
        """参考文献核验结果（链接 / 信任程度 / 状态，见 `ref_verify.py`）。"""
        return self.root / "refverify" / f"{doc_id}.json"

    # ---------------- 阅读记录(records.json) ----------------
    def _read_records(self) -> list[dict]:
        with self._lock:
            try:
                return json.loads(self.records_file.read_text(encoding="utf-8"))
            except Exception:
                return []

    def _write_records(self, rows: list[dict]) -> None:
        with self._lock:
            self.records_file.write_text(
                json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")

    def ensure_record(self, meta: dict) -> None:
        """新建记录；**已存在则不覆盖**（与 `MongoStore.ensure_record` 一致）。

        原来是删掉重加：同一个 doc_id 重新上传/重解析时，进度、共享名单、标注
        计数、后加的新字段全被清空。解析结果的变化由 `converter` 显式
        `update_record` 去写，不该靠“整体覆盖”来同步。
        """
        rows = self._read_records()
        for r in rows:
            if r.get("id") == meta["id"]:
                # 升级到“按账号隔离”之前的历史论文没有 owner：只补空值
                if not owner_of(r) and (meta.get("owner") or "").strip():
                    r["owner"] = meta["owner"]
                    self._write_records(rows)
                return
        rows.append(dict(meta))
        self._write_records(rows)

    def list_records(self) -> list[dict]:
        rows = self._read_records()
        rows.sort(key=lambda r: r.get("last_read_at") or r.get("created_at") or "", reverse=True)
        return rows

    def list_by_owner(self, owner: str | None = None) -> list[dict]:
        """某个账号的论文列表（`owner=None` = 全部，管理/迁移用）。"""
        rows = self._read_records()
        if owner is not None:
            rows = [r for r in rows if owner_of(r) == owner]
        rows.sort(key=lambda r: r.get("last_read_at") or r.get("created_at") or "", reverse=True)
        return rows

    def list_for_user(self, username: str) -> list[dict]:
        """某个账号**能看到的**论文：自己上传的 + 别人共享给他的。"""
        rows = [r for r in self._read_records() if perm_of(r, username)]
        readings = self.readings_for_user(username)
        rows.sort(key=lambda r: ((readings.get(r.get("id")) or {}).get("last_read_at")
                                 or r.get("created_at") or ""), reverse=True)
        return rows

    def adopt_orphans(self, owner: str) -> int:
        """把没有 owner 的历史论文归给指定账号（升级到“按账号隔离”后跑一次）。"""
        rows = self._read_records()
        n = 0
        for r in rows:
            if not owner_of(r):
                r["owner"] = owner
                n += 1
        if n:
            self._write_records(rows)
        return n

    def purge_owner(self, owner: str) -> int:
        """删掉某账号的全部论文（含标注/笔记/译文/图片目录），返回篇数。"""
        mine = self.list_by_owner(owner)
        for r in mine:
            self.delete(r["id"])
        return len(mine)

    def get_record(self, doc_id: str) -> dict | None:
        for r in self._read_records():
            if r.get("id") == doc_id:
                return r
        return None

    def update_record(self, doc_id: str, **fields) -> dict | None:
        rows = self._read_records()
        for r in rows:
            if r.get("id") == doc_id:
                r.update(fields)
                self._write_records(rows)
                return r
        return None

    # ---------------- 阅读进度（reading.json） ----------------
    # 与记录分开存：进度是「一篇 × 一人」的高频写数据，放回 records 会跟元数据
    # 抢同一个文档（并发覆盖、列表还得把别人的进度一起读出来）。
    # 接口与 `MongoStore` 保持一致，上层不用为两个后端分叉。
    def _read_readings_unlocked(self) -> dict:
        try:
            data = json.loads(self.reading_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _write_readings_unlocked(self, data: dict) -> None:
        self.reading_file.parent.mkdir(parents=True, exist_ok=True)
        self.reading_file.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def readings_for_user(self, username: str) -> dict[str, dict]:
        """某个账号在所有论文上的阅读进度 `{doc_id: reading}`（列表排序用）。"""
        out: dict[str, dict] = {}
        with self._reading_lock:
            data = self._read_readings_unlocked()
        for doc_id, per in data.items():
            if isinstance(per, dict) and isinstance(per.get(username), dict):
                out[doc_id] = _fill_reading(per[username])
        # 老结构兜底：records 顶层（所有者）/ reading.<用户名>（被共享者）
        for rec in self._read_records():
            doc_id = rec.get("id")
            if not doc_id or doc_id in out:
                continue
            legacy = reading_of(rec, username)
            if _has_reading(legacy):
                out[doc_id] = legacy
                self.set_reading(doc_id, username,
                                 {k: v for k, v in legacy.items() if v is not None})
        return out

    def get_reading(self, doc_id: str, username: str) -> dict:
        """某人在某篇上的阅读进度（没有就返回全 None；老数据顺手迁进 reading.json）。"""
        with self._reading_lock:
            per = (self._read_readings_unlocked().get(doc_id) or {})
        row = per.get(username) if isinstance(per, dict) else None
        if isinstance(row, dict):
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
        with self._reading_lock:
            data = self._read_readings_unlocked()
            per = data.get(doc_id)
            if not isinstance(per, dict):
                per = data[doc_id] = {}
            one = per.get(username)
            one = dict(one) if isinstance(one, dict) else {}
            one.update(patch)
            per[username] = one
            self._write_readings_unlocked(data)
        return _fill_reading(one)

    def delete_reading(self, doc_id: str, username: str) -> None:
        with self._reading_lock:
            data = self._read_readings_unlocked()
            per = data.get(doc_id)
            if not isinstance(per, dict):
                return
            per.pop(username, None)
            if per:
                data[doc_id] = per
            else:
                data.pop(doc_id, None)
            self._write_readings_unlocked(data)

    def delete_readings_for_doc(self, doc_id: str) -> None:
        with self._reading_lock:
            data = self._read_readings_unlocked()
            if data.pop(doc_id, None) is not None:
                self._write_readings_unlocked(data)

    def purge_user_links(self, username: str) -> int:
        """账号被删除后清掉它在**别人论文**上的残留：共享名单 + 阅读进度。

        删账号只删“自己名下”的论文；别人论文的 `shared` 名单与 `reading.<他>`
        不会跟着消失，同名新账号注册后会继承这些权限/进度。返回涉及的论文数。
        """
        name = (username or "").strip()
        if not name:
            return 0
        n = 0
        rows = self._read_records()
        for r in rows:
            shared = r.get("shared")
            if isinstance(shared, list):
                kept = [s for s in shared if (s or {}).get("user") != name]
                if len(kept) != len(shared):
                    r["shared"] = kept
                    n += 1
            legacy = r.get("reading")
            if isinstance(legacy, dict) and name in legacy:
                legacy.pop(name, None)
                n += 1
        if n:
            self._write_records(rows)
        with self._reading_lock:
            data = self._read_readings_unlocked()
            changed = False
            for doc_id, per in list(data.items()):
                if isinstance(per, dict) and per.pop(name, None) is not None:
                    changed = True
                    if not per:
                        data.pop(doc_id, None)
            if changed:
                self._write_readings_unlocked(data)
        return n

    def doc_slice_meta(self, doc_id: str) -> dict:
        """逐页加载要用的轻量元信息（JSON 版按需现算，不额外落盘）。"""
        doc = self.read_doc(doc_id)
        return {"page_sizes": doc_page_sizes(doc),
                "needs_math": doc_needs_math(doc)}

    def delete(self, doc_id: str) -> None:
        rows = [r for r in self._read_records() if r.get("id") != doc_id]
        self._write_records(rows)
        self._doc_cache.pop(doc_id, None)
        self.delete_readings_for_doc(doc_id)
        if self.doc_dir(doc_id).exists():
            shutil.rmtree(self.doc_dir(doc_id), ignore_errors=True)
        self.delete_refcheck(doc_id)
        self.delete_refverify(doc_id)

    # ---------------- 图片 ----------------
    # 接口与 `MongoStore` 对齐（那边存 GridFS，这边落盘）：`converter` 与
    # `/api/doc/{id}/img/{fname}` 用同一套调用，不用为两种后端分叉。
    def put_images(self, doc_id: str, src_dir: Path | str) -> int:
        """把 `src_dir` 里的图片收入这篇论文（返回张数）。"""
        src = Path(src_dir)
        if not src.exists():
            return 0
        dst = self.images_dir(doc_id)
        dst.mkdir(parents=True, exist_ok=True)
        n = 0
        for f in sorted(src.iterdir()):
            if f.is_file():
                shutil.copyfile(f, dst / f.name)
                n += 1
        return n

    def get_image(self, doc_id: str, fname: str) -> bytes | None:
        f = self.images_dir(doc_id) / fname
        return f.read_bytes() if f.exists() else None

    def list_images(self, doc_id: str) -> list[str]:
        d = self.images_dir(doc_id)
        if not d.exists():
            return []
        return sorted(p.name for p in d.iterdir() if p.is_file())

    def delete_images(self, doc_id: str) -> int:
        d = self.images_dir(doc_id)
        if not d.exists():
            return 0
        n = sum(1 for p in d.iterdir() if p.is_file())
        shutil.rmtree(d, ignore_errors=True)
        return n

    # ---------------- 版式文档 ----------------
    def save_doc(self, doc_id: str, doc: dict) -> None:
        f = self.doc_file(doc_id)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        self._doc_cache[doc_id] = (f.stat().st_mtime_ns, doc)

    def read_doc(self, doc_id: str) -> dict:
        """读版式文档（带按文件 mtime 自动失效的内存缓存）。

        与 MongoStore.read_doc 是同一机制（那边用 rev）：每次先 stat 文件的
        mtime，与缓存条目不一致（或没有缓存）就重新读盘 —— 别的进程（重解析、
        脚本工具）写完文件后，本进程下一个请求自动看到新数据，不用重启服务。
        """
        f = self.doc_file(doc_id)
        try:
            mtime = f.stat().st_mtime_ns
        except OSError:
            raise FileNotFoundError(doc_id)
        ent = self._doc_cache.get(doc_id)
        if ent and ent[0] == mtime:
            return ent[1]
        doc = json.loads(f.read_text(encoding="utf-8"))
        self._doc_cache[doc_id] = (mtime, doc)
        return doc

    def clear_cache(self, doc_id: str) -> None:
        self._doc_cache.pop(doc_id, None)

    # ---------------- 标注与笔记 ----------------
    def _read_json(self, path: Path, default):
        if not path.exists():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return default

    def _write_json(self, path: Path, data) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---------------- 参考文献核验缓存（旧版，只读迁移） ----------------
    # 老版本导出会把整张参考文献列表联网核验一遍，结果按「doc_id + 指纹」存在这里。
    # 现在阅读页与导出共用 `refverify` 一份结果，这里只用于迁移旧数据。
    def get_refcheck(self, doc_id: str) -> dict | None:
        """读旧版导出缓存（迁移用）；没有/损坏时返回 None。"""
        data = self._read_json(self.refcheck_file(doc_id), None)
        return data if isinstance(data, dict) else None

    def set_refcheck(self, doc_id: str, data: dict) -> None:
        self._write_json(self.refcheck_file(doc_id), data)

    def delete_refcheck(self, doc_id: str) -> None:
        try:
            self.refcheck_file(doc_id).unlink(missing_ok=True)
        except Exception:
            pass

    # ---------------- 参考文献核验结果 ----------------
    # 与 refcheck（导出侧的联网核验缓存）分开存：这里是**阅读页卡片**直接用的
    # 「链接 + 信任程度 + 三态状态」，按条目原文指纹逐条对齐（见 ref_verify.py）。
    def get_refverify(self, doc_id: str) -> dict | None:
        data = self._read_json(self.refverify_file(doc_id), None)
        return data if isinstance(data, dict) else None

    def set_refverify(self, doc_id: str, data: dict) -> None:
        self._write_json(self.refverify_file(doc_id), data)

    def delete_refverify(self, doc_id: str) -> None:
        try:
            self.refverify_file(doc_id).unlink(missing_ok=True)
        except Exception:
            pass

    def get_annotations(self, doc_id: str) -> dict:
        anno = self._read_json(self.anno_file(doc_id),
                               {"highlights": {}, "notes": [], "free_notes": []})
        anno.setdefault("highlights", {})
        anno.setdefault("notes", [])
        anno.setdefault("free_notes", [])
        return anno

    def get_translations(self, doc_id: str) -> dict:
        return self._read_json(self.trans_file(doc_id), {})

    def set_translations(self, doc_id: str, items: dict[str, str],
                         lang: str | None = None) -> int:
        """写译文缓存（JSON 版仍是一篇一个文件）。

        `lang` 只为与 `MongoStore.set_translations` 保持签名一致（Mongo 版要把译文
        落到具体页里，需要知道语言）；JSON 版的键本身已含语言信息，这里用不到。
        """
        cache = self.get_translations(doc_id)
        cache.update(items)
        self._write_json(self.trans_file(doc_id), cache)
        return len(items)

    # ---------------- 所选句译文卡片（跨刷新/重新登录保留） ----------------
    def get_seltrans(self, doc_id: str) -> list[dict]:
        rows = self._read_json(self.seltrans_file(doc_id), [])
        return rows if isinstance(rows, list) else []

    def add_seltrans(self, doc_id: str, card: dict) -> list[dict]:
        rows = [r for r in self.get_seltrans(doc_id) if r.get("key") != card["key"]]
        rows.append({**card, "created_at": card.get("created_at") or _now()})
        self._write_json(self.seltrans_file(doc_id), rows)
        return rows

    def del_seltrans(self, doc_id: str, key: str) -> list[dict]:
        rows = [r for r in self.get_seltrans(doc_id) if r.get("key") != key]
        self._write_json(self.seltrans_file(doc_id), rows)
        return rows

    def clear_seltrans(self, doc_id: str) -> list[dict]:
        self.seltrans_file(doc_id).unlink(missing_ok=True)
        return []

    def apply_anno(self, doc_id: str, action: str, block_id: str | None = None,
                   color: str | None = None, text: str | None = None,
                   note_id: str | None = None, by: str | None = None,
                   title: str | None = None) -> dict:
        """返回更新后的 annotations。动作:
          add_highlight / remove_highlight / add_note / remove_note /
          add_free_note / update_free_note / remove_free_note

        `by` = 写这条笔记的账号（共享论文里要标识「谁写的」，见 `anno_with_authors`）。
        """
        anno = self.get_annotations(doc_id)
        hl = anno.setdefault("highlights", {})
        notes = anno.setdefault("notes", [])
        free_notes = anno.setdefault("free_notes", [])

        if action == "add_highlight" and block_id:
            hl[block_id] = {"color": color or "yellow", "at": _now()}
        elif action == "remove_highlight" and block_id:
            hl.pop(block_id, None)
        elif action == "add_note" and block_id and text is not None:
            existing = next((n for n in notes if n.get("block_id") == block_id), None)
            if existing:
                existing["text"] = text
                existing["updated_at"] = _now()
                if by:                 # 同一句只有一条笔记：改写后归最后写的人
                    existing["by"] = by
            else:
                note = {"id": _uid(), "block_id": block_id, "text": text,
                        "created_at": _now(), "updated_at": _now()}
                if by:
                    note["by"] = by
                notes.append(note)
        elif action == "remove_note" and note_id:
            anno["notes"] = [n for n in notes if n.get("id") != note_id]
        elif action == "add_free_note" and text is not None:
            now = _now()
            note = {"id": _uid(), "title": (title or "").strip(), "text": text,
                    "created_at": now, "updated_at": now}
            if by:
                note["by"] = by
            free_notes.append(note)
        elif action == "update_free_note" and note_id and text is not None:
            existing = next((n for n in free_notes if n.get("id") == note_id), None)
            if existing:
                existing["title"] = (title or "").strip()
                existing["text"] = text
                existing["updated_at"] = _now()
                if by:
                    existing["by"] = by
        elif action == "remove_free_note" and note_id:
            anno["free_notes"] = [n for n in free_notes if n.get("id") != note_id]

        self._write_json(self.anno_file(doc_id), anno)
        self.update_record(doc_id,
                           highlights=len(anno["highlights"]),
                           notes=len(anno["notes"]) + len(anno["free_notes"]))
        return anno
