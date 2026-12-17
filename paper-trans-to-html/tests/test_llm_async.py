"""异步 LLM 客户端（`agents/llm.py::AsyncLlmClient`）。

用 `httpx.MockTransport` 验证流式解析、工具调用片段拼接、429 重试与 usage；
不访问真实网络。
"""
import asyncio
import json
import os
import unittest
from unittest.mock import patch

import httpx

from backend.agents.llm import (DEFAULT_ASYNC_MAX_CONCURRENCY, AsyncLlmClient,
                                LlmUnavailable, async_llm_concurrency)

def _response(text, *, status="completed"):
    return {"object": "response", "status": status,
            "output": [{"type": "message", "role": "assistant",
                        "content": [{"type": "output_text", "text": text}]}]}


_DELTA = ('data: {"type":"response.output_text.delta","delta":"Saving "}\n'
          'data: {"type":"response.output_text.delta","delta":"note"}\n')
_TOOL = (
    'data: {"type":"response.output_item.added","item":{"type":"function_call","id":"fc-1","call_id":"call-1","name":"echo","arguments":""},"output_index":1}\n'
    'data: {"type":"response.function_call_arguments.delta","item_id":"fc-1","delta":"{\\"text\\":"}\n'
    'data: {"type":"response.function_call_arguments.delta","item_id":"fc-1","delta":"\\"hi\\"}"}\n'
    'data: {"type":"response.function_call_arguments.done","item_id":"fc-1","arguments":"{\\"text\\":\\"hi\\"}"}\n'
)
_COMPLETED = (
    'data: {"type":"response.completed","response":{"status":"completed",'
    '"output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"Saving note"}]},'
    '{"type":"function_call","call_id":"call-1","name":"echo","arguments":"{\\"text\\":\\"hi\\"}"}],'
    '"usage":{"input_tokens":5,"output_tokens":2}}}\n'
)
_SSE = (_DELTA + _TOOL + _COMPLETED).encode()


def _client(handler, **cfg):
    cfg.setdefault("backend", "openai")
    cfg.setdefault("api_key", "test-key")
    cfg.setdefault("retry_backoff", 0)
    return AsyncLlmClient(cfg, transport=httpx.MockTransport(handler))


class AsyncStreamTest(unittest.IsolatedAsyncioTestCase):
    async def test_stream_parses_deltas_tool_calls_and_usage(self):
        client = _client(lambda request: httpx.Response(200, content=_SSE))
        try:
            events = [event async for event in client.chat_completion_stream(
                "sys", [{"role": "user", "content": "hi"}],
                tools=[{"type": "function",
                        "function": {"name": "echo",
                                     "parameters": {"type": "object"}}}])]
        finally:
            await client.aclose()

        self.assertEqual("".join(e["text"] for e in events if e["type"] == "delta"),
                         "Saving note")
        completion = [e for e in events if e["type"] == "completion"][-1]
        self.assertEqual(completion["message"]["tool_calls"][0]["id"], "call-1")
        self.assertEqual(
            completion["message"]["tool_calls"][0]["function"]["arguments"],
            '{"text":"hi"}')
        self.assertEqual(completion["usage"]["input_tokens"], 5)
        self.assertEqual(client.last_usage["input_tokens"], 5)
        self.assertEqual(client.last_usage["prompt_tokens"], 5)

    async def test_stream_non_200_is_not_retried(self):
        calls = {"n": 0}

        def handler(request):
            calls["n"] += 1
            return httpx.Response(401, text="bad key")

        client = _client(handler)
        try:
            with self.assertRaises(LlmUnavailable):
                [e async for e in client.chat_completion_stream(
                    "sys", [{"role": "user", "content": "hi"}])]
        finally:
            await client.aclose()
        self.assertEqual(calls["n"], 1)


class AsyncCompletionRetryTest(unittest.IsolatedAsyncioTestCase):
    async def test_retries_429_then_succeeds(self):
        calls = {"n": 0}

        def handler(request):
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(429, headers={"Retry-After": "0"})
            return httpx.Response(200, json={
                **_response("ok"),
                "usage": {"input_tokens": 3, "output_tokens": 1}})

        client = _client(handler)
        try:
            message = await client.chat_completion(
                "sys", [{"role": "user", "content": "hi"}])
        finally:
            await client.aclose()

        self.assertEqual(calls["n"], 2)
        self.assertEqual(message["content"], "ok")
        self.assertEqual(client.last_usage["input_tokens"], 3)
        self.assertEqual(client.last_usage["output_tokens"], 1)

    async def test_gives_up_after_retries(self):
        calls = {"n": 0}

        def handler(request):
            calls["n"] += 1
            return httpx.Response(503, text="down")

        client = _client(handler, retries=2)
        try:
            with self.assertRaises(LlmUnavailable):
                await client.chat_completion(
                    "sys", [{"role": "user", "content": "hi"}])
        finally:
            await client.aclose()
        self.assertEqual(calls["n"], 3)

    async def test_bad_request_is_not_retried(self):
        calls = {"n": 0}

        def handler(request):
            calls["n"] += 1
            return httpx.Response(400, text="bad request")

        client = _client(handler)
        try:
            with self.assertRaises(LlmUnavailable) as ctx:
                await client.chat_completion(
                    "sys", [{"role": "user", "content": "hi"}])
        finally:
            await client.aclose()
        self.assertEqual(calls["n"], 1)
        self.assertIn("400", str(ctx.exception))


class AsyncChatMethodsTest(unittest.IsolatedAsyncioTestCase):
    async def test_chat_and_chat_json(self):
        seen = []

        def handler(request):
            body = json.loads(request.content.decode())
            seen.append(body)
            if "text" in body:
                return httpx.Response(200, json={
                    **_response('{"ok": true}'),
                    "usage": {"input_tokens": 2, "output_tokens": 1}})
            return httpx.Response(200, json=_response("  你好  "))

        client = _client(handler)
        try:
            reply = await client.chat("sys", [{"role": "user", "content": "hi"}])
            data = await client.chat_json("sys", "整理")
        finally:
            await client.aclose()

        self.assertEqual(reply, "你好")
        self.assertEqual(data, {"ok": True})
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[1]["text"], {"format": {"type": "json_object"}})
        self.assertEqual(client.last_usage["input_tokens"], 2)


class AsyncConcurrencyLimitTest(unittest.IsolatedAsyncioTestCase):
    def test_env_setting_is_read_and_clamped(self):
        with patch.dict(os.environ, {"LLM_ASYNC_MAX_CONCURRENCY": "3"}):
            self.assertEqual(async_llm_concurrency(), 3)
        with patch.dict(os.environ, {"LLM_ASYNC_MAX_CONCURRENCY": "0"}):
            self.assertEqual(async_llm_concurrency(), 1)
        with patch.dict(os.environ, {"LLM_ASYNC_MAX_CONCURRENCY": "bad"}):
            self.assertEqual(async_llm_concurrency(),
                             DEFAULT_ASYNC_MAX_CONCURRENCY)

    async def test_concurrent_requests_are_capped_by_env(self):
        active = 0
        peak = 0

        async def handler(request):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.05)
            active -= 1
            return httpx.Response(200, json=_response("ok"))

        with patch.dict(os.environ, {"LLM_ASYNC_MAX_CONCURRENCY": "2"}):
            client = _client(handler)
            try:
                results = await asyncio.gather(*[
                    client.chat("sys", [{"role": "user", "content": f"q{i}"}])
                    for i in range(5)])
            finally:
                await client.aclose()

        self.assertEqual(results, ["ok"] * 5)
        self.assertEqual(peak, 2)


if __name__ == "__main__":
    unittest.main()
