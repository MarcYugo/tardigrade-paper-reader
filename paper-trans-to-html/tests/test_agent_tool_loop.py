"""统一 Agent 运行时（`backend/agents/agent.py`）的行为契约。

这是四个技能共享的唯一循环：轮数 / 调用次数上限、`tool_calls` 与 `tool` 消息
必须成对、参数校验、结果截断、事件字段、确认动作的发送时机 —— 任何一处坏了
都会同时影响「辅助阅读 / 笔记导出 / 笔记图片 / 通信桥」。这里用假的
`Completion` 把每条契约钉死，不需要真实的 LLM。

跑法：`python -m pytest -q tests/test_agent_tool_loop.py`
"""
import json
import unittest

from backend.agents.agent import (Skill, balanced_history, run_tool_loop,
                                  sanitize_tool_calls, stream_completion,
                                  tool_content, validate_tool_args)
from backend.agents.llm import LlmUnavailable


# --------------------------------------------------------------------- #
#  假的模型 / 工具
# --------------------------------------------------------------------- #
def _tool(name: str, parameters: dict | None = None) -> dict:
    return {"type": "function",
            "function": {"name": name, "description": "",
                         "parameters": parameters or {"type": "object",
                                                      "properties": {}}}}


def _call(name: str, args: dict | None = None, cid: str = "call-1") -> dict:
    return {"id": cid, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args or {})}}


def _text(value: str = "好的") -> list[dict]:
    return [{"type": "delta", "text": value},
            {"type": "completion", "message": {"content": value}}]


def _calls(*calls: dict, content: str | None = None) -> list[dict]:
    return [{"type": "completion",
             "message": {"content": content, "tool_calls": list(calls)}}]


class FakeCompletion:
    """按脚本依次返回每一轮的事件；同时记下每次请求的入参。"""

    def __init__(self, rounds: list[list[dict]]):
        self.rounds = list(rounds)
        self.requests: list[dict] = []

    def __call__(self, system, messages, tools, temperature):
        self.requests.append({
            "system": system,
            "messages": [dict(m) for m in messages],
            "tools": tools,
            "temperature": temperature,
        })
        events = (self.rounds.pop(0) if self.rounds
                  else _text("done"))
        yield from events


SKILL = Skill(name="test", title="测试", description="",
              tools=(_tool("echo"), _tool("fail"), _tool("confirm")))


def _skill(**kwargs) -> Skill:
    return Skill(name="test", title="测试", description="",
                 tools=(_tool("echo"), _tool("fail"), _tool("confirm")),
                 **kwargs)


def _run(rounds, *, skill=SKILL, execute=None, **kwargs):
    fake = FakeCompletion(rounds)
    events = list(run_tool_loop(
        complete=fake, system="sys", messages=[{"role": "user", "content": "hi"}],
        skill=skill, execute_tool=execute, **kwargs))
    return events, fake


def _tool_messages(fake, index: int = -1) -> list[dict]:
    return [m for m in fake.requests[index]["messages"] if m.get("role") == "tool"]


