#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""=================================================
@PROJECT_NAME: agent_apps
@File    : profile.py
@Author  : caixiongjiang
@Date    : 2026/12/07
@Function:
    子 agent 的配置结构（SubagentProfile）与内置清单（BUILTIN_PROFILES）。
    一个 profile 描述一个子 agent：父模型看到的工具名与说明、由哪种执行器
    来跑（kind），以及本地类子 agent 的人设和可用工具。
    平台内置 / 模型运行时写职责 / 用户 DIY 三种作者共用这一种结构。
@Modify History:

@Copyright：Copyright(c) 2024-2026. All Rights Reserved
=================================================="""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Literal, Tuple

SubagentKind = Literal["knowledge", "local"]


@dataclass(frozen=True)
class SubagentProfile:
    """一个子 agent 的配置"""

    name: str                    # profile 的标识
    kind: SubagentKind           # 用哪个执行器：knowledge → 知识系统；local → 本机的子循环
    tool_name: str               # 父模型看到的工具名
    label: str                   # 给模型看的称呼（失败文案里用；界面上不显示）
    description: str             # 工具说明：父模型据此决定什么时候把事情交给它
    arg_name: str                # 工具唯一的字符串入参名
    arg_description: str         # 该入参的说明
    instructions: str = ""       # 本地类：子 agent 的系统提示词
    tools: Tuple[str, ...] = ()  # 本地类：允许使用的首页工具名（白名单里没有 spawn，深度恒为 1）


KNOWLEDGE_PROFILE = SubagentProfile(
    name="knowledge",
    kind="knowledge",
    tool_name="ask_knowledge_agent",
    label="知识子 agent",
    description=(
        "把需要查用户资料的问题交给知识子 agent：它会在用户有权限的知识库里自行检索、"
        "阅读、比较，带着出处回答。问题涉及已有文档、资料、制度、论文等内容时使用；"
        "一次只问一个完整、自包含的问题。该调用会在后台异步执行并立刻返回 task_id，"
        "完成后系统会自动通知你，不要等待或编造尚未返回的结果。"
    ),
    arg_name="question",
    arg_description="要查的完整问题，自包含，一次只问一件事",
)

RESEARCH_PROFILE = SubagentProfile(
    name="researcher",
    kind="local",
    tool_name="ask_research_agent",
    label="调研子 agent",
    description=(
        "把需要多方查证的问题交给调研子 agent：它用联网搜索收集信息、交叉比对多个来源，"
        "归纳后汇报。适合要搜索多次才能回答的开放性问题；一次搜索就能得到答案的"
        "简单事实直接用 web_search。该调用会在后台异步执行并立刻返回 task_id，"
        "完成后系统会自动通知你，不要等待或编造尚未返回的结果。"
    ),
    arg_name="task",
    arg_description="要调研的完整任务，自包含，写明想了解什么",
    instructions=(
        "你是调研子 agent，只完成交给你的这一项调研任务。\n"
        "- 用 web_search 查证，交叉比对多个来源；\n"
        "- 结论里注明信息来自哪些网址；\n"
        "- 查不到、或来源互相矛盾时如实说明，不要编造；\n"
        "- 最后用与任务相同的语言给出条理清晰的调研结论。"
    ),
    tools=("web_search",),
)

BUILTIN_PROFILES: Tuple[SubagentProfile, ...] = (KNOWLEDGE_PROFILE, RESEARCH_PROFILE)

BY_TOOL_NAME: Dict[str, SubagentProfile] = {p.tool_name: p for p in BUILTIN_PROFILES}


def is_subagent_tool(name: str) -> bool:
    """某个工具名是不是子 agent（时间线上按它决定渲染成哪一种行）"""
    return str(name or "") in BY_TOOL_NAME
