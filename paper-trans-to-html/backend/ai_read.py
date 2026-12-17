"""模块八 · AI 辅助阅读（文末：把笔记整理清楚 + 就这篇聊下去）

定位：一篇文章读到结尾（进度 ≥ 95%）时，把它上面的**笔记**整理成结构化摘要，
并在同一屏提供对话 —— 目标是「帮用户想清楚」，不是「替用户读书」。

只依赖 `translate.Translator`（OpenAI 兼容后端）：Google 免费兜底只会逐句翻译，
这类任务会直接抛 `LlmUnavailable`，前端提示去「⚙ 设置 → LLM 服务」配 Key。

对外函数：

| 函数 | 作用 |
| --- | --- |
| `page_text()` | 拼一页正文与该页公式 LaTeX（对话与章节读取共用） |
| `article_text()` | 把整篇正文（含每页公式 LaTeX）压成对话上下文（兼容旧调用） |
| `build_summary()` | 把笔记整理成 JSON 摘要（总览 / 主题 / 关联 / 疑问 / 下一步） |
| `reply_chat()` | 带着正文、笔记与摘要聊一轮，返回助手正文（整段） |
| `reply_chat_stream()` | 同上，但**逐段 yield**，给前端做流式显示 |

对话的上下文（`chat_payload()`）支持两种形态：普通对话可传 `article`（整篇正文）；
阅读 Agent 走目录模式，只传 `outline` 与 `loaded_sections`，正文由 `paper_sections`
按 Agent 选择读取。`page_text()` 把每页正文与**该页公式的 LaTeX**（整页 OCR 路线的
`kind="formula"` 块；旧 doc.json 里还有 `pages[].formula_boxes`）拼在一起 ——
不然模型只看得见笔记，答不了「这篇论文讲了什么 / 这个公式是什么」。


`build_summary()` 除了笔记，还能带上**上一版整理**（`previous`，可能被用户手改过）与
**已发生的对话**（`chat`）—— 这就是「重新整理」把讨论成果并进来的方式。
`clean_summary(loose=True)` 给手工编辑用：上限放宽，不会把用户写的内容默默截掉。

`reply_chat_stream()` 与 `reply_chat()` 走同一个提示词（`chat_payload()` 共用），
只是把 `Translator.chat()` 换成 `Translator.chat_stream()`。

摘要为什么是 **JSON** 而不是 Markdown：结构化数据可以直接渲染成卡片；而且模型
偶尔字段缺失/类型不对，`clean_summary()` 能逐字段兜住，不会把页面弄花。
（**对话正文**是 Markdown：前端 `r2-md.js` 自带一个小渲染器负责排版，不引第三方
库；整理结果里的自由文本条目也过它 —— 所以字段内容里的 `**加粗**`、行内代码等
行内写法同样能显示成样式。）

笔记上下文 `[{sent, note, page}]` 由前端提供 —— 只有前端知道「这条笔记挂在哪句话上」
（句子切分在 `reader2.js` 里做），后端负责收敛长度并拼成提示词。

**带工具的对话 Agent 不在这里**：工具声明、工具循环与实现（按需读章节 / 写整理
卡片、定位页面 / 文本块）已在 `agents/skills/ai_read.py`（技能「辅助阅读」）与
`paper_sections.py`，循环本身在 `agents/agent.py`；本模块只保留共用的上下文拼装
（`chat_payload()`）与笔记整理。
"""
from __future__ import annotations

import hashlib
from typing import Iterable, Iterator

from .agents.llm import LlmUnavailable
from .translate import Translator

MAX_NOTES = 200            # 送进模型的笔记条数上限
MAX_SENT_CHARS = 600       # 单条「原句」截断
MAX_NOTE_CHARS = 1500      # 单条笔记截断
MAX_CONTEXT_CHARS = 12000  # 拼给模型的笔记上下文总长上限
MAX_ARTICLE_CHARS = 60000  # 对话上下文里的整篇正文（含公式 LaTeX）总长上限，按页截断
MAX_HISTORY = 20           # 聊天回灌的历史条数（不含本次提问）
MAX_REPLY_CHARS = 6000     # 助手回复保留长度上限（防模型跑飞）
MAX_CHAT_TURNS = 24        # 「重新整理」时把对话当素材：最多带几轮
MAX_CHAT_CHARS = 8000      # 「重新整理」时对话素材的总长上限