# --------------------------------------------------------------------- #
#  循环基本行为
# --------------------------------------------------------------------- #
class LoopBasicsTest(unittest.TestCase):
    def test_plain_reply_has_no_tool_events(self):
        events, fake = _run([_text("你好")])
        self.assertEqual([e["type"] for e in events], ["delta"])
        self.assertEqual(len(fake.requests), 1)

    def test_tool_events_carry_call_id_and_duration(self):
        seen = []

        def execute(name, args):
            seen.append((name, args))
            return {"ok": True, "message": "已执行"}

        events, fake = _run(
            [_calls(_call("echo", {"text": "x"}, cid="call-9")), _text("完成")],
            execute=execute)

        tool_events = [e for e in events if e["type"] == "tool"]
        self.assertEqual([e["status"] for e in tool_events], ["running", "done"])
        self.assertEqual({e["call_id"] for e in tool_events}, {"call-9"})
        self.assertIsInstance(tool_events[1]["duration_ms"], int)
        self.assertEqual(seen, [("echo", {"text": "x"})])

        # 历史里必须是一条 assistant(tool_calls) + 一条对应的 tool 消息
        messages = fake.requests[1]["messages"]
        assistant = [m for m in messages if m.get("role") == "assistant"][-1]
        self.assertEqual(assistant["tool_calls"][0]["id"], "call-9")
        self.assertEqual(_tool_messages(fake)[-1]["tool_call_id"], "call-9")

    def test_unknown_tool_is_rejected_without_executing(self):
        seen = []
        events, fake = _run(
            [_calls(_call("rm_rf")), _text("结束")],
            execute=lambda name, args: seen.append(name) or {"ok": True})
        self.assertEqual(seen, [])
        content = json.loads(_tool_messages(fake)[0]["content"])
        self.assertFalse(content["ok"])
        self.assertIn("不支持的工具", content["message"])

    def test_tool_exception_becomes_error_result(self):
        def boom(name, args):
            raise RuntimeError("存储挂了")

        events, fake = _run([_calls(_call("echo")), _text("继续")], execute=boom)
        content = json.loads(_tool_messages(fake)[0]["content"])
        self.assertFalse(content["ok"])
        self.assertIn("工具执行失败", content["message"])
        # 一轮工具失败不能让整轮对话抛异常
        self.assertEqual(events[-1]["type"], "delta")

    def test_skill_defaults_drive_the_loop(self):
        skill = _skill(max_rounds=1, temperature=0.9, max_calls=3)
        _, fake = _run([_text("ok")], skill=skill)
        self.assertEqual(fake.requests[0]["temperature"], 0.9)
        self.assertEqual(len(fake.requests), 1)

    def test_explicit_args_override_skill_defaults(self):
        skill = _skill(temperature=0.9)
        _, fake = _run([_text("ok")], skill=skill, temperature=0.1)
        self.assertEqual(fake.requests[0]["temperature"], 0.1)

    def test_per_round_limit_is_enforced(self):
        with self.assertRaises(LlmUnavailable):
            _run([_calls(_call("echo", cid="a"), _call("echo", cid="b"))],
                 skill=_skill(max_per_round=1),
                 execute=lambda *_a: {"ok": True})

    def test_max_calls_refuses_extra_calls(self):
        seen = []

        def execute(name, args):
            seen.append(name)
            return {"ok": True}

        events, fake = _run(
            [_calls(_call("echo", cid="a"), _call("echo", cid="b")), _text("结束")],
            skill=_skill(max_calls=1), execute=execute)
        self.assertEqual(seen, ["echo"])           # 第二次没执行
        statuses = [(e["call_id"], e["status"]) for e in events
                    if e["type"] == "tool"]
        self.assertEqual(statuses, [("a", "running"), ("a", "done")])
        self.assertEqual(len(fake.requests), 1)     # 达到上限后不再请求模型


