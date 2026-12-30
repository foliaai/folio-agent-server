#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""单元测试：run_turn 的子 agent 接线（src/runtime/agent_loop.py）。

做法同 test_external_tools.py：替掉 SDK 的 Runner，回放一段脚本化的"模型输出"。
区别是这里的假运行器会真的执行工具——执行器、桥、引用登记走的都是真实代码，
只有模型和知识系统是假的。
"""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from agents import RunItemStreamEvent, set_tracing_disabled
from agents.tool_context import ToolContext

from api.routes.v1.sessions import _to_message_item
from db.mongodb.models.agent_message import AgentMessage, ToolCallEntry
from db.mongodb.repositories import agent_message_repo
from src.runtime import agent_loop, turn_events
from src.runtime.turn_events import TurnEvents
from src.runtime.ws_protocol import ServerFrameType as Frame
from src.runtime.agent_loop import SessionState, run_turn
from src.subagent import restore_session_state
from src.subagent.guardrails import SubagentLimits
from src.subagent.knowledge import runner as knowledge_runner_mod
from src.subagent.knowledge.client import AksChatTurnClient
from src.tools.registry import ToolDeps, TOOLS_REGISTRY, build_homepage_tools
from test.unit.test_subagent_local import _FakeGateway, _text_turn, _tool_call_turn, install as install_local

set_tracing_disabled(True)

QUESTION = "对比 A、B 两份合同的付款条款"
CALL_KNOWLEDGE = ("p1", "ask_knowledge_agent", json.dumps({"question": QUESTION}, ensure_ascii=False))


def cite(alias, file_name):
    return {"alias": alias, "file_name": file_name, "page_index": 1, "section_title": "1 概述", "chunk_id": f"ck-{file_name}"}


def result(answer, *citations):
    return {
        "answer": answer,
        "citations": list(citations),
        "stats": {"rounds": 2, "tool_calls": 1, "time_ms": 9000.0},
        "usage": {"prompt_tokens": 900, "completion_tokens": 300, "total_tokens": 1200, "cached_tokens": 0},
    }


def sse(*frames):
    return "".join(f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n" for name, data in frames)


def aks_ok(*frames):
    content = sse(*frames)
    return lambda request: httpx.Response(200, text=content, headers={"content-type": "text/event-stream"})


def one_tool_round(citations, answer):
    """假知识系统的一轮：旁白 + 一次检索 + 最终结果"""
    return aks_ok(
        ("phase", {"value": "thinking"}),
        ("note", {"text": "我先查两份合同的付款章节。"}),
        ("tool_call.started", {"index": 0, "id": "t1", "name": "search_knowledge_base"}),
        ("retrieval.progress", {"stage": "searching", "tool_call_id": "t1"}),
        ("tool_call.completed", {"id": "t1", "name": "search_knowledge_base", "args": {"query_text": "付款条款"},
                                 "result_brief": "检索到 8 个片段", "items_added": 8, "time_ms": 1900}),
        ("result", result(answer, *citations)),
    )


# ---------------------------------------------------------------------------
# 假运行器：回放模型的每一步（一段正文 + 若干工具调用），工具调用真的执行
# ---------------------------------------------------------------------------


class _Item:
    """RunItem 的最小替身：run_turn 只读 raw_item 上的字段"""

    def __init__(self, **raw):
        self.raw_item = SimpleNamespace(**raw)


class _ScriptedRunner:
    steps = []
    captured = None
    hooks = None

    @classmethod
    def run_streamed(cls, agent, input_items, context=None, max_turns=None, hooks=None):
        cls.captured = agent
        cls.hooks = hooks
        return _ScriptedRun(agent, input_items, context, cls.steps, hooks)


class _ScriptedRun:
    def __init__(self, agent, input_items, context, steps, hooks=None):
        self.agent, self.input_items, self.context = agent, input_items, context
        self.steps = steps
        self.hooks = hooks
        self.items = []
        self.context_wrapper = SimpleNamespace(usage=None)

    async def _run_tool(self, call_id, name, args):
        tool = next(t for t in self.agent.tools if t.name == name)
        ctx = ToolContext(context=self.context, tool_name=name, tool_call_id=call_id, tool_arguments=args)
        item = _Item(call_id=call_id, name=name, arguments=args)  # 钩子收到的是工具调用项
        hooks = self.hooks
        if hooks is not None:  # 与 SDK 一致：钩子包在工具真正执行的前后
            await hooks.on_tool_start(ctx, self.agent, item)
        try:
            return await tool.on_invoke_tool(ctx, args)
        finally:
            if hooks is not None:
                await hooks.on_tool_end(ctx, self.agent, item, None)

    async def stream_events(self):
        for text, calls in self.steps:
            if text:  # 与 SDK 一致：没有正文的步骤不产生消息项
                self.items.append({"role": "assistant", "content": text})
                yield RunItemStreamEvent(name="message_output_created", item=_Item(content=[SimpleNamespace(text=text)]))
            for call_id, name, args in calls:  # 与 SDK 一致：tool_called 全部先出，再并行执行
                self.items.append({"type": "function_call", "call_id": call_id, "name": name, "arguments": args})
                yield RunItemStreamEvent(name="tool_called", item=_Item(call_id=call_id, name=name, arguments=args))
            outputs = await asyncio.gather(*(self._run_tool(*call) for call in calls))
            for (call_id, _, _), output in zip(calls, outputs):
                self.items.append({"type": "function_call_output", "call_id": call_id, "output": output})
                yield RunItemStreamEvent(name="tool_output", item=_Item(call_id=call_id, output=output))

    def to_input_list(self):
        first = [{"role": "user", "content": self.input_items}] if isinstance(self.input_items, str) else list(self.input_items)
        return first + self.items


@pytest.fixture
def wired(monkeypatch):
    """替掉模型、网关、外部工具；知识系统换成可编排的假的"""
    # This fixture simulates AKS chat SSE, not the container's live Knowledge MCP endpoint.
    monkeypatch.setenv("KNOWLEDGE_PATH", "legacy")
    state = SimpleNamespace(requests=[], responses=[])

    def handler(request):
        state.requests.append(request)
        respond = state.responses.pop(0)
        return respond(request) if callable(respond) else respond

    monkeypatch.setattr(agent_loop, "Runner", _ScriptedRunner)
    monkeypatch.setattr(agent_loop, "get_chat_model", lambda model=None: None)  # Runner 是假的，模型不会被用到

    async def no_external(**kwargs):
        return []

    monkeypatch.setattr(agent_loop, "load_external_tools", no_external)
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        knowledge_runner_mod,
        "AksChatTurnClient",
        lambda **kw: AksChatTurnClient("http://aks.test", transport=transport, **kw),
    )
    return state


async def run(script, session=None):
    """跑一轮；返回 (落库载荷, 发出的帧)"""
    _ScriptedRunner.steps = script
    frames = []

    async def send(frame):
        frames.append(frame)

    record = await run_turn(
        send, session or SessionState(session_id="s"), QUESTION, ToolDeps(user_id="u-alice", auth_token="tok-alice")
    )
    return record, frames


def of_type(frames, name):
    return [f["data"] for f in frames if f["type"] == name]


def done_record(frames, call_id):
    (frame,) = [f["data"] for f in frames if f["type"] == "subagent.done" and f["data"]["id"] == call_id]
    return frame


# ---------------------------------------------------------------------------
# 知识子 agent
# ---------------------------------------------------------------------------


async def test_knowledge_call_frames_citations_and_record(wired):
    wired.responses = [one_tool_round([cite("c1", "A合同.pdf"), cite("c2", "B合同.pdf")], "A 约定 30 天付款[c1]，B 约定 60 天[c2]。")]
    record, frames = await run([
        ("我到知识库里查一下。", [CALL_KNOWLEDGE]),
        ("A 合同约定 30 天内付款，B 合同是 60 天[c1]。", []),
    ])

    # 帧序：中间那条消息的 message.done 在工具调用之前收尾；最后那条在流结束后才发
    assert [f["type"] for f in frames] == [
        "content.delta", "message.done", "tool_call.started", "subagent.started", *["subagent.progress"] * 5,
        "subagent.done", "tool_call.completed", "content.delta", "message.done", "turn.done",
    ]
    assert frames[1]["data"] == {"role": "assistant", "finish_reason": "stop", "time_ms": frames[1]["data"]["time_ms"]}
    assert record.trace == [{"kind": "text", "text": "我到知识库里查一下。"}, {"kind": "tool", "id": "p1"}]
    assert of_type(frames, "tool_call.started") == [{"id": "p1", "name": "ask_knowledge_agent"}]
    assert of_type(frames, "subagent.started") == [{"id": "p1", "name": "ask_knowledge_agent", "task": QUESTION}]
    assert {f["data"]["id"] for f in frames if f["type"] == "subagent.progress"} == {"p1"}
    assert [f["data"].get("phase") for f in frames if f["type"] == "subagent.progress"] == ["thinking", None, None, None, None]

    sub = done_record(frames, "p1")
    assert sub["id"] == "p1" and sub["name"] == "ask_knowledge_agent" and sub["question"] == QUESTION
    assert sub["status"] == "done"
    assert sub["answer"] == "A 约定 30 天付款[c1]，B 约定 60 天[c2]。"
    assert [c["file_name"] for c in sub["citations"]] == ["A合同.pdf", "B合同.pdf"]
    assert [s["kind"] for s in sub["steps"]] == ["note", "tool"]
    assert sub["steps"][1]["status"] == "done" and sub["steps"][1]["items_added"] == 8
    assert {k: sub["stats"][k] for k in ("rounds", "tool_calls", "tokens", "aks_time_ms", "trace_id")} == {
        "rounds": 2,
        "tool_calls": 1,
        "tokens": 1200,
        "aks_time_ms": 9000.0,
        "trace_id": "p1",
    }
    for key in (
        "subagent_queue_ms",
        "aks_client_time_ms",
        "aks_transport_overhead_ms",
        "subagent_result_processing_ms",
        "subagent_dispatch_overhead_ms",
    ):
        assert key in sub["stats"], key

    (completed,) = of_type(frames, "tool_call.completed")
    assert completed["name"] == "ask_knowledge_agent" and completed["id"] == "p1"
    assert completed["result_brief"].startswith("A 约定 30 天付款[c1]，B 约定 60 天[c2]。\n\n【来源】")
    assert "引用了上面的资料时，在对应位置原样保留它的 [cN] 标记。" in completed["result_brief"]

    assert of_type(frames, "message.done")[1]["citations"] == [cite("c1", "A合同.pdf")], "最终回答只带正文里用到的"
    assert "citations" not in of_type(frames, "message.done")[0]

    assert [t.name for t in _ScriptedRunner.captured.tools] == [t.name for t in build_homepage_tools()] + [
        "ask_knowledge_agent", "ask_research_agent",
    ]
    (request,) = wired.requests
    assert request.headers["authorization"] == "Bearer tok-alice"
    assert json.loads(request.content) == {"query": QUESTION}

    (tc,) = record.tool_calls
    assert tc["id"] == "p1" and tc["name"] == "ask_knowledge_agent" and tc["arguments"] == {"question": QUESTION}
    assert tc["subagent"] == {k: v for k, v in sub.items() if k != "id"}, "落库的记录 = subagent.done 帧去掉 id"
    assert record.citations == [cite("c1", "A合同.pdf")]
    assert record.assistant_content == "A 合同约定 30 天内付款，B 合同是 60 天[c1]。"


async def test_final_answer_without_markers_gets_every_citation_of_the_turn(wired):
    wired.responses = [one_tool_round([cite("c1", "A合同.pdf"), cite("c2", "B合同.pdf")], "结论…[c1][c2]")]
    record, frames = await run([("", [CALL_KNOWLEDGE]), ("两份合同的付款条款对比如下：…", [])])

    expected = [cite("c1", "A合同.pdf"), cite("c2", "B合同.pdf")]
    assert of_type(frames, "message.done")[-1]["citations"] == expected, "兜底：正文没带标记时把本轮的引用都给前端"
    assert record.citations == expected


async def test_citations_across_two_calls_in_one_turn(wired):
    wired.responses = [
        one_tool_round([cite("c1", "A合同.pdf")], "…[c1]"),
        one_tool_round([cite("c1", "B合同.pdf")], "…[c1]"),  # 知识系统又从 c1 开始：这里接成 c2
    ]
    record, frames = await run([
        ("", [CALL_KNOWLEDGE]),
        ("先看 A：30 天付款[c1]。再看 B。", [("p2", "ask_knowledge_agent", json.dumps({"question": "B 合同的付款条款"}, ensure_ascii=False))]),
        ("综合来看：A 是 30 天，B 是 60 天[c2]。", []),
    ])

    middle, last = of_type(frames, "message.done")
    assert middle["citations"] == [cite("c1", "A合同.pdf")], "中间那条消息引用到的也随帧下发"
    assert last["citations"] == [cite("c2", "B合同.pdf")]
    assert done_record(frames, "p1")["answer"] == "…[c1]"
    assert done_record(frames, "p2")["answer"] == "…[c2]"
    assert record.citations == [cite("c2", "B合同.pdf")]
    assert [tc["id"] for tc in record.tool_calls] == ["p1", "p2"]


async def test_parallel_calls_get_separate_records_and_continuous_numbering(wired):
    wired.responses = [
        one_tool_round([cite("c1", "A合同.pdf")], "…[c1]"),
        one_tool_round([cite("c1", "B合同.pdf")], "…[c1]"),
    ]
    second = ("p2", "ask_knowledge_agent", json.dumps({"question": "B 合同的付款条款"}, ensure_ascii=False))
    record, frames = await run([("", [CALL_KNOWLEDGE, second]), ("A 与 B 的差别如上[c2]。", [])])

    assert [f["type"] for f in frames][:4] == ["tool_call.started", "subagent.started", "tool_call.started", "subagent.started"]
    assert {f["data"]["id"] for f in frames if f["type"] == "subagent.progress"} == {"p1", "p2"}
    assert [c["file_name"] for c in done_record(frames, "p1")["citations"]] == ["A合同.pdf"]
    assert [c["alias"] for c in done_record(frames, "p2")["citations"]] == ["c2"]
    assert record.citations == [cite("c2", "B合同.pdf")]


async def test_session_quota_rejects_without_calling_knowledge(wired, monkeypatch):
    monkeypatch.setattr(agent_loop, "get_limits", lambda: SubagentLimits(max_per_session=1))
    session = SessionState(session_id="s", spawn_count=1)
    record, frames = await run([("", [CALL_KNOWLEDGE]), ("这次没查成。", [])], session)

    sub = done_record(frames, "p1")
    assert sub["status"] == "rejected" and sub["answer"] == "" and sub["citations"] == [] and sub["steps"] == []
    assert sub["stats"]["time_ms"] < 5000
    (completed,) = of_type(frames, "tool_call.completed")
    assert "次数已用完" in completed["result_brief"]
    assert wired.requests == [] and session.spawn_count == 1
    assert record.citations == [] and record.tool_calls[0]["subagent"]["status"] == "rejected"


async def test_aks_outage_becomes_a_failed_record_and_honest_tool_text(wired):
    wired.responses = [httpx.Response(503, text="upstream unavailable")]
    record, frames = await run([("", [CALL_KNOWLEDGE]), ("知识库暂时不可用，这个问题我没查到。", [])])

    sub = done_record(frames, "p1")
    assert sub["status"] == "failed" and sub["answer"] == "" and sub["steps"] == []
    assert of_type(frames, "tool_call.completed")[0]["result_brief"] == (
        "知识子 agent没能完成：知识系统返回 HTTP 503（upstream unavailable）。请如实告诉用户这一步没有查到，不要编造内容。"
    )
    assert record.tool_calls[0]["subagent"]["status"] == "failed"


async def test_parallel_fast_tool_is_not_stretched_to_the_slow_one(wired):
    """并行的两个工具要等都跑完才一起报结果：耗时必须是各自真正执行的时长"""

    async def slow(request):
        await asyncio.sleep(0.15)
        return aks_ok(("result", result("慢的结论[c1]", cite("c1", "B合同.pdf"))))(request)

    wired.responses = [aks_ok(("result", result("快的结论[c1]", cite("c1", "A合同.pdf")))), slow]
    fast = ("p1", "ask_knowledge_agent", json.dumps({"question": "快的问题"}, ensure_ascii=False))
    slow_call = ("p2", "ask_knowledge_agent", json.dumps({"question": "慢的问题"}, ensure_ascii=False))
    record, frames = await run([("", [fast, slow_call]), ("两个都查到了[c2]。", [])])

    by_id = {d["id"]: d["time_ms"] for d in of_type(frames, "tool_call.completed")}
    assert by_id["p1"] < 120, "快的那个不被慢的那个拖长（0 毫秒也是有效值）"
    assert by_id["p2"] >= 140
    assert [tc["time_ms"] for tc in record.tool_calls] == [by_id["p1"], by_id["p2"]]
    offsets = {d["id"]: d["start_offset_ms"] for d in of_type(frames, "tool_call.completed")}
    for tc in record.tool_calls:
        assert ToolCallEntry(**tc).start_offset_ms == offsets[tc["id"]] >= 0
    assert abs(offsets["p1"] - offsets["p2"]) < by_id["p2"]
    assert done_record(frames, "p1")["stats"]["time_ms"] < 120, "桥记的总耗时与之一致"


async def test_tool_timings_only_record_calls_with_an_id():
    timings = agent_loop._ToolTimings()
    ctx = SimpleNamespace(tool_call_id="p1")
    await timings.on_tool_start(ctx, None, None)
    await asyncio.sleep(0.03)
    await timings.on_tool_end(ctx, None, None, None)
    assert 25 <= timings.ms["p1"] < 5000

    await timings.on_tool_end(SimpleNamespace(tool_call_id="ghost"), None, None, None)  # 没开始过：忽略
    await timings.on_tool_start(SimpleNamespace(tool_call_id=""), None, None)
    await timings.on_tool_end(SimpleNamespace(tool_call_id=""), None, None, None)  # 没有 id：忽略
    assert list(timings.ms) == ["p1"] and timings._t0 == {}


async def test_zero_millisecond_tool_keeps_zero_instead_of_falling_back(wired):
    """瞬时完成的工具：真实耗时 0 毫秒，不能被当成"没记到"而退回事件间隔"""
    wired.responses = [httpx.Response(503, text="down")]  # 不发流、瞬间失败
    _, frames = await run([("", [CALL_KNOWLEDGE]), ("没查到。", [])])
    (completed,) = of_type(frames, "tool_call.completed")
    assert completed["time_ms"] < 500


async def test_stop_during_a_subagent_call_sends_no_done_frame(wired):
    def cancelled(request):
        raise asyncio.CancelledError()

    wired.responses = [cancelled]
    frames = []

    async def send(frame):
        frames.append(frame)

    _ScriptedRunner.steps = [("", [CALL_KNOWLEDGE]), ("不该到这里", [])]
    with pytest.raises(asyncio.CancelledError):
        await run_turn(send, SessionState(session_id="s"), QUESTION, ToolDeps(user_id="u-alice", auth_token="tok"))

    types = [f["type"] for f in frames]
    assert types == ["tool_call.started", "subagent.started"], "停止：没有 subagent.done，界面按'已停止'收尾"


# ---------------------------------------------------------------------------
# 调研子 agent / 回放 / 注册表
# ---------------------------------------------------------------------------


async def test_research_subagent_reports_its_own_tool_calls(wired, monkeypatch):
    install_local(monkeypatch, _FakeGateway(_tool_call_turn("call_a", "FastSegFormer 评价"), _text_turn("调研结论：…")))
    call = ("p1", "ask_research_agent", json.dumps({"task": "调研 FastSegFormer 的公开评价"}, ensure_ascii=False))
    record, frames = await run([("", [call]), ("综合调研：…", [])])

    assert of_type(frames, "subagent.started") == [
        {"id": "p1", "name": "ask_research_agent", "task": "调研 FastSegFormer 的公开评价"}
    ]
    steps = [f["data"]["step"] for f in frames if f["type"] == "subagent.progress"]
    assert [(s.get("id"), s["status"]) for s in steps] == [("call_a", "running"), ("call_a", "done")]
    assert steps[1]["name"] == "web_search" and steps[1]["result_brief"] == "关于「FastSegFormer 评价」的 3 条搜索结果"
    sub = done_record(frames, "p1")
    assert sub["answer"] == "调研结论：…" and sub["citations"] == []
    assert {k: v for k, v in sub["stats"].items() if k != "time_ms"} == {"tool_calls": 1}
    assert of_type(frames, "message.done")[-1].get("citations", []) == []
    assert record.citations == [] and record.tool_calls[0]["subagent"] == {k: v for k, v in sub.items() if k != "id"}
    assert wired.requests == [], "调研子 agent 不经过知识系统"


async def test_restore_session_state(monkeypatch):
    persisted = [[cite("c1", "A.pdf"), cite("c2", "B.pdf")], [cite("c3", "C.pdf")]]

    async def list_citations(session_id, **kw):
        assert session_id == "s-old"
        return persisted

    monkeypatch.setattr(agent_message_repo, "list_citations", list_citations)
    session = SessionState(session_id="s-old")
    items = [
        {"type": "function_call", "call_id": "p1", "name": "ask_knowledge_agent", "arguments": "{}"},
        {"type": "function_call", "call_id": "x1", "name": "web_search", "arguments": "{}"},
        {"type": "function_call", "call_id": "p2", "name": "ask_research_agent", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "p1", "output": "…"},
    ]
    await restore_session_state(session, items)

    assert session.spawn_count == 2, "会话额度接着已有的调用数算"
    assert session.citations.turn_citations() == [], "恢复会话不能把历史来源当作本轮证据"
    assert session.citations.register([cite("c1", "D.pdf")]).items[0]["alias"] == "c4", "编号不回退"


def test_persisted_shapes_survive_the_models():
    subagent = {
        "name": "ask_knowledge_agent", "question": QUESTION, "status": "done",
        "steps": [
            {"kind": "note", "status": "done", "text": "我先查。"},
            {"id": "t1", "kind": "tool", "name": "search_knowledge_base", "status": "done", "items_added": 8, "time_ms": 1900,
             "args": {"query_text": "付款条款"}, "result_brief": "…"},
        ],
        "answer": "…[c1]", "citations": [cite("c1", "A.pdf")], "stats": {"rounds": 2, "tokens": 1200, "time_ms": 9000},
    }
    # Beanie 文档要连库才能实例化：回放接口只读属性，用同形的替身
    row = SimpleNamespace(
        id="agentmsg_1_a", session_id="s", role="assistant", content="…[c1]", trace=[{"kind": "tool", "id": "p1"}], thinking_ms=None,
        tool_calls=[ToolCallEntry(id="p1", name="ask_knowledge_agent", arguments={"question": QUESTION},
                                  result_brief="…", time_ms=9000, subagent=subagent)],
        usage=None, attachments=[], finish_reason="stop", create_time=None, items=[],
        citations=[cite("c1", "A.pdf")],
    )
    assert "citations" in AgentMessage.model_fields, "assistant 行上要有这个字段，否则落库时被静默丢弃"
    item = _to_message_item(row)
    assert item["citations"] == [cite("c1", "A.pdf")]
    assert item["tool_calls"][0]["subagent"] == subagent, "落库模型不丢字段"

    old = SimpleNamespace(**{**vars(row), "id": "agentmsg_1_b", "content": "旧消息", "citations": [],
                             "tool_calls": [ToolCallEntry(id="x", name="web_search", arguments={}, result_brief="r", time_ms=1)]})
    plain = _to_message_item(old)
    assert plain["citations"] == [] and plain["tool_calls"][0]["subagent"] is None, "旧消息向后兼容"


async def test_turn_trace_keeps_published_events_only():
    """AC-AGT-009: discarding an answer leaves surrounding reasoning and tool order intact."""
    frames = []

    async def send(frame):
        frames.append(frame)

    events = TurnEvents(send, strict=False, started=0)
    await events.reasoning("先想")
    await events.reasoning("一下")
    await events.emit(Frame.TOOL_CALL_STARTED, id="p1", name="web_search")
    await events.reasoning("再想")
    await events.emit(Frame.CONTENT_DELTA, text="失效", citations=[{"alias": "c1"}])
    await events.commit("资料不足", [])
    await events.finish(None)
    assert events.trace == [
        {"kind": "thinking", "text": "先想一下"}, {"kind": "tool", "id": "p1"},
        {"kind": "thinking", "text": "再想"},
    ]
    assert events.answer == "资料不足" and events.citations == []
    with pytest.raises(RuntimeError):
        await events.emit(Frame.CONTENT_DELTA, text="late")
    assert frames[-1]["type"] == "turn.done"


async def test_turn_excludes_tool_wait_from_reasoning_time(monkeypatch):
    """AC-AGT-008: separate SDK requests must not include the intervening tool wait."""
    emitted = []

    async def send(frame):
        emitted.append(frame)

    clock = iter([1.0, 1.25, 39.0, 39.5])
    monkeypatch.setattr(turn_events, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    events = TurnEvents(send, strict=True, started=0)
    await events.reasoning("private")
    events.end_thinking()
    await events.emit(Frame.TOOL_CALL_STARTED, id="t", name="search")
    await events.reasoning("private")
    events.end_thinking()
    assert events.thinking_ms == 750
    assert [f["data"] for f in emitted] == [
        {"phase": "thinking"}, {"id": "t", "name": "search"}, {"phase": "thinking"},
    ]
    assert events.trace == [{"kind": "tool", "id": "t"}]


async def test_turn_forwards_both_kinds_of_reasoning_delta():
    """SDK 的思考增量有两种事件，都要变成 thinking.delta：reasoning_content 字段走
    Summary；第三方平台的 reasoning 字段走 ResponseReasoningTextDeltaEvent（默认模型
    deepseek 是后者——漏了它实时就没有思考帧，只有刷新后的回放里有）。"""
    from openai.types.responses import (
        ResponseReasoningSummaryTextDeltaEvent,
        ResponseReasoningTextDeltaEvent,
        ResponseTextDeltaEvent,
    )

    frames: list = []

    async def send(frame):
        frames.append(frame)

    events = TurnEvents(send, strict=False, started=0)
    evidence = SimpleNamespace(denied=False, requires_check=False, has_pending=False,
                               release=lambda text: [{"text": text}])

    async def feed(event):
        await events._delta(event, evidence)

    await feed(ResponseReasoningTextDeltaEvent(delta="想", item_id="r", output_index=0, content_index=0,
                                               sequence_number=1, type="response.reasoning_text.delta"))
    await feed(ResponseReasoningSummaryTextDeltaEvent(delta="再想", item_id="r", output_index=0, summary_index=0,
                                                      sequence_number=2, type="response.reasoning_summary_text.delta"))
    await feed(ResponseTextDeltaEvent(delta="答", item_id="m", output_index=1, content_index=0,
                                      sequence_number=3, type="response.output_text.delta", logprobs=[]))

    assert [(f["type"], f["data"].get("text")) for f in frames] == [
        ("thinking.delta", "想"),
        ("thinking.delta", "再想"),
        ("content.delta", "答"),
    ]
    assert events.trace == [{"kind": "thinking", "text": "想再想"}]
    assert events.thinking_ms is not None, "思考耗时记下了（以前这种模型恒为 None，回放头部没有思考用时）"


def test_tool_registry_no_longer_lists_kb_retrieval():
    names = [m.name for m in TOOLS_REGISTRY]
    assert "kb_retrieval" not in names
    assert names[-2:] == ["ask_knowledge_agent", "ask_research_agent"]
    assert "kb_retrieval" not in [t.name for t in build_homepage_tools()]
