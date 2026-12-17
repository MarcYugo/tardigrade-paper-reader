"""论文本身：上传转换、原地重解析、阅读数据、改名、插图、引用与删除。"""
from __future__ import annotations

import logging
import re
import uuid

from pathlib import Path

from fastapi import APIRouter, Body, File, HTTPException, Request, UploadFile
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool

from ... import converter, pdf_refs as refs_mod
from ...notes_out import ref_verify as ref_verify_mod
from .. import parser_config, runtime
from ..config import DATA_DIR
from ..deps import doc_access, require_doc, require_user
from ..factories import llm_for_async
from ..views import doc_slice, doc_view
from .settings import scholar_agent_config


_IMG_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
             ".webp": "image/webp", ".gif": "image/gif"}

router = APIRouter()
log = logging.getLogger("uvicorn.error")


@router.post("/api/convert")
async def api_convert(request: Request, file: UploadFile = File(...)):
    user = require_user(request)
    name = file.filename or "paper.pdf"
    if not name.lower().endswith(".pdf"):
        raise HTTPException(400, "请上传 PDF 文件")
    doc_id = uuid.uuid4().hex
    tmp_dir = DATA_DIR / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp = tmp_dir / f"{doc_id}.pdf"
    tmp.write_bytes(await file.read())
    try:
        meta = await run_in_threadpool(converter.convert, runtime.store, doc_id, tmp, name,
                                       user["username"],
                                       parser_config.options_for(user["username"]))
    except Exception as exc:
        runtime.store.delete(doc_id)
        raise HTTPException(400, f"转换失败：{exc}") from exc
    finally:
        tmp.unlink(missing_ok=True)
    return meta


@router.post("/api/doc/{doc_id}/reparse")
async def api_doc_reparse(request: Request, doc_id: str,
                          file: UploadFile = File(...)):
    """用**这一篇的原始 PDF** 原地重解析版式数据。

    解析器升级（换后端 / 补公式 / 调 DPI）后，库里已存的论文不会自动跟着变；
    重新上传会生成新论文、笔记译文全丢，所以给一个原地重解析：只换
    `pages`/`parser`/`parser_info`/插图，笔记、高亮、译文、进度一个不动。
    解析失败不改动已有数据。
    """
    user = require_user(request)
    doc_access(request, doc_id, "write")
    name = file.filename or "paper.pdf"
    if not name.lower().endswith(".pdf"):
        raise HTTPException(400, "请上传这一篇的原始 PDF 文件")
    tmp_dir = DATA_DIR / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp = tmp_dir / f"reparse-{doc_id}.pdf"
    tmp.write_bytes(await file.read())
    try:
        summary = await run_in_threadpool(
            converter.reparse, runtime.store, doc_id, tmp,
            parser_options=parser_config.options_for(user["username"]))
    except FileNotFoundError as exc:
        raise HTTPException(404, "文档数据缺失") from exc
    except Exception as exc:
        raise HTTPException(400, f"重新解析失败：{exc}") from exc
    finally:
        tmp.unlink(missing_ok=True)
    # 版式已重写：清掉本进程的缓存条目兜底（其它进程/实例由 read_doc 的
    # rev 校验自动失效），下个请求从库重读，刷新页面即可见新版式。
    runtime.store.clear_cache(doc_id)
    log.info("版式已重新解析：%s → %s（带 latex 的块 %s）", doc_id,
             summary.get("parser"), summary.get("latex_blocks"))
    return {"ok": True, **summary}


@router.get("/api/docs")
def api_docs(request: Request):
    """当前账号能看到的论文：**自己的 + 别人共享给我的**。

    每行都带上 `perm`（owner/write/read）、`owner`、`shared`，以及**我自己的**阅读进度
    （共享论文的进度跟人走，不会覆盖所有者的）。
    """
    user = require_user(request)
    me = user["username"]
    readings = runtime.store.readings_for_user(me)
    return [doc_view(rec, me, readings.get(rec.get("id")))
            for rec in runtime.store.list_for_user(me)]


