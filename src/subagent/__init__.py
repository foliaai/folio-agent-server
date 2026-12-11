#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""=================================================
@PROJECT_NAME: agent_apps
@File    : __init__.py（src/subagent）
@Author  : caixiongjiang
@Date    : 2026/12/07
@Function:
    子 agent（设计与实施方案 docs/子agent设计与实施方案.md）。
    首页 agent 把一件事整个交给子 agent，自己只拿到"一段结论"；过程
    （步骤、阶段）经 subagent.* 帧给人看，不进父模型的上下文。
    - profile    子 agent 的配置结构与内置清单
    - runner     两条执行路径共用的部分 + 按清单装配
    - local      本地类执行器（本机子循环）
    - knowledge  知识类执行器（知识系统跑一轮对话）
    - bridge     过程 → subagent.* 帧，以及每次调用的记录
    - guardrails 会话额度、并发上限、失败文案
    两个子 agent 都不设轮数上限和超时；用户点停止是唯一的中断方式。
@Modify History:

@Copyright：Copyright(c) 2024-2026. All Rights Reserved
=================================================="""

from src.subagent.background import (
    BackgroundSubagentManager,
    SubagentNotification,
    TurnPersistBarrier,
    format_results_context,
    format_status_note,
    format_wakeup_prompt,
)
from src.subagent.bridge import SubagentBridge
from src.subagent.guardrails import SubagentLimits, get_limits
from src.subagent.profile import BUILTIN_PROFILES, SubagentProfile, is_subagent_tool
from src.subagent.runner import (
    TurnContext,
    build_subagent_tools,
    message_text,
    restore_session_state,
    run_guarded,
    task_text,
)

__all__ = [
    "BUILTIN_PROFILES",
    "BackgroundSubagentManager",
    "SubagentBridge",
    "SubagentLimits",
    "SubagentNotification",
    "SubagentProfile",
    "TurnContext",
    "TurnPersistBarrier",
    "build_subagent_tools",
    "format_results_context",
    "format_status_note",
    "format_wakeup_prompt",
    "get_limits",
    "is_subagent_tool",
    "message_text",
    "restore_session_state",
    "run_guarded",
    "task_text",
]