# 手工编辑整理结果时的上限（比模型输出宽松，避免把用户写的东西默默截掉）
EDIT_THEMES = 12
EDIT_POINTS = 20
EDIT_ITEMS = 20
EDIT_TITLE_CHARS = 200
EDIT_ITEM_CHARS = 1200
EDIT_OVERVIEW_CHARS = 4000

_SUMMARY_SYSTEM = (
    "你是学术阅读助手。用户读一篇论文时做了若干条笔记，你的任务是**把他的笔记整理清楚**，"
    "让他看清自己记了什么、这些点之间有什么关系、还有什么没想清楚。\n"
    "规则：\n"
    "1. 只依据用户给的「笔记 + 它挂在哪句话上」，**不要引入论文之外的资料**，也不要编造论文内容。\n"
    "2. 用**中文**输出；关键术语可以保留英文原词。\n"
    "3. 忠实于笔记：不要替用户下他还没下的结论；笔记之间若互相矛盾，指出来，而不是抹平。\n"
    "4. `overview`：3~5 句，概括**这些笔记整体在关心什么**（不是概括整篇论文）。\n"
    "5. `themes`：把笔记按主题分成 1~5 组，每组一个短标题 + 若干条要点；"
    "每条要点尽量带上页码（如「P3」）。\n"
    "6. `connections`：笔记之间的关联 / 递进 / 冲突（没有就给空数组）。\n"
    "7. `questions`：从笔记里能看出、但还没被回答的问题（目的是帮他想下去，不是给答案）。\n"
    "8. `next`：接下来可以做的事（回去读哪一节、验证什么、补什么笔记）。\n"
    "9. 没有内容的字段返回空数组，**不要**写「暂无」「无」之类的占位符。\n"
    "10. 如果给了「上一版整理」：以它为基础**增量更新** —— 我自己改过、又没被"
    "笔记或对话推翻的内容要原样保留，别因为换了措辞就把内容丢掉。\n"
    "11. 如果给了「我们之后的对话」：把我已经聊清楚/确认过的结论并进 `themes` 与 `next`，"
    "把新冒出来的疑问并进 `questions`。\n"
    "12. 不要在结果里出现「上一版」「对话中提到」「用户改成」这类元话术，"
    "直接写成结论本身。\n"
    "13. 数学公式一律用 `$…$`（行内）/ `$$…$$`（独立成行）包起来，**不要**用反引号或"
    "代码块写公式，也不要用 `\\(…\\)`。\n"
    "只输出 JSON：{\"overview\": \"...\", \"themes\": [{\"title\": \"...\", \"points\": [\"...\"]}],"
    " \"connections\": [\"...\"], \"questions\": [\"...\"], \"next\": [\"...\"]}"
)

_CHAT_SYSTEM = (
    "你是学术阅读助手，正在和用户讨论他正在读的一篇论文。下面会给出这篇论文的标题、"
    "目录（或已提供的正文；解析时公式在正文里被擦成了等长空格，因此每页末尾附有该页"
    "公式的 LaTeX 列表，正文里的空位要对照它来理解）、此前已读章节、他做的笔记、"
    "以及此前生成的笔记整理。\n"
    "原则：\n"
    "1. 以**帮他想清楚**为目标：先给结构和思路，再给结论；需要时反问一句帮助他往下想，"
    "但一次最多问一个问题。\n"
    "2. 依据下面提供的论文目录、已读章节正文与笔记回答（目录模式下可用章节读取工具"
    "获取正文）；里面没有的就说「论文里没有提到」，并指出还需要看哪一部分，"
    "**不要编造论文内容**。\n"
    "3. 用中文回答，简洁（一般 150~400 字）；必要时用小标题或短列表，不要空话、不要复述问题。\n"
    "4. 引用论文 / 笔记时带上页码（如 P4）。\n"
    "5. 数学公式一律用 `$…$`（行内）/ `$$…$$`（独立成行）包起来，**不要**用反引号或"
    "代码块写公式，也不要用 `\\(…\\)`。"
)