# --------------------------------------------------------------------- #
#  参数校验 / 结果截断 / 用量
# --------------------------------------------------------------------- #
class ArgsAndResultTest(unittest.TestCase):
    def test_schema_violation_blocks_execution(self):
        seen = []
        tool = _tool("echo", {"type": "object",
                              "properties": {"n": {"type": "integer"},
                                             "mode": {"type": "string",
                                                      "enum": ["a", "b"]}},
                              "required": ["n"],
                              "additionalProperties": False})
        skill = Skill(name="s", title="t", description="", tools=(tool,))
        _, fake = _run([_calls(_call("echo", {"n": "not-int"})), _text("x")],
                       skill=skill,
                       execute=lambda n, a: seen.append(a) or {"ok": True})
        self.assertEqual(seen, [])
        content = json.loads(_tool_messages(fake)[0]["content"])
        self.assertIn("类型应为 integer", content["message"])

    def test_missing_required_and_extra_key(self):
        params = {"type": "object", "properties": {"a": {"type": "string"}},
                  "required": ["a"], "additionalProperties": False}
        spec = _tool("t", params)
        self.assertIn("缺少必填参数", validate_tool_args(spec, {}))
        self.assertIn("不支持的参数", validate_tool_args(spec, {"a": "x", "b": 1}))
        self.assertEqual(validate_tool_args(spec, {"a": "x"}), "")

    def test_enum_and_length_limits(self):
        params = {"type": "object",
                  "properties": {"mode": {"type": "string", "enum": ["a", "b"]},
                                 "text": {"type": "string", "maxLength": 3},
                                 "n": {"type": "integer", "minimum": 1,
                                       "maximum": 9}}}
        spec = _tool("t", params)
        self.assertIn("只能是", validate_tool_args(spec, {"mode": "c"}))
        self.assertIn("长度上限", validate_tool_args(spec, {"text": "abcd"}))
        self.assertIn("不能小于", validate_tool_args(spec, {"n": 0}))
        self.assertIn("不能大于", validate_tool_args(spec, {"n": 10}))
        self.assertEqual(validate_tool_args(spec, {"mode": "a", "text": "abc", "n": 5}), "")

    def test_invalid_json_arguments_do_not_crash(self):
        bad = {"id": "call-1", "type": "function",
               "function": {"name": "echo", "arguments": "{not json"}}
        _, fake = _run([_calls(bad), _text("x")],
                       execute=lambda *_a: {"ok": True})
        content = json.loads(_tool_messages(fake)[0]["content"])
        self.assertIn("工具参数无效", content["message"])

    def test_tool_result_is_truncated(self):
        big = {"ok": True, "message": "ok",
               "rows": [{"text": "很长的内容" * 200} for _ in range(50)]}
        _, fake = _run([_calls(_call("echo")), _text("x")],
                       skill=_skill(max_tool_result_chars=600),
                       execute=lambda *_a: big)
        content = _tool_messages(fake)[0]["content"]
        self.assertLessEqual(len(content), 600 + 200)   # 允许摘要稍微超过一点
        self.assertIn("truncated", content)

    def test_tool_content_without_limit_keeps_everything(self):
        payload = {"ok": True, "text": "x" * 10000}
        self.assertGreater(len(tool_content(payload, 0)), 9000)

    def test_usage_events_are_accumulated(self):
        rounds = [[{"type": "completion",
                   "message": {"content": None, "tool_calls": [_call("echo")]},
                   "usage": {"prompt_tokens": 10, "completion_tokens": 5}}],
                  [{"type": "completion", "message": {"content": "b"},
                    "usage": {"prompt_tokens": 7, "completion_tokens": 3}}]]
        events, _ = _run(rounds, execute=lambda *_a: {"ok": True})
        usages = [e for e in events if e["type"] == "usage"]
        self.assertEqual(len(usages), 2)
        self.assertEqual(usages[-1]["total_usage"],
                         {"prompt_tokens": 17, "completion_tokens": 8})


