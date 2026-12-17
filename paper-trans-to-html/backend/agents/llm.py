"""LLM 接入层：OpenAI 兼容 **Responses API**（`POST {base}/responses`）的客户端
（对话 / 结构化 JSON / 流式 / 工具调用）。

只管「把一次请求发出去、把响应解析回来」：配置解析、能力校验（没 Key 或不是
OpenAI 兼容后端就拒绝）、chat 风格消息（含多模态图片）→ Responses `input` 的转换、
流式事件拼接、`function_call` 合并、错误归一成 `LlmUnavailable`。

**为什么用 Responses 而不是 chat/completions**：会话需要把论文里的图片（选区截图、
配图等）一起发给模型。Responses API 的 `input` 直接支持多模态内容项，客户端接受
下面几种写法（其它调用方不用改签名）：

* chat 风格分片：`{"role":"user","content":[{"type":"text","text":"…"},
  {"type":"image_url","image_url":{"url":"data:image/png;base64,…"}}]}`
* 简写：`{"role":"user","content":"…","images":["data:image/png;base64,…"]}`
* Responses 原生：`input_text` / `input_image`

工具循环里思考模型的 `reasoning` 项必须原样回传（DeepSeek 等模型在思考模式下会校验
`reasoning_text` 是否带回），客户端把响应里的 reasoning 项挂在 assistant message 的
`_responses_items` 上，下一轮转换 `input` 时自动带上。

它**不决定**问什么、要不要调工具、要不要再来一轮 —— 那是
`agents/agent.py` 的工具循环与 `agents/skills/ai_read.py`、`agents/skills/note_out.py`
两个技能的事；翻译业务的提示词与批量流程在 `translate.py`，整理/对话的提示词在 `ai_read.py`。

`translate.Translator` 把对话相关方法原样转发到 `LlmClient`（签名与报错保持历史形状），
翻译自身（`translate()` + Google 兜底）仍留在 `Translator` 里；因此本模块不依赖任何
业务模块，也不会与它们形成循环导入。

对外接口：

| 名字 | 作用 |
| --- | --- |
| `LlmClient` | 一次 HTTP 往返的客户端（无状态：历史每次由调用方传入） |
| `build_responses_input()` | chat 风格消息（含图片）→ Responses `(instructions, input)` |
| `build_responses_tools()` | chat 风格 `tools` → Responses 扁平工具声明 |
| `probe_llm()` | 「测试连接」用：验证 地址 + Key + 模型 是否可用 |
| `extract_json()` | 从模型输出里抠出 JSON（容忍 ``` 围栏与前后废话） |
| `LlmUnavailable` | LLM 侧不可用（没配 Key / 非 OpenAI 兼容 / 上游报错 / 返回无法解析） |
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
import weakref
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Iterator

import httpx

from ..envfile import env_value

log = logging.getLogger(__name__)

# 结构化 JSON 的输出上限：导出报告这类长输出用服务端默认（常见的 4096）会被截断，
# 截断后 `json.loads` 必然失败；这里显式给足，配置 `max_tokens` / `max_output_tokens`
# 可以覆盖（<=0 视为用默认）。
DEFAULT_JSON_MAX_TOKENS = 8192
MAX_JSON_MAX_TOKENS = 32768

# 异步 LLM 并发上限：进程内同时进行中的异步 LLM 请求数（`.env` 的
# `LLM_ASYNC_MAX_CONCURRENCY`，缺省 8，合法范围 1~256）。
DEFAULT_ASYNC_MAX_CONCURRENCY = 8


def async_llm_concurrency() -> int:
    """当前允许的异步 LLM 并发数（每次读取环境变量，`.env` 改动无需重启）。"""
    raw = env_value("LLM_ASYNC_MAX_CONCURRENCY")
    try:
        value = int(raw) if raw else DEFAULT_ASYNC_MAX_CONCURRENCY
    except (TypeError, ValueError):
        value = DEFAULT_ASYNC_MAX_CONCURRENCY
    return max(1, min(value, 256))


class LlmUnavailable(Exception):
    """LLM 侧不可用：没配 Key / 不是 OpenAI 兼容后端 / 上游报错 / 返回无法解析。

    这个异常不只属于翻译：对话、笔记整理、工具调用、结构化 JSON 都共用它。
    接口层据此回 503 或 SSE `{"type":"error"}`。

    旧名 `TranslationUnavailable` 保留为别名，避免老代码/外部脚本 import 失败。
    """


class _LlmHttpError(LlmUnavailable):
    """带 HTTP 状态码的上游错误（只用于判断「该不该重试」）。"""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


# 这些状态码重试有意义（限流 / 上游抖动）；401 / 400 / 404 重试也没用。
_RETRY_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504})
_MAX_RETRY_DELAY = 30.0


# 兼容旧名：早期只有翻译用它，外部代码可能仍在 import。
TranslationUnavailable = LlmUnavailable


_FENCE_RE = re.compile(r"```[A-Za-z0-9_+-]*\s*|\s*```")
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")


def _loads_lenient(text: str):
    """尽量把一段文本当成 JSON 解析（容忍尾随逗号与字符串里的裸换行）。"""
    text = (text or "").strip()
    if not text:
        return None
    for candidate in (text, _TRAILING_COMMA_RE.sub(r"\1", text)):
        for strict in (True, False):      # strict=False：容忍字符串里的控制字符
            try:
                return json.loads(candidate, strict=strict)
            except Exception:
                continue
    return None


def _balanced_slice(text: str, opener: str, closer: str) -> str | None:
    """从第一个 `opener` 截到括号配平的位置（模型在 JSON 前后写了废话时用）。"""
    start = text.find(opener)
    if start < 0:
        return None
    depth, in_str, esc = 0, False, False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return None                              # 没闭合（被截断）：交给调用方判失败


def extract_json(content: str):
    """从模型输出里挖出 JSON：容忍 ``` 围栏、前后废话、尾随逗号，失败返回 `None`。

    依次尝试：整段 → 去掉围栏后整段 → 第一对 `{}` / `[]` 配对区间。
    被 `max_tokens` 截断的半截 JSON 无法修复，会返回 `None`（由调用方重试）。
    """
    raw = str(content or "")
    for candidate in (raw.strip(), _FENCE_RE.sub("", raw).strip()):
        data = _loads_lenient(candidate)
        if data is not None:
            return data
    text = _FENCE_RE.sub("", raw).strip()
    best: tuple[int, str] | None = None          # 取「最靠前的那个」括号区间
    for opener, closer in (("{", "}"), ("[", "]")):
        chunk = _balanced_slice(text, opener, closer)
        if not chunk:
            continue
        start = text.find(opener)
        if best is None or start < best[0]:
            best = (start, chunk)
    if best is None:
        return None
    return _loads_lenient(best[1])


# =====================================================================
#  Responses API：请求转换（chat 风格消息 → instructions + input）
# =====================================================================
def _image_url_of(part: dict) -> str:
    """从内容片段里取图片地址（兼容 chat 风格 `image_url` 与 Responses 风格）。"""
    for key in ("image_url", "url", "data_url", "data"):
        value = part.get(key)
        if isinstance(value, dict):
            value = value.get("url")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _responses_content(role: str, content, images=None):
    """把 chat 风格 `content`（字符串 / 分片数组 / 可选 `images`）转成 Responses 内容。

    * 只有文本 → 直接回**字符串**（最兼容，所有代理都认）；
    * 带图片 → `[{"type":"input_text",…}, {"type":"input_image","image_url":…}]`；
    * 图片可写在分片数组里（`{"type":"image_url","image_url":{"url":"data:…"}}`），
      也可写在消息的 `images` 字段里（`["data:image/png;base64,…", …]`）。

    空片段直接丢掉；整条消息没有任何内容时返回 `""`。
    """
    parts: list[tuple] = []          # ("text", 文本) | ("image", 地址, detail)
    if isinstance(content, str):
        if content.strip():
            parts.append(("text", content))
    elif isinstance(content, list):
        for p in content:
            if isinstance(p, str):
                if p.strip():
                    parts.append(("text", p))
                continue
            if not isinstance(p, dict):
                continue
            kind = str(p.get("type") or "").lower()
            if kind in ("image_url", "input_image", "image"):
                url = _image_url_of(p)
                if url:
                    parts.append(("image", url, p.get("detail")))
            else:                       # text / input_text / output_text
                text = p.get("text")
                if isinstance(text, str) and text:
                    parts.append(("text", text))
    elif content is not None:
        text = str(content)
        if text.strip():
            parts.append(("text", text))
    for img in images if isinstance(images, list) else []:
        if isinstance(img, str) and img.strip():
            parts.append(("image", img.strip(), None))
        elif isinstance(img, dict):
            url = _image_url_of(img)
            if url:
                parts.append(("image", url, img.get("detail")))
    if not parts:
        return ""
    if all(part[0] == "text" for part in parts):
        return "\n".join(part[1] for part in parts)
    text_type = "output_text" if role == "assistant" else "input_text"
    out: list[dict] = []
    for part in parts:
        if part[0] == "text":
            out.append({"type": text_type, "text": part[1]})
        else:
            row = {"type": "input_image", "image_url": part[1]}
            if part[2]:
                row["detail"] = part[2]
            out.append(row)
    return out


def _tool_calls_to_items(message: dict) -> list[dict]:
    """chat 风格的 `tool_calls` → Responses 的 `function_call` 输入项。"""
    rows: list[dict] = []
    for call in message.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        fn = call.get("function") if isinstance(call.get("function"), dict) else {}
        call_id = str(call.get("id") or call.get("call_id") or "").strip()
        name = fn.get("name") or call.get("name") or ""
        arguments = fn.get("arguments", call.get("arguments"))
        if not call_id or not isinstance(name, str) or not name:
            continue
        if isinstance(arguments, dict):
            arguments = json.dumps(arguments, ensure_ascii=False)
        if not isinstance(arguments, str) or not arguments:
            arguments = "{}"
        rows.append({"type": "function_call", "call_id": call_id,
                     "name": name, "arguments": arguments})
    return rows


def build_responses_input(system: str, messages: list[dict]) -> tuple[str, list[dict]]:
    """把「system + chat 风格多轮消息」转成 Responses API 的 `(instructions, input)`。

    支持的消息形态（与原有 chat 历史一致，额外容忍多模态内容）：

    * `{"role":"user","content":"…"}`；`content` 也可以是分片数组（`text` /
      `image_url`，或 Responses 的 `input_text` / `input_image`），或另外带
      `"images": ["data:image/png;base64,…"]`；
    * `{"role":"assistant","content":…,"tool_calls":[…],"_responses_items":[…]}`：
      先回传思考模型的 reasoning 项（否则上游 400），再给 assistant 正文，最后是
      `function_call` 项；
    * `{"role":"tool","tool_call_id":"…","content":"…"}` → `function_call_output`。

    没有可发送的项时返回空列表（由调用方抛 `LlmUnavailable`）。
    """
    input_items: list[dict] = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role in ("user", "assistant"):
            if role == "assistant":
                # 思考模式的 reasoning 项必须原样回传（含 encrypted_content）
                for raw in m.get("_responses_items") or []:
                    if isinstance(raw, dict) and raw.get("type") == "reasoning":
                        input_items.append(raw)
            content = _responses_content(role, m.get("content"), m.get("images"))
            if content:
                input_items.append({"role": role, "content": content})
            if role == "assistant":
                input_items.extend(_tool_calls_to_items(m))
        elif role == "tool" and m.get("tool_call_id"):
            input_items.append({"type": "function_call_output",
                                "call_id": str(m["tool_call_id"]),
                                "output": str(m.get("content") or "")})
        elif not role and m.get("type") in ("function_call", "function_call_output"):
            input_items.append(dict(m))        # 已是 Responses 形态：原样透传
    return str(system or ""), input_items


def build_responses_tools(tools: list[dict] | None) -> list[dict]:
    """把 chat/completions 风格的 `tools` 声明转成 Responses 的扁平结构。"""
    out: list[dict] = []
    for spec in tools or []:
        if not isinstance(spec, dict):
            continue
        fn = spec.get("function") if isinstance(spec.get("function"), dict) else None
        if fn is not None:
            name = fn.get("name")
            if not isinstance(name, str) or not name:
                continue
            row: dict = {"type": "function", "name": name}
            if isinstance(fn.get("description"), str):
                row["description"] = fn["description"]
            if isinstance(fn.get("parameters"), dict):
                row["parameters"] = fn["parameters"]
            if isinstance(fn.get("strict"), bool):
                row["strict"] = fn["strict"]
            out.append(row)
        elif isinstance(spec.get("name"), str) and spec.get("name"):
            row = dict(spec)
            row.setdefault("type", "function")
            out.append(row)
    return out


# =====================================================================
#  Responses API：响应解析（→ 原 chat 风格的 assistant message）
# =====================================================================
def _response_output(data: dict) -> list[dict]:
    """Responses 对象的 `output` 项（忽略非对象）。"""
    out = data.get("output") if isinstance(data, dict) else None
    return [item for item in out if isinstance(item, dict)] if isinstance(out, list) else []


def _message_text(item: dict) -> str:
    """`message` 项里的正文（`output_text` 分片拼接；忽略 reasoning）。"""
    texts: list[str] = []
    for part in item.get("content") or []:
        if (isinstance(part, dict)
                and part.get("type") in ("output_text", "text")
                and isinstance(part.get("text"), str)):
            texts.append(part["text"])
    return "".join(texts)


def _response_text(data: dict) -> str:
    """取 Responses 对象的正文（所有 `message` 项的 `output_text`）。"""
    texts = [_message_text(item) for item in _response_output(data)
             if item.get("type") == "message"]
    text = "".join(texts)
    if not text and isinstance(data, dict) and isinstance(data.get("output_text"), str):
        text = data["output_text"]
    return text


def _response_tool_calls(items: list[dict]) -> list[dict]:
    """`function_call` 项 → chat 风格 `tool_calls`（`id` = `call_id`）。"""
    calls: list[dict] = []
    for item in items:
        if item.get("type") != "function_call":
            continue
        call_id = str(item.get("call_id") or item.get("id") or "").strip()
        if not call_id:
            continue
        arguments = item.get("arguments")
        if isinstance(arguments, dict):
            arguments = json.dumps(arguments, ensure_ascii=False)
        if not isinstance(arguments, str):
            arguments = ""
        calls.append({"id": call_id, "type": "function",
                      "function": {"name": str(item.get("name") or ""),
                                   "arguments": arguments}})
    return calls


def _response_reasoning_items(items: list[dict]) -> list[dict]:
    """思考模式必须回传的 reasoning 项（挂在 message 的 `_responses_items` 上）。"""
    return [item for item in items if item.get("type") == "reasoning"]


def _response_message(data: dict) -> dict:
    """把 Responses 对象转成原有的 assistant message 形状（`content` / `tool_calls`）。"""
    items = _response_output(data)
    message: dict = {"content": _response_text(data)}
    calls = _response_tool_calls(items)
    if calls:
        message["tool_calls"] = calls
    reasoning = _response_reasoning_items(items)
    if reasoning:
        message["_responses_items"] = reasoning
    return message


def _response_finish(data: dict) -> str:
    """把 Response 状态归一成旧口径：`length`（截断）/ `failed` / `stop`。"""
    if not isinstance(data, dict):
        return ""
    status = str(data.get("status") or "")
    if status == "incomplete":
        details = data.get("incomplete_details")
        reason = details.get("reason") if isinstance(details, dict) else ""
        return "length" if reason == "max_output_tokens" else str(reason or status)
    if status == "failed":
        return "failed"
    return "stop" if status in ("completed", "") else status


def _normalize_usage(usage) -> dict | None:
    """Responses 的 usage（`input_tokens` / `output_tokens`）→ 兼容 chat 口径的字典。"""
    if not isinstance(usage, dict):
        return None
    out = dict(usage)
    if "prompt_tokens" not in out and isinstance(out.get("input_tokens"), int):
        out["prompt_tokens"] = out["input_tokens"]
    if "completion_tokens" not in out and isinstance(out.get("output_tokens"), int):
        out["completion_tokens"] = out["output_tokens"]
    if ("total_tokens" not in out and isinstance(out.get("input_tokens"), int)
            and isinstance(out.get("output_tokens"), int)):
        out["total_tokens"] = out["input_tokens"] + out["output_tokens"]
    return out


def _ensure_response(data) -> dict:
    """校验响应对象：不是对象 / 带 error / 缺 output 都抛 `LlmUnavailable`。"""
    if not isinstance(data, dict):
        raise LlmUnavailable("模型响应格式不符")
    error = data.get("error")
    if isinstance(error, dict) and error.get("message"):
        raise LlmUnavailable(f"模型服务返回错误：{error['message']}")
    if not isinstance(data.get("output"), list) and not isinstance(data.get("output_text"), str):
        raise LlmUnavailable("模型响应格式不符：缺少 output")
    return data


def _parse_sse_line(raw: str) -> dict | None:
    """解析一行 Responses SSE：只取 `data:` 负载（`event:` / 注释 / 半截 JSON 跳过）。"""
    line = (raw or "").strip()
    if (not line or line.startswith(":") or line.startswith("event:")
            or line.startswith("id:") or line.startswith("retry:")):
        return None
    if line.startswith("data:"):
        line = line[5:].strip()
    if not line or line == "[DONE]":
        return None
    try:
        chunk = json.loads(line)
    except (TypeError, ValueError):
        return None
    return chunk if isinstance(chunk, dict) else None


class _ResponsesStream:
    """Responses 流式事件的状态机（同步 / 异步共用同一份解析逻辑）。

    `feed(chunk)` 吃进一个 SSE JSON 对象，返回要立刻给调用方的 `delta` 事件；
    流结束时调 `finish()` 得到与 `chat_completion()` 同形状的 `completion` 事件
    （含 `message` / `usage`）。`reasoning_text.delta` 一律丢弃（只流正文）。
    """

    def __init__(self) -> None:
        self.text: list[str] = []
        self.items: dict[str, dict] = {}
        self.calls: dict[str, dict] = {}
        self.final: dict | None = None
        self.usage: dict | None = None
        self.error = ""

    @staticmethod
    def _key(item: dict, chunk: dict) -> str:
        return str(item.get("id") or chunk.get("item_id")
                   or chunk.get("output_index") or "0")

    def feed(self, chunk: dict) -> list[dict]:
        events: list[dict] = []
        if not isinstance(chunk, dict):
            return events
        if chunk.get("object") == "response" and isinstance(chunk.get("output"), list):
            self.final = chunk                     # 服务端忽略 stream，直接回整包
            return events
        kind = str(chunk.get("type") or "")
        response = chunk.get("response")
        if isinstance(response, dict):
            self.final = response
            usage = _normalize_usage(response.get("usage"))
            if usage:
                self.usage = usage
        if kind == "response.output_text.delta":
            delta = chunk.get("delta")
            if isinstance(delta, str) and delta:
                self.text.append(delta)
                events.append({"type": "delta", "text": delta})
        elif kind == "response.output_item.added":
            item = chunk.get("item")
            if isinstance(item, dict) and item.get("type") == "function_call":
                self.calls.setdefault(self._key(item, chunk), {
                    "call_id": str(item.get("call_id") or item.get("id") or ""),
                    "name": str(item.get("name") or ""), "arguments": ""})
        elif kind == "response.function_call_arguments.delta":
            key = str(chunk.get("item_id") or chunk.get("output_index") or "0")
            row = self.calls.setdefault(key, {"call_id": "", "name": "", "arguments": ""})
            delta = chunk.get("delta")
            if isinstance(delta, str):
                row["arguments"] += delta
        elif kind == "response.function_call_arguments.done":
            key = str(chunk.get("item_id") or chunk.get("output_index") or "0")
            row = self.calls.setdefault(key, {"call_id": "", "name": "", "arguments": ""})
            arguments = chunk.get("arguments")
            if isinstance(arguments, str):
                row["arguments"] = arguments
        elif kind == "response.output_item.done":
            item = chunk.get("item")
            if isinstance(item, dict):
                if item.get("type") == "message":
                    if not self.text:          # 有的服务没有 delta，只在 done 给全文
                        text = _message_text(item)
                        if text:
                            self.text.append(text)
                            events.append({"type": "delta", "text": text})
                elif item.get("type") == "function_call":
                    row = self.calls.setdefault(self._key(item, chunk), {
                        "call_id": "", "name": "", "arguments": ""})
                    row["call_id"] = str(item.get("call_id") or row["call_id"]
                                          or item.get("id") or "")
                    row["name"] = str(item.get("name") or row["name"] or "")
                    arguments = item.get("arguments")
                    if isinstance(arguments, str):
                        row["arguments"] = arguments
                self.items[str(item.get("id") or "")] = item
        elif kind in ("response.failed", "response.incomplete", "response.cancelled"):
            if kind == "response.failed" and isinstance(response, dict):
                error = response.get("error")
                message = (error.get("message") if isinstance(error, dict)
                           else str(error or ""))
                self.error = message or "模型响应失败"
        elif kind == "error":
            message = chunk.get("message")
            if not isinstance(message, str):
                error = chunk.get("error")
                message = error.get("message") if isinstance(error, dict) else None
            self.error = str(message or "模型服务返回错误")
        return events

    def _tool_calls(self, items: list[dict]) -> list[dict]:
        calls = _response_tool_calls(items)
        if calls:
            return calls
        return [{"id": row["call_id"] or f"call_{i}", "type": "function",
                 "function": {"name": row["name"],
                              "arguments": row["arguments"] or "{}"}}
                for i, row in enumerate(self.calls.values()) if row.get("name")]

    def finish(self) -> dict:
        final = self.final if isinstance(self.final, dict) else {}
        error = self.error
        if not error and isinstance(final.get("error"), dict):
            error = str(final["error"].get("message") or "")
        if error:
            raise _LlmHttpError(error)
        items = _response_output(final) or list(self.items.values())
        content = "".join(self.text) or _response_text(final)
        if not content:
            content = "".join(_message_text(it) for it in items
                              if it.get("type") == "message")
        message: dict = {"content": content}
        calls = self._tool_calls(items)
        if calls:
            message["tool_calls"] = calls
        reasoning = _response_reasoning_items(items)
        if reasoning:
            message["_responses_items"] = reasoning
        usage = self.usage or _normalize_usage(final.get("usage"))
        event: dict = {"type": "completion", "message": message}
        if isinstance(usage, dict):
            event["usage"] = usage
        return event


class LlmClient:
    """一次 HTTP 往返的 LLM 客户端。

    无状态：既没有对话历史，也没有「下一步做什么」的决策 —— 历史与系统提示词
    每次由调用方传入，工具调用的循环在 `agents/agent.py`。
    """

    def __init__(self, config_file: Path | str | dict | None = None,
                 overrides: dict | None = None):
        """`config_file` 可以是配置文件路径，也可以直接是配置字典(便于叠加运行时设置)。"""
        cfg: dict = {}
        if isinstance(config_file, dict):
            cfg = dict(config_file)
        elif config_file and Path(config_file).exists():
            try:
                data = json.loads(Path(config_file).read_text(encoding="utf-8"))
                cfg = data if isinstance(data, dict) else {}
            except Exception:
                cfg = {}
        if overrides:
            cfg.update(overrides)
        self.config = cfg

        key = (cfg.get("api_key") or cfg.get("deepseek_api_key") or "").strip()
        self.provider = (cfg.get("backend") or cfg.get("provider") or
                         ("deepseek" if key else "google")).strip().lower()
        self.key = key
        self.base = (cfg.get("base_url") or cfg.get("deepseek_base_url")
                     or "https://api.deepseek.com").rstrip("/")
        self.model = cfg.get("model") or cfg.get("deepseek_model") or "deepseek-chat"
        self.timeout = float(cfg.get("timeout") or 120)
        # 结构化 JSON 的输出上限（0/未配置 → `DEFAULT_JSON_MAX_TOKENS`）
        self.max_tokens = cfg.get("max_tokens") or cfg.get("max_output_tokens") or 0
        # 429 / 5xx / 连接错误的重试次数与退避基数（工具循环一轮要发多次请求，
        # 任意一次上游抖动都不该让整轮对话作废）
        try:
            self.retries = max(0, min(5, int(cfg.get("retries", 2))))
        except (TypeError, ValueError):
            self.retries = 2
        try:
            self.retry_backoff = max(0.0, float(cfg.get("retry_backoff", 0.8)))
        except (TypeError, ValueError):
            self.retry_backoff = 0.8
        # 最近一次请求的 usage（上游没返回就是 None）；工具循环用它累计 token
        self.last_usage: dict | None = None
        # 有 Key 且不是显式选 Google → 一律按 OpenAI 兼容接口调用；否则退免费兜底
        self.backend = "google" if (self.provider == "google" or not key) else "openai"

    @property
    def provider_label(self) -> str:
        return {"deepseek": "DeepSeek", "openai": "OpenAI",
                "anthropic": "Anthropic (Claude)",
                "grok": "xAI Grok", "qwen": "通义千问 Qwen",
                "custom": "OpenAI 兼容服务", "google": "Google(免费兜底)"}.get(
                    self.provider, self.provider or "自定义")

    @property
    def ready(self) -> bool:
        """能不能发 Responses API（Google 兜底只能逐句翻译，不算就绪）。"""
        return self.backend == "openai" and bool(self.key)

    @property
    def status_text(self) -> str:
        return f"{self.provider_label} · {self.model}" if self.ready else "未配置"

    @property
    def responses_url(self) -> str:
        """Responses API 端点（OpenAI 兼容根路径 + `/responses`）。"""
        return f"{self.base}/responses"

    # ---------------- OpenAI 兼容 Responses 接口(DeepSeek / OpenAI / 自建中转) ----------------
    def post_text(self, body: dict) -> str:
        """POST 一次 Responses API，返回助手正文文本。"""
        data = self.post_responses(body)
        return _response_text(_ensure_response(data))

    def post_responses(self, body: dict) -> dict:
        """POST 一次 Responses API（`{base}/responses`），返回完整响应对象。

        429 / 5xx / 连接错误按指数退避重试（`retries` 次，`Retry-After` 优先）；
        401 / 400 / 404 之类直接失败。成功时顺手记下 `usage`（工具循环的 token 统计）。
        """
        attempt = 0
        while True:
            try:
                resp = httpx.post(
                    self.responses_url,
                    headers={"Authorization": "Bearer " + self.key,
                             "Content-Type": "application/json"},
                    json=body, timeout=self.timeout)
            except Exception as exc:
                if attempt < self.retries:
                    log.warning("请求模型服务失败（%s），第 %d 次重试", exc, attempt + 1)
                    self._sleep_before_retry(attempt, None)
                    attempt += 1
                    continue
                raise LlmUnavailable(f"请求模型服务失败：{exc}") from exc

            if resp.status_code == 200:
                break
            if resp.status_code in _RETRY_STATUS and attempt < self.retries:
                log.warning("模型服务返回 %s，第 %d 次重试",
                            resp.status_code, attempt + 1)
                self._sleep_before_retry(attempt, resp)
                attempt += 1
                continue
            raise _LlmHttpError(
                f"模型服务返回 {resp.status_code}：{resp.text[:200]}",
                status=resp.status_code)

        try:
            data = resp.json()
        except Exception as exc:
            raise LlmUnavailable(f"模型响应解析失败：{exc}") from exc
        self.last_usage = _normalize_usage(
            data.get("usage") if isinstance(data, dict) else None)
        return data

    def _sleep_before_retry(self, attempt: int, resp) -> None:
        """指数退避（`Retry-After` 优先，上限 30s）。"""
        delay = self.retry_backoff * (2 ** attempt)
        header = None
        if resp is not None:
            try:
                header = resp.headers.get("Retry-After")
            except Exception:
                header = None
        if header:
            try:
                delay = max(delay, float(header))
            except (TypeError, ValueError):
                pass
        if delay > 0:
            time.sleep(min(delay, _MAX_RETRY_DELAY))

    def _json_max_tokens(self, override: int | None) -> int:
        """本次结构化请求的输出上限：显式参数 → 配置 → `DEFAULT_JSON_MAX_TOKENS`。"""
        value = override if override is not None else self.max_tokens
        try:
            value = int(value or 0)
        except (TypeError, ValueError):
            value = 0
        if value <= 0:
            value = DEFAULT_JSON_MAX_TOKENS
        return max(256, min(MAX_JSON_MAX_TOKENS, value))

    def chat_json(self, system: str, user: str, *, temperature: float = 0.1,
                  max_tokens: int | None = None) -> dict:
        """做一次结构化对话，返回解析出来的 JSON 对象（目录 / 导出报告这类任务用）。

        只有 OpenAI 兼容后端能做（Google 兜底只能逐句翻译），不能用就抛
        `LlmUnavailable`，前端会提示去配置 LLM。

        稳健性（导出的 agent 模式依赖这里，一次格式抖动不该让整份报告降级）：

        * 显式带 `max_output_tokens`（默认 8192）：导出报告是长 JSON，用服务端默认
          （常见 4096）会被截断成非法 JSON；
        * 解析失败自动**重试一次**：截断 → 提示精简输出，其他 → 提示「只输出一个
          JSON 对象、不要代码块 / 尾随逗号」；
        * 服务端不认 `text.format=json_object`（400/422）时去掉该字段再发一次。
        """
        if not self.ready or self.backend != "openai":
            raise LlmUnavailable(
                f"当前 LLM 服务（{self.status_text}）不可用，"
                f"请到「⚙ 设置 → LLM 服务」配置 OpenAI 兼容服务与 API Key")
        limit = self._json_max_tokens(max_tokens)
        messages: list[dict] = [{"role": "user", "content": user}]
        reason, finish = "", ""
        for attempt in range(2):
            body = self._build_body(system, messages, temperature=temperature,
                                    json_object=True, max_output_tokens=limit)
            try:
                data = self.post_responses(body)
            except LlmUnavailable as exc:
                if "text" not in body or not re.search(r"\b(400|422)\b", str(exc)):
                    raise
                log.info("服务端不支持 text.format=json_object，去掉该字段重试：%s", exc)
                body.pop("text", None)
                data = self.post_responses(body)
            data = _ensure_response(data)
            finish = _response_finish(data)
            content = _response_text(data)
            parsed = extract_json(content)
            if isinstance(parsed, dict):
                return parsed
            if finish == "length":
                reason = f"模型输出被截断（max_output_tokens={limit}）"
                hint = ("上一次输出被长度上限截断。请输出**更精简**的 JSON：缩短 summary / "
                        "conclusion 等文字、减少数组条目数量，但 JSON 结构必须完整可解析。")
            elif not content.strip():
                reason = "模型返回了空内容"
                hint = "上一次没有返回内容。请直接输出一个 JSON 对象，不要输出任何其他文字。"
            else:
                reason = "返回结果不是合法 JSON"
                hint = ("上一次输出不是合法 JSON。请只输出**一个** JSON 对象：不要加解释文字、"
                        "不要用 ``` 代码块、不要有尾随逗号，字符串里的换行与引号要正确转义。")
            log.warning("chat_json 第 %d 次解析失败（%s，finish_reason=%s），重试中",
                        attempt + 1, reason, finish or "unknown")
            messages = messages + [{"role": "user", "content": hint + " 只输出 JSON。"}]
        raise LlmUnavailable(f"返回结果不是合法 JSON，请重试（{reason}，"
                             f"finish_reason={finish or 'unknown'}，max_output_tokens={limit}）")

    def _build_body(self, system: str, messages: list[dict], *,
                    tools: list[dict] | None = None,
                    temperature: float = 0.3,
                    stream: bool = False,
                    json_object: bool = False,
                    max_output_tokens: int | None = None) -> dict:
        """拼 Responses 请求体：`instructions` + `input`（+ tools / JSON 格式 / 流式）。"""
        instructions, input_items = self._convo(system, messages)
        body: dict = {"model": self.model, "input": input_items,
                      "temperature": temperature}
        if instructions:
            body["instructions"] = instructions
        if tools:
            specs = build_responses_tools(tools)
            if specs:
                body["tools"] = specs
                body["tool_choice"] = "auto"
        if json_object:
            body["text"] = {"format": {"type": "json_object"}}
        if max_output_tokens:
            body["max_output_tokens"] = int(max_output_tokens)
        if stream:
            body["stream"] = True
        return body

    def chat(self, system: str, messages: list[dict], *, temperature: float = 0.3) -> str:
        """普通多轮对话，返回助手正文文本（AI 辅助阅读的聊天用）。

        `messages` 形如 `[{"role": "user"|"assistant", "content": "..."}]`；`content`
        可以是字符串，也可以是带图片的多模态分片数组（或消息上带 `images` 字段），
        会拼在 `system`（→ `instructions`）之后。
        """
        body = self._build_body(system, messages, temperature=temperature)
        return (self.post_text(body) or "").strip()

    def chat_completion(self, system: str, messages: list[dict], *,
                        tools: list[dict] | None = None,
                        temperature: float = 0.3) -> dict:
        """执行一次 Responses 请求，返回 assistant message（可含 `tool_calls` / `_responses_items`）。"""
        body = self._build_body(system, messages, tools=tools,
                                temperature=temperature)
        data = _ensure_response(self.post_responses(body))
        return _response_message(data)

    def chat_completion_stream(self, system: str, messages: list[dict], *,
                               tools: list[dict] | None = None,
                               temperature: float = 0.3) -> Iterator[dict]:
        """流式输出正文增量，并在末尾返回完整的 assistant message/tool_calls。"""
        body = self._build_body(system, messages, tools=tools,
                                temperature=temperature, stream=True)
        return self._stream_completion(body)

    def _stream_completion(self, body: dict) -> Iterator[dict]:
        """流式请求（带重试）：已经吐过正文就不再重试，免得前端收到重复内容。"""
        attempt = 0
        while True:
            emitted = False
            try:
                for event in self._stream_once(body):
                    if event.get("type") == "delta":
                        emitted = True
                    elif isinstance(event.get("usage"), dict):
                        self.last_usage = event["usage"]
                    yield event
                return
            except LlmUnavailable as exc:
                status = getattr(exc, "status", None)
                retryable = status is None or status in _RETRY_STATUS
                if emitted or not retryable or attempt >= self.retries:
                    raise
                log.warning("流式请求失败（尚未输出正文），第 %d 次重试：%s",
                            attempt + 1, exc)
                self._sleep_before_retry(attempt, None)
                attempt += 1
            except Exception as exc:
                if emitted or attempt >= self.retries:
                    raise LlmUnavailable(f"请求模型服务失败：{exc}") from exc
                log.warning("流式请求失败（尚未输出正文），第 %d 次重试：%s",
                            attempt + 1, exc)
                self._sleep_before_retry(attempt, None)
                attempt += 1

    def _stream_once(self, body: dict) -> Iterator[dict]:
        """一次 Responses **流式**请求：逐段 yield 正文增量，末尾 yield completion 事件。"""
        parser = _ResponsesStream()
        try:
            with httpx.stream(
                    "POST", self.responses_url,
                    headers={"Authorization": "Bearer " + self.key,
                             "Content-Type": "application/json",
                             "Accept": "text/event-stream"},
                    json=body, timeout=self.timeout) as resp:
                if resp.status_code != 200:
                    detail = resp.read().decode("utf-8", "replace")[:200]
                    raise _LlmHttpError(
                        f"模型服务返回 {resp.status_code}：{detail}",
                        status=resp.status_code)
                for raw in resp.iter_lines():
                    chunk = _parse_sse_line(raw)
                    if chunk is None:
                        continue
                    for event in parser.feed(chunk):
                        yield event
            event = parser.finish()
            if isinstance(event.get("usage"), dict):
                self.last_usage = event["usage"]
            yield event
        except LlmUnavailable:
            raise
        except Exception as exc:
            raise _LlmHttpError(f"请求模型服务失败：{exc}") from exc

    def validate_chat(self, messages: list[dict]) -> None:
        """在开启流式响应前校验当前账号是否可用对话模型。"""
        self._convo("", messages)

    def _convo(self, system: str, messages: list[dict]) -> tuple[str, list[dict]]:
        """把 `system` + 多轮消息转成 Responses 的 `(instructions, input)`，顺便做能力校验。"""
        if not self.ready or self.backend != "openai":
            raise LlmUnavailable(
                f"当前 LLM 服务（{self.status_text}）不可用，"
                f"请到「⚙ 设置 → LLM 服务」配置 OpenAI 兼容服务与 API Key")
        instructions, input_items = build_responses_input(system, messages)
        if not input_items:                       # 只有 system，没什么可答的
            raise LlmUnavailable("没有可发送的内容")
        return instructions, input_items

    def chat_stream(self, system: str, messages: list[dict], *,
                    temperature: float = 0.3) -> Iterator[str]:
        """流式版 `chat()`：返回一个**逐段 yield 正文增量**的生成器。

        校验（没配 Key / 不是 OpenAI 兼容后端 / 没内容）在**调用时**就抛出，
        网络请求要等真正开始迭代才发 —— 这样接口层能先把错误变成 503，
        而不是等头已经发出去了才发现连不上。
        """
        body = self._build_body(system, messages, temperature=temperature,
                                stream=True)
        return self._stream_text(body)

    def _stream_text(self, body: dict) -> Iterator[str]:
        for event in self._stream_completion(body):
            if event.get("type") == "delta":
                text = event.get("text")
                if text:
                    yield text


