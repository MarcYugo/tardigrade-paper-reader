import unittest
from unittest import mock

from backend.agents.llm import (DEFAULT_JSON_MAX_TOKENS, LlmClient, LlmUnavailable,
                               build_responses_input, build_responses_tools,
                               extract_json)


def _client(handler):
    """一个不发 HTTP 的 `LlmClient`：用 `handler(body)` 造 Responses 响应。"""
    client = LlmClient({"api_key": "k", "model": "m"})
    client.post_responses = handler
    return client


def _payload(content, finish="stop"):
    if finish == "length":
        return {"object": "response", "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "output": [{"type": "message", "role": "assistant",
                            "content": [{"type": "output_text", "text": content}]}]}
    return {"object": "response", "status": "completed",
            "output": [{"type": "message", "role": "assistant",
                        "content": [{"type": "output_text", "text": content}]}]}


class ExtractJsonTest(unittest.TestCase):
    def test_plain_object(self):
        self.assertEqual(extract_json('{"a": 1}'), {"a": 1})

    def test_fenced_object(self):
        self.assertEqual(extract_json('```json\n{"a": 1}\n```'), {"a": 1})

    def test_prose_around_object(self):
        self.assertEqual(extract_json('好的，报告如下：\n{"a": {"b": 2}}\n以上。'),
                         {"a": {"b": 2}})

    def test_trailing_comma_and_raw_newline(self):
        self.assertEqual(extract_json('{"a": "line1\nline2", "b": [1, 2,],}'),
                         {"a": "line1\nline2", "b": [1, 2]})

    def test_array_still_supported(self):
        self.assertEqual(extract_json('说明：\n[{"id": 1}]'), [{"id": 1}])

    def test_truncated_json_is_none(self):
        self.assertIsNone(extract_json('{"summary": "被截断的报告'))
        self.assertIsNone(extract_json(""))


class ChatJsonTest(unittest.TestCase):
    def test_uses_explicit_max_tokens(self):
        seen = {}

        def handler(body):
            seen.update(body)
            return _payload('{"ok": true}')

        self.assertEqual(_client(handler).chat_json("sys", "user"), {"ok": True})
        self.assertEqual(seen["max_output_tokens"], DEFAULT_JSON_MAX_TOKENS)
        self.assertEqual(seen["text"], {"format": {"type": "json_object"}})
        self.assertEqual(seen["instructions"], "sys")
        self.assertEqual(seen["input"][-1], {"role": "user", "content": "user"})

    def test_retries_after_truncation(self):
        calls = []

        def handler(body):
            calls.append(body)
            if len(calls) == 1:
                return _payload('{"summary": "被截断', finish="length")
            return _payload('{"summary": "ok"}')

        self.assertEqual(_client(handler).chat_json("sys", "user"),
                         {"summary": "ok"})
        self.assertEqual(len(calls), 2)
        # 第二次把「输出被截断」的提示补进对话，且 JSON 模式仍在
        self.assertEqual(calls[1]["input"][-1]["role"], "user")
        self.assertIn("截断", calls[1]["input"][-1]["content"])

    def test_raises_after_two_bad_attempts(self):
        calls = []

        def handler(body):
            calls.append(body)
            return _payload("这不是 JSON")

        with self.assertRaises(LlmUnavailable) as ctx:
            _client(handler).chat_json("sys", "user")
        self.assertIn("不是合法 JSON", str(ctx.exception))
        self.assertEqual(len(calls), 2)

    def test_drops_json_format_when_server_rejects(self):
        calls = []

        def handler(body):
            calls.append(dict(body))
            if "text" in body:
                raise LlmUnavailable("模型服务返回 400：text.format unsupported")
            return _payload('{"ok": 1}')

        self.assertEqual(_client(handler).chat_json("sys", "user"), {"ok": 1})
        self.assertIn("text", calls[0])
        self.assertNotIn("text", calls[1])


PNG = "data:image/png;base64,AAAA"


