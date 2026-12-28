#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""=================================================
@PROJECT_NAME: agent_apps
@File    : local.py
@Author  : caixiongjiang
@Date    : 2026/12/07
@Function:
    本地类子 agent 的执行器（LocalRunner）：在 agent-server 本机跑一个子循环
    （SDK 的 Agent.as_tool）。子循环沿用父 agent 的模型，工具取 profile 白名单
    里的首页工具；它自己的工具调用和中间旁白经 on_stream 变成步骤。
    父模型只看到"调用 → 一段结论"；过程只给人看（subagent.progress 帧）。
@Modify History:

@Copyright：Copyright(c) 2024-2026. All Rights Reserved
=================================================="""

from __future__ import annotations

import json
import time
from dataclasses import replace
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from agents import Agent, ModelSettings, RunItemStreamEvent
from agents.tool_context import ToolContext
from loguru import logger

from src.runtime.model_client import get_chat_model, measure_http
from src.subagent.profile import SubagentProfile
from src.subagent.runner import TurnContext, make_tool, message_text, run_guarded
from src.tools.registry import build_homepage_tools

# SDK 的 max_turns=None 等于默认 10 轮；"不设上限"（D13）只能显式给一个足够大的数
NO_LIMIT = 10_000

# 步骤上的结果摘要上限（只是时间线上的那一行，工具返回给子模型的仍是全文）
RESULT_BRIEF_LIMIT = 300


class LocalRunner:
    """把本地类 profile 装配成工具"""

    @staticmethod
    async def run_body(
        turn: TurnContext,
        profile: SubagentProfile,
        call_id: str,
        task: str,
        on_step: Callable[[Dict[str, Any]], Awaitable[None]],
        ctx: Optional[Any] = None,
    ) -> Tuple[str, List[Dict[str, Any]], Dict[str, Any], str]:
        """跑一次本机子循环，返回 (最终结论, [], stats, 最终结论)"""
        # 子循环的每次工具调用：起始时刻 + 参数（完成时算耗时、进步骤）
        child_calls: Dict[str, Dict[str, Any]] = {}
        # 子循环最后一条消息就是它的结论（工具返回值），不进步骤。
        # 消息到齐时看不出是不是最后一条，先攥着：后面紧跟工具调用或又来一条
        # 消息，才把它当作旁白发出去；跑到结束还攥着的就是结论。
        held_note: List[str] = []

        async def release_note() -> None:
            if held_note:
                await on_step({"kind": "note", "status": "done", "text": held_note.pop()})

        async def on_stream(payload: Dict[str, Any]) -> None:
            ev = payload.get("event") if isinstance(payload, dict) else payload
            if not isinstance(ev, RunItemStreamEvent):
                return
            if ev.name == "tool_called":
                await release_note()
                raw = getattr(ev.item, "raw_item", None)
                child_id = str(getattr(raw, "call_id", "") or "")
                child_calls[child_id] = {
                    "t0": time.monotonic(),
                    "args": _parse_args(getattr(raw, "arguments", "")),
                }
                await on_step(
                    {
                        "id": child_id,
                        "kind": "tool",
                        "name": str(getattr(raw, "name", "") or ""),
                        "status": "running",
                    }
                )
            elif ev.name == "tool_output":
                raw = getattr(ev.item, "raw_item", None)
                child_id = str(getattr(ev.item, "call_id", "") or getattr(raw, "call_id", "") or "")
                call = child_calls.get(child_id) or {}
                output = getattr(raw, "output", None) or getattr(ev.item, "output", "")
                await on_step(
                    {
                        "id": child_id,
                        "status": "done",
                        "args": call.get("args"),
                        "result_brief": str(output)[:RESULT_BRIEF_LIMIT],
                        "time_ms": int((time.monotonic() - call.get("t0", time.monotonic())) * 1000),
                    }
                )
            elif ev.name == "message_output_created":
                await release_note()
                text = message_text(ev.item)
                if text:
                    held_note.append(text)

        sub = Agent(
            name=f"subagent-{profile.name}",
            instructions=profile.instructions,
            model=get_chat_model(turn.model),
            tools=[t for t in build_homepage_tools() if getattr(t, "name", "") in profile.tools],
            # SDK 新版拒绝 model_settings=None；空 ModelSettings = 模型默认行为
            model_settings=ModelSettings(),
        )
        if not sub.tools:
            logger.warning(f"子 agent {profile.name} 的工具白名单里没有可用工具: {profile.tools}")
        inner = sub.as_tool(
            tool_name=profile.tool_name,
            tool_description=profile.description,
            max_turns=NO_LIMIT,
            # 失败不转成默认文案（默认文案会让父模型反复重试）：原样抛出，
            # 由外层统一转成"如实转告"的那一句
            failure_error_function=None,
            on_stream=on_stream,
        )
        payload_json = json.dumps({"input": task}, ensure_ascii=False)
        detached = ctx is None
        invoke_ctx = ctx or ToolContext(
            context=turn.deps,
            tool_name=profile.tool_name,
            tool_call_id=call_id,
            tool_arguments=payload_json,
        )
        with measure_http() as counts:
            out = await inner.on_invoke_tool(invoke_ctx, payload_json)
        text = str(out or "")
        stats: Dict[str, Any] = {"tool_calls": len(child_calls)}
        if detached:
            stats.update(http_attempts=counts["attempts"], http_retries=counts["retries"])
            total_tokens = int(getattr(getattr(invoke_ctx, "usage", None), "total_tokens", 0) or 0)
            if total_tokens > 0:
                stats["tokens"] = total_tokens
        return text, [], stats, text

    def make_tool(self, turn: TurnContext, profile: SubagentProfile) -> Any:
        async def invoke(ctx: Any, task: str) -> str:
            # 父侧工具调用 id：步骤帧、记录、时间线上的那一行都靠它对应
            call_id = str(getattr(ctx, "tool_call_id", "") or "")

            # 后台非阻塞路径（生产会话）：立刻派发并返回句柄，子循环用独立 ToolContext 跑
            if turn.bg_manager is not None:
                # 调研可能与主轮或其他调研并发，搜索来源只归属当前任务。
                child_turn = replace(turn, deps=replace(turn.deps, web_sources={}))
                text, _ = turn.bg_manager.dispatch(
                    call_id=call_id,
                    profile=profile,
                    question=task,
                    body=lambda on_step, _on_phase: self.run_body(
                        child_turn, profile, call_id, task, on_step, ctx=None
                    ),
                    limits=turn.limits,
                    session=turn.session,
                    knowledge_scope=turn.deps.knowledge_scope,
                    web_sources=child_turn.deps.web_sources,
                    persist_barrier=turn.persist_barrier,
                )
                return text

            # 同步兜底路径（仅无 bg_manager 的独立单测使用）
            turn.bridge.ensure(call_id, profile, task)

            async def body() -> str:
                text, citations, stats, _ = await self.run_body(
                    turn,
                    profile,
                    call_id,
                    task,
                    lambda step: turn.bridge.on_step(call_id, step),
                    ctx=ctx,
                )
                turn.bridge.finish(
                    call_id, status="done", answer=text, citations=citations, stats=stats
                )
                return text

            return await run_guarded(turn, call_id, profile, body)

        return make_tool(profile, invoke)


def _parse_args(raw: Any) -> Dict[str, Any]:
    """子循环的工具参数原文 → dict（解析不了留原文）"""
    try:
        parsed = json.loads(raw) if isinstance(raw, str) and raw.strip() else {}
    except ValueError:
        parsed = {"_raw": str(raw)[:500]}
    return parsed if isinstance(parsed, dict) else {"_raw": str(raw)[:500]}
