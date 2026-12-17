"""统一 Agent 运行时：技能声明 + 工具调用循环 + 历史卫生。

`agents/` 目录里只有**一套** Agent 逻辑（本文件）；两个业务能力以「技能」的形式挂在
它下面（`agents/skills/`）：

* `skills/ai_read.py` —— 辅助阅读技能：流式对话 + 写整理卡片 + 定位论文页 / 笔记；
* `skills/note_out.py` —— 笔记导出技能：只读工具（核验参考文献 / 找代码仓库）+
  结构化分析报告；
* `skills/note_out_image.py` —— Agent 笔记图片：生成绘图代码并交给 draw-sandbox 执行；
* `skills/agent_comm.py` —— 通信桥：消费 `agent_comm_service` 的 Redis Streams，
  按消息导出笔记 / 列笔记 / 回答并回包。

技能只声明「系统提示词 + 工具 + 工具执行器 + 怎么收尾」，循环本身（轮数 / 调用次数
上限、`tool_calls` 与 `tool` 消息成对、正文截断、页面动作与待确认事件）只在这里实现
一次 —— 免得两套 Agent 各写一遍循环、各自踩不同的坑。

对外接口：

| 名字 | 作用 |
| --- | --- |
| `Skill` | 技能声明：`name / title / description / system_prompt / tools` |
| `run_tool_loop()` | 统一工具循环，yield `delta` / `tool` / `action` / `confirmation` |
| `stream_completion()` | 把流式 `chat_completion_stream` 适配成循环要的事件流 |
| `blocking_completion()` | 把阻塞 `chat_completion` 适配成循环要的事件流 |
| `sanitize_tool_calls()` | 过滤无法回应的 `tool_call`（非对象 / 无 ID / 重号） |
| `balanced_history()` | 修复 `tool_calls` ↔ `tool` 消息成对（上游 400 的兜底） |

事件契约（`run_tool_loop` 的产出，调用方按需转发）：

| 事件 | 含义 |
| --- | --- |
| `{"type":"delta","text":…}` | 助手正文增量 |
| `{"type":"tool","name":…,"call_id":…,"status":"running"｜"done"｜"error","message":…,"duration_ms":…}` | 工具状态（`call_id` 对应 `tool_call.id`） |
| `{"type":"action","action":{…}}` | 工具结果里带的前端动作（写卡片 / 跳转…） |
| `{"type":"confirmation","confirmation":{…}}` | 结束时仍待用户确认的动作（技能自行决定怎么发） |
| `{"type":"usage","usage":…,"round":n,"total_usage":…}` | 上游返回用量时才有；调用方可以不转发 |
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import threading
import time
from dataclasses import dataclass, field
from functools import partial
from typing import Any, AsyncIterator, Callable, Iterator

import anyio

from .llm import LlmUnavailable

log = logging.getLogger(__name__)


# =====================================================================
#  技能声明
# =====================================================================
@dataclass(frozen=True)
class Skill:
    """一个技能：系统提示词 + 工具声明 + **循环策略**。

    技能本身**不含循环**：循环在 `run_tool_loop()` 里，工具执行器由调用方注入
    （HTTP 层要管权限 / 落库，纯数据层要管状态，两边各管各的）。

    `tools` 用 OpenAI `tools` 参数的原样结构（`[{"type":"function","function":{…}}]`），
    工具名从声明里自动解析，循环据此拒绝技能没声明的工具调用。

    策略字段（`max_rounds` / `max_calls` / …）就是 `run_tool_loop()` 的默认值：
    技能自己声明「最多跑几轮、允许多少次调用、正文留多长、温度多少」，
    调用方不用再重复传参，也不会出现四份一模一样的 `MAX_TOOL_*` 常量。
    """

    name: str
    title: str
    description: str
    system_prompt: str = ""
    tools: tuple[dict, ...] = field(default_factory=tuple)
    # ---- 循环策略（run_tool_loop 的默认值；调用方显式传参仍可覆盖）----
    max_rounds: int = 5
    max_calls: int = 12
    max_per_round: int = 0            # 0 = 不限制单轮并行调用数
    max_chars: int = 0                # 0 = 不限制正文长度
    max_tool_result_chars: int = 8000  # 单条 tool 消息正文上限（0 = 不限制）
    temperature: float = 0.3
    final_reply: bool = False         # 轮数/次数用尽后是否再要一段不带工具的收尾

    @property
    def tool_names(self) -> frozenset[str]:
        """本技能声明了哪些工具（用于校验模型返回的 `tool_call`）。"""
        names = set()
        for spec in self.tools:
            if not isinstance(spec, dict):
                continue
            fn = spec.get("function")
            name = fn.get("name") if isinstance(fn, dict) else None
            if isinstance(name, str) and name:
                names.add(name)
        return frozenset(names)

    def tool_specs(self) -> list[dict]:
        """给 LLM 的 `tools` 参数（复制一份，避免调用方改到技能声明本身）。"""
        return [dict(spec) for spec in self.tools if isinstance(spec, dict)]


# =====================================================================
#  历史卫生：tool_calls ↔ tool 消息必须严格成对
# =====================================================================
def sanitize_tool_calls(calls: Any) -> list[dict]:
    """过滤掉「无法回应」的工具调用：非对象、没有 ID、同一轮里重号。

    OpenAI 兼容后端要求 assistant 消息里的**每一个** `tool_call_id` 都紧跟一条
    对应的 `tool` 消息；留着一条回应不了的调用，下一轮整包请求就 400
    （`insufficient tool messages following tool_calls message`）。
    """
    if not isinstance(calls, (list, tuple)):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for call in calls:
        if not isinstance(call, dict):
            continue
        call_id = str(call.get("id") or "").strip()
        if not call_id or call_id in seen:
            continue
        if not isinstance(call.get("function"), dict):
            continue
        seen.add(call_id)
        out.append({**call, "id": call_id,
                    "type": call.get("type") or "function"})
    return out


def _has_message_content(value: Any) -> bool:
    """消息内容是否非空（字符串去空白；多模态分片数组只要有东西就算非空）。"""
    if isinstance(value, str):
        return bool(value.strip())
    return bool(value)


def _assistant_tool_message(parts: list[str], calls: list[dict],
                            response: dict | None) -> dict:
    """写回历史的 assistant 消息。

    Responses API 下思考模型的 `reasoning` 项必须原样回传（否则下一轮上游 400），
    `LlmClient` 把它们挂在 message 的 `_responses_items` 上，这里原样带进历史。
    """
    message: dict[str, Any] = {"role": "assistant",
                               "content": "".join(parts) or None,
                               "tool_calls": calls}
    reasoning = (response or {}).get("_responses_items")
    if isinstance(reasoning, list) and reasoning:
        message["_responses_items"] = reasoning
    return message


def balanced_history(msgs: list[dict]) -> list[dict]:
    """兜底修复工具消息历史：`tool_calls` 与 `tool` 消息必须严格成对。

    * 没有 tool 消息回应的 tool_call 直接丢掉（若整条 assistant 因此变空、
      但还有正文，就退化成一条普通 assistant 消息）；
    * 找不到主人的 tool 消息丢掉。
    """
    out: list[dict] = []
    i, total = 0, len(msgs or [])
    while i < total:
        m = msgs[i]
        if not isinstance(m, dict):
            i += 1
            continue
        role = m.get("role")
        if role != "assistant" or not m.get("tool_calls"):
            if role != "tool":                    # 孤儿 tool 消息丢掉
                out.append(m)
            i += 1
            continue
        calls = [c for c in m.get("tool_calls") or []
                 if isinstance(c, dict) and str(c.get("id") or "").strip()]
        answered: dict[str, dict] = {}
        j = i + 1
        while j < total and isinstance(msgs[j], dict) and msgs[j].get("role") == "tool":
            cid = str(msgs[j].get("tool_call_id") or "").strip()
            if cid and cid not in answered:
                answered[cid] = msgs[j]
            j += 1
        kept = [c for c in calls if str(c.get("id")).strip() in answered]
        if kept:
            row = {"role": "assistant", "content": m.get("content"),
                   "tool_calls": kept}
            if m.get("_responses_items"):
                row["_responses_items"] = m["_responses_items"]
            out.append(row)
            out.extend(answered[str(c.get("id")).strip()] for c in kept)
        elif _has_message_content(m.get("content")):
            out.append({"role": "assistant", "content": m.get("content")})
        i = j
    return out


# =====================================================================
#  LLM 适配器：把两种客户端折成同一种「事件流」
# =====================================================================
Completion = Callable[[str, list[dict], list[dict], float], Iterator[dict]]
AsyncCompletion = Callable[[str, list[dict], list[dict], float], AsyncIterator[dict]]


def stream_completion(translator) -> Completion:
    """流式适配器：`Translator.chat_completion_stream` → 循环要的事件流。

    原样透传 `delta` / `completion` 两种事件；校验（没配 Key / 没内容）仍在
    第一次迭代时抛出 `LlmUnavailable`，与拆分前一致。

    请求前同样过 `balanced_history()`：对话历史是从库里读出来的，多进程 / 旧版本
    遗留下来的 ``tool_calls`` 缺失配对也会在这里被修掉，不至于第一个请求就 400。
    """
    def complete(system: str, messages: list[dict], tools: list[dict],
                 temperature: float) -> Iterator[dict]:
        yield from translator.chat_completion_stream(
            system, balanced_history(list(messages)), tools=tools or None,
            temperature=temperature)
    return complete


def stream_completion_async(translator) -> AsyncCompletion:
    """异步流式适配器：`Translator.chat_completion_stream_async` → 异步事件流。

    与同步版一样先过 `balanced_history()`；`complete(...)` 返回的是异步迭代器，
    校验（没配 Key / 没内容）在取迭代器时就已抛出，接口层能先把错误变成 503。
    """
    def complete(system: str, messages: list[dict], tools: list[dict],
                 temperature: float) -> AsyncIterator[dict]:
        return translator.chat_completion_stream_async(
            system, balanced_history(list(messages)), tools=tools or None,
            temperature=temperature)
    return complete


def blocking_completion(llm) -> Completion:
    """阻塞适配器：`LlmClient.chat_completion` → 循环要的事件流（只有 completion）。

    每次请求前都过一遍 `balanced_history()`：这是历史上踩过的 400
    （`insufficient tool messages following tool_calls message`）的兜底。
    `usage`（如果客户端支持）随 completion 事件一并带出，循环据此统计 token。
    """
    def complete(system: str, messages: list[dict], tools: list[dict],
                 temperature: float) -> Iterator[dict]:
        message = llm.chat_completion(
            system, balanced_history(list(messages)), tools=tools or None,
            temperature=temperature)
        event = {"type": "completion", "message": message}
        usage = getattr(llm, "last_usage", None)
        if isinstance(usage, dict):
            event["usage"] = usage
        yield event
    return complete


def async_completion(llm) -> AsyncCompletion:
    """异步适配器：`AsyncLlmClient.chat_completion` → 循环要的异步事件流。

    同样每次请求前过 `balanced_history()`；兼容返回普通 dict 的同步替身
    （测试/自定义客户端），`inspect.isawaitable` 判断后按需 await。
    """
    async def complete(system: str, messages: list[dict], tools: list[dict],
                       temperature: float) -> AsyncIterator[dict]:
        convo = balanced_history(list(messages))
        call = llm.chat_completion
        if inspect.iscoroutinefunction(call):
            result = call(system, convo, tools=tools or None,
                          temperature=temperature)
        else:
            # 传入的是同步客户端（兼容旧调用方）：放线程里跑，别阻塞事件循环
            result = await asyncio.to_thread(
                call, system, convo, tools=tools or None,
                temperature=temperature)
        if inspect.isawaitable(result):
            result = await result
        event = {"type": "completion", "message": result}
        usage = getattr(llm, "last_usage", None)
        if isinstance(usage, dict):
            event["usage"] = usage
        yield event
    return complete


def run_coro_sync(coro):
    """把协程同步跑完（给保留的同步包装函数用）。

    当前线程没有运行中的事件循环 → 直接 `asyncio.run`；已有循环（在异步代码里
    调用同步包装）→ 放到临时线程里跑，避免
    `asyncio.run() cannot be called from a running event loop`。

    结束前会回收本事件循环的共享异步 HTTP 连接池（每次 `asyncio.run` 都是新循环，
    不回收会残留 keep-alive 连接）。
    """
    async def _run():
        try:
            return await coro
        finally:
            try:
                from .llm import close_async_clients
                await close_async_clients()
            except Exception:
                pass

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_run())

    box: dict[str, Any] = {}

    def _runner() -> None:
        try:
            box["value"] = asyncio.run(_run())
        except BaseException as exc:      # 原样抛回调用方
            box["error"] = exc

    thread = threading.Thread(target=_runner, name="run-coro-sync", daemon=True)
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]
    return box.get("value")


# =====================================================================
#  统一工具循环
# =====================================================================
def _call_name(call: dict) -> str:
    fn = call.get("function")
    name = fn.get("name") if isinstance(fn, dict) else ""
    return name if isinstance(name, str) else ""


def _call_args(call: dict) -> dict:
    fn = call.get("function") or {}
    raw = fn.get("arguments") if isinstance(fn, dict) else "{}"
    args = raw if isinstance(raw, dict) else json.loads(raw or "{}")
    if not isinstance(args, dict):
        raise ValueError("工具参数必须是对象")
    return args


# ---- 工具参数校验 ------------------------------------------------------
# 工具声明里写了 `required` / `type` / `enum` / `maxLength` / `minimum` / `maximum` /
# `additionalProperties`，但模型并不保证遵守。这里做一次**最小**校验：不引入
# jsonschema 依赖，只查最常被违反的几项，让工具实现少写一堆 isinstance 防御。
_JSON_TYPES: dict[str, Callable[[Any], bool]] = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "null": lambda v: v is None,
}


def validate_tool_args(spec: dict, args: dict) -> str:
    """按工具声明的 `parameters` 校验参数；返回空串表示通过。

    只覆盖「模型最容易写错、且写错会直接抛异常」的几类：必填、类型、枚举、
    字符串长度、数值上下界、是否允许多余字段。更复杂的嵌套结构交给工具自己。
    """
    fn = spec.get("function") if isinstance(spec, dict) else None
    params = fn.get("parameters") if isinstance(fn, dict) else None
    if not isinstance(params, dict):
        return ""
    props = params.get("properties")
    props = props if isinstance(props, dict) else {}
    required = params.get("required")
    for key in required if isinstance(required, list) else []:
        if key not in args:
            return f"缺少必填参数 {key}"
    strict = params.get("additionalProperties") is False
    for key, value in args.items():
        field = props.get(key)
        if not isinstance(field, dict):
            if strict:
                return f"不支持的参数 {key}"
            continue
        expected = field.get("type")
        check = _JSON_TYPES.get(expected) if isinstance(expected, str) else None
        if check is not None and not check(value):
            return f"参数 {key} 类型应为 {expected}"
        enum = field.get("enum")
        if isinstance(enum, list) and value not in enum:
            return f"参数 {key} 只能是 {' / '.join(str(x) for x in enum)}"
        if isinstance(value, str):
            limit = field.get("maxLength")
            if isinstance(limit, int) and limit > 0 and len(value) > limit:
                return f"参数 {key} 超过长度上限 {limit}"
        if isinstance(value, int) and not isinstance(value, bool):
            low, high = field.get("minimum"), field.get("maximum")
            if isinstance(low, int) and value < low:
                return f"参数 {key} 不能小于 {low}"
            if isinstance(high, int) and value > high:
                return f"参数 {key} 不能大于 {high}"
    return ""


# ---- 工具结果截断 ------------------------------------------------------
def _shrink_result(value: Any, *, max_str: int = 800, max_items: int = 20) -> Any:
    """递归缩短工具结果：长字符串截断、长数组只留前几项（尽量保留结构）。"""
    if isinstance(value, str):
        return value if len(value) <= max_str else value[:max_str] + "…"
    if isinstance(value, list):
        return [_shrink_result(v, max_str=max_str, max_items=max_items)
                for v in value[:max_items]]
    if isinstance(value, dict):
        return {k: _shrink_result(v, max_str=max_str, max_items=max_items)
                for k, v in value.items()}
    return value


def tool_content(result: dict, limit: int) -> str:
    """把工具结果写成 `tool` 消息正文；超过 `limit` 时先精简，再不行只留摘要。

    工具结果会原样进对话历史，`read_notes` 这类工具一次能回几十条笔记 ——
    不设上限的话，几轮之后上下文就会被撑爆（还可能是无效的 token 花费）。
    """
    text = json.dumps(result, ensure_ascii=False)
    if not limit or len(text) <= limit:
        return text
    text = json.dumps(_shrink_result(result), ensure_ascii=False)
    if len(text) <= limit:
        return text
    summary = {
        "ok": result.get("ok"),
        "truncated": True,
        "message": str(result.get("message") or "")[:400],
        "note": (f"工具结果超过 {limit} 字符，已截断；"
                 "请缩小范围（如 page / limit）后重试。"),
    }
    return json.dumps(summary, ensure_ascii=False)


def _merge_usage(total: dict, usage: Any) -> dict:
    """把一轮的 `usage` 累加进总量（只累加数字字段）。"""
    if not isinstance(usage, dict):
        return total
    for key, value in usage.items():
        if isinstance(value, int) and not isinstance(value, bool):
            total[key] = total.get(key, 0) + value
    return total


def _specs_by_name(skill: Skill) -> dict[str, dict]:
    """工具名 → 工具声明（用于按声明校验参数）。"""
    out: dict[str, dict] = {}
    for spec in skill.tool_specs():
        fn = spec.get("function") if isinstance(spec, dict) else None
        name = fn.get("name") if isinstance(fn, dict) else None
        if isinstance(name, str) and name:
            out[name] = spec
    return out


def run_tool_loop(*, complete: Completion, system: str, messages: list[dict],
                  skill: Skill, execute_tool=None,
                  max_rounds: int | None = None, max_calls: int | None = None,
                  max_per_round: int | None = None,
                  max_chars: int | None = None,
                  max_tool_result_chars: int | None = None,
                  temperature: float | None = None,
                  final_reply: bool | None = None) -> Iterator[dict]:
    """跑一轮（多回合）工具调用，yield 正文增量、工具状态与页面动作。

    参数：

    * `complete`：`stream_completion()` / `blocking_completion()` 产出的适配器；
    * `system` / `messages`：初始上下文（技能自己的提示词 + 业务拼好的消息）；
    * `skill`：用哪个技能（决定 `tools`、合法工具名，以及下面的默认策略）；
    * `execute_tool(name, args)`：工具执行器，返回 `{ok, message?, action?, confirmation?}`；
    * 其余策略参数（`max_rounds` / `max_calls` / `max_per_round` / `max_chars` /
      `max_tool_result_chars` / `temperature` / `final_reply`）默认取 `skill` 上的声明，
      传了才覆盖 —— 调用方不必再重复一份「这个技能最多跑几轮」。

    事件（除正文与工具状态外）：

    * `{"type":"tool", ...}` 带 `call_id`（与 `tool_call.id` 对应）与 `duration_ms`；
    * `{"type":"usage","usage":…,"round":n,"total_usage":…}` 只有上游返回用量时才发，
      调用方可以不转发（`server/ai_chat.py` 会汇总进 `done` 帧）。
    """
    max_rounds = skill.max_rounds if max_rounds is None else max_rounds
    max_calls = skill.max_calls if max_calls is None else max_calls
    max_per_round = skill.max_per_round if max_per_round is None else max_per_round
    max_chars = skill.max_chars if max_chars is None else max_chars
    max_tool_result_chars = (skill.max_tool_result_chars
                             if max_tool_result_chars is None
                             else max_tool_result_chars)
    temperature = skill.temperature if temperature is None else temperature
    final_reply = skill.final_reply if final_reply is None else final_reply

    msgs = list(messages or [])
    specs = _specs_by_name(skill)
    used = 0
    calls_made = 0
    total_usage: dict = {}
    pending: dict | None = None

    def take(text: Any) -> str:
        """取一段正文，按 `max_chars` 截断并累计。"""
        nonlocal used
        piece = str(text or "")
        if max_chars:
            piece = piece[:max(0, max_chars - used)]
        used += len(piece)
        return piece

    ended_clean = False
    for round_no in range(max(1, int(max_rounds))):
        response = None
        usage = None
        parts: list[str] = []
        for event in complete(system, msgs, skill.tool_specs(), temperature):
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind == "delta":
                piece = take(event.get("text"))
                if piece:
                    parts.append(piece)
                    yield {"type": "delta", "text": piece}
            elif kind == "completion":
                response = event.get("message")
                usage = event.get("usage")
        if not isinstance(response, dict):
            raise LlmUnavailable("模型没有返回有效的对话结果")
        if isinstance(usage, dict):
            _merge_usage(total_usage, usage)
            yield {"type": "usage", "usage": usage, "round": round_no + 1,
                   "total_usage": dict(total_usage)}

        calls = sanitize_tool_calls(response.get("tool_calls"))
        if not calls:
            ended_clean = True
            break
        if max_per_round and len(calls) > int(max_per_round):
            raise LlmUnavailable("模型返回的工具调用数超出限制")

        # 关键：写回历史的 assistant 消息里有几个 tool_call，就必须补几条 tool 消息。
        msgs.append(_assistant_tool_message(parts, calls, response))
        for call in calls:
            name = _call_name(call)
            call_id = str(call.get("id") or "")
            if name not in skill.tool_names:
                result = {"ok": False, "message": "不支持的工具"}
            elif calls_made >= int(max_calls):
                result = {"ok": False, "message": "本轮工具调用次数已达上限"}
            else:
                calls_made += 1
                started = time.monotonic()
                yield {"type": "tool", "name": name, "call_id": call_id,
                       "status": "running"}
                try:
                    args = _call_args(call)
                    problem = validate_tool_args(specs.get(name) or {}, args)
                    if problem:
                        result = {"ok": False,
                                  "message": f"工具参数不合法：{problem}"}
                    else:
                        result = (execute_tool(name, args) if execute_tool
                                  else {"ok": False, "message": "工具不可用"})
                except (json.JSONDecodeError, TypeError, ValueError) as exc:
                    result = {"ok": False, "message": f"工具参数无效：{exc}"}
                except Exception as exc:      # 工具内部异常不该打断整轮对话
                    log.warning("工具 %s 执行失败：%s", name, exc, exc_info=True)
                    result = {"ok": False, "message": f"工具执行失败：{exc}"}
                if not isinstance(result, dict):
                    result = {"ok": False, "message": "工具返回了无效结果"}
                action = result.get("action")
                if isinstance(action, dict):
                    yield {"type": "action", "action": action}
                confirmation = result.get("confirmation")
                if isinstance(confirmation, dict):
                    pending = confirmation
                yield {"type": "tool", "name": name, "call_id": call_id,
                       "status": "done" if result.get("ok") else "error",
                       "message": str(result.get("message") or "")[:500],
                       "duration_ms": int((time.monotonic() - started) * 1000)}
            msgs.append({"role": "tool", "tool_call_id": call["id"],
                         "content": tool_content(result, int(max_tool_result_chars))})
        if calls_made >= int(max_calls):
            break

    if ended_clean:
        # 待确认的动作只在这一轮真正说完之后才发给前端（否则会插在正文中间）
        if pending:
            yield {"type": "confirmation", "confirmation": pending}
        return

    if final_reply:
        # 调用次数耗尽后仍让模型给用户一段自然语言总结，而不是暴露工具协议。
        for event in complete(system, msgs, [], temperature):
            if not isinstance(event, dict):
                continue
            if event.get("type") == "delta":
                piece = take(event.get("text"))
                if piece:
                    yield {"type": "delta", "text": piece}
            elif isinstance(event.get("usage"), dict):
                _merge_usage(total_usage, event.get("usage"))
                yield {"type": "usage", "usage": event.get("usage"),
                       "round": 0, "total_usage": dict(total_usage)}


async def _execute_tool_async(execute_tool, name: str, args: dict) -> Any:
    """执行一个工具：异步执行器直接 await，同步执行器丢进线程池。"""
    if execute_tool is None:
        return {"ok": False, "message": "工具不可用"}
    call = getattr(execute_tool, "__call__", None)
    if inspect.iscoroutinefunction(execute_tool) or inspect.iscoroutinefunction(call):
        return await execute_tool(name, args)
    # 同步工具（数据库 / 文件 / CPU）：绝不能直接在事件循环里跑
    return await anyio.to_thread.run_sync(partial(execute_tool, name, args))


async def run_tool_loop_async(*, complete: AsyncCompletion, system: str,
                              messages: list[dict], skill: Skill,
                              execute_tool=None,
                              max_rounds: int | None = None,
                              max_calls: int | None = None,
                              max_per_round: int | None = None,
                              max_chars: int | None = None,
                              max_tool_result_chars: int | None = None,
                              temperature: float | None = None,
                              final_reply: bool | None = None) -> AsyncIterator[dict]:
    """`run_tool_loop()` 的异步版：事件契约、策略默认值、校验/截断完全一致。

    区别只有两点：`complete` 返回**异步**迭代器；工具执行器可以是 `async def`
    （同步执行器会被自动放进线程池，避免阻塞事件循环）。
    """
    max_rounds = skill.max_rounds if max_rounds is None else max_rounds
    max_calls = skill.max_calls if max_calls is None else max_calls
    max_per_round = skill.max_per_round if max_per_round is None else max_per_round
    max_chars = skill.max_chars if max_chars is None else max_chars
    max_tool_result_chars = (skill.max_tool_result_chars
                             if max_tool_result_chars is None
                             else max_tool_result_chars)
    temperature = skill.temperature if temperature is None else temperature
    final_reply = skill.final_reply if final_reply is None else final_reply

    msgs = list(messages or [])
    specs = _specs_by_name(skill)
    used = 0
    calls_made = 0
    total_usage: dict = {}
    pending: dict | None = None

    def take(text: Any) -> str:
        nonlocal used
        piece = str(text or "")
        if max_chars:
            piece = piece[:max(0, max_chars - used)]
        used += len(piece)
        return piece

    ended_clean = False
    for round_no in range(max(1, int(max_rounds))):
        response = None
        usage = None
        parts: list[str] = []
        async for event in complete(system, msgs, skill.tool_specs(), temperature):
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind == "delta":
                piece = take(event.get("text"))
                if piece:
                    parts.append(piece)
                    yield {"type": "delta", "text": piece}
            elif kind == "completion":
                response = event.get("message")
                usage = event.get("usage")
        if not isinstance(response, dict):
            raise LlmUnavailable("模型没有返回有效的对话结果")
        if isinstance(usage, dict):
            _merge_usage(total_usage, usage)
            yield {"type": "usage", "usage": usage, "round": round_no + 1,
                   "total_usage": dict(total_usage)}

        calls = sanitize_tool_calls(response.get("tool_calls"))
        if not calls:
            ended_clean = True
            break
        if max_per_round and len(calls) > int(max_per_round):
            raise LlmUnavailable("模型返回的工具调用数超出限制")

        msgs.append(_assistant_tool_message(parts, calls, response))
        for call in calls:
            name = _call_name(call)
            call_id = str(call.get("id") or "")
            if name not in skill.tool_names:
                result = {"ok": False, "message": "不支持的工具"}
            elif calls_made >= int(max_calls):
                result = {"ok": False, "message": "本轮工具调用次数已达上限"}
            else:
                calls_made += 1
                started = time.monotonic()
                yield {"type": "tool", "name": name, "call_id": call_id,
                       "status": "running"}
                try:
                    args = _call_args(call)
                    problem = validate_tool_args(specs.get(name) or {}, args)
                    if problem:
                        result = {"ok": False,
                                  "message": f"工具参数不合法：{problem}"}
                    else:
                        result = await _execute_tool_async(execute_tool, name, args)
                except (json.JSONDecodeError, TypeError, ValueError) as exc:
                    result = {"ok": False, "message": f"工具参数无效：{exc}"}
                except Exception as exc:      # 工具内部异常不该打断整轮对话
                    log.warning("工具 %s 执行失败：%s", name, exc, exc_info=True)
                    result = {"ok": False, "message": f"工具执行失败：{exc}"}
                if not isinstance(result, dict):
                    result = {"ok": False, "message": "工具返回了无效结果"}
                action = result.get("action")
                if isinstance(action, dict):
                    yield {"type": "action", "action": action}
                confirmation = result.get("confirmation")
                if isinstance(confirmation, dict):
                    pending = confirmation
                yield {"type": "tool", "name": name, "call_id": call_id,
                       "status": "done" if result.get("ok") else "error",
                       "message": str(result.get("message") or "")[:500],
                       "duration_ms": int((time.monotonic() - started) * 1000)}
            msgs.append({"role": "tool", "tool_call_id": call["id"],
                         "content": tool_content(result, int(max_tool_result_chars))})
        if calls_made >= int(max_calls):
            break

    if ended_clean:
        if pending:
            yield {"type": "confirmation", "confirmation": pending}
        return

    if final_reply:
        async for event in complete(system, msgs, [], temperature):
            if not isinstance(event, dict):
                continue
            if event.get("type") == "delta":
                piece = take(event.get("text"))
                if piece:
                    yield {"type": "delta", "text": piece}
            elif isinstance(event.get("usage"), dict):
                _merge_usage(total_usage, event.get("usage"))
                yield {"type": "usage", "usage": event.get("usage"),
                       "round": 0, "total_usage": dict(total_usage)}


__all__ = ["Skill", "run_tool_loop", "run_tool_loop_async",
           "stream_completion", "stream_completion_async", "async_completion",
           "blocking_completion", "run_coro_sync", "sanitize_tool_calls",
           "balanced_history", "validate_tool_args", "tool_content"]