# =====================================================================
#  异步客户端：对话 / 流式链路用（不占工作线程）
# =====================================================================
# 共享连接池：每个请求新建 AsyncClient 会丢掉 keep-alive，高并发时全是 TLS 握手。
# **按事件循环各建一个**（不同循环共享同一个连接池会踩到 loop 绑定错误）：
# uvicorn 主循环里的请求共用同一个池；后台线程里的 `asyncio.run` 各用自己的。
# 关闭时由 `server/lifecycle.py` 调 `close_async_clients()`。
_ASYNC_CLIENTS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient]" = (
    weakref.WeakKeyDictionary())
_ASYNC_LOCK = threading.Lock()


def _shared_async_client() -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    with _ASYNC_LOCK:
        client = _ASYNC_CLIENTS.get(loop)
        if client is None or client.is_closed:
            client = httpx.AsyncClient(
                limits=httpx.Limits(max_connections=100,
                                    max_keepalive_connections=20),
                timeout=None,          # 每次请求单独传 self.timeout
            )
            _ASYNC_CLIENTS[loop] = client
        return client


async def close_async_clients() -> None:
    """应用关闭时回收当前事件循环的异步 HTTP 连接池。"""
    loop = asyncio.get_running_loop()
    with _ASYNC_LOCK:
        client = _ASYNC_CLIENTS.pop(loop, None)
    if client is not None:
        try:
            await client.aclose()
        except Exception:
            pass


