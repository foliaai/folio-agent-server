#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""单元测试：本地类子 agent（src/subagent/local.py）。

用假的模型网关（httpx.MockTransport 回放 ChatCompletions 流）把一个真实的 SDK
子循环跑起来：子循环的工具调用、中间旁白怎么变成步骤，最后一条消息怎么成为
结论，以及"不设轮数上限、不设超时"（D13）确实落到了 as_tool 上。不发真实请求。
"""

import json

import httpx
import pytest
from agents import Agent, OpenAIChatCompletionsModel, function_tool, set_tracing_disabled
from agents.tool_context import ToolContext
from openai import AsyncOpenAI

from src.runtime.agent_loop import SessionState
from src.subagent import local
from src.subagent.bridge import SubagentBridge
from src.subagent.guardrails import SubagentLimits
from src.subagent.local import NO_LIMIT, LocalRunner
from src.subagent.profile import RESEARCH_PROFILE
from src.subagent.runner import TurnContext
from src.tools.registry import ToolDeps

set_tracing_disabled(True)


# ---------------------------------------------------------------------------
# 假的模型网关：按顺序回放几次 ChatCompletions 流，每次请求用掉一段
# ---------------------------------------------------------------------------


def _chunk(delta, finish=None):
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "test-model",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


def _call_delta(index, *, call_id=None, name=None, arguments=None):
    function = {}
    if name is not None:
        function["name"] = name
    if arguments is not None:
        function["arguments"] = arguments
    tool_call = {"index": index, "type": "function", "function": function}
    if call_id:
        tool_call["id"] = call_id
    return tool_call


def _tool_call_turn(call_id, query, text=None):
    """模型的一次回答：可选的一段正文 + 一次 web_search 调用"""
    chunks = []
    if text:
        chunks.append(_chunk({"role": "assistant", "content": text}))
    chunks += [
        _chunk({"role": "assistant", "tool_calls": [_call_delta(0, call_id=call_id, name="web_search", arguments="")]}),
        _chunk({"tool_calls": [_call_delta(0, arguments=json.dumps({"query": query}))]}),
        _chunk({}, finish="tool_calls"),
    ]
    return chunks


def _text_turn(text):
    """模型的最终回答：只有正文"""
    return [_chunk({"role": "assistant", "content": text}), _chunk({}, finish="stop")]


def _sse(chunks, *, reasoning_tokens=None):
    usage = {
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "test-model",
        "choices": [],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
    }
    if reasoning_tokens is not None:
        usage["usage"]["completion_tokens_details"] = {"reasoning_tokens": reasoning_tokens}
    return "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + f"data: {json.dumps(usage)}\n\ndata: [DONE]\n\n"


class _FakeGateway:
    def __init__(self, *turns):
        self._turns = list(turns)  # 每项：chunk 列表，或"返回 httpx.Response 的函数"
        self.requests = []

    def model(self):
        client = AsyncOpenAI(
            base_url="http://model.test/v1",
            api_key="test-key",
            max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(self._handle)),
        )
        return OpenAIChatCompletionsModel(model="test-model", openai_client=client)

    def _handle(self, request):
        self.requests.append(json.loads(request.content))
        turn = self._turns.pop(0)
        if callable(turn):
            return turn()
        return httpx.Response(200, text=_sse(turn), headers={"content-type": "text/event-stream"})


@function_tool
def web_search(query: str) -> str:
    """搜索公开网络信息（测试替身）"""
    return f"关于「{query}」的 3 条搜索结果"


def install(monkeypatch, gateway):
    """子循环沿用父模型：这里换成假网关；首页工具面只留替身搜索"""
    monkeypatch.setattr(local, "get_chat_model", lambda model=None: gateway.model())
    monkeypatch.setattr(local, "build_homepage_tools", lambda: [web_search])


def make_turn():
    frames = []

    async def send(frame):
        frames.append(frame)

    turn = TurnContext(
        bridge=SubagentBridge(send),
        deps=ToolDeps(user_id="u-alice"),
        session=SessionState(session_id="s"),
        limits=SubagentLimits(),
    )
    return turn, frames


def parent_ctx(call_id, task):
    """父侧工具调用上下文（真实运行时由 SDK 的 Runner 给出）"""
    return ToolContext(
        context=ToolDeps(user_id="u-alice"),
        tool_name="ask_research_agent",
        tool_call_id=call_id,
        tool_arguments=json.dumps({"task": task}, ensure_ascii=False),
    )


# ---------------------------------------------------------------------------
# 用例
# ---------------------------------------------------------------------------


async def test_nested_loop_reports_steps_and_returns_its_conclusion(monkeypatch):
    gateway = _FakeGateway(
        _tool_call_turn("call_a", "FastSegFormer 公开评价"),
        _tool_call_turn("call_b", "SegFormer 公开评价", text="先查到一条，再补一次。"),
        _text_turn("调研结论：两者主要差在编码器。"),
    )
    install(monkeypatch, gateway)
    turn, frames = make_turn()
    turn.bridge.begin("p1", "ask_research_agent", "调研 FastSegFormer")  # run_turn 在 tool_called 时做的一步
    tool = LocalRunner().make_tool(turn, RESEARCH_PROFILE)

    out = await tool.on_invoke_tool(parent_ctx("p1", "调研 FastSegFormer"), json.dumps({"task": "调研 FastSegFormer"}))

    assert out == "调研结论：两者主要差在编码器。", "父模型只拿到子循环的最后一条消息"
    assert len(gateway.requests) == 3
    # 子循环真的用上了白名单里的工具：第二次请求带着替身搜索的结果
    outputs = [m for m in gateway.requests[1]["messages"] if m.get("role") == "tool"]
    assert outputs[0]["content"] == "关于「FastSegFormer 公开评价」的 3 条搜索结果"

    assert all(f["type"] == "subagent.progress" and f["data"]["id"] == "p1" for f in frames)
    steps = [f["data"]["step"] for f in frames]
    assert [(s.get("id") or s.get("kind"), s["status"]) for s in steps] == [
        ("call_a", "running"), ("call_a", "done"), ("note", "done"), ("call_b", "running"), ("call_b", "done"),
    ]
    assert steps[0] == {"id": "call_a", "kind": "tool", "name": "web_search", "status": "running"}
    assert steps[2] == {"kind": "note", "status": "done", "text": "先查到一条，再补一次。"}, "后面还有工具调用的正文是旁白"
    for done, query in ((steps[1], "FastSegFormer 公开评价"), (steps[4], "SegFormer 公开评价")):
        assert done["name"] == "web_search" and done["args"] == {"query": query}
        assert done["result_brief"] == f"关于「{query}」的 3 条搜索结果"
        assert isinstance(done["time_ms"], int)

    record = turn.bridge.take("p1")
    assert record == {
        "name": "ask_research_agent",
        "question": "调研 FastSegFormer",
        "status": "done",
        "steps": [steps[1], steps[2], steps[4]],
        "answer": "调研结论：两者主要差在编码器。",
        "citations": [],  # 调研子 agent 不产生引用对象
        "stats": {"tool_calls": 2, "time_ms": record["stats"]["time_ms"]},
    }
    assert isinstance(record["stats"]["time_ms"], int)
    assert not any("调研结论" in (s.get("text") or "") for s in record["steps"]), "结论不重复进步骤"
    assert turn.session.spawn_count == 1


async def test_nested_run_has_no_turn_cap_and_uses_the_profile(monkeypatch):
    """D13：SDK 的 max_turns=None 等于默认 10 轮，必须显式给一个很大的数"""
    captured = {}
    original = Agent.as_tool

    def spy(self, **kwargs):
        captured.update(kwargs)
        captured["agent_name"] = self.name
        captured["agent_tools"] = [t.name for t in self.tools]
        captured["agent_instructions"] = self.instructions
        return original(self, **kwargs)

    monkeypatch.setattr(Agent, "as_tool", spy)
    install(monkeypatch, _FakeGateway(_text_turn("结论")))
    tool = LocalRunner().make_tool(make_turn()[0], RESEARCH_PROFILE)

    assert await tool.on_invoke_tool(parent_ctx("p1", "任务"), json.dumps({"task": "任务"})) == "结论"

    assert captured["max_turns"] == NO_LIMIT == 10_000
    assert captured["failure_error_function"] is None, "失败不转成 SDK 默认的 Please try again（会诱导父模型重试）"
    assert "timeout" not in captured, "不设超时"
    assert captured["tool_name"] == "ask_research_agent"
    assert captured["tool_description"] == RESEARCH_PROFILE.description
    assert captured["agent_name"] == "subagent-researcher"
    assert captured["agent_instructions"] == RESEARCH_PROFILE.instructions
    assert captured["agent_tools"] == ["web_search"], "只有白名单里的工具；没有子 agent 工具，深度恒为 1"


async def test_model_failure_is_turned_into_honest_text(monkeypatch):
    install(monkeypatch, _FakeGateway(lambda: httpx.Response(500, json={"error": {"message": "gateway exploded"}})))
    turn, frames = make_turn()
    turn.bridge.begin("p1", "ask_research_agent", "任务")
    tool = LocalRunner().make_tool(turn, RESEARCH_PROFILE)

    out = await tool.on_invoke_tool(parent_ctx("p1", "任务"), json.dumps({"task": "任务"}))

    assert out.startswith("调研子 agent没能完成：") and "500" in out
    assert out.endswith("请如实告诉用户这一步没有查到，不要编造内容。")
    assert "Please try again" not in out
    assert turn.bridge.take("p1")["status"] == "failed"
    assert frames == []


def test_tool_shape_comes_from_the_profile():
    tool = LocalRunner().make_tool(make_turn()[0], RESEARCH_PROFILE)
    assert tool.name == "ask_research_agent"
    assert tool.params_json_schema == {
        "type": "object",
        "properties": {"task": {"type": "string", "description": "要调研的完整任务，自包含，写明想了解什么"}},
        "required": ["task"],
        "additionalProperties": False,
    }


@pytest.mark.parametrize("args_json", ["{}", "not json", '{"task": "  "}'])
async def test_missing_task_is_reported_without_starting_the_nested_loop(monkeypatch, args_json):
    gateway = _FakeGateway()
    install(monkeypatch, gateway)
    tool = LocalRunner().make_tool(make_turn()[0], RESEARCH_PROFILE)

    assert await tool.on_invoke_tool(parent_ctx("p1", ""), args_json) == (
        "没有收到要交给调研子 agent的任务（参数 task）。请补上后再调用。"
    )
    assert gateway.requests == []
