#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""=================================================
@PROJECT_NAME: agent_apps
@File    : steps.py
@Author  : caixiongjiang
@Date    : 2026/12/07
@Function:
    知识系统的事件 → 步骤 / 阶段。全是纯函数，不依赖网络。
    只做形状转换，不生成给人看的文字：工具名、阶段名原样进步骤，
    中文由前端翻译（和知识库对话界面同一套措辞）。
@Modify History:

@Copyright：Copyright(c) 2024-2026. All Rights Reserved
=================================================="""

from __future__ import annotations

from typing import Any, Dict, Optional

# 知识系统对话轮接口（POST /api/chat/turns）会发的事件名
PROGRESS_EVENTS = frozenset({"retrieval.progress", "tool.progress"})
TOOL_EVENTS = frozenset({"tool_call.started", "tool_call.completed"})
STEP_EVENTS = PROGRESS_EVENTS | TOOL_EVENTS | {"note"}
PHASE_EVENT = "phase"


def frame_to_step(event: str, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """一条事件 → 步骤的新增或更新；不是步骤类事件返回 None。

    - 进度类：只带工具调用 id 和阶段名，更新到对应的那条工具步骤上；
    - tool_call.started：新增一条工具步骤（进行中）；
    - tool_call.completed：把那条步骤置为完成，补上参数、结果摘要、段数、耗时；
    - note：中间轮的旁白，追加一条（没有 id）。
    """
    data = data if isinstance(data, dict) else {}
    if event in PROGRESS_EVENTS:
        tool_call_id = str(data.get("tool_call_id") or "")
        return {"id": tool_call_id, "stage": data.get("stage")} if tool_call_id else None
    if event == "tool_call.started":
        return {
            "id": str(data.get("id") or ""),
            "kind": "tool",
            "name": str(data.get("name") or ""),
            "status": "running",
        }
    if event == "tool_call.completed":
        step = {
            "id": str(data.get("id") or ""),
            "status": "done",
            "name": str(data.get("name") or "") or None,
            "args": data.get("args") if isinstance(data.get("args"), dict) else None,
            "result_brief": data.get("result_brief"),
            "items_added": data.get("items_added"),
            "time_ms": data.get("time_ms"),
        }
        if isinstance(data.get("retrieval_timing"), dict):
            step["retrieval_timing"] = data["retrieval_timing"]
        if data.get("skipped"):
            step["skipped"] = True
        return step
    if event == "note":
        text = str(data.get("text") or "")
        return {"kind": "note", "status": "done", "text": text} if text else None
    return None


def frame_to_phase(event: str, data: Dict[str, Any]) -> Optional[str]:
    """阶段提示事件 → thinking / writing；其它返回 None"""
    if event != PHASE_EVENT or not isinstance(data, dict):
        return None
    value = data.get("value")
    return value if value in ("thinking", "writing") else None