class MultimodalInputTest(unittest.TestCase):
    def test_user_message_with_image_parts_becomes_input_image(self):
        _, items = build_responses_input("sys", [
            {"role": "user", "content": [
                {"type": "text", "text": "这是什么图？"},
                {"type": "image_url", "image_url": {"url": PNG}},
            ]},
        ])
        self.assertEqual(items, [{"role": "user", "content": [
            {"type": "input_text", "text": "这是什么图？"},
            {"type": "input_image", "image_url": PNG},
        ]}])

    def test_images_shorthand_and_responses_native_parts(self):
        _, items = build_responses_input("", [
            {"role": "user", "content": "看图", "images": [PNG]},
            {"role": "user", "content": [
                {"type": "input_text", "text": "再问一次"},
                {"type": "input_image", "image_url": PNG},
            ]},
        ])
        self.assertEqual(items[0]["content"], [
            {"type": "input_text", "text": "看图"},
            {"type": "input_image", "image_url": PNG},
        ])
        self.assertEqual(items[1]["content"][1],
                         {"type": "input_image", "image_url": PNG})

    def test_text_only_message_stays_plain_string(self):
        _, items = build_responses_input("sys", [{"role": "user", "content": "你好"}])
        self.assertEqual(items, [{"role": "user", "content": "你好"}])

    def test_tool_protocol_and_reasoning_round_trip(self):
        reasoning = {"type": "reasoning", "id": "rs-1",
                     "content": [{"type": "reasoning_text", "text": "想一下"}],
                     "encrypted_content": "enc"}
        _, items = build_responses_input("sys", [
            {"role": "user", "content": "查天气"},
            {"role": "assistant", "content": None,
             "tool_calls": [{"id": "call-1", "type": "function",
                             "function": {"name": "get_weather",
                                          "arguments": '{"city":"Paris"}'}}],
             "_responses_items": [reasoning]},
            {"role": "tool", "tool_call_id": "call-1", "content": '{"temp":20}'},
        ])
        self.assertEqual(items[0], {"role": "user", "content": "查天气"})
        self.assertEqual(items[1], reasoning)
        self.assertEqual(items[2], {"type": "function_call", "call_id": "call-1",
                                    "name": "get_weather",
                                    "arguments": '{"city":"Paris"}'})
        self.assertEqual(items[3], {"type": "function_call_output",
                                    "call_id": "call-1", "output": '{"temp":20}'})

    def test_tools_are_flattened_for_responses(self):
        specs = build_responses_tools([{
            "type": "function",
            "function": {"name": "echo", "description": "回显",
                         "parameters": {"type": "object"}},
        }])
        self.assertEqual(specs, [{"type": "function", "name": "echo",
                                  "description": "回显",
                                  "parameters": {"type": "object"}}])


class StreamReasoningTest(unittest.TestCase):
    def test_reasoning_items_are_kept_for_next_round(self):
        sse = ('data: {"type":"response.completed","response":{"status":"completed",'
               '"output":[{"type":"reasoning","id":"rs-1",'
               '"content":[{"type":"reasoning_text","text":"想"}],'
               '"encrypted_content":"enc"},'
               '{"type":"function_call","call_id":"call-1","name":"echo","arguments":"{}"}],'
               '"usage":{"input_tokens":1,"output_tokens":1}}}\n')

        class _Stream:
            status_code = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def iter_lines(self):
                return iter(sse.splitlines())

        client = LlmClient({"api_key": "k", "model": "m"})
        with mock.patch("backend.agents.llm.httpx.stream", return_value=_Stream()):
            events = list(client.chat_completion_stream(
                "sys", [{"role": "user", "content": "hi"}]))
        message = [e for e in events if e["type"] == "completion"][-1]["message"]
        self.assertEqual(message["_responses_items"][0]["type"], "reasoning")
        self.assertEqual(message["_responses_items"][0]["encrypted_content"], "enc")
        self.assertEqual(message["tool_calls"][0]["id"], "call-1")


if __name__ == "__main__":
    unittest.main()
