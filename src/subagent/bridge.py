#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""=================================================
@PROJECT_NAME: agent_apps
@File    : bridge.py
@Author  : caixiongjiang
@Date    : 2026/12/07
@Function:
    SubagentBridge（一轮一个）：执行器上报的步骤 / 阶段 → subagent.* 帧，
    同时维护每次调用的记录，工具返回时交给 run_turn 落库。
    记录里的步骤形状与 subagent.progress 帧里的 step、落库的
    tool_calls[i].subagent.steps、前端类型逐一相同（见 docs/ws-protocol.md）。
@Modify History:

@Copyright：Copyright(c) 2024-2026. All Rights Reserved
=================================================="""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional

from loguru import logger

from src.runtime.ws_protocol import ServerFrameType, make_frame
from src.subagent.profile import SubagentProfile

SendFn = Callable[[dict], Awaitable[None]]


@dataclass
class _Run:
    """一次进行中的子 agent 调用"""

    name: str
    question: str
    started: float
    steps: List[Dict[str, Any]] = field(default_factory=list)
    phase: Optional[str] = None


def with_outer_timing_stats(
    stats: Optional[Dict[str, Any]],
    total_ms: float,
) -> Dict[str, Any]:
    """合并外层总墙钟，并推导跨服务耗时拆解中的残余开销。

    执行器先给出 ``subagent_queue_ms`` / ``aks_client_time_ms`` /
    ``subagent_result_processing_ms`` / ``aks_time_ms``；这里只在记录定型时
    做纯计算。残余值是估计口径，不伪装成直接测量。
    """
    merged: Dict[str, Any] = {**(stats or {}), "time_ms": total_ms}
    aks_time = merged.get("aks_time_ms")
    aks_client_time = merged.get("aks_client_time_ms")
    session_create_time = merged.get("session_create_time_ms")
    if all(isinstance(v, (int, float)) for v in (aks_time, aks_client_time)):
        # aks_client_time 是父侧 HTTP/SSE 整段墙钟：服务端在流开始前还要建
        # 一次性会话。该段耗时已单列；残余只作为认证、网络与流式消费的合并估计。
        create_ms = (
            float(session_create_time)
            if isinstance(session_create_time, (int, float)) and not isinstance(session_create_time, bool)
            else 0.0
        )
        merged["aks_transport_overhead_ms"] = max(
            0.0, float(aks_client_time) - create_ms - float(aks_time),
        )
    queue_ms = merged.get("subagent_queue_ms")
    result_processing_ms = merged.get("subagent_result_processing_ms")
    if all(isinstance(v, (int, float)) for v in (queue_ms, aks_client_time, result_processing_ms)):
        merged["subagent_dispatch_overhead_ms"] = max(
            0.0,
            float(total_ms)
            - float(queue_ms)
            - float(aks_client_time)
            - float(result_processing_ms),
        )
    return merged


def upsert_step(steps: List[Dict[str, Any]], step: Dict[str, Any]) -> Dict[str, Any]:
    """把一条步骤的新增 / 更新并进步骤列表。

    带 id 的步骤按 id 找到已有的那条就地更新（进度、完成事件都靠它对上）；
    找不到或没有 id 时追加一条。
    """
    patch = {key: value for key, value in step.items() if value is not None}
    step_id = patch.get("id")
    if step_id:
        for existing in steps:
            if existing.get("id") == step_id:
                existing.update(patch)
                return existing
        patch = {"kind": "tool", "status": "running", **patch}
    steps.append(patch)
    return patch


class SubagentBridge:
    """一轮一个。按父侧工具调用 id 区分各次调用——并行调用时步骤不会串。"""

    def __init__(self, send: SendFn) -> None:
        self._send = send
        self._runs: Dict[str, _Run] = {}
        self._finished: Dict[str, Dict[str, Any]] = {}

    def begin(self, call_id: str, name: str, question: str) -> None:
        """父模型发起了调用（tool_called 时由 run_turn 调用）"""
        if call_id:
            self._runs[call_id] = _Run(name=name, question=question, started=time.monotonic())

    def started_at(self, call_id: str) -> Optional[float]:
        """父模型发起该次调用的 monotonic 时间戳；未知调用返回 None。"""
        run = self._runs.get(call_id)
        return run.started if run is not None else None

    def ensure(self, call_id: str, profile: SubagentProfile, question: str) -> None:
        """执行器开始跑之前确认记录在（正常在 begin 里已建；这里是兜底）"""
        if call_id and call_id not in self._runs:
            self._runs[call_id] = _Run(
                name=profile.tool_name, question=question, started=time.monotonic()
            )

    async def on_step(self, call_id: str, step: Dict[str, Any]) -> None:
        """一条步骤的新增或更新：记进记录并发 subagent.progress"""
        run = self._runs.get(call_id)
        if run is None:
            return
        merged = upsert_step(run.steps, step)
        # 发出去的是这一刻的快照：步骤以后还会被更新，帧不能跟着变
        await self._send(
            make_frame(ServerFrameType.SUBAGENT_PROGRESS, id=call_id, step=dict(merged))
        )

    async def on_phase(self, call_id: str, phase: str) -> None:
        """阶段提示（thinking / writing）：只改界面上的状态文案，不进记录"""
        run = self._runs.get(call_id)
        if run is None or run.phase == phase:
            return
        run.phase = phase
        await self._send(make_frame(ServerFrameType.SUBAGENT_PROGRESS, id=call_id, phase=phase))

    def finish(
        self,
        call_id: str,
        *,
        status: str = "done",
        answer: str = "",
        citations: Optional[List[Dict[str, Any]]] = None,
        stats: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """调用结束：出记录，并清掉进行中的状态。

        记录留在桥里，等 run_turn 在 tool_output 时取走发帧、落库。
        status 取 done / failed / rejected；总耗时按"父模型发起调用的时刻"算，
        stats 里的其余字段（轮数、工具次数、token）由执行器给。
        """
        run = self._runs.pop(call_id, None) if call_id else None
        if run is None:
            logger.warning(f"子 agent 调用没有对应的进行中记录: call_id={call_id}")
            run = _Run(name="", question="", started=time.monotonic())
        total_ms = int((time.monotonic() - run.started) * 1000)
        merged_stats = with_outer_timing_stats(stats, total_ms)
        record: Dict[str, Any] = {
            "name": run.name,
            "question": run.question,
            "status": status,
            "steps": list(run.steps),
            "answer": answer,
            "citations": list(citations or []),
            "stats": merged_stats,
        }
        # 没跑完就结束时，留在"进行中"的步骤一并收尾，界面上不留转圈的行
        if status != "done":
            for step in record["steps"]:
                if step.get("status") == "running":
                    step["status"] = "done"
        self._finished[call_id] = record
        return record

    def take(self, call_id: str) -> Dict[str, Any]:
        """工具返回时取走这次调用的记录（执行器正常结束会先 finish；万一没有，按完成补一份）"""
        record = self._finished.pop(call_id, None)
        if record is None:
            record = self.finish(call_id, status="done")
        return record
