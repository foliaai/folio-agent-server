#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""单元测试：子 agent 的结构性护栏（src/subagent/guardrails.py + runner.run_guarded）。

额度、并发上限、硬顶；失败统一转成"如实转告"的文案；取消原样向上传。
"""

import asyncio

import pytest

from src.runtime.agent_loop import SessionState
from src.subagent.guardrails import (
    DEFAULT_MAX_CONCURRENT,
    DEFAULT_MAX_PER_SESSION,
    HARD_CEILING_MAX_CONCURRENT,
    HARD_CEILING_MAX_PER_SESSION,
    SubagentError,
    SubagentLimits,
    get_limits,
    limits_from_config,
    reset_limits,
)
from src.subagent.profile import KNOWLEDGE_PROFILE, RESEARCH_PROFILE
from src.subagent.bridge import SubagentBridge
from src.subagent.runner import TurnContext, run_guarded
from src.tools.registry import ToolDeps
from src.utils.config_manager import get_config_manager


def test_defaults_clamping_and_hard_ceiling():
    assert limits_from_config(None) == SubagentLimits()
    assert limits_from_config({}).max_per_session == DEFAULT_MAX_PER_SESSION == 10
    assert limits_from_config({}).max_concurrent == DEFAULT_MAX_CONCURRENT == 3

    configured = limits_from_config({"max_per_session": 3, "max_concurrent": "5"})
    assert (configured.max_per_session, configured.max_concurrent) == (3, 5)

    over = limits_from_config({"max_per_session": 9999, "max_concurrent": 9999})
    assert over.max_per_session == HARD_CEILING_MAX_PER_SESSION == 50
    assert over.max_concurrent == HARD_CEILING_MAX_CONCURRENT == 16

    broken = limits_from_config({"max_per_session": "abc", "max_concurrent": 0, "max_turns": 5})
    assert (broken.max_per_session, broken.max_concurrent) == (DEFAULT_MAX_PER_SESSION, 1)
    assert not hasattr(broken, "max_turns"), "两个子 agent 都不设轮数上限（D11 / D13）"


def test_shipped_config_has_a_sane_subagent_section():
    limits = limits_from_config(get_config_manager().get_section("subagent"))
    assert 1 <= limits.max_per_session <= HARD_CEILING_MAX_PER_SESSION
    assert 1 <= limits.max_concurrent <= HARD_CEILING_MAX_CONCURRENT


def test_get_limits_reads_config_once(monkeypatch):
    import src.utils.config_manager as config_manager

    monkeypatch.setattr(config_manager, "get_config_section", lambda section: {"max_per_session": 4} if section == "subagent" else {})
    reset_limits()
    try:
        first = get_limits()
        assert first.max_per_session == 4
        monkeypatch.setattr(config_manager, "get_config_section", lambda section: {})
        assert get_limits() is first, "进程级单例：配置只读一次"
    finally:
        reset_limits()


def test_admit_counts_calls_and_rejects_after_quota():
    session = SessionState(session_id="s")
    limits = SubagentLimits(max_per_session=2)
    assert limits.admit(session) is None
    assert limits.admit(session) is None
    assert session.spawn_count == 2

    verdict = limits.admit(session)
    assert "上限 2 次" in verdict and "不要再调用" in verdict and "如实告诉用户" in verdict
    assert session.spawn_count == 2, "被拒的那次不计"


async def test_slot_queues_beyond_the_concurrency_limit():
    limits = SubagentLimits(max_concurrent=1)
    order = []

    async def worker(name):
        async with limits.slot():
            order.append(f"{name}:in")
            await asyncio.sleep(0.01)
            order.append(f"{name}:out")

    await asyncio.gather(worker("a"), worker("b"), worker("c"))
    assert order == ["a:in", "a:out", "b:in", "b:out", "c:in", "c:out"]


def make_turn(session=None, limits=None):
    async def send(frame):
        pass

    return TurnContext(
        send=send,
        bridge=SubagentBridge(send),
        deps=ToolDeps(),
        session=session or SessionState(session_id="s"),
        limits=limits or SubagentLimits(),
    )


async def test_run_guarded_rejects_without_running_the_body():
    turn = make_turn(SessionState(session_id="s", spawn_count=1), SubagentLimits(max_per_session=1))
    ran = False

    async def body():
        nonlocal ran
        ran = True
        return "不该到这里"

    out = await run_guarded(turn, "p1", KNOWLEDGE_PROFILE, body)
    assert "次数已用完" in out and not ran
    record = turn.bridge.take("p1")
    assert record["status"] == "rejected" and record["answer"] == "" and record["citations"] == []
    assert turn.session.spawn_count == 1


async def test_run_guarded_returns_the_body_result_and_leaves_the_record_to_the_executor():
    turn = make_turn()

    async def body():
        return "结论"

    assert await run_guarded(turn, "p1", KNOWLEDGE_PROFILE, body) == "结论"
    # 执行器自己 finish；这里没 finish，取的时候按完成补一份空记录
    assert turn.bridge.take("p1")["status"] == "done"


@pytest.mark.parametrize(
    "error, reason",
    [
        (SubagentError("知识系统返回 HTTP 401"), "知识系统返回 HTTP 401"),
        (RuntimeError("boom\n第二行不该出现"), "boom"),
        (RuntimeError(), "RuntimeError"),
    ],
)
async def test_run_guarded_turns_failure_into_an_honest_text(error, reason):
    turn = make_turn()
    turn.bridge.begin("p1", KNOWLEDGE_PROFILE.tool_name, "q")
    await turn.bridge.on_step("p1", {"id": "t1", "kind": "tool", "name": "search_knowledge_base", "status": "running"})

    async def body():
        raise error

    out = await run_guarded(turn, "p1", KNOWLEDGE_PROFILE, body)
    assert out == f"知识子 agent没能完成：{reason}。请如实告诉用户这一步没有查到，不要编造内容。"
    record = turn.bridge.take("p1")
    assert record["status"] == "failed" and record["answer"] == ""
    assert record["steps"][0]["status"] == "done"


async def test_failure_text_names_the_kind_of_subagent():
    turn = make_turn()

    async def body():
        raise RuntimeError("x")

    out = await run_guarded(turn, "p1", RESEARCH_PROFILE, body)
    assert out.startswith("调研子 agent没能完成：x。")


async def test_run_guarded_lets_cancellation_through():
    turn = make_turn()
    turn.bridge.begin("p1", KNOWLEDGE_PROFILE.tool_name, "q")

    async def body():
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await run_guarded(turn, "p1", KNOWLEDGE_PROFILE, body)
    # 取消不是失败：不产生记录（run_turn 也走不到 tool_output，不会发 subagent.done）
    assert turn.bridge._finished == {}
    assert turn.session.spawn_count == 1, "但这次调用已经记入会话额度"