class _CrossLoopGate:
    """跨事件循环的并发闸门（上限每次从 `.env` 读取，动态生效）。

    同步线程（通信桥 / 文献核验后台任务）里各自的 `asyncio.run()` 也要共用同一个
    并发上限，所以不能用某个 loop 私有的 `asyncio.Semaphore`。这里用同步锁保护
    计数，唤醒时通过 `loop.call_soon_threadsafe` 投递到各等待者所在循环。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active = 0
        self._waiters: deque = deque()

    async def acquire(self) -> None:
        loop = asyncio.get_running_loop()
        with self._lock:
            self._wake_locked()
            if self._active < async_llm_concurrency():
                self._active += 1
                return
            fut = loop.create_future()
            state = {"granted": False}
            entry = (loop, fut, state)
            self._waiters.append(entry)
        try:
            await fut
        except BaseException:
            with self._lock:
                if state["granted"]:
                    state["granted"] = False
                    self._active = max(0, self._active - 1)
                    self._wake_locked()
                else:
                    try:
                        self._waiters.remove(entry)
                    except ValueError:
                        pass
            raise

    def release(self) -> None:
        with self._lock:
            self._active = max(0, self._active - 1)
            self._wake_locked()

    def _wake_locked(self) -> None:
        limit = async_llm_concurrency()
        while self._waiters and self._active < limit:
            entry = self._waiters.popleft()
            loop, fut, state = entry
            if fut.done() or loop.is_closed():
                continue
            self._active += 1
            state["granted"] = True
            try:
                loop.call_soon_threadsafe(self._deliver, fut, state)
            except RuntimeError:
                self._active = max(0, self._active - 1)
                state["granted"] = False

    def _deliver(self, fut: asyncio.Future, state: dict) -> None:
        if not fut.done():
            fut.set_result(None)
            return
        with self._lock:
            if state["granted"]:
                state["granted"] = False
                self._active = max(0, self._active - 1)
                self._wake_locked()


_ASYNC_GATE = _CrossLoopGate()


@asynccontextmanager
async def async_llm_slot():
    """占用一个异步 LLM 并发槽（`LLM_ASYNC_MAX_CONCURRENCY`）。"""
    await _ASYNC_GATE.acquire()
    try:
        yield
    finally:
        _ASYNC_GATE.release()


class AsyncLlmClient(LlmClient):
    """`LlmClient` 的异步版：配置解析、重试参数、错误归一化完全一致。

    实现异步的 `chat_completion` / `chat_completion_stream` / `chat` / `chat_json`
    （均受 `LLM_ASYNC_MAX_CONCURRENCY` 限制）；流式吐过正文后不再重试，避免前端
    收到重复内容。
    """

    def __init__(self, config_file: Path | str | dict | None = None,
                 overrides: dict | None = None, *, transport=None):
        super().__init__(config_file, overrides)
        self._transport = transport
        self._own_client: httpx.AsyncClient | None = None
        self.last_usage: dict | None = None

    async def _client(self) -> httpx.AsyncClient:
        if self._transport is None:
            return _shared_async_client()
        if self._own_client is None or self._own_client.is_closed:
            self._own_client = httpx.AsyncClient(transport=self._transport,
                                                 timeout=None)
        return self._own_client

    async def aclose(self) -> None:
        """关闭测试注入的私有客户端（共享池由 `close_async_clients()` 管）。"""
        if self._own_client is not None:
            await self._own_client.aclose()
            self._own_client = None

    def _headers(self, *, stream: bool = False) -> dict:
        headers = {"Authorization": "Bearer " + self.key,
                   "Content-Type": "application/json"}
        if stream:
            headers["Accept"] = "text/event-stream"
        return headers

    async def _sleep_before_retry(self, attempt: int, resp=None) -> None:
        delay = self.retry_backoff * (2 ** attempt)
        header = None
        if resp is not None:
            try:
                header = resp.headers.get("Retry-After")
            except Exception:
                header = None
        if header:
            try:
                delay = max(delay, float(header))
            except (TypeError, ValueError):
                pass
        if delay > 0:
            await asyncio.sleep(min(delay, _MAX_RETRY_DELAY))

    async def _post_payload(self, body: dict) -> dict:
        """异步 POST 一次 Responses API（`{base}/responses`）。"""
        client = await self._client()
        attempt = 0
        while True:
            try:
                async with async_llm_slot():
                    resp = await client.post(
                        self.responses_url,
                        headers=self._headers(), json=body, timeout=self.timeout)
            except Exception as exc:
                if attempt < self.retries:
                    log.warning("请求模型服务失败（%s），第 %d 次重试", exc, attempt + 1)
                    await self._sleep_before_retry(attempt)
                    attempt += 1
                    continue
                raise LlmUnavailable(f"请求模型服务失败：{exc}") from exc

            if resp.status_code == 200:
                break
            if resp.status_code in _RETRY_STATUS and attempt < self.retries:
                log.warning("模型服务返回 %s，第 %d 次重试",
                            resp.status_code, attempt + 1)
                await self._sleep_before_retry(attempt, resp)
                attempt += 1
                continue
            raise _LlmHttpError(
                f"模型服务返回 {resp.status_code}：{resp.text[:200]}",
                status=resp.status_code)

        try:
            data = resp.json()
        except Exception as exc:
            raise LlmUnavailable(f"模型响应解析失败：{exc}") from exc
        self.last_usage = _normalize_usage(
            data.get("usage") if isinstance(data, dict) else None)
        return data

    async def post_text_async(self, body: dict) -> str:
        """异步 POST 一次 Responses API，返回助手正文。"""
        data = await self._post_payload(body)
        return _response_text(_ensure_response(data))

    async def chat_completion(self, system: str, messages: list[dict], *,
                              tools: list[dict] | None = None,
                              temperature: float = 0.3) -> dict:
        body = self._build_body(system, messages, tools=tools,
                                temperature=temperature)
        data = _ensure_response(await self._post_payload(body))
        return _response_message(data)

    async def chat(self, system: str, messages: list[dict], *,
                   temperature: float = 0.3) -> str:
        """普通多轮对话（异步），返回助手正文。"""
        body = self._build_body(system, messages, temperature=temperature)
        return (await self.post_text_async(body) or "").strip()

    async def chat_json(self, system: str, user: str, *, temperature: float = 0.1,
                        max_tokens: int | None = None) -> dict:
        """做一次结构化对话（异步），返回解析出来的 JSON 对象。

        重试与 `LlmClient.chat_json()` 完全一致：截断 / 非法 JSON 会带提示重试一次，
        服务端不支持 `text.format`（400/422）时去掉该字段再发一次。
        """
        if not self.ready or self.backend != "openai":
            raise LlmUnavailable(
                f"当前 LLM 服务（{self.status_text}）不可用，"
                f"请到「⚙ 设置 → LLM 服务」配置 OpenAI 兼容服务与 API Key")
        limit = self._json_max_tokens(max_tokens)
        messages: list[dict] = [{"role": "user", "content": user}]
        reason, finish = "", ""
        for attempt in range(2):
            body = self._build_body(system, messages, temperature=temperature,
                                    json_object=True, max_output_tokens=limit)
            try:
                data = await self._post_payload(body)
            except LlmUnavailable as exc:
                if "text" not in body or not re.search(r"\b(400|422)\b", str(exc)):
                    raise
                log.info("服务端不支持 text.format=json_object，去掉该字段重试：%s", exc)
                body.pop("text", None)
                data = await self._post_payload(body)
            data = _ensure_response(data)
            finish = _response_finish(data)
            content = _response_text(data)
            parsed = extract_json(content)
            if isinstance(parsed, dict):
                return parsed
            if finish == "length":
                reason = f"模型输出被截断（max_output_tokens={limit}）"
                hint = ("上一次输出被长度上限截断。请输出**更精简**的 JSON：缩短 summary / "
                        "conclusion 等文字、减少数组条目数量，但 JSON 结构必须完整可解析。")
            elif not content.strip():
                reason = "模型返回了空内容"
                hint = "上一次没有返回内容。请直接输出一个 JSON 对象，不要输出任何其他文字。"
            else:
                reason = "返回结果不是合法 JSON"
                hint = ("上一次输出不是合法 JSON。请只输出**一个** JSON 对象：不要加解释文字、"
                        "不要用 ``` 代码块、不要有尾随逗号，字符串里的换行与引号要正确转义。")
            log.warning("chat_json 第 %d 次解析失败（%s，finish_reason=%s），重试中",
                        attempt + 1, reason, finish or "unknown")
            messages = messages + [{"role": "user", "content": hint + " 只输出 JSON。"}]
        raise LlmUnavailable(f"返回结果不是合法 JSON，请重试（{reason}，"
                             f"finish_reason={finish or 'unknown'}，max_output_tokens={limit}）")

    def chat_completion_stream(self, system: str, messages: list[dict], *,
                               tools: list[dict] | None = None,
                               temperature: float = 0.3) -> AsyncIterator[dict]:
        """返回异步事件流（请求要等开始迭代才真正发出，与同步版一致）。"""
        body = self._build_body(system, messages, tools=tools,
                                temperature=temperature, stream=True)
        return self._stream(body)

    async def _stream(self, body: dict) -> AsyncIterator[dict]:
        attempt = 0
        while True:
            emitted = False
            try:
                async for event in self._stream_once(body):
                    if event.get("type") == "delta":
                        emitted = True
                    elif isinstance(event.get("usage"), dict):
                        self.last_usage = event["usage"]
                    yield event
                return
            except LlmUnavailable as exc:
                status = getattr(exc, "status", None)
                retryable = status is None or status in _RETRY_STATUS
                if emitted or not retryable or attempt >= self.retries:
                    raise
                log.warning("异步流式请求失败（尚未输出正文），第 %d 次重试：%s",
                            attempt + 1, exc)
                await self._sleep_before_retry(attempt)
                attempt += 1
            except Exception as exc:
                if emitted or attempt >= self.retries:
                    raise LlmUnavailable(f"请求模型服务失败：{exc}") from exc
                log.warning("异步流式请求失败（尚未输出正文），第 %d 次重试：%s",
                            attempt + 1, exc)
                await self._sleep_before_retry(attempt)
                attempt += 1

    async def _stream_once(self, body: dict) -> AsyncIterator[dict]:
        client = await self._client()
        parser = _ResponsesStream()
        try:
            async with async_llm_slot():
                async with client.stream(
                        "POST", self.responses_url,
                        headers=self._headers(stream=True), json=body,
                        timeout=self.timeout) as resp:
                    if resp.status_code != 200:
                        raw = await resp.aread()
                        detail = raw.decode("utf-8", "replace")[:200]
                        raise _LlmHttpError(
                            f"模型服务返回 {resp.status_code}：{detail}",
                            status=resp.status_code)
                    async for raw_line in resp.aiter_lines():
                        chunk = _parse_sse_line(raw_line)
                        if chunk is None:
                            continue
                        for event in parser.feed(chunk):
                            yield event
            event = parser.finish()
            if isinstance(event.get("usage"), dict):
                self.last_usage = event["usage"]
            yield event
        except LlmUnavailable:
            raise
        except Exception as exc:
            raise _LlmHttpError(f"请求模型服务失败：{exc}") from exc


# =====================================================================
#  连通性探测：给“首次登录配置 LLM”页面的「测试连接」用
# =====================================================================
def _probe_body(model: str) -> dict:
    """极小的 Responses 探测请求：只验证 地址 + Key + 模型。"""
    return {"model": model, "input": "ping", "max_output_tokens": 16}


def probe_llm(base_url: str, api_key: str, model: str, timeout: float = 30) -> str:
    """用一次极小的 Responses 请求验证 地址+Key+模型 是否可用。

    成功返回一句可展示的说明；失败抛 `LlmUnavailable`，消息尽量给出可操作的原因。
    """
    base = (base_url or "").strip().rstrip("/")
    key = (api_key or "").strip()
    model = (model or "").strip()
    if not base.startswith(("http://", "https://")):
        raise LlmUnavailable("服务地址需以 http:// 或 https:// 开头")
    if not key:
        raise LlmUnavailable("请先填写 API Key")
    if not model:
        raise LlmUnavailable("请先填写模型名")
    try:
        resp = httpx.post(
            f"{base}/responses",
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
            json=_probe_body(model),
            timeout=timeout)
    except Exception as exc:
        raise LlmUnavailable(f"无法连接 {base}：{exc}") from exc

    if resp.status_code == 200:
        return f"连接成功：{base} / {model}"
    detail = resp.text[:300].replace("\n", " ")
    if resp.status_code in (401, 403):
        raise LlmUnavailable(f"认证失败({resp.status_code})：API Key 无效或无权限。{detail}")
    if resp.status_code == 404:
        raise LlmUnavailable(f"接口不存在(404)：请确认服务地址是 OpenAI 兼容（Responses）根路径，"
                             f"当前为 {base}。{detail}")
    if resp.status_code == 429:
        raise LlmUnavailable(f"触发限流(429)：Key 可用但额度/频率受限。{detail}")
    raise LlmUnavailable(f"服务返回 {resp.status_code}：{detail}")


async def probe_llm_async(base_url: str, api_key: str, model: str,
                          timeout: float = 30) -> str:
    """`probe_llm()` 的异步版：校验与报错文案保持一致。"""
    base = (base_url or "").strip().rstrip("/")
    key = (api_key or "").strip()
    model = (model or "").strip()
    if not base.startswith(("http://", "https://")):
        raise LlmUnavailable("服务地址需以 http:// 或 https:// 开头")
    if not key:
        raise LlmUnavailable("请先填写 API Key")
    if not model:
        raise LlmUnavailable("请先填写模型名")
    client = _shared_async_client()
    try:
        async with async_llm_slot():
            resp = await client.post(
                f"{base}/responses",
                headers={"Authorization": "Bearer " + key,
                         "Content-Type": "application/json"},
                json=_probe_body(model),
                timeout=timeout)
    except Exception as exc:
        raise LlmUnavailable(f"无法连接 {base}：{exc}") from exc

    if resp.status_code == 200:
        return f"连接成功：{base} / {model}"
    detail = resp.text[:300].replace("\n", " ")
    if resp.status_code in (401, 403):
        raise LlmUnavailable(f"认证失败({resp.status_code})：API Key 无效或无权限。{detail}")
    if resp.status_code == 404:
        raise LlmUnavailable(f"接口不存在(404)：请确认服务地址是 OpenAI 兼容（Responses）根路径，"
                             f"当前为 {base}。{detail}")
    if resp.status_code == 429:
        raise LlmUnavailable(f"触发限流(429)：Key 可用但额度/频率受限。{detail}")
    raise LlmUnavailable(f"服务返回 {resp.status_code}：{detail}")
