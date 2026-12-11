#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""=================================================
@PROJECT_NAME: agent_apps
@File    : guardrails.py
@Author  : caixiongjiang
@Date    : 2026/12/07
@Function:
    子 agent 的结构性护栏（架构方案 §7）：
    - SubagentLimits：config.toml [subagent] → 会话额度、并发上限；硬顶写在代码里
    - SubagentError：执行器失败时抛出，hint 是给模型看的一句话原因
    两个子 agent 都不设轮数上限，也不设超时，跑到自己结束；用户点停止是
    唯一的中断方式。所以这里只有额度与并发两项，失败时统一转成给模型的文案。
@Modify History:

@Copyright：Copyright(c) 2024-2026. All Rights Reserved
=================================================="""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from src.subagent.profile import SubagentProfile

DEFAULT_MAX_PER_SESSION = 10
DEFAULT_MAX_CONCURRENT = 3

# 硬顶（写入代码而非配置：配置文件被改大也不允许越过红线）
HARD_CEILING_MAX_PER_SESSION = 50
HARD_CEILING_MAX_CONCURRENT = 16


class SubagentError(Exception):
    """子 agent 执行失败。hint 是给模型看的一句话原因（不含堆栈）"""

    def __init__(self, hint: str) -> None:
        super().__init__(hint)
        self.hint = hint


@dataclass
class SubagentLimits:
    """会话额度 + 并发名额。一个进程一个实例（见 get_limits）"""

    max_per_session: int = DEFAULT_MAX_PER_SESSION
    max_concurrent: int = DEFAULT_MAX_CONCURRENT
    # 一个信号量只能属于一个事件循环：按循环各建一个
    _semaphores: Dict[Any, asyncio.Semaphore] = field(default_factory=dict, repr=False, compare=False)

    def admit(self, session: Any) -> Optional[str]:
        """会话额度：超了返回给模型的拒绝文案；没超返回 None，并记一次调用"""
        if int(getattr(session, "spawn_count", 0)) >= self.max_per_session:
            return (
                f"本会话调用子 agent 的次数已用完（上限 {self.max_per_session} 次），这次没有执行。"
                "请基于已有信息作答，并如实告诉用户这个限制；不要再调用。"
            )
        session.spawn_count = int(getattr(session, "spawn_count", 0)) + 1
        return None

    def slot(self) -> asyncio.Semaphore:
        """并发名额：超出的子 agent 在这里排队，直到有名额"""
        loop = asyncio.get_running_loop()
        semaphore = self._semaphores.get(loop)
        if semaphore is None:
            semaphore = asyncio.Semaphore(max(1, self.max_concurrent))
            self._semaphores[loop] = semaphore
        return semaphore

    @staticmethod
    def failure_text(profile: SubagentProfile, error: BaseException) -> str:
        """执行失败时回给父模型的文本：说清是哪一步没成，并要求如实转告、不要编造"""
        if isinstance(error, SubagentError):
            reason = error.hint
        else:
            text = str(error).strip() or type(error).__name__
            reason = text.splitlines()[0][:200]
        return (
            f"{profile.label}没能完成：{reason}。"
            "请如实告诉用户这一步没有查到，不要编造内容。"
        )


def _clamp(value: Any, default: int, ceiling: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(1, min(parsed, ceiling))


def limits_from_config(section: Optional[Dict[str, Any]]) -> SubagentLimits:
    """从 config.toml [subagent] 段构造限制值（缺项用默认值，越线压回硬顶）"""
    section = section or {}
    return SubagentLimits(
        max_per_session=_clamp(
            section.get("max_per_session"), DEFAULT_MAX_PER_SESSION, HARD_CEILING_MAX_PER_SESSION
        ),
        max_concurrent=_clamp(
            section.get("max_concurrent"), DEFAULT_MAX_CONCURRENT, HARD_CEILING_MAX_CONCURRENT
        ),
    )


_limits: Optional[SubagentLimits] = None


def get_limits() -> SubagentLimits:
    """进程级限制值（惰性创建；配置文件只在这里读一次）"""
    global _limits
    if _limits is None:
        from src.utils.config_manager import get_config_section

        _limits = limits_from_config(get_config_section("subagent"))
    return _limits


def reset_limits() -> None:
    """仅供测试：丢弃进程级单例，下次 get_limits 重新读配置"""
    global _limits
    _limits = None
