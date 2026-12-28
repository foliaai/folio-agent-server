#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""=================================================
@PROJECT_NAME: agent_apps
@File    : runner.py
@Author  : caixiongjiang
@Date    : 2026/12/07
@Function:
    两条执行路径（知识系统 / 本机子循环）共用的部分：
    - TurnContext：一轮对话里执行器要用到的东西（发帧、桥、依赖、会话、限制）
    - run_guarded：额度 → 并发 → 失败文案，写一次两条路径共用
    - make_tool：把一个执行器的调用函数包装成父模型能看到的工具
    - build_subagent_tools：按内置清单装配本轮的全部子 agent 工具
    两个子 agent 都不设轮数上限和超时，跑到自己结束；用户点停止时整个
    任务被取消，这里的任何一层都不会拦截取消。
@Modify History:

@Copyright：Copyright(c) 2024-2026. All Rights Reserved
=================================================="""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Awaitable, Callable, List, Optional

from loguru import logger

from src.subagent.bridge import SendFn, SubagentBridge
from src.subagent.guardrails import SubagentLimits
from src.subagent.profile import BUILTIN_PROFILES, SubagentProfile, is_subagent_tool
from src.tools.registry import ToolDeps

if TYPE_CHECKING:  # 仅用于类型标注，避免与 agent_loop 互相导入
    from src.runtime.agent_loop import SessionState
    from src.subagent.background import BackgroundSubagentManager, TurnPersistBarrier

InvokeFn = Callable[[Any, str], Awaitable[str]]


@dataclass
class TurnContext:
    """一轮对话里，子 agent 的执行器要用到的东西"""

    send: SendFn
    bridge: SubagentBridge
    deps: ToolDeps
    session: "SessionState"
    limits: SubagentLimits
    model: Optional[str] = None  # 本轮父 agent 用的模型；本地类子 agent 沿用同一个
    # 生产会话传入会话级后台管理器与落库屏障 → 派发即返、不阻塞主对话；
    # 为 None 时退回同步模式（兼容独立执行器单测）
    bg_manager: Optional["BackgroundSubagentManager"] = None
    persist_barrier: Optional["TurnPersistBarrier"] = None
    inline_question: str = ""
    knowledge_root: Any = None


async def run_guarded(turn: TurnContext, call_id: str, profile: SubagentProfile, body: Callable[[], Awaitable[str]]) -> str:
    """子 agent 的统一入口。

    额度用完：不发请求，直接回拒绝文案；执行出错：转成给模型的文案。
    取消（CancelledError）不是 Exception，原样向上传，由停止按钮收尾。
    """
    verdict = turn.limits.admit(turn.session)
    if verdict:
        turn.bridge.finish(call_id, status="rejected")
        return verdict

    async with turn.limits.slot():
        try:
            return await body()
        except Exception as e:  # noqa: BLE001 —— 子 agent 的失败以文案回给模型，不打断父轮
            logger.warning(f"子 agent 执行失败: tool={profile.tool_name} err={type(e).__name__}: {e}")
            turn.bridge.finish(call_id, status="failed", answer="", citations=[], stats={})
            return turn.limits.failure_text(profile, e)


def make_tool(profile: SubagentProfile, invoke: InvokeFn) -> Any:
    """把执行器的调用函数包装成 SDK 的 FunctionTool。

    工具名、说明、入参名都只来自 profile（单一来源）；入参只有一个字符串。
    """
    from agents.tool import FunctionTool

    thing = "问题" if profile.kind == "knowledge" else "任务"

    async def on_invoke(ctx: Any, args_json: str) -> str:
        try:
            args = json.loads(args_json or "{}")
        except ValueError:
            args = {}
        task = str((args or {}).get(profile.arg_name) or "").strip() if isinstance(args, dict) else ""
        if not task:
            return f"没有收到要交给{profile.label}的{thing}（参数 {profile.arg_name}）。请补上后再调用。"
        return await invoke(ctx, task)

    return FunctionTool(
        name=profile.tool_name,
        description=profile.description,
        params_json_schema={
            "type": "object",
            "properties": {profile.arg_name: {"type": "string", "description": profile.arg_description}},
            "required": [profile.arg_name],
            "additionalProperties": False,
        },
        on_invoke_tool=on_invoke,
    )


def build_subagent_tools(turn: TurnContext) -> List[Any]:
    """按内置清单装配本轮的全部子 agent 工具（每轮新建：工具闭包里带着本轮的上下文）"""
    from src.subagent.knowledge.runner import KnowledgeRunner
    from src.subagent.local import LocalRunner

    runners = {"knowledge": KnowledgeRunner(), "local": LocalRunner()}
    return [
        runners[profile.kind].make_tool(turn, profile)
        for profile in BUILTIN_PROFILES
        if profile.kind != "knowledge" or turn.deps.knowledge_scope.mode != "off"
    ]


def task_text(name: str, raw_args: str) -> str:
    """从父模型给出的工具参数里取出任务文本（取不到就给参数原文的前一段）"""
    profile = next((p for p in BUILTIN_PROFILES if p.tool_name == name), None)
    key = profile.arg_name if profile else "question"
    try:
        args = json.loads(raw_args or "{}")
    except ValueError:
        args = None
    if isinstance(args, dict) and isinstance(args.get(key), str) and args[key].strip():
        return args[key].strip()
    return (raw_args or "").strip()[:200]


def message_text(item: Any) -> str:
    """MessageOutputItem → 这条助手消息的完整正文。

    消息到齐时 content 已经是全文（流式增量早就发过），不用再拼增量；
    content 是 Responses 风格的列表，个别适配器给字符串。
    """
    content = getattr(getattr(item, "raw_item", None), "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(getattr(part, "text", "") or "") for part in content)
    return ""


async def restore_session_state(session: "SessionState", items: List[dict]) -> None:
    """进程重启 / 首次接入后，从已落库的内容恢复会话级的子 agent 状态：
    引用编号接着已有的往后排；会话内的子 agent 调用数按已有的调用记录数算。
    """
    from db.mongodb.repositories import agent_message_repo

    session.citations.rebuild(await agent_message_repo.list_citations(session.session_id))
    session.spawn_count = sum(
        1
        for item in items or []
        if isinstance(item, dict)
        and item.get("type") in ("function_call", "tool_call")
        and is_subagent_tool(str(item.get("name") or ""))
    )


__all__ = [
    "TurnContext",
    "build_subagent_tools",
    "make_tool",
    "message_text",
    "restore_session_state",
    "run_guarded",
    "task_text",
]
