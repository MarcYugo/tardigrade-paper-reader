"""异步 SSE（`server/ai_chat.py::sse_stream_async`）。

对话链路改成异步后，落库仍然是同步 Mongo 写，必须走线程。这里验证：
正常结束会落库并在 `done` 帧带上 usage；中途失败会把已产出的半句也存下来。
"""
import json
import unittest
from unittest import mock

from backend.agents.llm import LlmUnavailable
from backend.server import ai_chat


class _Store:
    def __init__(self):
        self.calls = []

    def update_record(self, doc_id, **fields):
        self.calls.append((doc_id, fields))


class _Tr:
    ready = True
    status_text = "TestLLM · m"


def _frames(raw_frames):
    return [json.loads(raw[len("data: "):].strip()) for raw in raw_frames]


async def _gen(events):
    for event in events:
        yield event


class AsyncSseTest(unittest.IsolatedAsyncioTestCase):
    async def test_done_frame_saves_reply_and_usage(self):
        store = _Store()
        with mock.patch.object(ai_chat.runtime, "store", store):
            frames = _frames([frame async for frame in ai_chat.sse_stream_async(
                _gen([{"type": "delta", "text": "你好"},
                      {"type": "usage", "total_usage": {"prompt_tokens": 3}}]),
                ai={}, history=[], message="hi", doc_id="d1", tr=_Tr())])

        self.assertEqual(frames[0]["type"], "delta")
        self.assertEqual(frames[-1]["type"], "done")
        self.assertEqual(frames[-1]["chat"][-1]["content"], "你好")
        self.assertEqual(frames[-1]["usage"], {"prompt_tokens": 3})
        self.assertEqual(len(store.calls), 1)
        self.assertEqual(store.calls[0][0], "d1")

    async def test_partial_reply_is_saved_when_upstream_fails(self):
        store = _Store()

        async def broken():
            yield {"type": "delta", "text": "半句"}
            raise LlmUnavailable("上游挂了")

        with mock.patch.object(ai_chat.runtime, "store", store):
            frames = _frames([frame async for frame
                              in ai_chat.sse_stream_async(
                                  broken(), ai={}, history=[], message="hi",
                                  doc_id="d2", tr=_Tr())])

        self.assertEqual(frames[-1]["type"], "error")
        self.assertIn("上游挂了", frames[-1]["message"])
        self.assertEqual(frames[-1]["chat"][-1]["content"], "半句")
        self.assertEqual(len(store.calls), 1)

    async def test_empty_reply_reports_error_without_writing(self):
        store = _Store()
        with mock.patch.object(ai_chat.runtime, "store", store):
            frames = _frames([frame async for frame in ai_chat.sse_stream_async(
                _gen([]), ai={}, history=[], message="hi",
                doc_id="d3", tr=_Tr())])

        self.assertEqual(frames[-1]["type"], "error")
        self.assertEqual(store.calls, [])


if __name__ == "__main__":
    unittest.main()