def clean_notes(raw) -> list[dict]:
    """收敛前端传来的笔记上下文：条数、单条长度、总长度都设上限。"""
    out: list[dict] = []
    if not isinstance(raw, list):
        return out
    used = 0
    for r in raw[:MAX_NOTES]:
        if not isinstance(r, dict):
            continue
        note = " ".join(str(r.get("note") or "").split())[:MAX_NOTE_CHARS]
        if not note:
            continue                                  # 空笔记不占位置
        sent = " ".join(str(r.get("sent") or "").split())[:MAX_SENT_CHARS]
        try:
            page = int(r.get("page") or 0)
        except Exception:
            page = 0
        note_id = str(r.get("id") or "")[:100]
        title = " ".join(str(r.get("title") or "").split())[:200]
        size = len(sent) + len(note) + len(note_id) + len(title) + 24
        if used + size > MAX_CONTEXT_CHARS:
            break
        row = {"sent": sent, "note": note, "page": max(0, page)}
        if note_id:
            row["id"] = note_id
        if title:
            row["title"] = title
        out.append(row)
        used += size
    return out


def notes_text(notes: list[dict]) -> str:
    """把笔记拼成给模型看的文本：一条一段，带页码与它挂在哪句话上。"""
    if not notes:
        return "（还没有笔记）"
    blocks: list[str] = []
    for i, n in enumerate(notes, 1):
        lines = [f"{i}. " + (f"【ID: {n['id']}】" if n.get("id") else "")
                 + (f"【第 {n['page']} 页】" if n.get("page") else "")]
        if n.get("title"):
            lines.append(f"   标题：{n['title']}")
        if n.get("sent"):
            lines.append(f"   原文句：{n['sent']}")
        lines.append(f"   我的笔记：{n['note']}")
        blocks.append("\n".join(lines))
    return "\n".join(blocks)


def notes_fingerprint(rows) -> str:
    """笔记指纹：包含句子关联、独立笔记标题与内容，与时间无关。

    用它判断已生成的整理是否过期 —— 比时间戳可靠：同一秒内改笔记也看得出来，
    换台机器/时区不一致也不会误判。`rows` 是存储层的笔记（含 `block_id` 与 `text`）。
    """
    parts = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        text = str(row.get("text") or "").strip()
        block_id = str(row.get("block_id") or "")
        if block_id:
            parts.append(f"{block_id}\x01{text}")
        else:
            parts.append(f"\x03{str(row.get('id') or '')}\x01"
                         f"{str(row.get('title') or '').strip()}\x01{text}")
    parts.sort()
    return hashlib.sha1("\x02".join(parts).encode("utf-8")).hexdigest()[:16]


def _str_list(value, limit: int, item_chars: int) -> list[str]:
    """把「可能是字符串、可能是数组」的字段收敛成干净的字符串列表。"""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for v in value:
        s = " ".join(str(v or "").split())
        if s:
            out.append(s[:item_chars])
        if len(out) >= limit:
            break
    return out


def clean_summary(data, *, loose: bool = False) -> dict:
    """把（模型返回或用户手改的）JSON 收敛成固定结构。

    `loose=True` 给**手工编辑**用：条数与字数上限放宽，免得把用户写的内容默默截掉；
    模型输出用默认上限，防它跑飞。字段缺失/类型不对在这两种情况下都能兜住。
    """
    max_themes = EDIT_THEMES if loose else 5
    max_points = EDIT_POINTS if loose else 8
    max_items = EDIT_ITEMS if loose else 8
    max_title = EDIT_TITLE_CHARS if loose else 80
    item_chars = EDIT_ITEM_CHARS if loose else 300
    over_chars = EDIT_OVERVIEW_CHARS if loose else 1500
    data = data if isinstance(data, dict) else {}
    themes: list[dict] = []
    raw_themes = data.get("themes")
    if isinstance(raw_themes, dict):                 # 有的模型会包一层 {1: {...}}
        raw_themes = list(raw_themes.values())
    for t in (raw_themes or [])[:max_themes] if isinstance(raw_themes, list) else []:
        if isinstance(t, dict):
            title = " ".join(str(t.get("title") or "").split())[:max_title]
            points = _str_list(t.get("points"), max_points, item_chars)
        else:
            title = " ".join(str(t or "").split())[:max_title]
            points = []
        if title or points:
            themes.append({"title": title or "要点", "points": points})
    return {
        "overview": " ".join(str(data.get("overview") or "").split())[:over_chars],
        "themes": themes,
        "connections": _str_list(data.get("connections"), max_items, item_chars),
        "questions": _str_list(data.get("questions"), max_items, item_chars),
        "next": _str_list(data.get("next"), max_items, item_chars),
    }