# --------------------------------------------------------------------- #
#  确认动作 / 历史卫生
# --------------------------------------------------------------------- #
class ConfirmationAndHistoryTest(unittest.TestCase):
    def test_confirmation_is_sent_after_the_final_text(self):
        events, _ = _run(
            [_calls(_call("confirm")), _text("需要跳到第 2 页，是否继续？")],
            execute=lambda *_a: {"ok": True, "message": "待确认",
                                 "confirmation": {"target": "paper", "page": 2}})
        self.assertEqual(events[-1]["type"], "confirmation")
        self.assertEqual(events[-1]["confirmation"]["page"], 2)
        self.assertEqual(events[-2]["type"], "delta")

    def test_confirmation_is_not_sent_mid_conversation(self):
        events, _ = _run(
            [_calls(_call("confirm")), _calls(_call("echo", cid="call-2")),
             _text("结束")],
            execute=lambda name, args: ({"ok": True, "confirmation": {"page": 1}}
                                        if name == "confirm" else {"ok": True}))
        self.assertEqual([e["type"] for e in events].count("confirmation"), 1)
        self.assertEqual(events[-1]["type"], "confirmation")

    def test_balanced_history_drops_dangling_calls_and_orphans(self):
        call = {"id": "a", "type": "function",
                "function": {"name": "echo", "arguments": "{}"}}
        other = {"id": "b", "type": "function",
                 "function": {"name": "echo", "arguments": "{}"}}
        msgs = [
            {"role": "tool", "tool_call_id": "ghost", "content": "{}"},   # 孤儿
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": None, "tool_calls": [call, other]},
            {"role": "tool", "tool_call_id": "a", "content": "{}"},       # b 没回应
        ]
        fixed = balanced_history(msgs)
        self.assertEqual([m["role"] for m in fixed], ["user", "assistant", "tool"])
        self.assertEqual([c["id"] for c in fixed[1]["tool_calls"]], ["a"])
        self.assertEqual(fixed[2]["tool_call_id"], "a")

    def test_balanced_history_keeps_text_when_all_calls_dropped(self):
        msgs = [{"role": "assistant", "content": "只有正文",
                 "tool_calls": [{"id": "x", "type": "function",
                                 "function": {"name": "echo", "arguments": "{}"}}]}]
        fixed = balanced_history(msgs)
        self.assertEqual(fixed, [{"role": "assistant", "content": "只有正文"}])

    def test_sanitize_tool_calls_filters_broken_calls(self):
        calls = [{"id": "", "function": {"name": "a"}},
                 {"id": "1"},                              # 没有 function
                 "not-a-dict",
                 {"id": "2", "function": {"name": "b"}},
                 {"id": "2", "function": {"name": "copy"}}]  # 重号
        clean = sanitize_tool_calls(calls)
        self.assertEqual([c["id"] for c in clean], ["2"])

    def test_streaming_adapter_also_repairs_history(self):
        class FakeTranslator:
            def __init__(self):
                self.seen = None

            def chat_completion_stream(self, system, messages, **kwargs):
                self.seen = messages
                yield {"type": "completion", "message": {"content": "ok"}}

        tr = FakeTranslator()
        list(run_tool_loop(
            complete=stream_completion(tr), system="s",
            messages=[{"role": "tool", "tool_call_id": "ghost", "content": "{}"},
                      {"role": "user", "content": "hi"}],
            skill=SKILL))
        self.assertEqual([m["role"] for m in tr.seen], ["user"])


class ResponsesReasoningTest(unittest.TestCase):
    def test_tool_loop_keeps_reasoning_items_for_next_round(self):
        reasoning = {"type": "reasoning", "id": "rs-1",
                     "content": [{"type": "reasoning_text", "text": "想"}],
                     "encrypted_content": "enc"}
        rounds = [[{"type": "completion",
                    "message": {"content": None,
                                "tool_calls": [_call("echo", {"text": "x"})],
                                "_responses_items": [reasoning]}}],
                  _text("完成")]
        _events, fake = _run(rounds, execute=lambda n, a: {"ok": True})
        assistant = [m for m in fake.requests[1]["messages"]
                     if m.get("role") == "assistant"][-1]
        self.assertEqual(assistant["_responses_items"], [reasoning])

    def test_balanced_history_keeps_responses_items(self):
        reasoning = {"type": "reasoning", "id": "rs-1", "encrypted_content": "enc"}
        msgs = [
            {"role": "assistant", "content": None,
             "tool_calls": [_call("echo", {}, cid="call-1")],
             "_responses_items": [reasoning]},
            {"role": "tool", "tool_call_id": "call-1", "content": "{}"},
        ]
        out = balanced_history(msgs)
        self.assertEqual(out[0]["_responses_items"], [reasoning])


if __name__ == "__main__":
    unittest.main()
