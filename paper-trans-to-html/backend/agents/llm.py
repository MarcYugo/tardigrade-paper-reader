"""LLM 接入层：OpenAI 兼容 chat/completions 的客户端（对话 / 结构化 JSON / 流式 / 工具调用）。

只管「把一次请求发出去、把响应解析回来」：配置解析、能力校验（没 Key 或不是
OpenAI 兼容后端就拒绝）、流式增量拼接、`tool_calls` 片段合并、错误归一成
`LlmUnavailable`。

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
| `probe_llm()` | 「测试连接」用：验证 地址 + Key + 模型 是否可用 |
| `iter_sse_deltas()` | OpenAI 兼容流式响应的逐行解析（正文增量） |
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
from pathlib import Path
from typing import AsyncIterator, Iterable, Iterator

import httpx

log = logging.getLogger(__name__)

# 结构化 JSON 的输出上限：导出报告这类长输出用服务端默认（常见的 4096）会被截断，
# 截断后 `json.loads` 必然失败；这里显式给足，配置 `max_tokens` / `max_output_tokens`
# 可以覆盖（<=0 视为用默认）。
DEFAULT_JSON_MAX_TOKENS = 8192
MAX_JSON_MAX_TOKENS = 32768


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


def _first_message(data: dict) -> tuple[dict, str]:
    """从 chat/completions 响应里取 `(assistant message, finish_reason)`。"""
    try:
        choice = data["choices"][0]
    except (KeyError, IndexError, TypeError):
        return {}, ""
    if not isinstance(choice, dict):
        return {}, ""
    message = choice.get("message")
    return (message if isinstance(message, dict) else {}), str(choice.get("finish_reason") or "")


def _delta_text(value) -> str:
    """`delta.content` 既可能是字符串，也可能是分片数组（有的服务这么返回）。"""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for p in value:
            if isinstance(p, dict):
                if isinstance(p.get("text"), str):
                    parts.append(p["text"])
            elif isinstance(p, str):
                parts.append(p)
        return "".join(parts)
    return ""


def iter_sse_deltas(lines: Iterable[str]) -> Iterator[str]:
    """把 OpenAI 兼容的**流式**响应行解析成正文增量。

    - 逐行 `data: {...}`（SSE），`data: [DONE]` 结束；
    - 服务端忽略 `stream` 直接回整包 JSON 时也能拿到整段正文（只 yield 一次）；
    - 空行 / 注释 / `event:` / 半截 JSON 一律跳过，不让它们打断流。
    """
    for raw in lines:
        line = (raw or "").strip()
        if not line or line.startswith(":"):
            continue
        if line.startswith("data:"):
            line = line[5:].strip()
        if not line:
            continue
        if line == "[DONE]":
            return
        try:
            obj = json.loads(line)
        except Exception:
            continue                    # 可能是不完整的一行，跳过就好
        if not isinstance(obj, dict):
            continue
        choices = obj.get("choices")
        if not isinstance(choices, list) or not choices:
            continue
        ch = choices[0] if isinstance(choices[0], dict) else {}
        delta = ch.get("delta")
        text = _delta_text(delta.get("content")) if isinstance(delta, dict) else ""
        if not text:
            msg = ch.get("message")      # 非流式的整包响应
            text = _delta_text(msg.get("content")) if isinstance(msg, dict) else ""
        if text:
            # 注意：`reasoning_content`(思维链) 故意丢弃，只把正文流给前端
            yield text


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
        """能不能发 chat/completions（Google 兜底只能逐句翻译，不算就绪）。"""
        return self.backend == "openai" and bool(self.key)

    @property
    def status_text(self) -> str:
        return f"{self.provider_label} · {self.model}" if self.ready else "未配置"

    # ---------------- OpenAI 兼容接口(DeepSeek / OpenAI / 自建中转) ----------------
    def post_chat(self, body: dict) -> str:
        """POST 一次 chat/completions，返回助手正文。"""
        data = self.post_chat_payload(body)
        try:
            return data["choices"][0]["message"]["content"]
        except Exception as exc:
            raise LlmUnavailable(f"模型响应解析失败：{exc}") from exc

    def post_chat_payload(self, body: dict) -> dict:
        """POST 一次 chat/completions，返回完整的 OpenAI 兼容响应。

        429 / 5xx / 连接错误按指数退避重试（`retries` 次，`Retry-After` 优先）；
        401 / 400 / 404 之类直接失败。成功时顺手记下 `usage`（工具循环的 token 统计）。
        """
        attempt = 0
        while True:
            try:
                resp = httpx.post(
                    f"{self.base}/chat/completions",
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
            raise LlmUnavailable(
                f"模型服务返回 {resp.status_code}：{resp.text[:200]}")

        try:
            data = resp.json()
        except Exception as exc:
            raise LlmUnavailable(f"模型响应解析失败：{exc}") from exc
        if isinstance(data, dict) and isinstance(data.get("usage"), dict):
            self.last_usage = data["usage"]
        else:
            self.last_usage = None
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

        只有 OpenAI 兼容后端能做（Google 兑底只能逐句翻译），不能用就抛
        `LlmUnavailable`，前端会提示去配置 LLM。

        稳健性（导出的 agent 模式依赖这里，一次格式抖动不该让整份报告降级）：

        * 显式带 `max_tokens`（默认 8192）：导出报告是长 JSON，用服务端默认
          （常见 4096）会被截断成非法 JSON；
        * 解析失败自动**重试一次**：截断 → 提示精简输出，其他 → 提示「只输出一个
          JSON 对象、不要代码块 / 尾随逗号」；
        * 服务端不认 `response_format`（400/422）时去掉该字段再发一次。
        """
        if not self.ready or self.backend != "openai":
            raise LlmUnavailable(
                f"当前 LLM 服务（{self.status_text}）不可用，"
                f"请到「⚙ 设置 → LLM 服务」配置 OpenAI 兼容服务与 API Key")
        limit = self._json_max_tokens(max_tokens)
        messages = [{"role": "system", "content": system},
                    {"role": "user", "content": user}]
        reason, finish = "", ""
        for attempt in range(2):
            body = {"model": self.model, "messages": messages,
                    "temperature": temperature,
                    "response_format": {"type": "json_object"},
                    "max_tokens": limit}
            try:
                data = self.post_chat_payload(body)
            except LlmUnavailable as exc:
                if "response_format" not in body or not re.search(r"\b(400|422)\b", str(exc)):
                    raise
                log.info("服务端不支持 response_format，去掉该字段重试：%s", exc)
                body.pop("response_format")
                data = self.post_chat_payload(body)
            message, finish = _first_message(data)
            content = _delta_text(message.get("content"))
            parsed = extract_json(content)
            if isinstance(parsed, dict):
                return parsed
            if finish == "length":
                reason = f"模型输出被截断（max_tokens={limit}）"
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
                             f"finish_reason={finish or 'unknown'}，max_tokens={limit}）")

    def chat(self, system: str, messages: list[dict], *, temperature: float = 0.3) -> str:
        """普通多轮对话，返回助手正文文本（AI 辅助阅读的聊天用）。

        `messages` 形如 `[{"role": "user"|"assistant", "content": "..."}]`，
        会拼在 `system` 之后。非 OpenAI 兼容后端同样抛 `LlmUnavailable`。
        """
        convo = self._convo(system, messages)
        return (self.post_chat({
            "model": self.model,
            "messages": convo,
            "temperature": temperature,
        }) or "").strip()

    def chat_completion(self, system: str, messages: list[dict], *,
                        tools: list[dict] | None = None,
                        temperature: float = 0.3) -> dict:
        """执行一次 OpenAI 兼容聊天请求，返回 assistant message（可包含 tool_calls）。"""
        convo = self._convo(system, messages)
        body = {"model": self.model, "messages": convo, "temperature": temperature}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        data = self.post_chat_payload(body)
        try:
            message = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LlmUnavailable(f"模型响应解析失败：{exc}") from exc
        if not isinstance(message, dict):
            raise LlmUnavailable("模型响应格式不符")
        return message

    def chat_completion_stream(self, system: str, messages: list[dict], *,
                               tools: list[dict] | None = None,
                               temperature: float = 0.3) -> Iterator[dict]:
        """流式输出正文增量，并在末尾返回完整的 assistant message/tool_calls。"""
        convo = self._convo(system, messages)
        body = {"model": self.model, "messages": convo,
                "temperature": temperature, "stream": True}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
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
        content: list[str] = []
        calls: dict[int, dict] = {}
        usage = None
        try:
            with httpx.stream(
                    "POST", f"{self.base}/chat/completions",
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
                    line = (raw or "").strip()
                    if not line or line.startswith(":"):
                        continue
                    if line.startswith("data:"):
                        line = line[5:].strip()
                    if not line:
                        continue
                    if line == "[DONE]":
                        break
                    try:
                        chunk = json.loads(line)
                    except (TypeError, ValueError):
                        continue
                    if isinstance(chunk, dict) and isinstance(chunk.get("usage"), dict):
                        # 支持 `stream_options.include_usage` 的服务会把用量放在
                        # 最后一个 choices 为空的 chunk 里；不支持的就当没有。
                        usage = chunk["usage"]
                    choices = chunk.get("choices") if isinstance(chunk, dict) else None
                    if not isinstance(choices, list) or not choices:
                        continue
                    choice = choices[0] if isinstance(choices[0], dict) else {}
                    delta = choice.get("delta")
                    if not isinstance(delta, dict):
                        message = choice.get("message")
                        delta = message if isinstance(message, dict) else {}
                    text = delta.get("content")
                    if isinstance(text, str) and text:
                        content.append(text)
                        yield {"type": "delta", "text": text}
                    for call in delta.get("tool_calls") or []:
                        if not isinstance(call, dict):
                            continue
                        try:
                            index = int(call.get("index", 0))
                        except (TypeError, ValueError):
                            continue
                        row = calls.setdefault(index, {
                            "id": "", "type": "function",
                            "function": {"name": "", "arguments": ""},
                        })
                        if call.get("id"):
                            row["id"] = str(call["id"])
                        function = call.get("function")
                        if isinstance(function, dict):
                            if isinstance(function.get("name"), str):
                                row["function"]["name"] += function["name"]
                            arguments = function.get("arguments")
                            if isinstance(arguments, str):
                                row["function"]["arguments"] += arguments
                            elif isinstance(arguments, dict):
                                row["function"]["arguments"] = arguments
            message = {"content": "".join(content)}
            if calls:
                message["tool_calls"] = [calls[i] for i in sorted(calls)]
            event = {"type": "completion", "message": message}
            if isinstance(usage, dict):
                event["usage"] = usage
            yield event
        except LlmUnavailable:
            raise
        except Exception as exc:
            raise _LlmHttpError(f"请求模型服务失败：{exc}") from exc

    def validate_chat(self, messages: list[dict]) -> None:
        """在开启流式响应前校验当前账号是否可用对话模型。"""
        self._convo("", messages)

    def _convo(self, system: str, messages: list[dict]) -> list[dict]:
        """把 `system` + 多轮消息拼成 OpenAI 的 `messages`，顺便做能力校验。"""
        if not self.ready or self.backend != "openai":
            raise LlmUnavailable(
                f"当前 LLM 服务（{self.status_text}）不可用，"
                f"请到「⚙ 设置 → LLM 服务」配置 OpenAI 兼容服务与 API Key")
        convo = [{"role": "system", "content": system}]
        for m in messages or []:
            role = m.get("role")
            if role in ("user", "assistant"):
                content = m.get("content")
                if isinstance(content, str):
                    content = content.strip() or None
                if content or (role == "assistant" and m.get("tool_calls")):
                    row = {"role": role, "content": content}
                    if role == "assistant" and m.get("tool_calls"):
                        row["tool_calls"] = m["tool_calls"]
                    convo.append(row)
            elif role == "tool" and m.get("tool_call_id"):
                convo.append({"role": "tool", "tool_call_id": str(m["tool_call_id"]),
                              "content": str(m.get("content") or "")})
        if len(convo) < 2:                       # 只有 system，没什么可答的
            raise LlmUnavailable("没有可发送的内容")
        return convo

    def chat_stream(self, system: str, messages: list[dict], *,
                    temperature: float = 0.3) -> Iterator[str]:
        """流式版 `chat()`：返回一个**逐段 yield 正文增量**的生成器。

        校验（没配 Key / 不是 OpenAI 兼容后端 / 没内容）在**调用时**就抛出，
        网络请求要等真正开始迭代才发 —— 这样接口层能先把错误变成 503，
        而不是等头已经发出去了才发现连不上。
        """
        convo = self._convo(system, messages)
        return self._stream_chat({"model": self.model, "messages": convo,
                                  "temperature": temperature, "stream": True})

    def _stream_chat(self, body: dict) -> Iterator[str]:
        try:
            with httpx.stream(
                    "POST", f"{self.base}/chat/completions",
                    headers={"Authorization": "Bearer " + self.key,
                             "Content-Type": "application/json",
                             "Accept": "text/event-stream"},
                    json=body, timeout=self.timeout) as resp:
                if resp.status_code != 200:
                    detail = resp.read().decode("utf-8", "replace")[:200]
                    raise LlmUnavailable(
                        f"模型服务返回 {resp.status_code}：{detail}")
                yield from iter_sse_deltas(resp.iter_lines())
        except LlmUnavailable:
            raise
        except Exception as exc:                     # 连接中断 / 超时 / 解码失败
            raise LlmUnavailable(f"请求模型服务失败：{exc}") from exc


# =====================================================================
#  异步客户端：对话 / 流式链路用（不占工作线程）
# =====================================================================
# 共享连接池：每个请求新建 AsyncClient 会丢掉 keep-alive，高并发时全是 TLS 握手。
# 进程内只建一个；关闭时由 `server/lifecycle.py` 调 `close_async_clients()`。
_ASYNC_CLIENT: httpx.AsyncClient | None = None
_ASYNC_LOCK = threading.Lock()


def _shared_async_client() -> httpx.AsyncClient:
    global _ASYNC_CLIENT
    with _ASYNC_LOCK:
        if _ASYNC_CLIENT is None or _ASYNC_CLIENT.is_closed:
            _ASYNC_CLIENT = httpx.AsyncClient(
                limits=httpx.Limits(max_connections=100,
                                    max_keepalive_connections=20),
                timeout=None,          # 每次请求单独传 self.timeout
            )
        return _ASYNC_CLIENT


async def close_async_clients() -> None:
    """应用关闭时回收共享的异步 HTTP 连接池。"""
    global _ASYNC_CLIENT
    with _ASYNC_LOCK:
        client, _ASYNC_CLIENT = _ASYNC_CLIENT, None
    if client is not None:
        try:
            await client.aclose()
        except Exception:
            pass


class AsyncLlmClient(LlmClient):
    """`LlmClient` 的异步版：配置解析、重试参数、错误归一化完全一致。

    只实现对话 / 流式两条路径（`chat_completion` / `chat_completion_stream`）；
    结构化 JSON（`chat_json`）仍走同步版（导出/报告合成在外围线程池里跑）。
    流式吐过正文后不再重试，避免前端收到重复内容。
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
        client = await self._client()
        attempt = 0
        while True:
            try:
                resp = await client.post(
                    f"{self.base}/chat/completions",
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
            raise LlmUnavailable(
                f"模型服务返回 {resp.status_code}：{resp.text[:200]}")

        try:
            data = resp.json()
        except Exception as exc:
            raise LlmUnavailable(f"模型响应解析失败：{exc}") from exc
        if isinstance(data, dict) and isinstance(data.get("usage"), dict):
            self.last_usage = data["usage"]
        else:
            self.last_usage = None
        return data

    async def chat_completion(self, system: str, messages: list[dict], *,
                              tools: list[dict] | None = None,
                              temperature: float = 0.3) -> dict:
        convo = self._convo(system, messages)
        body = {"model": self.model, "messages": convo,
                "temperature": temperature}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        data = await self._post_payload(body)
        try:
            message = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LlmUnavailable(f"模型响应解析失败：{exc}") from exc
        if not isinstance(message, dict):
            raise LlmUnavailable("模型响应格式不符")
        return message

    def chat_completion_stream(self, system: str, messages: list[dict], *,
                               tools: list[dict] | None = None,
                               temperature: float = 0.3) -> AsyncIterator[dict]:
        """返回异步事件流（请求要等开始迭代才真正发出，与同步版一致）。"""
        convo = self._convo(system, messages)
        body = {"model": self.model, "messages": convo,
                "temperature": temperature, "stream": True}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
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
        content: list[str] = []
        calls: dict[int, dict] = {}
        usage = None
        try:
            async with client.stream(
                    "POST", f"{self.base}/chat/completions",
                    headers=self._headers(stream=True), json=body,
                    timeout=self.timeout) as resp:
                if resp.status_code != 200:
                    raw = await resp.aread()
                    detail = raw.decode("utf-8", "replace")[:200]
                    raise _LlmHttpError(
                        f"模型服务返回 {resp.status_code}：{detail}",
                        status=resp.status_code)
                async for raw_line in resp.aiter_lines():
                    line = (raw_line or "").strip()
                    if not line or line.startswith(":"):
                        continue
                    if line.startswith("data:"):
                        line = line[5:].strip()
                    if not line:
                        continue
                    if line == "[DONE]":
                        break
                    try:
                        chunk = json.loads(line)
                    except (TypeError, ValueError):
                        continue
                    if isinstance(chunk, dict) and isinstance(chunk.get("usage"), dict):
                        usage = chunk["usage"]
                    choices = chunk.get("choices") if isinstance(chunk, dict) else None
                    if not isinstance(choices, list) or not choices:
                        continue
                    choice = choices[0] if isinstance(choices[0], dict) else {}
                    delta = choice.get("delta")
                    if not isinstance(delta, dict):
                        message = choice.get("message")
                        delta = message if isinstance(message, dict) else {}
                    text = delta.get("content")
                    if isinstance(text, str) and text:
                        content.append(text)
                        yield {"type": "delta", "text": text}
                    for call in delta.get("tool_calls") or []:
                        if not isinstance(call, dict):
                            continue
                        try:
                            index = int(call.get("index", 0))
                        except (TypeError, ValueError):
                            continue
                        row = calls.setdefault(index, {
                            "id": "", "type": "function",
                            "function": {"name": "", "arguments": ""},
                        })
                        if call.get("id"):
                            row["id"] = str(call["id"])
                        function = call.get("function")
                        if isinstance(function, dict):
                            if isinstance(function.get("name"), str):
                                row["function"]["name"] += function["name"]
                            arguments = function.get("arguments")
                            if isinstance(arguments, str):
                                row["function"]["arguments"] += arguments
                            elif isinstance(arguments, dict):
                                row["function"]["arguments"] = arguments
            message = {"content": "".join(content)}
            if calls:
                message["tool_calls"] = [calls[i] for i in sorted(calls)]
            event = {"type": "completion", "message": message}
            if isinstance(usage, dict):
                event["usage"] = usage
            yield event
        except LlmUnavailable:
            raise
        except Exception as exc:
            raise _LlmHttpError(f"请求模型服务失败：{exc}") from exc


# =====================================================================
#  连通性探测：给“首次登录配置 LLM”页面的「测试连接」用
# =====================================================================
def probe_llm(base_url: str, api_key: str, model: str, timeout: float = 30) -> str:
    """用一次极小的 chat/completions 请求验证 地址+Key+模型 是否可用。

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
            f"{base}/chat/completions",
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
            json={"model": model,
                  "messages": [{"role": "user", "content": "ping"}],
                  "max_tokens": 1},
            timeout=timeout)
    except Exception as exc:
        raise LlmUnavailable(f"无法连接 {base}：{exc}") from exc

    if resp.status_code == 200:
        return f"连接成功：{base} / {model}"
    detail = resp.text[:300].replace("\n", " ")
    if resp.status_code in (401, 403):
        raise LlmUnavailable(f"认证失败({resp.status_code})：API Key 无效或无权限。{detail}")
    if resp.status_code == 404:
        raise LlmUnavailable(f"接口不存在(404)：请确认服务地址是 OpenAI 兼容根路径，"
                             f"当前为 {base}。{detail}")
    if resp.status_code == 429:
        raise LlmUnavailable(f"触发限流(429)：Key 可用但额度/频率受限。{detail}")
    raise LlmUnavailable(f"服务返回 {resp.status_code}：{detail}")