@router.get("/api/doc/{doc_id}")
def api_doc(request: Request, doc_id: str,
            page_from: int | None = None, page_to: int | None = None):
    """版式文档。

    不带 `page_from` / `page_to` 时与以前完全一致（整篇下发，老调用方不受影响）；
    带参数时只下发这一段页（见 `_doc_slice`），供阅读页**逐页加载**：
    首屏只要看得见的那几页，剩下的在后台一批批补，等待时间与论文总页数解耦。
    """
    doc_access(request, doc_id)
    try:
        doc = runtime.store.read_doc(doc_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, "文档数据缺失") from exc
    if page_from is None and page_to is None:
        return doc
    return doc_slice(doc, page_from, page_to,
                     meta=runtime.store.doc_slice_meta(doc_id))


@router.post("/api/doc/{doc_id}/title")
def api_doc_title(request: Request, doc_id: str, payload: dict = Body(...)):
    """重命名论文（阅读页顶栏的标题可以直接改）。

    标题在库里存了**两份**，必须一起改，否则首页与阅读页会各显示一个名字：
      · 记录（records）的 `title`：首页列表、共享信息、AI 整理的上下文都用它；
      · 版式文档（doc.json）的 `title`：阅读页顶栏、分享弹窗的文案用它。
    只动名字、不碰解析数据，所以不用走重解析流程；笔记/译文/进度都不受影响。
    有「可写」权限就能改名（只读者不行），与原文件名的 `source` 字段无关。
    """
    doc_access(request, doc_id, need="write")
    title = " ".join(str(payload.get("title") or "").split())[:200].strip()
    if not title:
        raise HTTPException(400, "标题不能为空")
    runtime.store.update_record(doc_id, title=title)
    try:
        doc = runtime.store.read_doc(doc_id)
    except FileNotFoundError:
        doc = None
    if isinstance(doc, dict):
        doc["title"] = title
        runtime.store.save_doc(doc_id, doc)
    log.info("论文改名：%s → %s", doc_id, title)
    return {"ok": True, "title": title}


@router.get("/api/doc/{doc_id}/refs")
def api_doc_refs(request: Request, doc_id: str):
    """引用跳转：PDF 内部链接（正文引用标记 → 参考文献条目）算好的映射。

    纯本地、零 LLM 成本（毫秒级），所以**不缓存、每次现算** —— 重解析后自然就是
    新数据；PDF 本身没有内部链接（绝大多数扫描件）时返回空映射，前端静默。
    数据结构见 `backend/pdf_refs/refs.py`。

    另外把**已存的文献核验结果**并进 `entries[i].verify`（链接 / 信任程度 / 三态状态，
    见 `backend/notes_out/ref_verify.py`）：只读缓存、不联网，核验由下面的 POST 接口触发。
    还有 `verify`（总计数与核验时间）供前端弹窗/角标用。
    """
    doc_access(request, doc_id)
    try:
        doc = runtime.store.read_doc(doc_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, "文档数据缺失") from exc
    info = refs_mod.build_refs(doc)
    return ref_verify_mod.attach_verify(info, runtime.store, doc_id)


