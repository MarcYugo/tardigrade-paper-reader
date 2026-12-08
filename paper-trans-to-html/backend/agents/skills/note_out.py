"""技能 · 笔记导出：联网核验参考文献 + 提取代码仓库 + 形成分析报告。

原 `agents/note_out_agent.py`，现在是挂在统一 Agent 运行时（`agents/agent.py`）
上的一个技能：**只声明**「系统提示词 + 两个只读工具 + 工具实现 + 报告合成」，
工具循环交给 `run_tool_loop()`（阻塞模式）。`note_out.py` 的 agent 模式会调用它：

1. 带着论文标题 / 摘要 / 正文 / 参考文献 / 笔记，告诉模型可以调用两个**只读工具**：
   * `verify_reference`：按标题、作者、年份、DOI、arXiv 号，在 OpenAlex、Crossref、
     arXiv 与网页搜索（Bing / Serper / Brave / Tavily / DuckDuckGo）上检索，
     判断这条参考文献是否真实存在；
   * `find_code_repository`：从论文正文与笔记里提取 GitHub / GitLab 等代码地址，
     联网确认仓库可达；正文里没有时，还能按标题去 GitHub 搜一次仓库。
2. 工具结果只作为**证据**记下来（不直接写正文），最后再用一次结构化 JSON 调用，
   让模型只写「AI 分析部分」（论文要点 / 笔记整理 / 需人工复核的文献 / 代码仓库 /
   结论 / 下一步）。

**Agent 导出 = 机械导出 + AI 总结/检查**：分节结构、页数、笔记统计、参考文献结构检查、
配图、代码链接这些**确定性内容由 `notes_out/note_out.py` 的机械导出发好**，本技能
**不重写整份报告**；两边由 `notes_out.note_out.merge_agent_report()` 合并
（机械打底，AI 只补文字分析与非空字段），所以模型少给字段或措辞跑偏也不会丢结构数据。

**参考文献是全量核验的**（2026-11）：进模型之前先由 `_verify_all_references()`
把整张列表（上限 `MAX_AUTO_VERIFY` 条、并发 `AUTO_VERIFY_WORKERS` 条、
总时长 `AUTO_VERIFY_DEADLINE` 秒）逐条查一遍：每条按
**OpenAlex → Crossref → arXiv → 网页搜索** 顺序检索，达到阈值（默认 0.68）即停；
全都没通过时保留置信度最高的那一条（实现见 `backend/refs_search.py`）。
统计「检索到且信息对得上」
（verified + likely）的条数写进报告的 `references_stats`；模型只负责复核
其中没过的那几条（最多 4 条），不再由它挑「值得核验的」。
环境变量 `NOTE_OUT_VERIFY_ALL=0` 可关闭全量核验（离线环境/测试用）。

**核验结果只有一份**：与阅读页（`backend/ref_verify.py`）共用 `refverify` 存储
（按原文哈希对齐、存原始证据）。先看阅读页再导出，导出直接复用、不再联网；
反过来（先导出再打开阅读页）也一样能看到结果。复用规则：`verified` / `likely`
永久复用，`not_found` 复用 7 天，`unverified` 下次重查。
`NOTE_OUT_REF_CACHE=0` 关闭复用，调用方也可传 `refresh_ref_cache=True` 强制重查。

设计原则：

* **不臆造**：工具返回什么就记什么；检索失败（网络不可用 / 限流）记 `unverified`，
  不能当成 `not_found`。
* **离线安全**：所有联网检索都包在 try/except 里，失败只写进结果，不打断导出；
  测试环境没有网络时，机械导出不受影响，Agent 导出只是证据少一些。
* **不依赖业务存储**：本模块只接收 `paper` / `sections` / `notes` 这些纯数据，
  不读数据库、不碰权限（权限与落库由 `server/api/export.py` / `server/api/transfer.py` 负责）。

对外接口：

| 名字 | 作用 |
| --- | --- |
| `SKILL` | 技能声明（`name="note_out"`，提示词 + 两个只读工具） |
| `run_note_out_agent()` | 跑工具循环 + 生成**AI 分析部分**（由 `merge_agent_report()` 合进机械报告） |
| `extract_code_links()` | 从任意文本里提取代码仓库地址（机械导出也会复用） |
| `NOTE_OUT_TOOLS` | 工具声明（调试/测试用） |
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Any

import httpx

from ... import locks
from ...envfile import env_value as _env_value
from ..agent import Skill, blocking_completion, run_tool_loop
from ..llm import LlmClient, LlmUnavailable
from .note_out_links import _clean_code_url, _valid_code_url, extract_code_links
from .note_out_parse import (_find_arxiv, _find_doi, _find_year, _guess_authors,
                             _guess_title, _norm_text, _title_key)

log = logging.getLogger(__name__)

# 学术库密钥的配置名（`.env` / 进程环境变量 / 账号设置都用这几个名字）
CFG_OPENALEX = "OPENALEX_API_KEY"
CFG_MAILTO = "SCHOLARLY_MAILTO"


# =====================================================================
#  工具声明
# =====================================================================
NOTE_OUT_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "verify_reference",
            "description": (
                "核验一条参考文献是否真实存在：按标题/作者/年份/DOI/arXiv 号，"
                "依次检索 OpenAlex、Crossref、arXiv 与网页搜索（自动 DuckDuckGo，"
                "也可配 Bing/Serper/Brave/Tavily）。"
                "返回 verified（确认存在）/ likely（高度疑似）/ not_found（没查到）/ "
                "unverified（网络不可用，无法判断）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "reference_id": {
                        "type": "integer",
                        "description": "参考文献在导出列表里的编号（从 1 开始）",
                    },
                    "title": {
                        "type": "string",
                        "description": "文献标题；留空时按 reference_id 取导出列表里的原文",
                    },
                    "authors": {"type": "string", "description": "第一作者或作者串（可空）"},
                    "year": {"type": "integer", "description": "发表年份（可空）"},
                    "doi": {"type": "string", "description": "DOI（可空）"},
                    "arxiv": {"type": "string", "description": "arXiv 编号，如 2301.12345（可空）"},
                    "engine": {
                        "type": "string",
                        "enum": ["auto", "openalex", "crossref", "arxiv", "bing"],
                        "description": (
                            "用哪个检索源（可省略）。auto = OpenAlex→Crossref→arXiv→网页搜索，"
                            "命中即停；openalex 覆盖广；crossref 适合有 DOI 的期刊/会议；"
                            "arxiv 适合 CS/物理预印本；bing 用于技术报告/书籍/网页。"
                        ),
                    },
                },
                "required": ["reference_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_code_repository",
            "description": (
                "提取论文的代码仓库地址并确认可达：从正文/笔记里的 GitHub、GitLab、"
                "Bitbucket、Hugging Face 链接中找；也可以按标题搜索 GitHub 仓库。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "已知的仓库地址（可空）"},
                    "query": {
                        "type": "string",
                        "description": "搜索词（默认用论文标题；可空）",
                    },
                    "search_github": {
                        "type": "boolean",
                        "description": "正文里没找到时，是否按标题搜索 GitHub（默认 true）",
                    },
                },
                "additionalProperties": False,
            },
        },
    },
]


# =====================================================================
#  提示词
# =====================================================================
_AGENT_SYSTEM = (
    "你是论文阅读助手，导出笔记前做一轮核查。可用两个工具：\n"
    "1. verify_reference：核验单条参考文献是否存在；\n"
    "2. find_code_repository：提取并确认代码仓库地址。\n"
    "注意：参考文献已由系统全量核验（见「参考文献自动核验」一节），不要逐条重查。\n"
    "- 只对「需要复核的条目」（not_found / likely / unverified）挑最多 4 条，"
    "换检索词再查一次（可选）。可按需指定 `engine`：arxiv 适合预印本/CS/物理，"
    "crossref 适合有 DOI 的期刊会议，openalex 覆盖最广，bing 适合技术报告/书籍/网页，"
    "不确定就省略（auto）。\n"
    "- 再调用一次 find_code_repository 找代码。\n"
    "规则：不要编造工具未返回的结果；网络不可用时说明「无法核验」；"
    "不要写报告，完成工具调用后立即结束。\n"
)

_REPORT_SYSTEM = (
    "你是论文阅读助手。分节结构、页数、笔记统计、参考文献结构检查已由机械导出算好"
    "（见 `report` 字段），不要复述；你只写「AI 分析部分」。"
    "根据分节内容、用户笔记和工具核验证据，写一份**中文**分析。\n"
    "要求：\n"
    "1. 只依据给定内容，不编造；正文被截断时不要假装看过全文。\n"
    "2. `summary`：200~300 字，写研究问题、方法、主要结论，以及笔记集中在哪些点。\n"
    "3. `paper_overview`：problem、method、contributions[]、findings[]、"
    "limitations[]（没有就给空数组）。\n"
    "4. `notes_analysis`：整理**用户笔记**（不是复述论文）：overview（3~5 句）、"
    "themes[{title, points[]}]、connections、questions、next。"
    "**只要用户有笔记就必须写**（至少 overview + 1 个主题），"
    "这是导出 JSON 与图片第三栏「AI 整理笔记」的唯一来源，不能返回空对象；"
    "完全没有笔记时才全部留空。\n"
    "5. `references_review`：**只列需人工复核的条目**（not_found / likely / unverified），"
    "每条 {id, status, note}；status 必须与证据一致、不能改写；"
    "verified 的条目由系统补全，不要写。**note 只写结论/说明，不要写相似度** —— "
    "`similarity` 与相似度统计由系统按证据自动补全。\n"
    "6. `code_repositories`：只写证据里出现过的仓库 {url, verified, note}，没有就给空数组。\n"
    "7. `conclusion`：100~200 字总结；`next_steps`：3~6 条可执行建议。\n"
    "8. 核验统计（total / checked / matched / verified / likely / not_found / unverified）"
    "已由系统写好，引用时直接用给定数字（尤其 `matched`），**不要自己计算或另出统计**。\n"
    "9. 没有内容的字段返回空数组或空字符串，不要写「暂无」「无」之类的占位符。\n"
    "10. 公式用 LaTeX：行内 `$…$`、独立成行 `$$…$$`，不要用反引号或纯文本写公式。\n"
    "11. **输出精简**：整份 JSON 控制在 2000 字以内，每个数组最多 6 条，避免被截断。\n"
    "只输出 JSON："
    "{\"summary\":\"…\","
    "\"paper_overview\":{\"problem\":\"…\",\"method\":\"…\",\"contributions\":[],"
    "\"findings\":[],\"limitations\":[]},"
    "\"notes_analysis\":{\"overview\":\"…\",\"themes\":[{\"title\":\"…\",\"points\":[]}],"
    "\"connections\":[],\"questions\":[],\"next\":[]},"
    "\"references_review\":[{\"id\":3,\"status\":\"not_found\",\"note\":\"…\"}],"
    "\"code_repositories\":[{\"url\":\"…\",\"verified\":true,\"note\":\"…\"}],"
    "\"conclusion\":\"…\",\"next_steps\":[]}"
)

SKILL = Skill(
    name="note_out",
    title="笔记导出",
    description=("导出笔记前先核查一轮：核验参考文献是否真实存在、提取并确认代码仓库地址，"
                 "再生成结构化分析报告。工具只读，联网失败不打断导出。"),
    system_prompt=_AGENT_SYSTEM,
    tools=tuple(NOTE_OUT_TOOLS),
    # 导出是阻塞模式，不往外发事件；只关心工具对 state 的副作用
    max_rounds=5,
    max_calls=12,
    temperature=0.3,
)


# =====================================================================
#  一些上限（防止把整篇论文 / 整份证据链塞爆模型）
# =====================================================================
MAX_ABSTRACT_CHARS = 5000
MAX_MAIN_CHARS = 24000
MAX_APPENDIX_CHARS = 6000
MAX_REF_TEXT_CHARS = 600
MAX_REFS = 60
MAX_NOTES_ROWS = 120
MAX_NOTE_CHARS = 1000
MAX_TOOL_CANDIDATES = 4
# 全量核验：默认把整张参考文献列表都查一遍（不依赖模型挑选）
MAX_AUTO_VERIFY = 120        # 最多自动核验这么多条（再多也不会无限打外部接口）
AUTO_VERIFY_WORKERS = 3      # 并发核验的文献条数（每条内部按引擎顺序查，命中即停）
AUTO_VERIFY_DEADLINE = 180.0  # 全量核验的总时长上限（秒），超时剩下的标 unverified

# 参考文献核验缓存：同一篇论文只联网核验一次，结果落库（store.get/set_refcheck），
# 之后的导出直接复用 —— 不再每次导出都把整张列表重查一遍。
REF_CACHE_VERSION = 1
REF_CACHE_NEG_TTL = 7 * 86400   # not_found 结论的复用期（秒），过期后重查一次
REF_CACHE_KEEP = ("verified", "likely")   # 这两类结论永远复用（不会随时间变化）

_STRONG_STATUS = {"verified", "likely", "not_found", "unverified"}

_UA = {
    "User-Agent": "tardigrade-note-out/1.0 (paper reader export)",
    "Accept": "application/json",
}


# =====================================================================
#  配置：账号设置 → 进程环境变量 → 仓库里的 .env
# =====================================================================
# 读配置（`_cfg_value` / `_polite_mailto`）与限流熔断状态统一由
# `backend/refs_search.py` 提供，见下面的 import。


# =====================================================================
#  参考文献检索（实现在 backend/refs_search.py）
# =====================================================================
# 阅读页（ref_verify）和导出共用同一套顺序检索：OpenAlex → Crossref →
# arXiv → 网页搜索，命中即停；全都没通过时保留置信度最高的那一条。
from ...refs_search import (  # noqa: F401,E402
    CFG_MAILTO, CFG_OPENALEX, CFG_WEB_KEY, CFG_WEB_PROVIDER, CFG_WEB_URL,
    DEFAULT_ORDER, PASS_SCORE, PROBE_QUERY, WEB_DEFAULT_URLS,
    _arxiv_lookup, _arxiv_search, _cfg_value, _crossref_doi, _crossref_search,
    _http_json, _openalex_search, _pick_best, _polite_mailto,
    _reference_result, _source_ready, down_sources, probe_scholar,
    reset_sources, verify_reference as _verify_reference,
)


# =====================================================================
#  工具实现：代码仓库
# =====================================================================
def _check_url(url: str) -> dict:
    """访问一次仓库地址，确认它可达（不下载大文件，只取响应头/前一点内容）。"""
    try:
        resp = httpx.get(url, headers={"User-Agent": _UA["User-Agent"]},
                         timeout=8.0, follow_redirects=True)
        return {
            "url": url,
            "final_url": str(resp.url),
            "verified": resp.status_code < 400,
            "status_code": resp.status_code,
            "note": "" if resp.status_code < 400 else f"HTTP {resp.status_code}",
        }
    except Exception as exc:
        return {"url": url, "final_url": url, "verified": False,
                "status_code": 0, "note": f"{type(exc).__name__}: {exc}"[:160]}


def _github_search(query: str, per_page: int = 5) -> tuple[list[dict], str]:
    data, err = _http_json(
        "https://api.github.com/search/repositories",
        {"q": query, "sort": "stars", "order": "desc", "per_page": per_page},
        timeout=8.0)
    if err:
        return [], err
    rows = []
    for item in (data or {}).get("items") or []:
        if not isinstance(item, dict):
            continue
        html_url = _clean_code_url(item.get("html_url") or "")
        if not _valid_code_url(html_url):
            continue
        rows.append({
            "url": html_url,
            "final_url": html_url,
            "verified": True,
            "status_code": 200,
            "source": "github_search",
            "stars": item.get("stargazers_count"),
            "description": _norm_text(item.get("description"), 300),
            "note": "按标题搜索到的仓库（不一定就是论文官方实现）",
        })
    return rows, ""


def _find_code_repository(*, source_text: str, paper_title: str, url: str = "",
                          query: str = "", search_github: bool = True) -> dict:
    from_text = extract_code_links(source_text)
    if url:
        clean = _clean_code_url(url)
        if _valid_code_url(clean):
            from_text.insert(0, clean)

    candidates: list[dict] = []
    seen: set[str] = set()
    for candidate in from_text:
        key = candidate.lower()
        if key in seen:
            continue
        seen.add(key)
        row = _check_url(candidate)
        row["source"] = "paper_text"
        candidates.append(row)

    errors: list[str] = []
    if not candidates and search_github:
        rows, err = _github_search((query or paper_title or "").strip(), 5)
        if err:
            errors.append("GitHub 搜索：" + err)
        for row in rows:
            key = row["url"].lower()
            if key in seen:
                continue
            seen.add(key)
            candidates.append(row)

    verified = [c for c in candidates if c.get("verified")]
    if verified:
        message = f"找到 {len(verified)} 个可达的代码地址"
    elif candidates:
        message = "提取到代码地址，但都没能确认可达"
    else:
        message = "没有在论文正文/笔记里找到代码地址"
    return {
        "ok": True,
        "message": message,
        "candidates": candidates[:MAX_TOOL_CANDIDATES],
        "errors": errors[:4],
    }


# =====================================================================
#  工具循环
# =====================================================================
def _refs_of(sections: dict) -> list[dict]:
    refs = (sections or {}).get("references") or {}
    entries = refs.get("entries") if isinstance(refs, dict) else None
    return [e for e in (entries or []) if isinstance(e, dict)]


def _notes_text(notes: dict) -> str:
    rows: list[str] = []
    for n in (notes or {}).get("sentence_notes") or []:
        if not isinstance(n, dict):
            continue
        rows.append(
            f"- [P{n.get('page') or '?'}] 原句：{_norm_text(n.get('sentence'), 500)}\n"
            f"  笔记：{_norm_text(n.get('note'), MAX_NOTE_CHARS)}")
        if len(rows) >= MAX_NOTES_ROWS:
            break
    for n in (notes or {}).get("free_notes") or []:
        if not isinstance(n, dict):
            continue
        rows.append(f"- [独立笔记] {_norm_text(n.get('title'), 120)}："
                    f"{_norm_text(n.get('text'), MAX_NOTE_CHARS)}")
        if len(rows) >= MAX_NOTES_ROWS + 40:
            break
    return "\n".join(rows) or "（没有笔记）"


def _agent_context(paper: dict, sections: dict, notes: dict,
                   instructions: str = "", state: dict | None = None) -> str:
    refs = _refs_of(sections)
    ref_lines = []
    for i, e in enumerate(refs[:MAX_REFS], 1):
        n = e.get("index") or i
        ref_lines.append(f"[{n}] " + _norm_text(e.get("text"), MAX_REF_TEXT_CHARS))
    abstract = _norm_text((sections.get("abstract") or {}).get("text"),
                          MAX_ABSTRACT_CHARS)
    main = _norm_text((sections.get("main_text") or {}).get("text"), MAX_MAIN_CHARS)
    appendix = _norm_text((sections.get("appendix") or {}).get("text"),
                          MAX_APPENDIX_CHARS)
    stats = _reference_stats(sections, state)
    attention = _attention_lines(sections, state)
    stats_block = [
        "===== 参考文献自动核验（已全量完成） =====",
        f"共 {stats['total']} 条，已核验 {stats['checked']} 条；"
        f"检索到且信息对得上 {stats['matched']} 条"
        f"（verified {stats['verified']} / likely {stats['likely']}），"
        f"没查到 {stats['not_found']} 条，无法核验 {stats['unverified']} 条。",
    ]
    if attention:
        stats_block += ["需要复核的条目：", *attention]
    return "\n\n".join([
        "===== 论文信息 =====",
        f"标题：{paper.get('title') or '（未知）'}\n页数：{paper.get('num_pages') or '?'}",
        "===== 摘要 =====", abstract or "（没有识别到摘要）",
        "===== 正文（可能截断） =====", main or "（没有正文）",
        *(["===== 附录（可能截断） =====", appendix] if appendix else []),
        "===== 参考文献 =====",
        "\n".join(ref_lines) or "（没有识别到参考文献）",
        *stats_block,
        "===== 用户笔记 =====", _notes_text(notes),
        "===== 额外要求 =====", (instructions or "（无）")[:2000],
        "参考文献已由系统全量核验，不要重复核验；只对上面「需要复核的条目」"
        "挑最多 4 条用 verify_reference 再查一次，再调用 find_code_repository 找代码。"
        "完成后停止，不要自己写最终报告。",
    ])


def _execute_tool(name: str, args: dict, *, paper: dict, sections: dict,
                  notes: dict, state: dict) -> dict:
    if name == "verify_reference":
        rid = args.get("reference_id")
        try:
            rid = int(rid)
        except (TypeError, ValueError):
            return {"ok": False, "message": "reference_id 必须是整数"}
        refs = _refs_of(sections)
        raw = ""
        for pos, entry in enumerate(refs, 1):
            entry_id = _entry_ref_id(entry, pos)
            if rid in (pos, entry_id):
                rid = entry_id          # 统一用条目自己的编号，避免同一篇存两份证据
                raw = str(entry.get("text") or "")
                break
        title = _norm_text(args.get("title") or "", 600)
        if not title:
            # 从原文里粗略取标题：去掉编号/作者/年份后的前半段
            title = _guess_title(raw)
        doi = _norm_text(args.get("doi") or "", 200) or _find_doi(raw)
        arxiv = _norm_text(args.get("arxiv") or "", 80) or _find_arxiv(raw)
        year = args.get("year")
        try:
            year = int(year) if year not in (None, "") else _find_year(raw)
        except (TypeError, ValueError):
            year = _find_year(raw)
        authors = _norm_text(args.get("authors") or "", 300) or _guess_authors(raw)
        result = _verify_reference(
            rid, title=title, authors=authors, year=year, doi=doi,
            arxiv=arxiv, query=args.get("query") or raw,
            cfg=state.get("scholar") or None,
            engine=args.get("engine") or "auto")
        # 证据表：同一条被核验多次时，verified/likely 优先
        prev = state["references"].get(rid)
        if not prev or _status_rank(result.get("status")) >= _status_rank(
                prev.get("status")):
            state["references"][rid] = result
        return result

    if name == "find_code_repository":
        source_text = "\n".join(
            str((sections.get(k) or {}).get("text") or "")
            for k in ("title", "abstract", "main_text", "references", "appendix"))
        source_text += "\n" + _notes_text(notes)
        result = _find_code_repository(
            source_text=source_text,
            paper_title=str(paper.get("title") or ""),
            url=_norm_text(args.get("url") or "", 300),
            query=_norm_text(args.get("query") or "", 300),
            search_github=args.get("search_github") is not False)
        prev = state.get("code")
        if not prev or (result.get("candidates") and not prev.get("candidates")):
            state["code"] = result
        return result

    return {"ok": False, "message": "不支持的工具"}


def _status_rank(status: Any) -> int:
    return {"unverified": 0, "not_found": 1, "likely": 2, "verified": 3}.get(
        str(status or ""), 0)


# =====================================================================
#  全量核验（确定性，不依赖模型挑选）
# =====================================================================
def _entry_ref_id(entry: dict, pos: int) -> int:
    """参考文献条目的编号：优先用它自带的 `index`，否则用列表位置（从 1 开始）。"""
    try:
        value = int((entry or {}).get("index") or 0)
    except (TypeError, ValueError):
        value = 0
    return value if value > 0 else pos


def _unverified_result(rid: int, message: str) -> dict:
    return {"ok": False, "reference_id": rid, "status": "unverified",
            "message": message, "candidates": [], "errors": []}


def _reference_stats(sections: dict, state: dict | None) -> dict:
    """参考文献核验统计。

    核心数字是 `matched`（= verified + likely）：**在学术库里检索到、
    且标题/年份对得上**的条数；`verified` 是其中严格一致的那部分。
    """
    total = len(_refs_of(sections))
    evidence = (state or {}).get("references") or {}
    counts = {"verified": 0, "likely": 0, "not_found": 0, "unverified": 0}
    for ev in evidence.values():
        status = str((ev or {}).get("status") or "").strip().lower()
        counts[status if status in counts else "unverified"] += 1
    checked = sum(counts.values())
    matched = counts["verified"] + counts["likely"]
    return {
        "total": total,
        "checked": checked,
        "not_checked": max(0, total - checked),
        "matched": matched,
        "verified": counts["verified"],
        "likely": counts["likely"],
        "not_found": counts["not_found"],
        "unverified": counts["unverified"],
        "match_rate": round(matched / checked, 4) if checked else 0.0,
        # 本轮因限流/缺 API key 没能用上的学术库（结果可能偏保守）
        "sources_unavailable": down_sources(),
        # 这次有多少条是直接复用上次核验结果（没有联网重查）
        "reused": int((state or {}).get("ref_reused") or 0),
    }


def _attention_lines(sections: dict, state: dict | None, limit: int = 12) -> list[str]:
    """给模型看的「自动核验没过」的条目：not_found / likely / unverified。"""
    by_id: dict[int, str] = {}
    for pos, entry in enumerate(_refs_of(sections), 1):
        by_id[_entry_ref_id(entry, pos)] = str(entry.get("text") or "")
    lines: list[str] = []
    for rid, ev in sorted(((state or {}).get("references") or {}).items()):
        status = str((ev or {}).get("status") or "unverified")
        if status == "verified":
            continue
        lines.append(f"[{rid}] {status} — {_norm_text(by_id.get(rid), 220)}")
        if len(lines) >= limit:
            break
    return lines


# =====================================================================
#  核验结果缓存（一次联网核验 → 落库 → 后续导出直接复用）
# =====================================================================
_REF_LOCK_TIMEOUT = 300.0   # 等另一进程核验完（NOTE_OUT_REF_LOCK_TIMEOUT）
_REF_LOCK_TTL = 900.0       # 锁自动过期（NOTE_OUT_REF_LOCK_TTL），要覆盖整轮核验


def _float_env(name: str, default: float) -> float:
    try:
        return float(_env_value(name) or default)
    except (TypeError, ValueError):
        return default


def _ref_lock(key: str) -> locks.CrossProcessLock:
    """同一篇论文的核验串行：有 Redis 时**跨进程**只联网一次，否则只在本进程内。"""
    return locks.named_lock(key, timeout=_float_env("NOTE_OUT_REF_LOCK_TIMEOUT", _REF_LOCK_TIMEOUT),
                            ttl=_float_env("NOTE_OUT_REF_LOCK_TTL", _REF_LOCK_TTL))


def _ref_cache_enabled() -> bool:
    return _env_value("NOTE_OUT_REF_CACHE").lower() not in ("0", "false", "no", "off")


def _ref_cache_neg_ttl() -> float:
    """`not_found` 结论的复用期（秒）：`NOTE_OUT_REF_CACHE_DAYS`，默认 7 天。"""
    raw = _env_value("NOTE_OUT_REF_CACHE_DAYS")
    try:
        days = float(raw) if raw else REF_CACHE_NEG_TTL / 86400
    except ValueError:
        days = REF_CACHE_NEG_TTL / 86400
    return max(0.0, days) * 86400


def _scholar_sig(cfg: dict | None) -> str:
    """学术库配置指纹：换了 Key（或第一次配 Key）后，旧缓存失效、重新核验。"""
    return ",".join(
        f"{name}={1 if _cfg_value(name, cfg) else 0}"
        for name in (CFG_OPENALEX, CFG_MAILTO, CFG_WEB_PROVIDER, CFG_WEB_KEY))


def reference_fingerprint(sections: dict, cfg: dict | None = None) -> str:
    """参考文献列表 + 学术库配置的指纹：列表一变（重解析 / 换论文）缓存自然失效。"""
    parts = [f"v{REF_CACHE_VERSION}", "cfg:" + _scholar_sig(cfg)]
    for pos, entry in enumerate(_refs_of(sections), 1):
        parts.append(f"{_entry_ref_id(entry, pos)}:"
                     f"{_title_key(entry.get('text'))[:300]}")
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def load_reference_cache(store, sections: dict, doc_id: str = "", *,
                         cfg: dict | None = None,
                         refresh: bool = False) -> dict[int, dict]:
    """读**统一核验结果**（与阅读页共用一份），返回 `{reference_id: 证据}`。

    复用规则与阅读页完全一致（`ref_verify._reusable`）：`verified` / `likely`
    永久复用；`not_found` 7 天内复用；`unverified` 不复用。
    `refresh=True`、`NOTE_OUT_REF_CACHE=0`、没有 store / doc_id 时返回空。
    """
    if refresh or not doc_id or not store or not _ref_cache_enabled():
        return {}
    try:
        from ... import ref_verify          # 延迟导入：避开包初始化时的循环
        return ref_verify.load_evidence(
            store, doc_id, ref_verify.entries_from_sections(sections),
            reuse_failed_all=False)
    except Exception:                        # 缓存读失败不能影响导出
        log.debug("读取参考文献核验结果失败", exc_info=True)
        return {}


def save_reference_cache(store, sections: dict, doc_id: str, evidence: dict | None,
                         *, cfg: dict | None = None) -> bool:
    """把本轮核验证据合并进**统一结果**（`refverify`），阅读页立即可见。

    返回是否写入成功；写失败只是下次还要再查一遍，不影响本次导出。
    """
    if not doc_id or not store or not evidence or not _ref_cache_enabled():
        return False
    try:
        from ... import ref_verify
        return ref_verify.save_evidence(
            store, doc_id, ref_verify.entries_from_sections(sections), evidence)
    except Exception:                        # 缓存写失败：下次重新核验即可
        log.warning("参考文献核验结果写入失败：%s", doc_id, exc_info=True)
        return False


def _verify_with_cache(sections: dict, state: dict, *, store=None, doc_id: str = "",
                       cfg: dict | None = None, refresh: bool = False) -> dict:
    """核验：先用缓存、只查缺的那几条，结束后把完整结果写回缓存。"""
    prefilled = load_reference_cache(store, sections, doc_id, cfg=cfg,
                                     refresh=refresh)
    stats = _verify_all_references(sections, state, cfg=cfg, prefilled=prefilled)
    save_reference_cache(store, sections, doc_id, state.get("references") or {},
                         cfg=cfg)
    return stats


def _verify_all_references(sections: dict, state: dict, *,
                           workers: int = AUTO_VERIFY_WORKERS,
                           deadline: float = AUTO_VERIFY_DEADLINE,
                           cfg: dict | None = None,
                           prefilled: dict | None = None) -> dict:
    """把**整张参考文献列表**逐条送去核验（不让模型决定查哪几条）。

    每条先按 DOI / arXiv 精确查，查不到再用「标题 + 作者 + 年份」去
    OpenAlex / Crossref / arXiv / 网页搜索 分级检索 —— 都是
    `_verify_reference` 里现成的逻辑，这里只负责「全部跑一遍 + 并发 + 去重 + 超时兜底」。
    结果写进 `state["references"]`（与 Agent 后续 `verify_reference` 共用一张
    证据表，状态取「更确定」的那个），并返回统计字典。

    `cfg`：当前账号的学术库配置（Key / 邮箱），不传就回落环境变量 / `.env`。
    `prefilled`：之前核验过、可以直接复用的证据（`{reference_id: 证据}`）。
    有结论的条目**不再联网重查**，只查缺的那些 —— 这是「第二次导出快很多」的关键。
    """
    entries = _refs_of(sections)[:MAX_AUTO_VERIFY]
    reset_sources()                           # 每轮导出重新试一次，上一轮的熔断不带过来
    # 同一篇文献被列了两遍时只查一次（按去标点后的文本去重）
    todo: list[tuple[int, str]] = []
    seen: dict[str, int] = {}
    dup: list[tuple[int, int]] = []
    reused = 0
    for raw_rid, ev in (prefilled or {}).items():
        try:
            rid = int(raw_rid)
        except (TypeError, ValueError):
            continue
        if isinstance(ev, dict):
            state["references"][rid] = ev      # 直接复用：不再联网核验
            reused += 1
    state["ref_reused"] = reused
    for pos, entry in enumerate(entries, 1):
        rid = _entry_ref_id(entry, pos)
        raw = str(entry.get("text") or "")
        key = _title_key(raw)[:240]
        if key and key in seen:
            dup.append((rid, seen[key]))
            continue
        if key:
            seen[key] = rid
        if rid in state["references"]:       # 已有结论（缓存/前面复用）：不用再查
            continue
        todo.append((rid, raw))

    def work(item: tuple[int, str]) -> tuple[int, dict]:
        rid, raw = item
        try:
            return rid, _verify_reference(
                rid, title=_guess_title(raw), authors=_guess_authors(raw),
                year=_find_year(raw), doi=_find_doi(raw), arxiv=_find_arxiv(raw),
                query=raw, cfg=cfg)
        except Exception as exc:                  # 单条失败不影响整批
            return rid, _unverified_result(rid, f"核验失败：{exc}"[:200])

    def record(rid: int, result: dict) -> None:
        prev = state["references"].get(rid)
        if not prev or _status_rank(result.get("status")) >= _status_rank(
                prev.get("status")):
            state["references"][rid] = result

    started = time.time()
    budget = max(1.0, float(deadline))
    if todo:
        with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
            futures = {pool.submit(work, item): item[0] for item in todo}
            done, pending = wait(futures, timeout=budget * 0.7)
            for future in done:
                rid, result = future.result()
                record(rid, result)
            for future in pending:                # 超时：剩下的先标 unverified
                future.cancel()
                record(futures[future], _unverified_result(
                    futures[future], "核验超时，未能完成检索"))

        # 第二轮：被限流（429）或超时的条目串行补查 —— 并发降下来后成功率高很多，
        # 否则一场限流就会把真实存在的文献误记成「没查到」。
        for rid, raw in todo:
            ev = state["references"].get(rid) or {}
            if str(ev.get("status") or "") not in ("not_found", "unverified"):
                continue
            if not ev.get("errors"):
                continue
            if time.time() - started >= budget:
                break
            new_rid, result = work((rid, raw))
            record(new_rid, result)
            time.sleep(0.4)
    for rid, source in dup:
        base = state["references"].get(source)
        if isinstance(base, dict):
            clone = dict(base)
            clone["reference_id"] = rid
            clone["duplicate_of"] = source
            record(rid, clone)
    return _reference_stats(sections, state)


def _ref_note(ev: dict) -> str:
    """证据 → 一句话说明（状态含义 + 对上的那条文献）。

    ⚠️ 相似度**不写进 note**：它单独放在 `similarity` 字段里（见 `_clean_ref_review`）。
    """
    ev = ev if isinstance(ev, dict) else {}
    message = _s(ev.get("message"), 300)
    best = ev.get("best") if isinstance(ev.get("best"), dict) else {}
    bits: list[str] = []
    if best.get("title"):
        bits.append(_s(best.get("title"), 200))
    if best.get("year"):
        bits.append(str(best.get("year")))
    if best.get("doi"):
        bits.append("DOI " + _s(best.get("doi"), 120))
    joined = "；".join(b for b in bits if b)
    return _s(f"{message}（{joined}）" if joined else message, 800)


# 相似度分档：≥ HIGH 算“高相似度”，< LOW 算“低相似度”，中间算“中等”
_SIM_HIGH = 0.90
_SIM_LOW = 0.75


def _to_similarity(value: Any) -> float | None:
    """把证据里的 similarity 归一成 0~1 的浮点数（无值/非法值返回 None）。"""
    if isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num:                      # NaN
        return None
    return round(max(0.0, min(1.0, num)), 4)


def _ev_similarity(ev: Any) -> float | None:
    """证据里「对上的那条」的标题相似度（0~1）；没有就返回 None。"""
    if not isinstance(ev, dict):
        return None
    best = ev.get("best") if isinstance(ev.get("best"), dict) else {}
    sim = _to_similarity(best.get("similarity"))
    if sim is not None:
        return sim
    # best 没给相似度时，退一步用候选里最高的那个（仅作参考）
    scores = [_to_similarity((c or {}).get("similarity"))
              for c in (ev.get("candidates") or []) if isinstance(c, dict)]
    scores = [s for s in scores if s is not None]
    return max(scores) if scores else None


def run_note_out_agent(llm: LlmClient, *, paper: dict, sections: dict,
                       notes: dict, instructions: str = "",
                       verify_all: bool | None = None,
                       scholar: dict | None = None,
                       store=None, doc_id: str = "",
                       refresh_ref_cache: bool = False) -> dict:
    """跑 Agent 工具循环，再生成**AI 分析部分**（不重写整份报告）。

    `llm` 直接使用 `agents/llm.py` 的 `LlmClient`（不经过 `translate.Translator` 转发）。
    `paper` / `sections` / `notes` 都由 `note_out.py` 准备好（纯数据）；
    返回值只有 AI 能提供的部分：`summary` / `paper_overview` / `notes_analysis` /
    `references_stats` / `references_review` / `code_repositories` / `conclusion` /
    `next_steps` / `evidence` —— 分节、统计、参考文献结构检查等确定性内容仍由
    `build_mechanical_report()` 提供，两边由 `merge_agent_report()` 合并成最终 `report`。
    LLM 不可用时抛 `LlmUnavailable`（上层按 `allow_fallback` 降级为机械导出）。

    `verify_all` 控制「是否先把整张参考文献列表自动核验一遍」：默认读环境变量
    `NOTE_OUT_VERIFY_ALL`（缺省为开），测试/离线环境可以直接传 `False`。

    `scholar`：当前账号在「设置 → 学术检索」里配的学术库 Key（键名
    `OPENALEX_API_KEY` / `SCHOLARLY_MAILTO` / `WEB_SEARCH_PROVIDER`），
    不传就用环境变量 / `.env`。

    `store` / `doc_id`：参考文献核验结果的**缓存位置**（`store.get_refcheck` /
    `set_refcheck`）。传了就把整张列表的核验结论存下来，下次导出（以及并发导出
    这篇论文的其它请求）直接复用、只查缺的那几条，不再每条都联网重查。
    `refresh_ref_cache=True` 强制忽略旧缓存重新核验（`NOTE_OUT_REF_CACHE=0` 可关掉缓存）。
    """
    state: dict = {"references": {}, "code": None, "scholar": dict(scholar or {})}
    if verify_all is None:
        verify_all = _env_value("NOTE_OUT_VERIFY_ALL").lower() not in (
            "0", "false", "no", "off")
    if verify_all:
        # 全量核验放在进模型之前：既能让报告给出准确条数，
        # 也省掉「让模型自己挑哪几条去查」这一步（原本最多只能查 12 条）。
        # 有 store/doc_id 时走缓存；同一篇论文并发导出只让一个请求联网核验。
        lock = _ref_lock(f"note-out-refcheck:{doc_id}") if doc_id else None
        if lock is not None:
            with lock:
                _verify_with_cache(sections, state, store=store, doc_id=doc_id,
                                   cfg=state["scholar"] or None,
                                   refresh=refresh_ref_cache)
        else:
            _verify_with_cache(sections, state, store=store, doc_id=doc_id,
                               cfg=state["scholar"] or None,
                               refresh=refresh_ref_cache)
    system = SKILL.system_prompt
    msgs: list[dict] = [{"role": "user",
                         "content": _agent_context(paper, sections, notes,
                                                   instructions, state)}]

    def execute_tool(name: str, args: dict) -> dict:
        return _execute_tool(name, args, paper=paper, sections=sections,
                             notes=notes, state=state)

    # 循环（轮数 / 调用次数上限、tool_calls 与 tool 消息必须成对）在统一运行时里；
    # 导出是**阻塞模式**，只关心工具对 state 的副作用，事件不往外发。
    for _event in run_tool_loop(
            complete=blocking_completion(llm), system=system, messages=msgs,
            skill=SKILL, execute_tool=execute_tool):
        pass

    # 模型在工具循环里可能把某条 not_found 复核成 verified：把更新后的证据再存一次
    if verify_all:
        save_reference_cache(store, sections, doc_id,
                             state.get("references") or {},
                             cfg=state["scholar"] or None)
    return _synthesize_report(llm, paper=paper, sections=sections,
                              notes=notes, state=state, instructions=instructions)


# =====================================================================
#  结构化报告
# =====================================================================
def _s(v: Any, limit: int) -> str:
    return " ".join(str(v or "").split())[:limit]


def _list(v: Any, limit: int, chars: int) -> list[str]:
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list):
        return []
    out: list[str] = []
    for item in v:
        text = _s(item, chars)
        if text:
            out.append(text)
        if len(out) >= limit:
            break
    return out


def _notes_analysis(raw: Any) -> dict:
    data = raw if isinstance(raw, dict) else {}
    themes = []
    raw_themes = data.get("themes")
    if isinstance(raw_themes, dict):
        raw_themes = list(raw_themes.values())
    for t in (raw_themes or [])[:8] if isinstance(raw_themes, list) else []:
        if isinstance(t, dict):
            title = _s(t.get("title"), 120)
            points = _list(t.get("points"), 10, 500)
        else:
            title, points = _s(t, 120), []
        if title or points:
            themes.append({"title": title or "要点", "points": points})
    return {
        "overview": _s(data.get("overview"), 2000),
        "themes": themes,
        "connections": _list(data.get("connections"), 12, 500),
        "questions": _list(data.get("questions"), 12, 500),
        "next": _list(data.get("next"), 12, 500),
    }


def _paper_overview(raw: Any) -> dict:
    data = raw if isinstance(raw, dict) else {}
    return {
        "problem": _s(data.get("problem"), 1000),
        "method": _s(data.get("method"), 1500),
        "contributions": _list(data.get("contributions"), 10, 500),
        "findings": _list(data.get("findings"), 10, 500),
        "limitations": _list(data.get("limitations"), 8, 500),
    }


def _clean_ref_review(raw: Any, evidence: dict) -> list[dict]:
    rows: list[dict] = []
    seen: set[int] = set()
    ev_map = (evidence or {}).get("references") or {}
    for row in raw if isinstance(raw, list) else []:
        if not isinstance(row, dict):
            continue
        try:
            rid = int(row.get("id") or row.get("reference_id") or 0)
        except (TypeError, ValueError):
            continue
        if rid <= 0 or rid in seen:
            continue
        status = str(row.get("status") or "").strip().lower()
        ev = ev_map.get(rid) or {}
        ev_status = str(ev.get("status") or "").strip().lower()
        if ev_status in _STRONG_STATUS:
            # 状态以工具/自动核验为准（模型只能改写说明），保证与统计数字一致
            status = ev_status
        if status not in _STRONG_STATUS:
            continue
        seen.add(rid)
        rows.append({"id": rid, "status": status,
                     "similarity": _ev_similarity(ev),
                     "note": _s(row.get("note"), 800)})
    # 证据里有、但模型没写的条目：按证据补上（状态以工具为准）
    for rid, ev in sorted(ev_map.items()):
        if rid in seen:
            continue
        rows.append({
            "id": rid,
            "status": ev.get("status") if ev.get("status") in _STRONG_STATUS else "unverified",
            "similarity": _ev_similarity(ev),
            "note": _ref_note(ev),
        })
    rows.sort(key=lambda r: r["id"])
    return rows


def _ref_similarity_summary(rows: list[dict]) -> dict:
    """`references_review` 的相似度分布统计（高 / 中 / 低各几条）。

    阈值：`similarity >= 0.90` 高；`0.75 ~ 0.90` 中等；`< 0.75` 低。
    没有相似度（没检索到结果 / 接口没回 similarity）的条数单独记在 `missing` 里。
    """
    rows = [r for r in (rows or []) if isinstance(r, dict)]
    sims = [float(r["similarity"]) for r in rows
            if isinstance(r.get("similarity"), (int, float))
            and not isinstance(r.get("similarity"), bool)]
    high = sum(1 for s in sims if s >= _SIM_HIGH)
    low = sum(1 for s in sims if s < _SIM_LOW)
    medium = len(sims) - high - low
    total = len(rows)
    missing = total - len(sims)
    avg = round(sum(sims) / len(sims), 4) if sims else None
    lo = round(min(sims), 4) if sims else None
    hi = round(max(sims), 4) if sims else None
    if sims:
        text = (f"共 {total} 条：高相似度（≥{_SIM_HIGH:.2f}）{high} 条、"
                f"中等（{_SIM_LOW:.2f}–{_SIM_HIGH:.2f}）{medium} 条、"
                f"低相似度（<{_SIM_LOW:.2f}）{low} 条；"
                f"平均 {avg:.3f}，最低 {lo:.3f}，最高 {hi:.3f}。")
        if missing:
            text += f"另有 {missing} 条没有相似度（未检索到结果）。"
    else:
        text = "没有可统计的相似度（未检索到匹配文献）。"
    return {
        "total": total,
        "with_similarity": len(sims),
        "missing": missing,
        "high": high,
        "medium": medium,
        "low": low,
        "avg": avg,
        "min": lo,
        "max": hi,
        "thresholds": {"high": _SIM_HIGH, "low": _SIM_LOW},
        "text": text,
    }


def _clean_code_review(raw: Any, evidence: dict) -> list[dict]:
    rows: list[dict] = []
    seen: set[str] = set()
    for row in raw if isinstance(raw, list) else []:
        if not isinstance(row, dict):
            continue
        url = _clean_code_url(row.get("url") or "")
        if not _valid_code_url(url) or url.lower() in seen:
            continue
        seen.add(url.lower())
        rows.append({"url": url, "verified": bool(row.get("verified")),
                     "note": _s(row.get("note"), 500)})
    code_ev = (evidence or {}).get("code") or {}
    for cand in code_ev.get("candidates") or []:
        url = _clean_code_url(cand.get("url") or "")
        if not _valid_code_url(url) or url.lower() in seen:
            continue
        seen.add(url.lower())
        rows.append({
            "url": url,
            "verified": bool(cand.get("verified")),
            "note": _s(cand.get("note") or cand.get("description") or "", 500),
        })
    return rows[:10]


def _evidence_view(state: dict) -> dict:
    refs = []
    for rid, ev in sorted(((state or {}).get("references") or {}).items()):
        refs.append({
            "id": rid,
            "status": ev.get("status") or "unverified",
            "query": _s(ev.get("query"), 300),
            "best": ev.get("best"),
            "candidates": (ev.get("candidates") or [])[:MAX_TOOL_CANDIDATES],
            "errors": (ev.get("errors") or [])[:4],
        })
    code = (state or {}).get("code") or {}
    return {
        "references": refs,
        "code_search": {
            "message": _s(code.get("message"), 300),
            "candidates": (code.get("candidates") or [])[:MAX_TOOL_CANDIDATES],
            "errors": (code.get("errors") or [])[:4],
        },
    }


def _report_payload(paper: dict, sections: dict, notes: dict, state: dict,
                    instructions: str) -> str:
    refs = _refs_of(sections)
    ref_lines = [f"[{e.get('index') or i}] " + _norm_text(e.get("text"),
                                                          MAX_REF_TEXT_CHARS)
                 for i, e in enumerate(refs[:MAX_REFS], 1)]
    evidence = _evidence_view(state)
    # 全量核验后证据条数可能上百条：verified 的只留“对上的那一条”的摘要，
    # 没过的才保留候选与错误，避免把模型的上下文塞爆。
    compact_refs = []
    for row in evidence["references"]:
        if row.get("status") == "verified":
            best = row.get("best") or {}
            compact_refs.append({
                "id": row.get("id"), "status": "verified",
                "matched": _s(best.get("title"), 200),
                "year": best.get("year"),
                "doi": _s(best.get("doi"), 80),
                "similarity": best.get("similarity"),
            })
        else:
            compact_refs.append(row)
    payload = {
        "reference_stats": _reference_stats(sections, state),
        "paper": {
            "title": paper.get("title") or "",
            "num_pages": paper.get("num_pages") or 0,
            "parser": paper.get("parser") or "",
        },
        "sections": {
            "abstract": _norm_text((sections.get("abstract") or {}).get("text"),
                                   MAX_ABSTRACT_CHARS),
            "main_text": _norm_text((sections.get("main_text") or {}).get("text"),
                                    MAX_MAIN_CHARS),
            "appendix": _norm_text((sections.get("appendix") or {}).get("text"),
                                   MAX_APPENDIX_CHARS),
            "references": ref_lines,
        },
        "notes": _notes_text(notes),
        "evidence": {"references": compact_refs,
                     "code_search": evidence["code_search"]},
        "instructions": (instructions or "")[:2000],
    }
    return json.dumps(payload, ensure_ascii=False)


def _notes_analysis_empty(data: dict | None) -> bool:
    data = data if isinstance(data, dict) else {}
    return not any((data.get("overview"), data.get("themes"),
                    data.get("connections"), data.get("questions"),
                    data.get("next")))


def _fallback_notes_analysis(notes: dict) -> dict:
    """模型没给 `notes_analysis` 时的兜底：按页码把笔记**原样**归成主题。

    只搬运（页码 + 笔记原文），不替用户下结论 —— 目的是让导出 JSON 和图片第三栏
    在任何情况下都有「笔记整理」，而不是因为模型偷懒就整块缺失。
    """
    groups: dict[str, list[str]] = {}
    count = 0
    for n in (notes or {}).get("sentence_notes") or []:
        if not isinstance(n, dict):
            continue
        text = _s(n.get("note"), 300)
        if not text:
            continue
        page = n.get("page")
        groups.setdefault(f"P{page}" if page else "未标页码", []).append(text)
        count += 1
        if count >= MAX_NOTES_ROWS:
            break
    for n in (notes or {}).get("free_notes") or []:
        if not isinstance(n, dict):
            continue
        text = _s(n.get("text"), 300)
        title = _s(n.get("title"), 120)
        if not (text or title):
            continue
        groups.setdefault("独立笔记", []).append(
            f"{title}：{text}" if title and text else (title or text))
        count += 1
        if count >= MAX_NOTES_ROWS + 40:
            break
    if not count:
        return {"overview": "", "themes": [], "connections": [],
                "questions": [], "next": []}
    return {
        "overview": f"共 {count} 条笔记，按页码归类如下。",
        "themes": [{"title": title, "points": points[:8]}
                   for title, points in list(groups.items())[:8]],
        "connections": [], "questions": [], "next": [],
    }


def _synthesize_report(llm: LlmClient, *, paper: dict, sections: dict,
                       notes: dict, state: dict, instructions: str) -> dict:
    """让模型产出**AI 分析部分**（总结 / 论文要点 / 笔记整理 / 核验说明 / 结论）。

    分节、统计、参考文献结构检查这些确定性内容不靠模型输出 —— 它们已经在机械报告里，
    本函数的结果由 `merge_agent_report()` 叠加到机械报告上。
    """
    raw = llm.chat_json(
        _REPORT_SYSTEM,
        _report_payload(paper, sections, notes, state, instructions),
        temperature=0.2)
    data = raw if isinstance(raw, dict) else {}
    ref_review = _clean_ref_review(data.get("references_review"), state)
    notes_analysis = _notes_analysis(data.get("notes_analysis"))
    if _notes_analysis_empty(notes_analysis):
        # 模型没整理笔记：用原样笔记兜底，保证「笔记整理」不会整块缺失
        notes_analysis = _fallback_notes_analysis(notes)
    report = {
        "summary": _s(data.get("summary"), 3000),
        "paper_overview": _paper_overview(data.get("paper_overview")),
        "notes_analysis": notes_analysis,
        "references_stats": _reference_stats(sections, state),
        "references_review": ref_review,
        "references_review_summary": _ref_similarity_summary(ref_review),
        "code_repositories": _clean_code_review(data.get("code_repositories"), state),
        "conclusion": _s(data.get("conclusion"), 2000),
        "next_steps": _list(data.get("next_steps"), 10, 500),
        "evidence": _evidence_view(state),
    }
    if not any((report["summary"], report["conclusion"],
                report["paper_overview"].get("method"),
                report["notes_analysis"].get("overview"),
                report["references_review"], report["code_repositories"])):
        raise LlmUnavailable("模型没有返回可用的 AI 分析，请重试")
    return report
