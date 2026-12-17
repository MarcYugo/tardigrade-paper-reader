"""工具声明 · 通信桥（`agent_comm` 技能）：体检 / 取消息 / 回包。"""
from __future__ import annotations

# 回包类型与协议层保持单一来源（`agent_comm_protocol.REPLY_KINDS`）。
# 协议层只依赖 envfile / httpx，不拉 Redis 与技能模块，不破坏懒加载。
from ..skills.agent_comm_protocol import REPLY_KINDS


def _tool(name: str, description: str, parameters: dict | None = None) -> dict:
    """一条 OpenAI 风格的 function 声明。"""
    return {"type": "function",
            "function": {"name": name, "description": description,
                         "parameters": parameters or {"type": "object",
                                                      "properties": {}}}}


AGENT_COMM_TOOLS = [
    _tool("comm_status", "检查 agent_comm_service 是否在线、Redis 队列长度与积压，"
                         "以及当前消费组状态。"),
    _tool("comm_poll", "从 outside-in-stream 取一批待处理消息，按内容执行动作"
                       "（导出笔记 / 笔记列表 / 回答）并写回 inside-out-stream。",
          {"type": "object", "properties": {
              "limit": {"type": "integer", "minimum": 1, "maximum": 32,
                        "description": "本次最多取几条，默认 4"},
              "block_ms": {"type": "integer", "minimum": 0, "maximum": 30000,
                           "description": "阻塞时长（毫秒），0 表示不等待"}}}),
    _tool("comm_reply", "向某个 request_id 的回传流发送一条消息；"
                        "kind 只能是 ack / progress / final / error / cancelled。",
          {"type": "object",
           "properties": {"request_id": {"type": "string"},
                          "kind": {"type": "string", "enum": list(REPLY_KINDS)},
                          "data": {"type": "object",
                                   "description": "要回传的 JSON 内容"}},
           "required": ["request_id", "kind", "data"]}),
]

TOOLS = tuple(AGENT_COMM_TOOLS)

__all__ = ["AGENT_COMM_TOOLS", "TOOLS"]
