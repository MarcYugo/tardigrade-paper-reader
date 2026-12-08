"""异步 LLM 客户端（`agents/llm.py::AsyncLlmClient`）。

用 `httpx.MockTransport` 验证流式解析、工具调用片段拼接、429 重试与 usage；
不访问真实网络。
"""
import json
import unittest

import httpx

from backend.agents.llm import AsyncLlmClient, LlmUnavailable

_SSE = (
    'data: {"choices":[{"delta":{"content":"Saving ","tool_calls":[{"index":0,"id":"call-1","type":"function","function":{"name":"echo","arguments":"{\\"text\\":"}}]}}]}\n'
    'data: {"choices":[{"delta":{"content":"note","tool_calls":[{"index":0,"function":{"arguments":"\\"hi\\"}"}}]}}]}\n'
    'data: {"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":2}}\n'
    'data: [DONE]\n'
).encode()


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
                tools=[{"type": "function"}])]
        finally:
            await client.aclose()

        self.assertEqual("".join(e["text"] for e in events if e["type"] == "delta"),
                         "Saving note")
        completion = [e for e in events if e["type"] == "completion"][-1]
        self.assertEqual(completion["message"]["tool_calls"][0]["id"], "call-1")
        self.assertEqual(
            completion["message"]["tool_calls"][0]["function"]["arguments"],
            '{"text":"hi"}')
        self.assertEqual(completion["usage"]["prompt_tokens"], 5)
        self.assertEqual(client.last_usage,
                         {"prompt_tokens": 5, "completion_tokens": 2})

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
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 1}})

        client = _client(handler)
        try:
            message = await client.chat_completion(
                "sys", [{"role": "user", "content": "hi"}])
        finally:
            await client.aclose()

        self.assertEqual(calls["n"], 2)
        self.assertEqual(message["content"], "ok")
        self.assertEqual(client.last_usage,
                         {"prompt_tokens": 3, "completion_tokens": 1})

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


if __name__ == "__main__":
    unittest.main()