def summary_empty(summary: dict | None) -> bool:
    """摘要里一条可用内容都没有（模型偶尔会返回空壳）。"""
    if not isinstance(summary, dict):
        return True
    if (summary.get("overview") or "").strip():
        return False
    return not any(summary.get(k) for k in ("themes", "connections", "questions", "next"))


def summary_text(summary: dict | None) -> str:
    """把摘要压成文本，给对话当上下文（也用于回灌给模型）。"""
    if not isinstance(summary, dict):
        return ""
    lines: list[str] = []
    if summary.get("overview"):
        lines.append("【总览】" + summary["overview"])
    for t in summary.get("themes") or []:
        lines.append("【主题】" + (t.get("title") or ""))
        lines.extend("  - " + p for p in (t.get("points") or []))
    for key, label in (("connections", "关联"), ("questions", "待想清楚"),
                       ("next", "下一步")):
        rows = summary.get(key) or []
        if rows:
            lines.append(f"【{label}】")
            lines.extend("  - " + r for r in rows)
    return "\n".join(lines)


def _plain_text(content) -> str:
    """消息 `content` 的纯文本（可能是字符串，也可能是多模态分片数组；图片忽略）。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for p in content:
            if isinstance(p, str):
                parts.append(p)
            elif isinstance(p, dict):
                text = p.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return " ".join(parts)
    return ""


def history_text(chat) -> str:
    """把已发生的对话压成给模型看的文本（「重新整理」时当素材用）。

    只保留 `role` + `content`，并按轮数与总长度收敛 —— 整理任务不需要逐字精确。
    多模态消息（分片数组 / `images`）只取文本部分。
    """
    rows: list[str] = []
    used = 0
    for m in (chat or [])[-MAX_CHAT_TURNS:]:
        if not isinstance(m, dict):
            continue
        content = " ".join(_plain_text(m.get("content")).split())
        if not content:
            continue
        line = ("我：" if m.get("role") == "user" else "AI：") + content[:MAX_NOTE_CHARS]
        if used + len(line) > MAX_CHAT_CHARS:
            break
        rows.append(line)
        used += len(line)
    return "\n".join(rows)


def _formula_row(latex: str, class_name: str, pos) -> dict:
    """一条公式记录：`{latex, class_name, pos}`，`pos` 是归一化的 `(cy, cx)`。"""
    return {"latex": latex, "class_name": class_name, "pos": pos}


def _page_formulas(page: dict) -> list[dict]:
    r"""页面里的公式（LaTeX + 位置），两个来源合并：

      * `pages[].texts[]` 里 `kind="formula"` 且带 `latex` 的块 —— **当前流程**
        （Surya 2 / Unlimited-OCR 整页 OCR 下发的独立公式块），位置由块框 x/y/w/h 折算；
      * `pages[].formula_boxes` —— 本地 PyMuPDF 公式覆盖框
        字段（该链路已移除），旧 doc.json 里仍可能存在；识别失败（`error`）或没有
        LaTeX 的条目跳过。`bbox_norm = [cx, cy, w, h]`。
    """
    rows: list[dict] = []
    for fb in page.get("formula_boxes") or []:
        if not isinstance(fb, dict) or fb.get("error"):
            continue
        latex = str(fb.get("latex") or "").strip()
        if not latex:
            continue
        pos = None
        bbox = fb.get("bbox_norm")
        if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
            try:                           # YOLO 口径：cx, cy 在前
                pos = (float(bbox[1]), float(bbox[0]))
            except (TypeError, ValueError):
                pos = None
        rows.append(_formula_row(latex, str(fb.get("class_name") or ""), pos))
    try:
        pw = float(page.get("w") or 0.0)
        ph = float(page.get("h") or 0.0)
    except (TypeError, ValueError):
        pw = ph = 0.0
    for blk in page.get("texts") or []:
        if not isinstance(blk, dict) or blk.get("kind") != "formula":
            continue
        latex = str(blk.get("latex") or "").strip()
        if not latex:
            continue
        pos = None
        if pw > 0 and ph > 0:
            try:
                pos = ((float(blk.get("y") or 0.0) + float(blk.get("h") or 0.0) / 2) / ph,
                       (float(blk.get("x") or 0.0) + float(blk.get("w") or 0.0) / 2) / pw)
            except (TypeError, ValueError):
                pos = None
        rows.append(_formula_row(latex, "formula_block", pos))
    return rows


def _ordered_formulas(rows: list[dict]) -> list[dict]:
    """公式按阅读顺序排（先上下、再左右），同一位置的重复项去重。

    服务组偶尔把一条公式同时标成 `DisplayedFormulaLine` 与 `InlineFormula`（实测有，
    两条 LaTeX 相同、位置几乎重合），只保留先出现的那条。
    """
    ordered = sorted(rows, key=lambda r: (r["pos"] is None, r["pos"] or (0.0, 0.0)))
    out: list[dict] = []
    for row in ordered:
        if row["pos"]:
            dup = any(o["pos"] and o["latex"] == row["latex"]
                      and abs(o["pos"][0] - row["pos"][0]) < 0.01
                      and abs(o["pos"][1] - row["pos"][1]) < 0.01 for o in out)
            if dup:
                continue
        out.append(row)
    return out


def page_text(page: dict, page_no: int) -> str:
    """一页正文 + 该页公式 LaTeX（页码从 1 开始）；空页返回空串。

    解析时公式字形被擦成等长空格（见 `pdf_parser` 包文档），正文里那些空位看不出
    公式内容；把该页公式按阅读顺序列在页尾，模型就能把两者对上。
    """
    if not isinstance(page, dict):
        return ""
    lines: list[str] = []
    for blk in page.get("texts") or []:
        if not isinstance(blk, dict):
            continue
        if blk.get("kind") == "formula" and str(blk.get("latex") or "").strip():
            continue                   # 旧数据的公式块：内容并入页尾公式列表
        t = str(blk.get("text") or "").strip()
        if t:
            lines.append(t)
    formulas = _ordered_formulas(_page_formulas(page))
    if not lines and not formulas:
        return ""
    block = [f"【第 {page_no} 页】", *lines]
    if formulas:
        block.append("〔本页公式 LaTeX（按阅读顺序）〕")
        block.extend(
            f"{i}. " + ("（行内）" if "inline" in f["class_name"].lower() else "")
            + "$" + f["latex"] + "$"
            for i, f in enumerate(formulas, 1))
    return "\n".join(block)


def article_text(doc: dict, *, max_chars: int = MAX_ARTICLE_CHARS) -> str:
    """把整篇正文压成给对话模型看的文本：**每页正文 + 该页公式的 LaTeX**。

    `doc` 是存储层的版式文档（`store.read_doc()` 的返回值），这里只读 `pages`；
    没有可读内容时返回空串，调用方据此省略整个正文段。超过 `max_chars` 时**按页
    截断**（不会截半页就断供），并附一句说明页码总数的提示。
    """
    pages = (doc or {}).get("pages") or []
    chunks: list[str] = []
    used = 0
    kept = 0
    for pi, pg in enumerate(pages, start=1):
        text = page_text(pg, pi)
        if not text:
            continue
        size = len(text) + 2
        if used + size > max_chars:
            if kept == 0:                  # 第一页就超长：至少给出截断后的开头
                chunks.append(text[:max_chars] + "…")
                chunks.append(f"…（本页起内容已截断；全文共 {len(pages)} 页）")
            else:
                chunks.append(f"…（全文共 {len(pages)} 页，超出输入上限；"
                              f"第 {pi} 页起已省略）")
            break
        chunks.append(text)
        used += size
        kept += 1
    return "\n\n".join(chunks)


def _summary_prompt(*, title: str, notes: list[dict], pages: int = 0,
                    progress: float = 0.0, previous: dict | None = None,
                    chat=None) -> str:
    if not notes:
        raise LlmUnavailable("还没有笔记可以整理：先在正文里选中句子写几条笔记")
    head = [f"论文标题：{title or '（未知）'}"]
    if pages:
        pct = round(max(0.0, min(1.0, float(progress or 0))) * 100)
        head.append(f"论文共 {pages} 页，我读到 {pct}%")
    parts = ["\n".join(head) + f"\n\n我的笔记（共 {len(notes)} 条）：\n" + notes_text(notes)]
    prev = summary_text(previous)
    if prev:
        parts.append("===== 上一版整理（可能被我改过） =====\n" + prev)
    convo = history_text(chat)
    if convo:
        parts.append("===== 我们之后的对话 =====\n" + convo)
    parts.append("请按要求输出这一版的 JSON。")
    return "\n\n".join(parts)


def build_summary(translator: Translator, *, title: str, notes: list[dict],
                  pages: int = 0, progress: float = 0.0,
                  previous: dict | None = None, chat=None) -> dict:
    """把笔记整理成结构化摘要。LLM 不可用时抛 `LlmUnavailable`。

    `previous` 是上一版整理（**可能被用户手改过**），`chat` 是已发生的对话：
    两者都作为素材一起喂进去 —— 所以「重新整理」是把讨论成果并进来，而不是推倒重来。
    """
    user = _summary_prompt(title=title, notes=notes, pages=pages,
                           progress=progress, previous=previous, chat=chat)
    return clean_summary(translator.chat_json(_SUMMARY_SYSTEM, user,
                                              temperature=0.2))


async def build_summary_async(translator: Translator, *, title: str, notes: list[dict],
                              pages: int = 0, progress: float = 0.0,
                              previous: dict | None = None, chat=None) -> dict:
    """`build_summary()` 的异步版（LLM 请求不占工作线程）。"""
    user = _summary_prompt(title=title, notes=notes, pages=pages,
                           progress=progress, previous=previous, chat=chat)
    return clean_summary(await translator.chat_json_async(
        _SUMMARY_SYSTEM, user, temperature=0.2))

def reply_chat(translator: Translator, *, title: str, notes: list[dict],
               summary: dict | None, history: list[dict], message: str,
               article: str = "", images: list | None = None) -> str:
    """带着这篇的正文、笔记与摘要回答一轮，返回助手正文。

    `article` 是整篇正文（含每页公式 LaTeX，`article_text()` 生成）；不传也照常能聊，
    只是模型看不到全文。`images` 是附加图片：带 `label` 的 dict（论文配图，进会话上下文）
    或字符串 URL（附在本次提问上），经由 Responses API 的 `input_image` 发给模型。
    """
    system, msgs = chat_payload(title=title, notes=notes, summary=summary,
                                history=history, message=message, article=article,
                                images=images)
    reply = (translator.chat(system, msgs, temperature=0.5) or "").strip()
    if not reply:
        raise LlmUnavailable("模型没有返回内容，请重试")
    return reply[:MAX_REPLY_CHARS]


def reply_chat_stream(translator: Translator, *, title: str, notes: list[dict],
                      summary: dict | None, history: list[dict], message: str,
                      article: str = "", images: list | None = None) -> Iterator[str]:
    """流式版 `reply_chat()`：返回一个**逐段 yield 正文增量**的生成器。

    与 `reply_chat()` 一样，参数不对/没配 LLM 会在**调用时**立即抛
    `LlmUnavailable`（方便接口层先回 503）；真正的网络请求等开始迭代才发。
    总长仍然招在 `MAX_REPLY_CHARS` 以内 —— 超了就停，免得模型跑飞。
    """
    system, msgs = chat_payload(title=title, notes=notes, summary=summary,
                                history=history, message=message, article=article,
                                images=images)
    return _cap_chunks(translator.chat_stream(system, msgs, temperature=0.5),
                       MAX_REPLY_CHARS)


def _cap_chunks(chunks: Iterable[str], limit: int) -> Iterator[str]:
    """把增量流的总长度招到 `limit`：到顶就结束，不会多吐一个字。"""
    used = 0
    for c in chunks:
        text = c or ""
        if not text:
            continue
        room = limit - used
        if room <= 0:
            return
        text = text[:room]
        used += len(text)
        yield text


def _context_images(images) -> list[dict]:
    """把传入图片列表规整成 `{url, label}`。

    元素可以是字符串（data URL / URL），也可以是 dict：
    `{"url": "...", "label": "第 3 页 · Figure · 图注：…"}`（也接受 `image_url` / `data_url` / `text`）。
    没有地址的项丢掉。
    """
    rows: list[dict] = []
    for img in images if isinstance(images, list) else []:
        if isinstance(img, str):
            url, label = img.strip(), ""
        elif isinstance(img, dict):
            raw = img.get("image_url")
            url = str(raw.get("url") if isinstance(raw, dict) else (raw or "")).strip()
            if not url:
                url = str(img.get("url") or img.get("data_url") or "").strip()
            label = " ".join(str(img.get("label") or img.get("text") or "").split())
        else:
            continue
        if url:
            rows.append({"url": url, "label": label})
    return rows


def _section_ref_text(rows) -> str:
    lines: list[str] = []
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and row.get("id"):
            lines.append(f"[{row['id']}] {row.get('title') or ''}".strip())
        elif isinstance(row, str) and row.strip():
            lines.append(row.strip())
    return "\n".join(lines)


def chat_payload(*, title: str, notes: list[dict], summary: dict | None,
                 history: list[dict], message: str,
                 article: str = "", outline: str = "",
                 loaded_sections: list | None = None,
                 images: list | None = None) -> tuple[str, list[dict]]:
    """拼出对话要发给模型的 `(system, messages)`。两个对话入口共用。

    `article`（`article_text()` 生成的整篇正文）与 `outline`（目录）二选一：
    目录模式下只给目录和此前已读章节标题，正文由 Agent 通过 `read_section`
    按需读取；`loaded_sections` 是 `[{id, title}]`，只列出章节不重复正文。

    `messages` 保持 chat 风格；图片可以写在历史消息的 `content` 分片数组或 `images`
    字段里，也可以由 `images` 传入（字符串 URL，或带 `label` 的 `{"url", "label"}`），
    由 `agents/llm.py` 统一转成 Responses 的 `input_image`：

    * **带 `label` 的**（论文配图：页码 / 图注标签） → 在消息最前面拼成一条多模态
      上下文消息（“论文配图（共 N 张）”：每张前面一段标签文字 + 一张图），与论文正文
      一起作为会话上下文；
    * **不带 `label` 的** → 仍作为本次提问的附图挂在最后一条 user 消息上；
    * 多模态历史原样透传，不会被裁掉。
    """
    message = _plain_text(message).strip()
    rows = _context_images(images)
    if not message and not rows:
        raise LlmUnavailable("请输入内容")
    ctx = [f"===== 论文标题 =====\n{title or '（未知）'}"]
    article = (article or "").strip()
    outline = (outline or "").strip()
    if article:
        ctx.append("===== 论文正文（公式位置在正文里是空格；每页末尾附有该页公式的"
                   " LaTeX 列表）=====\n" + article)
    elif outline:
        ctx.append("===== 论文目录（正文按需读取：用 read_section 按 section_id 取对应章节，"
                   "read_page 取指定页；公式位置在正文里是空格，每页末尾附该页公式 LaTeX）"
                   "=====\n" + outline)
    else:
        ctx.append("（本次没拿到论文正文或目录，只能依据笔记与整理回答；"
                   "涉及正文内容时请说明这一点）")
    refs = _section_ref_text(loaded_sections)
    if refs:
        ctx.append("===== 此前已读章节（需要正文可再次 read_section）=====\n" + refs)
    ctx.extend([
        f"===== 我的笔记（共 {len(notes)} 条）=====\n{notes_text(notes)}",
        "===== 已生成的笔记整理 =====\n" + (summary_text(summary) or "（还没生成整理）"),
    ])
    labeled = [row for row in rows if row["label"]]
    question_images = [row["url"] for row in rows if not row["label"]]
    msgs: list[dict] = []
    if labeled:
        parts: list[dict] = [{
            "type": "text",
            "text": (f"===== 论文配图（共 {len(labeled)} 张）=====\n"
                     "以下图片是论文里的插图，已按页码顺序附上；每张图前面的文字是它的"
                     "页码 / 图注。回答涉及图片内容时请结合这些配图并标注页码，"
                     "不要编造图片里没画的东西。"),
        }]
        for row in labeled:
            parts.append({"type": "text", "text": row["label"]})
            parts.append({"type": "image_url", "image_url": {"url": row["url"]}})
        msgs.append({"role": "user", "content": parts})
    for m in (history or [])[-MAX_HISTORY:]:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        content = m.get("content")
        if isinstance(content, list):
            # 多模态历史（选区截图等）原样保留，由 agents/llm.py 转成 Responses 内容项
            keep = bool(content)
        else:
            content = _plain_text(content).strip()
            keep = bool(content)
        if role in ("user", "assistant") and keep:
            row = {"role": role, "content": content}
            history_images = m.get("images")
            if isinstance(history_images, list) and history_images:
                row["images"] = history_images
            msgs.append(row)
    if question_images:
        msgs.append({"role": "user", "content": message
                     if message else "请看附带的图片内容。", "images": question_images})
    else:
        msgs.append({"role": "user", "content": message})
    return _CHAT_SYSTEM + "\n\n" + "\n\n".join(ctx), msgs
