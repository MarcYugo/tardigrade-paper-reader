"""LLM 客户端的上游重试与用量采集（`backend/agents/llm.py`）。

工具循环一轮会发好几次请求：429 / 5xx / 连接抖动必须退避重试，401/400 不该重试；
流式请求一旦已经吐出正文就不能重试（否则前端会看到重复内容）。`usage` 则要
被记下来，供工具循环统计 token。
"""
import json
import unittest
from unittest import mock

from backend.agents.llm import LlmClient, LlmUnavailable


class _Resp:
    def __init__(self, status: int, payload: dict | None = None,
                 headers: dict | None = None):
        self.status_code = status
        self._payload = payload or {}
        self.text = json.dumps(self._payload)[:200]
        self.headers = headers or {}

    def json(self):
        return self._payload


class _Stream:
    def __init__(self, lines, *, status: int = 200, boom_after: int | None = None):
        self.status_code = status
        self._lines = lines
        self._boom_after = boom_after

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return b'{"error": "boom"}'

    def iter_lines(self):
        for i, line in enumerate(self._lines):
            if self._boom_after is not None and i >= self._boom_after:
                raise RuntimeError("connection reset")
            yield line


def _client(**cfg) -> LlmClient:
    return LlmClient({"backend": "openai", "api_key": "test-key",
                      "retry_backoff": 0, **cfg})


_OK = {"object": "response", "status": "completed",
       "output": [{"type": "message", "role": "assistant",
                   "content": [{"type": "output_text", "text": "ok"}]}],
       "usage": {"input_tokens": 3, "output_tokens": 1}}
_DELTA = 'data: {"type":"response.output_text.delta","delta":"hi"}'
_USAGE = ('data: {"type":"response.completed","response":{"status":"completed",'
          '"output":[],"usage":{"input_tokens":5,"output_tokens":2}}}')


class RetryTest(unittest.TestCase):
    def test_retries_429_then_succeeds(self):
        client = _client()
        with mock.patch("backend.agents.llm.httpx.post",
                        side_effect=[_Resp(429), _Resp(200, _OK)]) as post:
            data = client.post_responses({"model": "m"})
        self.assertEqual(post.call_count, 2)
        self.assertEqual(data["output"][0]["content"][0]["text"], "ok")
        self.assertEqual(client.last_usage["input_tokens"], 3)
        self.assertEqual(client.last_usage["output_tokens"], 1)
        self.assertEqual(client.last_usage["prompt_tokens"], 3)   # chat 口径兼容
        self.assertTrue(post.call_args.args[0].endswith("/responses"))

    def test_does_not_retry_bad_request(self):
        client = _client()
        with mock.patch("backend.agents.llm.httpx.post",
                        side_effect=[_Resp(400)]) as post:
            with self.assertRaises(LlmUnavailable) as ctx:
                client.post_responses({"model": "m"})
        self.assertEqual(post.call_count, 1)
        self.assertIn("400", str(ctx.exception))

    def test_gives_up_after_configured_retries(self):
        client = _client(retries=2)
        with mock.patch("backend.agents.llm.httpx.post",
                        side_effect=[_Resp(503), _Resp(503), _Resp(503)]) as post:
            with self.assertRaises(LlmUnavailable):
                client.post_responses({"model": "m"})
        self.assertEqual(post.call_count, 3)          # 1 次 + 2 次重试

    def test_retries_connection_errors(self):
        client = _client()
        with mock.patch("backend.agents.llm.httpx.post",
                        side_effect=[RuntimeError("dns"), _Resp(200, _OK)]) as post:
            client.post_responses({"model": "m"})
        self.assertEqual(post.call_count, 2)

    def test_no_retry_when_disabled(self):
        client = _client(retries=0)
        with mock.patch("backend.agents.llm.httpx.post",
                        side_effect=[_Resp(429)]) as post:
            with self.assertRaises(LlmUnavailable):
                client.post_responses({"model": "m"})
        self.assertEqual(post.call_count, 1)


class StreamUsageTest(unittest.TestCase):
    def test_stream_records_usage_and_emits_it(self):
        client = _client()
        stream = _Stream([_DELTA, _USAGE, "data: [DONE]"])
        with mock.patch("backend.agents.llm.httpx.stream", return_value=stream):
            events = list(client.chat_completion_stream(
                "sys", [{"role": "user", "content": "hi"}]))
        self.assertEqual(client.last_usage["input_tokens"], 5)
        self.assertEqual(client.last_usage["output_tokens"], 2)
        completion = [e for e in events if e["type"] == "completion"][-1]
        self.assertEqual(completion["usage"]["input_tokens"], 5)
        self.assertEqual(completion["message"]["content"], "hi")

    def test_stream_retries_before_any_delta(self):
        client = _client()
        broken = _Stream(["data: x"], boom_after=0)  # 第一次取行就断
        good = _Stream([_DELTA, "data: [DONE]"])
        with mock.patch("backend.agents.llm.httpx.stream",
                        side_effect=[broken, good]) as stream:
            events = list(client.chat_completion_stream(
                "sys", [{"role": "user", "content": "hi"}]))
        self.assertEqual(stream.call_count, 2)
        self.assertEqual("".join(e["text"] for e in events
                                 if e["type"] == "delta"), "hi")

    def test_stream_does_not_retry_after_delta(self):
        client = _client()
        broken = _Stream([_DELTA, "data: x"], boom_after=1)  # 吐过正文才断
        with mock.patch("backend.agents.llm.httpx.stream",
                        side_effect=[broken]) as stream:
            with self.assertRaises(LlmUnavailable):
                list(client.chat_completion_stream(
                    "sys", [{"role": "user", "content": "hi"}]))
        self.assertEqual(stream.call_count, 1)


if __name__ == "__main__":
    unittest.main()
