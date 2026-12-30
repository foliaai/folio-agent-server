#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""=================================================
@PROJECT_NAME: agent_apps
@File    : ws_protocol.py
@Author  : caixiongjiang
@Date    : 2026/10/03
@Function:
    平台 WS 帧协议（架构方案 §8.3）。
    AKS 现有帧协议升格为平台协议：agent_apps 与 AKS 各自实现、帧名与载荷
    字段保持一致（对照档 docs/ws-protocol.md，M2 随本文件落档）。
    agent_apps 新增：subagent.*（子 agent 的过程透出，见 docs/子agent设计与实施方案.md）、
    usage 帧；budget.* 已留位、尚未使用。
    retrieval.* 为 AKS 专属，本服务不发。
@Modify History:

@Copyright：Copyright(c) 2024-2026. All Rights Reserved
=================================================="""

import enum
from dataclasses import dataclass, field
from typing import Any, Dict, Optional


class ServerFrameType(str, enum.Enum):
    """S→C 帧（帧名与载荷字段对齐 AKS ChatEventType）"""

    SESSION_READY = "session.ready"
    THINKING_DELTA = "thinking.delta"        # {"text"}
    TURN_PHASE = "turn.phase"                # {"phase": "thinking" | "answering" | "checking" | "reviewing"}
    CONTENT_DELTA = "content.delta"          # {"text", "citations"?}
    CONTENT_RESET = "content.reset"          # discard the open paragraph stream, not the tool trace
    TOOL_CALL_STARTED = "tool_call.started"  # {"id", "name"}
    TOOL_CALL_COMPLETED = "tool_call.completed"    # {"id", "name", "args", "result_brief", "time_ms", "start_offset_ms"?}
    MESSAGE_DONE = "message.done"            # {"message_id"?, "role", "finish_reason", "usage"?, "time_ms", "citations"?}
    TURN_DONE = "turn.done"                  # {"rounds", "tool_calls_count", "time_ms"}
    USAGE = "usage"                          # Turn usage plus observed thinking_ms
    ERROR = "error"                          # {"phase", "error", "cancelled"?}
    PONG = "pong"                            # {}

    # agent_apps 新增（平台协议扩展）
    SESSION_STATE = "session.state"          # {"session_id", "turn_running", "turn_trigger"?, "subagents"}
    TURN_STARTED = "turn.started"            # {"session_id", "trigger", "subagent_ids"?}
    SUBAGENT_STARTED = "subagent.started"    # {"session_id"?, "id", "name", "task", "started_at"?}
    SUBAGENT_PROGRESS = "subagent.progress"  # {"session_id"?, "id", "step"?, "phase"?}
    SUBAGENT_DONE = "subagent.done"          # {"session_id"?, "id", "name", "status", "question", "steps", "answer", "citations", "stats", "error"?}
    BUDGET_WARNING = "budget.warning"        # {"used_ratio", "remaining"}（尚未使用）
    BUDGET_EXCEEDED = "budget.exceeded"      # {"reason"}（尚未使用）


class ClientFrameType(str, enum.Enum):
    """C→S 帧（对齐 AKS ws 路由的入站帧）"""

    START = "start"                          # {message, model?, session_id?, thinking_level?, attachments?}
                                              # message 里可带技能 / MCP 引用：[$名字](skill://技能名)、
                                              # [@名字](mcp://服务[/<工具>])（输入框「/」菜单选中项，见 docs/adr/0006）
    STOP = "stop"                            # {session_id?} —— 只停当前主 turn，不停后台子智能体
    SESSION_SUBSCRIBE = "session.subscribe"  # {session_id}
    SUBAGENT_STOP = "subagent.stop"          # {session_id, id} —— 单独停一个后台子智能体
    PING = "ping"


@dataclass
class ServerFrame:
    """S→C 帧的可序列化形态"""

    type: ServerFrameType
    data: Dict[str, Any] = field(default_factory=dict)

    def encode(self) -> dict:
        return {"type": self.type.value, "data": self.data}


def make_frame(ftype: ServerFrameType, **data: Any) -> dict:
    """构造一条服务端帧的 wire dict（json.dumps 即发）"""
    return ServerFrame(ftype, data).encode()


def make_error_frame(phase: str, error: str, extra: Optional[Dict[str, Any]] = None) -> dict:
    data = {"phase": phase, "error": error}
    if extra:
        data.update(extra)
    return make_frame(ServerFrameType.ERROR, **data)


def parse_client_frame(raw: str) -> Optional[dict]:
    """
    解析 C→S 帧。

    Returns:
        {"type": ClientFrameType, "data": {...}}；坏帧/未知类型返回 None
    """
    import json

    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None
    try:
        ftype = ClientFrameType(obj.get("type", ""))
    except ValueError:
        return None
    data = obj.get("data")
    return {"type": ftype, "data": data if isinstance(data, dict) else {}}
