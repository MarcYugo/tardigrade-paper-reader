"""异步工具循环（`agents/agent.py::run_tool_loop_async`）。

与同步版共享同一套契约：轮数/次数上限、参数校验、结果截断、事件字段
（`call_id` / `duration_ms`）、`confirmation` 的发送时机、usage 累计。
另外验证两点异步特有行为：

* `async def` 执行器直接 await；
* 同步执行器被放进线程池（不阻塞事件循环）。
"""
import asyncio
import json
import threading
import unittest

from backend.agents.agent import (Skill, run_tool_loop_async, stream_completion_async)
from backend.agents.llm import LlmUnavailable


def _tool(name, parameters=None):
    return {"type": "function",
            "function": {"name": name, "description": "",
                         "parameters": parameters or {"type": "object",
                                                      "properties": {}}}}


def _call(name, args=None, cid="call-1"):
    return {"id": cid, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args or {})}}


def _text(value="好的"):
    return [{"type": "delta", "text": value},
            {"type": "completion", "message": {"content": value}}]


def _calls(*calls, content=None):
    return [{"type": "completion",
             "message": {"content": content, "tool_calls": list(calls)}}]


class AsyncFakeCompletion:
    def __init__(self, rounds):
        self.rounds = list(rounds)
        self.requests = []

    def __call__(self, system, messages, tools, temperature):
        self.requests.append({
            "system": system,
            "messages": [dict(m) for m in messages],
            "tools": tools,
            "temperature": temperature,
        })
        events = self.rounds.pop(0) if self.rounds else _text("done")

        async def gen():
            for event in events:
                yield event
        return gen()


SKILL = Skill(name="test", title="测试", description="",
              tools=(_tool("echo"), _tool("confirm")),
              max_calls=8, max_rounds=3)


def _skill(**kwargs):
    return Skill(name="test", title="测试", description="",
                 tools=(_tool("echo"), _tool("confirm")), **kwargs)


async def _collect(rounds, *, skill=SKILL, execute=None, **kwargs):
    fake = AsyncFakeCompletion(rounds)
    events = [event async for event in run_tool_loop_async(
        complete=fake, system="sys",
        messages=[{"role": "user", "content": "hi"}],
        skill=skill, execute_tool=execute, **kwargs)]
    return events, fake


def _tool_messages(fake, index=-1):
    return [m for m in fake.requests[index]["messages"] if m.get("role") == "tool"]


class AsyncLoopTest(unittest.IsolatedAsyncioTestCase):
    async def test_plain_reply(self):
        events, fake = await _collect([_text("你好")])
        self.assertEqual([e["type"] for e in events], ["delta"])
        self.assertEqual(len(fake.requests), 1)

    async def test_async_tool_executor(self):
        async def execute(name, args):
            return {"ok": True, "message": "已执行"}

        events, fake = await _collect(
            [_calls(_call("echo", {"text": "x"}, cid="call-9")), _text("完成")],
            execute=execute)
        tool_events = [e for e in events if e["type"] == "tool"]
        self.assertEqual([e["status"] for e in tool_events], ["running", "done"])
        self.assertEqual({e["call_id"] for e in tool_events}, {"call-9"})
        self.assertIsInstance(tool_events[1]["duration_ms"], int)
        assistant = [m for m in fake.requests[1]["messages"]
                     if m.get("role") == "assistant"][-1]
        self.assertEqual(assistant["tool_calls"][0]["id"], "call-9")
        self.assertEqual(_tool_messages(fake)[-1]["tool_call_id"], "call-9")

    async def test_sync_tool_executor_runs_off_the_loop(self):
        seen = {}

        def execute(name, args):
            seen["name"] = name
            seen["thread"] = threading.current_thread().name
            return {"ok": True}

        await _collect([_calls(_call("echo")), _text("x")], execute=execute)
        self.assertEqual(seen["name"], "echo")
        self.assertNotEqual(seen["thread"], threading.current_thread().name)

    async def test_unknown_tool_and_schema_violation(self):
        def execute(name, args):
            return {"ok": True}

        tool = _tool("echo", {"type": "object",
                              "properties": {"n": {"type": "integer"}},
                              "required": ["n"]})
        skill = Skill(name="s", title="t", description="", tools=(tool,))
        events, fake = await _collect(
            [_calls(_call("rm_rf"), _call("echo", {"n": "x"}, cid="c2")),
             _text("x")],
            skill=skill, execute=execute)
        contents = [json.loads(m["content"]) for m in _tool_messages(fake)]
        self.assertIn("不支持的工具", contents[0]["message"])
        self.assertIn("类型应为 integer", contents[1]["message"])

    async def test_tool_exception_becomes_error_result(self):
        async def boom(name, args):
            raise RuntimeError("存储挂了")

        events, fake = await _collect([_calls(_call("echo")), _text("继续")],
                                      execute=boom)
        content = json.loads(_tool_messages(fake)[0]["content"])
        self.assertFalse(content["ok"])
        self.assertIn("工具执行失败", content["message"])
        self.assertEqual(events[-1]["type"], "delta")

    async def test_max_calls_and_confirmation(self):
        async def execute(name, args):
            if name == "confirm":
                return {"ok": True, "confirmation": {"target": "paper", "page": 2}}
            return {"ok": True}

        events, _ = await _collect(
            [_calls(_call("confirm")), _text("需要跳到第 2 页，是否继续？")],
            execute=execute)
        self.assertEqual(events[-1]["type"], "confirmation")
        self.assertEqual(events[-1]["confirmation"]["page"], 2)

        seen = []

        async def counting(name, args):
            seen.append(name)
            return {"ok": True}

        _, fake = await _collect(
            [_calls(_call("echo", cid="a"), _call("echo", cid="b")), _text("x")],
            skill=_skill(max_calls=1), execute=counting)
        self.assertEqual(seen, ["echo"])
        self.assertEqual(len(fake.requests), 1)

    async def test_usage_is_accumulated(self):
        rounds = [[{"type": "completion",
                    "message": {"content": None, "tool_calls": [_call("echo")]},
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5}}],
                  [{"type": "completion", "message": {"content": "b"},
                    "usage": {"prompt_tokens": 7, "completion_tokens": 3}}]]
        events, _ = await _collect(rounds, execute=lambda *_a: {"ok": True})
        usages = [e for e in events if e["type"] == "usage"]
        self.assertEqual(len(usages), 2)
        self.assertEqual(usages[-1]["total_usage"],
                         {"prompt_tokens": 17, "completion_tokens": 8})

    async def test_per_round_limit(self):
        with self.assertRaises(LlmUnavailable):
            await _collect([_calls(_call("echo", cid="a"), _call("echo", cid="b"))],
                           skill=_skill(max_per_round=1),
                           execute=lambda *_a: {"ok": True})

    async def test_stream_adapter_repairs_history(self):
        class FakeTranslator:
            def __init__(self):
                self.seen = None

            def chat_completion_stream_async(self, system, messages, **kwargs):
                self.seen = messages

                async def gen():
                    yield {"type": "completion", "message": {"content": "ok"}}
                return gen()

        tr = FakeTranslator()
        [event async for event in run_tool_loop_async(
            complete=stream_completion_async(tr), system="s",
            messages=[{"role": "tool", "tool_call_id": "ghost", "content": "{}"},
                      {"role": "user", "content": "hi"}],
            skill=SKILL)]
        self.assertEqual([m["role"] for m in tr.seen], ["user"])


if __name__ == "__main__":
    unittest.main()