@router.post("/api/doc/{doc_id}/refs/verify")
async def api_doc_refs_verify(request: Request, doc_id: str,
                              payload: dict = Body(default=None)):
    """用学术库检索工具链把**整张参考文献列表**核验一遍。

    路径选择：**LLM 已配置且测试连通** → 触发 `agents/skills/ref_verify.py` 的
    Agent 技能（LLM 提取标题 / 作者 / 年份 / DOI / arXiv，再调 `verify_references`
    工具检索 OpenAlex → Crossref → arXiv → 网页搜索）；**LLM 未配置 / 测试不连通 /
    Agent 失败** → 自动回退 `notes_out/ref_verify.py` 的机械核验（启发式解析 + 同一检索层）。
    两条路径的结果都写回同一份 `refverify` 存储。

    逐条给 OpenAlex / Crossref / arXiv / 网页搜索检索，得到文献链接与
    信任程度，并把结果**跟论文数据一样存进存储后端**（`store.set_refverify`）：
    刷新页面、换浏览器、隔天再看都还在，重复核验只补查没结论的条目。

    这个接口**不等核验跑完**：任务丢到后台线程后立刻返回（`{"running": true, ...}`），
    前端用下面的 `GET .../refs/verify/status` 轮询进度。这样关弹窗 / 刷新页面
    都不会把核验打断（原来放在 `run_in_threadpool` 里，跟请求同生共死）。

    body / query：`only_pending=true`（「核验未核验的」按钮）只查**还没有结论**的条目，
    已通过 / 已不通过的一律复用（连过期的“不通过”也不再重查）；
    `only_failed=true`（「核验未通过的文献」按钮）只复用已通过的结论，failed / pending
    的条目重新联网核验；`refresh=true`（「强制重新联网核验」）则全部重查。
    需要「可写」权限（会写入这篇论文的共享数据）；核验可能耗时几十秒。
    """
    doc_access(request, doc_id, "write")
    user = require_user(request)
    payload = payload or {}
    try:
        doc = runtime.store.read_doc(doc_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, "文档数据缺失") from exc
    cfg = scholar_agent_config(runtime.settings.scholar_merged(user["username"]))
    llm = llm_for_async(user["username"])
    if getattr(llm, "ready", False):
        # LLM 已配置：优先走 Agent 技能（内部会先测连通，不通/失败自动回退机械核验）
        from ...agents.skills.ref_verify import run_ref_verify_or_fallback_async

        def verify_runner(**kwargs):
            return run_ref_verify_or_fallback_async(llm, **kwargs)

        return ref_verify_mod.start_verify(
            doc, store=runtime.store, doc_id=doc_id, cfg=cfg,
            refresh=bool(payload.get("refresh")),
            only_pending=bool(payload.get("only_pending")),
            only_failed=bool(payload.get("only_failed")),
            verify_runner=verify_runner, mode="agent")
    return ref_verify_mod.start_verify(
        doc, store=runtime.store, doc_id=doc_id, cfg=cfg,
        refresh=bool(payload.get("refresh")),
        only_pending=bool(payload.get("only_pending")),
        only_failed=bool(payload.get("only_failed")),
        mode="mechanical")


@router.post("/api/doc/{doc_id}/refs/verify/stop")
async def api_doc_refs_verify_stop(request: Request, doc_id: str):
    """停止这篇论文正在跑的文献核验（前端「停止核验」按钮）。

    协作式：只把停止信号置位，`verify_references` 的调度循环在下一轮（≤1s）就不再
    下发新任务 —— **已经查完的条目照常落库**，没跑完的留作「待核验」，下次点
    「核验未核验的（N 条）」接着查，不用从头再来。已经在飞的那几条请求会自然结束，
    所以返回时 `running` 可能还是 `true`（`stopping: true`），前端继续轮询到
    `running: false` 才算真正停下来。
    """
    doc_access(request, doc_id, "write")
    return {"ok": True, **ref_verify_mod.stop_verify(doc_id)}


@router.get("/api/doc/{doc_id}/refs/verify/status")
async def api_doc_refs_verify_status(request: Request, doc_id: str):
    """文献核验进度（前端每 1.5s 轮询一次）。

    只读内存里的运行状态，不读存储、不联网，很轻。`running` 为 `false` 时看
    `counts` / `error` 就知道这轮的结果；从没跑过则 `running: false`、无其它字段。
    """
    doc_access(request, doc_id)
    status = ref_verify_mod.run_status(doc_id)
    if not status:
        return {"ok": True, "running": False, "doc_id": doc_id}
    return {"ok": True, **status}


@router.get("/api/doc/{doc_id}/img/{fname}")
def api_img(request: Request, doc_id: str, fname: str):
    """论文插图。本体存在存储后端里（MongoDB 走 GridFS，回退模式读磁盘），
    所以服务重启/重建容器都不会再出现“图打不开”的情况。"""
    if not re.fullmatch(r"p\d+_i\d+\.(png|jpe?g|webp|gif)", fname, re.I):
        raise HTTPException(400, "非法的图片名")
    doc_access(request, doc_id)
    data = runtime.store.get_image(doc_id, fname)
    if not data:
        raise HTTPException(404, "图片不存在")
    # 图片跟 doc_id 绑定、内容不会变，交给浏览器缓存，翻页/来回滚动不重复下载
    mime = _IMG_MIME.get(Path(fname).suffix.lower(), "application/octet-stream")
    return Response(data, media_type=mime,
                    headers={"Cache-Control": "private, max-age=604800"})


@router.delete("/api/doc/{doc_id}")
def api_delete_doc(request: Request, doc_id: str):
    require_doc(request, doc_id)          # 只能删自己的论文（共享者不能删）
    runtime.store.delete(doc_id)
    return {"ok": True}
