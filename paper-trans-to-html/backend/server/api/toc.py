"""侧栏目录：PDF 书签优先，没有书签时触发 `toc` Agent 技能从全文提取。"""
from __future__ import annotations

from fastapi import APIRouter, Body, HTTPException, Request

from ...agents.llm import LlmUnavailable
from ...agents.skills.toc import build_outline_context, run_toc_agent_async
from .. import runtime
from ..deps import doc_access, require_user
from ..factories import llm_for_async


router = APIRouter()

# 兼容旧写法/旧文档：候选标题行构造已迁入 `agents/skills/toc.py`
_outline_context = build_outline_context


@router.get("/api/doc/{doc_id}/toc")
def api_get_toc(request: Request, doc_id: str):
    """论文目录。PDF 自带书签在建论文时就存下了；没有书签则返回空，
    由前端按需调 POST 让 LLM 从全文提取（提取结果也会存起来，不再重复花 token）。"""
    rec, _perm = doc_access(request, doc_id)
    return {"items": rec.get("toc") or [], "source": rec.get("toc_source") or ""}


@router.post("/api/doc/{doc_id}/toc")
async def api_build_toc(request: Request, doc_id: str, payload: dict = Body(default=None)):
    """触发 `toc` Agent 技能从全文提取目录。`{"force": true}` = 忽略已存的、重新提取。

    流程：把正文压成按页候选标题行 → `agents/skills/toc.py` 的 Agent 识别章节 →
    调用 `save_toc` 工具 → 清洗/夹紧页码后写回记录（`toc` / `toc_source="llm"`）。
    目录存在记录里、大家共用，所以需要写权限。
    """
    rec, _perm = doc_access(request, doc_id, "write")
    user = require_user(request)
    if rec.get("toc") and not (payload or {}).get("force"):
        return {"items": rec["toc"], "source": rec.get("toc_source") or ""}
    try:
        doc = runtime.store.read_doc(doc_id)
    except FileNotFoundError as exc:
        raise HTTPException(404, "文档数据缺失") from exc

    if not build_outline_context(doc).strip():
        raise HTTPException(400, "这篇论文没有可用来提取目录的文本")
    try:
        items = await run_toc_agent_async(
            llm_for_async(user["username"]), doc=doc,
            title=doc.get("title") or "", store=runtime.store, doc_id=doc_id)
    except LlmUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    if not items:
        raise HTTPException(400, "没能从全文里识别出章节标题")
    return {"items": items, "source": "llm"}
