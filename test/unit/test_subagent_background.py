#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""单元测试：子 agent 非阻塞后台执行、会话级运行时、自动唤醒、独立停止与落库屏障。"""

import asyncio
import inspect
import json
from types import SimpleNamespace

import httpx
import pytest
from agents import RunItemStreamEvent, set_tracing_disabled
from agents.tool_context import ToolContext

from api.routes.v1.sessions import _build_segments, _to_message_item
from db.mongodb.models.agent_message import AgentMessage, SubagentRecordEntry, ToolCallEntry
from db.mongodb.repositories.agent_message_repo import AgentMessageRepository
from src.runtime import agent_loop
from src.runtime.agent_loop import SessionState
from src.runtime.knowledge_scope import KnowledgeScope
from src.runtime.session_runtime import SessionRuntime, SessionRuntimeRegistry
from src.runtime.ws_protocol import ClientFrameType, parse_client_frame
from src.subagent.guardrails import SubagentLimits
from src.subagent import local
from src.subagent.knowledge import runner as knowledge_runner_mod
from src.subagent.knowledge.client import AksChatTurnClient
from src.tools.builtin.web_search import web_search
from test.unit.test_subagent_local import (
    _FakeGateway,
    _text_turn,
    _tool_call_turn,
    install as install_local,
)

set_tracing_disabled(True)


def cite(alias, file_name):
    return {
        "alias": alias,
        "file_name": file_name,
        "page_index": 2,
        "section_title": "2.3 架构",
        "chunk_id": f"ck-{file_name}-{alias}",
    }


def sse(*frames):
    return "".join(f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n" for name, data in frames)


class _Item:
    def __init__(self, **raw):
        self.raw_item = SimpleNamespace(**raw)


class _QueueScriptedRunner:
    """支持多轮脚本队列的假 Runner，每调一次 run_streamed 弹出一段脚本。"""

    turn_scripts = []
    seen_inputs = []

    @classmethod
    def reset(cls, *scripts):
        cls.turn_scripts = list(scripts)
        cls.seen_inputs = []

    @classmethod
    def run_streamed(cls, agent, input_items, context=None, max_turns=None, hooks=None):
        cls.seen_inputs.append(input_items)
        script = cls.turn_scripts.pop(0)
        return _ScriptedRun(agent, input_items, context, script, hooks)


class _ScriptedRun:
    def __init__(self, agent, input_items, context, script, hooks=None):
        self.agent = agent
        self.input_items = input_items
        self.context = context
        self.script = script  # list of (text, calls[, gate_event])
        self.hooks = hooks
        self.items = []
        self.context_wrapper = SimpleNamespace(usage=None)

    async def _run_tool(self, call_id, name, args):
        tool = next(t for t in self.agent.tools if t.name == name)
        ctx = ToolContext(context=self.context, tool_name=name, tool_call_id=call_id, tool_arguments=args)
        item = _Item(call_id=call_id, name=name, arguments=args)
        if self.hooks is not None:
            await self.hooks.on_tool_start(ctx, self.agent, item)
        try:
            return await tool.on_invoke_tool(ctx, args)
        finally:
            if self.hooks is not None:
                await self.hooks.on_tool_end(ctx, self.agent, item, None)

    async def stream_events(self):
        for step in self.script:
            text, calls = step[0], step[1]
            gate = step[2] if len(step) > 2 else None
            if gate is not None:
                await gate.wait()
            if text:
                self.items.append({"type": "message", "role": "assistant", "content": text})
                yield RunItemStreamEvent(
                    name="message_output_created",
                    item=_Item(content=[SimpleNamespace(text=text)]),
                )
            for call_id, name, args in calls:
                self.items.append({"type": "function_call", "call_id": call_id, "name": name, "arguments": args})
                yield RunItemStreamEvent(
                    name="tool_called",
                    item=_Item(call_id=call_id, name=name, arguments=args),
                )
            if calls:
                outputs = await asyncio.gather(*(self._run_tool(*c) for c in calls))
                for (call_id, _, _), output in zip(calls, outputs):
                    self.items.append({"type": "function_call_output", "call_id": call_id, "output": output})
                    yield RunItemStreamEvent(
                        name="tool_output",
                        item=_Item(call_id=call_id, output=output),
                    )

    def to_input_list(self):
        first = (
            [{"role": "user", "content": self.input_items}]
            if isinstance(self.input_items, str)
            else list(self.input_items)
        )
        return first + self.items


@pytest.fixture
def env(monkeypatch):
    """装配假 Runner + 可控异步假 AKS"""
    state = SimpleNamespace(aks_handlers=[], persisted_turns=[], patched=[])

    async def handler(request):
        fn = state.aks_handlers.pop(0)
        res = fn(request)
        return await res if inspect.isawaitable(res) else res

    monkeypatch.setattr(agent_loop, "Runner", _QueueScriptedRunner)
    monkeypatch.setattr(agent_loop, "get_chat_model", lambda model=None: None)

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


async def wait_until(pred, timeout=3.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if pred():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("wait_until timed out")


def make_runtime(env, *, session_id="s-bg", user_id="u-1", persist_gate=None):
    frames = []

    async def send(frame):
        frames.append(frame)

    async def persist_turn(record):
        if persist_gate is not None:
            await persist_gate.wait()
        env.persisted_turns.append(("turn", record))

    async def persist_patch(sid, call_id, record, time_ms, updater):
        env.patched.append((sid, call_id, record, time_ms))

    rt = SessionRuntime(
        SessionState(session_id=session_id, user_id=user_id),
        auth_token="tok-1",
        persist_turn_fn=persist_turn,
        persist_patch_fn=persist_patch,
    )
    rt.subscribe(send)
    return rt, frames, send


# ---------------------------------------------------------------------------
# 核心场景：非阻塞派发 → 期间自由对话 → 完成后自动唤醒汇报
# ---------------------------------------------------------------------------


async def test_background_dispatch_does_not_block_main_chat_and_auto_wakes_up(env):
    release_aks = asyncio.Event()

    async def slow_aks(_req):
        await release_aks.wait()
        body = sse(
            ("phase", {"value": "thinking"}),
            ("tool_call.started", {"id": "t1", "name": "search_knowledge_base"}),
            ("tool_call.completed", {"id": "t1", "name": "search_knowledge_base", "args": {"query_text": "FastSegFormer"}, "result_brief": "命中 5 段", "items_added": 5, "time_ms": 300}),
            ("result", {"answer": "FastSegFormer 用 PoolFormer 骨干[c1]。", "citations": [cite("c1", "FastSegFormer.pdf")], "stats": {"rounds": 2, "tool_calls": 1}, "usage": {"total_tokens": 5000}}),
        )
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    env.aks_handlers = [slow_aks]
    call_k = ("p1", "ask_knowledge_agent", json.dumps({"question": "FastSegFormer 网络结构"}, ensure_ascii=False))
    _QueueScriptedRunner.reset(
        # Turn 1：派发知识子智能体后立即回复并结束
        [("", [call_k]), ("已派后台去查 FastSegFormer，查完会自动告诉你。", [])],
        # Turn 2：后台还没跑完时用户继续发消息，主对话完全不阻塞
        [("1+1 等于 2。", [])],
        # Turn 3（自动唤醒）：收到系统通知后整理汇报并保留 [c1]
        [("后台查好了：FastSegFormer 用 PoolFormer 骨干[c1]。", [])],
    )

    rt, frames, _ = make_runtime(env)

    # 1. 发起 Turn 1，立刻完成而不等 release_aks
    assert await rt.start_user_turn(message="帮我查 FastSegFormer") is True
    await wait_until(lambda: any(f["type"] == "turn.done" for f in frames))
    assert not release_aks.is_set(), "Turn 1 在后台任务完成前就已结束"
    assert not rt.is_turn_running(), "主对话已解锁"
    assert rt.bg_manager.has_running(), "子智能体仍在后台跑"
    assert not any(f["type"] == "subagent.done" for f in frames), "派发轮结束时不发 subagent.done"
    assert any(f["type"] == "subagent.started" and "started_at" in f["data"] and f["data"]["session_id"] == "s-bg" for f in frames)

    await wait_until(lambda: len(env.persisted_turns) == 1)
    t1_record = env.persisted_turns[0][1]
    assert t1_record.trigger == "user"
    assert t1_record.tool_calls[0]["subagent"]["status"] == "running"

    # 2. 后台仍在跑，用户立刻发 Turn 2 聊别的事
    assert await rt.start_user_turn(message="1+1 等于几") is True
    await wait_until(lambda: sum(1 for f in frames if f["type"] == "turn.done") == 2)
    # Turn 2 的 LLM 输入尾部带着 [后台任务状态]，但展示清洗会剥掉
    t2_input = _QueueScriptedRunner.seen_inputs[1][-1]
    assert "[后台任务状态]" in t2_input["content"] and "task_id=p1" in t2_input["content"]
    assert AgentMessageRepository._user_text(t2_input) == "1+1 等于几"

    # 3. 放行后台知识子任务 → 广播 progress/done + 原子回写 DB + 自动触发唤醒 Turn 3
    release_aks.set()
    await wait_until(lambda: sum(1 for f in frames if f["type"] == "turn.done") == 3)
    await wait_until(lambda: len(env.patched) == 1 and len(env.persisted_turns) == 3)

    # 检查 subagent.done 与回写
    (sub_done,) = [f["data"] for f in frames if f["type"] == "subagent.done"]
    assert sub_done["id"] == "p1" and sub_done["status"] == "done" and sub_done["session_id"] == "s-bg"
    assert env.patched[0][1] == "p1" and env.patched[0][2]["status"] == "done"

    # 检查自动唤醒 turn.started 与单条 assistant 落库结构
    wakeup_starts = [f["data"] for f in frames if f["type"] == "turn.started" and f["data"]["trigger"] == "subagent"]
    assert wakeup_starts == [{"session_id": "s-bg", "trigger": "subagent", "subagent_ids": ["p1"]}]
    t3_record = env.persisted_turns[2][1]
    assert t3_record.trigger == "subagent"
    assert t3_record.citations == [cite("c1", "FastSegFormer.pdf")]
    assert t3_record.assistant_items[0]["role"] == "user", "LLM 上下文保留系统通知 user item"
    assert "[系统通知：以下后台任务已结束" in t3_record.assistant_items[0]["content"]
    # 回放 _build_segments 自动忽略其中的 role=user 通知项，不产生假用户气泡
    fake_row = SimpleNamespace(role="assistant", items=t3_record.assistant_items, content=t3_record.assistant_content)
    assert _build_segments(fake_row) == [{"kind": "text", "id": "msg-1", "final": True}]
    await rt.shutdown()


# ---------------------------------------------------------------------------
# 并发任务在主对话忙时完成 → 合并成一轮唤醒
# ---------------------------------------------------------------------------


async def test_multiple_completions_during_busy_turn_coalesce_into_one_wakeup(env):
    gate_aks = asyncio.Event()
    gate_turn2 = asyncio.Event()

    async def aks_reply(label, filename):
        await gate_aks.wait()
        body = sse(("result", {"answer": f"{label}结论[c1]", "citations": [cite("c1", filename)], "stats": {}, "usage": {}}))
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    env.aks_handlers = [
        lambda _r: aks_reply("A", "A.pdf"),
        lambda _r: aks_reply("B", "B.pdf"),
    ]
    c1 = ("p1", "ask_knowledge_agent", json.dumps({"question": "查 A"}, ensure_ascii=False))
    c2 = ("p2", "ask_knowledge_agent", json.dumps({"question": "查 B"}, ensure_ascii=False))
    _QueueScriptedRunner.reset(
        [("", [c1, c2]), ("已同时派两路后台去查。", [])],
        [("好的，先回你这句。", [], gate_turn2)],
        [("两路结果都回来了，合并汇报如上。", [])],  # 不写 [cN] 也能靠 seed_citations 兜底
    )

    rt, frames, _ = make_runtime(env)
    assert await rt.start_user_turn(message="同时查 A 和 B") is True
    await wait_until(lambda: sum(1 for f in frames if f["type"] == "turn.done") == 1)

    # 开 Turn 2 卡住主对话，然后同时放行两个后台子任务
    assert await rt.start_user_turn(message="先聊句别的") is True
    await asyncio.sleep(0.02)
    gate_aks.set()
    await wait_until(lambda: sum(1 for f in frames if f["type"] == "subagent.done") == 2)
    assert sum(1 for f in frames if f["type"] == "turn.started" and f["data"]["trigger"] == "subagent") == 0, "主对话正忙，先排队不打断"

    # 放行 Turn 2 → 立刻合并成 1 轮唤醒
    gate_turn2.set()
    await wait_until(lambda: sum(1 for f in frames if f["type"] == "turn.done") == 3)
    await asyncio.sleep(0.05)

    wakeups = [f["data"] for f in frames if f["type"] == "turn.started" and f["data"]["trigger"] == "subagent"]
    assert len(wakeups) == 1 and set(wakeups[0]["subagent_ids"]) == {"p1", "p2"}
    # 唤醒正文未显式写 [cN]，seed_citations 兜底带回两条且编号连续 c1/c2
    last_msg_done = [f["data"] for f in frames if f["type"] == "message.done"][-1]
    assert [c["alias"] for c in last_msg_done["citations"]] == ["c1", "c2"]
    await rt.shutdown()


# ---------------------------------------------------------------------------
# 独立停止单个子智能体 vs 停止主对话
# ---------------------------------------------------------------------------


async def test_stop_single_subagent_and_stop_main_turn_are_decoupled(env):
    never = asyncio.Event()
    gate_turn2 = asyncio.Event()

    async def hang(_req):
        await never.wait()

    env.aks_handlers = [hang, hang]
    c1 = ("p1", "ask_knowledge_agent", json.dumps({"question": "任务一"}, ensure_ascii=False))
    c2 = ("p2", "ask_knowledge_agent", json.dumps({"question": "任务二"}, ensure_ascii=False))
    _QueueScriptedRunner.reset(
        [("", [c1, c2]), ("两个都派下去了。", [])],
        [("永远等不完的主回复", [], gate_turn2)],
        [("知道了，任务一已停，任务二还在跑。", [])],
    )

    rt, frames, _ = make_runtime(env)
    await rt.start_user_turn(message="派两个任务")
    await wait_until(lambda: sum(1 for f in frames if f["type"] == "turn.done") == 1)

    # 1. 只停 p1：广播 cancelled、不触发唤醒、不影响 p2
    assert rt.stop_subagent("p1") is True
    await wait_until(lambda: any(f["type"] == "subagent.done" and f["data"]["id"] == "p1" for f in frames))
    (p1_done,) = [f["data"] for f in frames if f["type"] == "subagent.done" and f["data"]["id"] == "p1"]
    assert p1_done["status"] == "cancelled"
    await asyncio.sleep(0.05)
    assert not any(f["type"] == "turn.started" and f["data"]["trigger"] == "subagent" for f in frames), "手动停止不触发唤醒"
    assert [r.call_id for r in rt.bg_manager.running_runs()] == ["p2"], "p2 不受影响继续运行"

    # 2. 主对话停主 turn：只取消 Turn 2，不杀后台 p2
    await rt.start_user_turn(message="说个长故事")
    await asyncio.sleep(0.02)
    assert rt.stop_main_turn() is True
    await wait_until(lambda: any(f["type"] == "error" and f["data"].get("cancelled") for f in frames))
    assert [r.call_id for r in rt.bg_manager.running_runs()] == ["p2"], "主 turn 被停止时 p2 依然在后台跑"

    # 3. 下一轮用户发消息，LLM 收到 p1 已手动停止 + p2 仍在运行的注记
    await rt.start_user_turn(message="现在啥状态？")
    await wait_until(lambda: sum(1 for f in frames if f["type"] == "turn.done") == 2)
    last_input = _QueueScriptedRunner.seen_inputs[-1][-1]["content"]
    assert "已被用户手动停止的后台任务" in last_input and "p1" in last_input
    assert "当前仍在后台运行的任务" in last_input and "p2" in last_input
    await rt.shutdown()


# ---------------------------------------------------------------------------
# 落库屏障：极快后台任务不会抢在 insert_turn 之前 patch
# ---------------------------------------------------------------------------


async def test_persist_barrier_orders_turn_insert_before_subagent_patch(env):
    order = []
    allow_persist = asyncio.Event()

    async def fast_aks(_req):
        body = sse(("result", {"answer": "秒回结论", "citations": [], "stats": {}, "usage": {}}))
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    env.aks_handlers = [fast_aks]
    c1 = ("p1", "ask_knowledge_agent", json.dumps({"question": "快问"}, ensure_ascii=False))
    _QueueScriptedRunner.reset(
        [("", [c1]), ("已派后台。", [])],
        [("秒回结论已整理。", [])],
    )

    frames = []

    async def send(f):
        frames.append(f)

    async def persist_turn(rec):
        if rec.trigger == "user":
            await allow_persist.wait()
        order.append(("insert", rec.trigger))

    async def persist_patch(sid, cid, rec, time_ms, updater):
        order.append(("patch", cid, rec["status"]))

    rt = SessionRuntime(
        SessionState(session_id="s-fast", user_id="u-1"),
        persist_turn_fn=persist_turn,
        persist_patch_fn=persist_patch,
    )
    rt.subscribe(send)
    await rt.start_user_turn(message="快问")

    await wait_until(lambda: any(f["type"] == "subagent.done" for f in frames))
    await asyncio.sleep(0.05)
    assert order == [], "insert_turn 还没落完前，patch 必须等待屏障"

    allow_persist.set()
    await wait_until(lambda: ("patch", "p1", "done") in order)
    assert order.index(("insert", "user")) < order.index(("patch", "p1", "done"))
    await rt.shutdown()


# ---------------------------------------------------------------------------
# 额度超限 / 后台失败 / 调研子 agent 后台运行
# ---------------------------------------------------------------------------


async def test_quota_rejected_in_background_mode_does_not_spawn_or_wakeup(env, monkeypatch):
    monkeypatch.setattr(agent_loop, "get_limits", lambda: SubagentLimits(max_per_session=1))
    c1 = ("p1", "ask_knowledge_agent", json.dumps({"question": "超额问题"}, ensure_ascii=False))
    _QueueScriptedRunner.reset([("", [c1]), ("次数已用完。", [])])

    rt, frames, _ = make_runtime(env)
    rt.session.spawn_count = 1
    await rt.start_user_turn(message="再查一次")
    await wait_until(lambda: any(f["type"] == "turn.done" for f in frames))
    await wait_until(lambda: any(f["type"] == "subagent.done" for f in frames))

    (sub,) = [f["data"] for f in frames if f["type"] == "subagent.done"]
    assert sub["status"] == "rejected"
    assert not rt.bg_manager.has_running()
    await asyncio.sleep(0.05)
    assert not any(f["type"] == "turn.started" and f["data"]["trigger"] == "subagent" for f in frames)
    await rt.shutdown()


async def test_background_failure_carries_error_and_wakes_up_honestly(env):
    env.aks_handlers = [lambda _req: httpx.Response(503, text="upstream down")]
    c1 = ("p1", "ask_knowledge_agent", json.dumps({"question": "会失败的问题"}, ensure_ascii=False))
    _QueueScriptedRunner.reset(
        [("", [c1]), ("已派后台。", [])],
        [("知识库暂时不可用，没查到。", [])],
    )

    rt, frames, _ = make_runtime(env)
    await rt.start_user_turn(message="查一下")
    await wait_until(lambda: sum(1 for f in frames if f["type"] == "turn.done") == 2)

    (sub,) = [f["data"] for f in frames if f["type"] == "subagent.done"]
    assert sub["status"] == "failed" and "503" in sub.get("error", "")
    await rt.shutdown()


@pytest.mark.parametrize("background", [False, True])
async def test_search_sources_survive_summary_truncation_and_replay(env, monkeypatch, background):
    sources = [{"url": f"https://example.org/{i}", "title": f"Page {i}"} for i in range(6)]

    async def search(self, **kwargs):
        return {"results": [{**s, "content": "x" * 400} for s in [*sources, sources[0]]]}

    monkeypatch.setattr("tavily.AsyncTavilyClient.search", search)
    monkeypatch.setattr("src.tools.builtin.web_search.get_env_manager",
                        lambda: SimpleNamespace(get_tavily_api_key=lambda: "fixture"))
    if background:
        gateway = _FakeGateway(_tool_call_turn("search", "test"), _text_turn("research"))
        monkeypatch.setattr(local, "get_chat_model", lambda model=None: gateway.model())
        monkeypatch.setattr(local, "build_homepage_tools", lambda: [web_search])
        call = ("r1", "ask_research_agent", '{"task":"test"}')
        _QueueScriptedRunner.reset([("", [call]), ("dispatched", [])], [("report", [])])
    else:
        call = ("w1", "web_search", '{"query":"test","max_results":7}')
        _QueueScriptedRunner.reset([("", [call]), ("report", [])])

    rt, frames, _ = make_runtime(env)
    try:
        await rt.start_user_turn(message="search")
        await wait_until(lambda: len(env.persisted_turns) == (2 if background else 1))
        replies = [f["data"] for f in frames if f["type"] == "message.done"]
        if background:
            assert "web_sources" not in replies[0]
            sub = next(f["data"] for f in frames if f["type"] == "subagent.done")
            assert SubagentRecordEntry(**sub).web_sources == sources
        assert replies[-1]["web_sources"] == sources
        assert env.persisted_turns[-1][1].web_sources == sources
    finally:
        await rt.shutdown()


async def test_local_research_subagent_runs_detached_in_background(env, monkeypatch):
    install_local(
        monkeypatch,
        _FakeGateway(_tool_call_turn("call_w", "FastSegFormer 基准"), _text_turn("公开评测：89.33% mIoU")),
    )
    c1 = ("r1", "ask_research_agent", json.dumps({"task": "调研 FastSegFormer 评测"}, ensure_ascii=False))
    _QueueScriptedRunner.reset(
        [("", [c1]), ("已派后台联网调研。", [])],
        [("调研回来了：公开评测 89.33% mIoU。", [])],
    )

    rt, frames, _ = make_runtime(env)
    await rt.start_user_turn(message="联网调研 FastSegFormer")
    await wait_until(lambda: sum(1 for f in frames if f["type"] == "turn.done") == 2)

    (sub,) = [f["data"] for f in frames if f["type"] == "subagent.done"]
    assert sub["id"] == "r1" and sub["status"] == "done"
    assert sub["answer"] == "公开评测：89.33% mIoU"
    assert sub["stats"]["tool_calls"] == 1 and sub["stats"].get("tokens", 0) > 0
    await rt.shutdown()


# ---------------------------------------------------------------------------
# WS 断连不杀任务 + 重连恢复 + HTTP 回放叠加 / 重启降级 + 删除/清空清理
# ---------------------------------------------------------------------------


async def test_disconnect_keeps_task_alive_and_replay_overlay_and_teardown(env):
    never = asyncio.Event()

    async def hang(_req):
        await never.wait()

    env.aks_handlers = [hang]
    c1 = ("p1", "ask_knowledge_agent", json.dumps({"question": "长任务"}, ensure_ascii=False))
    _QueueScriptedRunner.reset([("", [c1]), ("后台跑着呢。", [])])

    reg = SessionRuntimeRegistry()
    rt, frames, send = make_runtime(env, session_id="s-live")
    reg._runtimes["s-live"] = rt

    await rt.start_user_turn(message="跑个长任务")
    await wait_until(lambda: any(f["type"] == "turn.done" for f in frames))

    # 模拟 WS 断连：只取消订阅，后台任务继续运行
    rt.unsubscribe(send)
    assert rt.bg_manager.has_running()

    # 模拟重连 session.subscribe → state_payload 返回正在运行的快照
    state = rt.state_payload()
    assert state["session_id"] == "s-live" and state["turn_running"] is False
    assert len(state["subagents"]) == 1 and state["subagents"][0]["id"] == "p1"
    assert state["subagents"][0]["status"] == "running" and state["subagents"][0]["started_at"] > 0

    # HTTP 回放叠加：内存里有 → 保持 running；另一会话无内存态（重启后）→ 降级 cancelled
    row_live = [{"tool_calls": [{"id": "p1", "subagent": {"name": "ask_knowledge_agent", "status": "running", "steps": []}}]}]
    overlaid = reg.overlay_replay("s-live", row_live)
    assert overlaid[0]["tool_calls"][0]["subagent"]["status"] == "running"

    row_orphan = [{"tool_calls": [{"id": "p9", "subagent": {"name": "ask_knowledge_agent", "status": "running", "steps": []}}]}]
    downgraded = reg.overlay_replay("s-restarted", row_orphan)
    assert downgraded[0]["tool_calls"][0]["subagent"]["status"] == "cancelled"

    # 删除会话 → 静默取消后台任务并移除注册表
    await reg.close_session("s-live")
    assert reg.get("s-live") is None
    assert not rt.bg_manager.has_running()


def test_ws_protocol_and_models_support_new_frames_and_statuses():
    assert parse_client_frame(json.dumps({"type": "session.subscribe", "data": {"session_id": "s1"}})) == {
        "type": ClientFrameType.SESSION_SUBSCRIBE,
        "data": {"session_id": "s1"},
    }
    assert parse_client_frame(json.dumps({"type": "subagent.stop", "data": {"session_id": "s1", "id": "p1"}})) == {
        "type": ClientFrameType.SUBAGENT_STOP,
        "data": {"session_id": "s1", "id": "p1"},
    }
    entry = SubagentRecordEntry(name="ask_knowledge_agent", question="q", status="running", started_at=123456)
    assert entry.status == "running" and entry.started_at == 123456
    cancelled = SubagentRecordEntry(name="ask_knowledge_agent", question="q", status="cancelled")
    assert cancelled.status == "cancelled"
    assert "trigger" in AgentMessage.model_fields
    row = SimpleNamespace(
        id="agentmsg_1", session_id="s1", role="assistant", trigger="subagent", content="汇报",
        thinking=None, thinking_ms=None, tool_calls=[ToolCallEntry(id="p1", name="ask_knowledge_agent", subagent=entry)],
        usage=None, attachments=[], finish_reason="stop", create_time=None, items=[], citations=[],
    )
    item = _to_message_item(row)
    assert item["trigger"] == "subagent" and item["tool_calls"][0]["subagent"]["status"] == "running"


# ---------------------------------------------------------------------------
# 唤醒回复的优先级低于用户：抢占 / 手动停掉 / stop 后紧接着发言
# ---------------------------------------------------------------------------


def _fast_result(label, filename):
    body = sse(("result", {"answer": f"{label}[c1]", "citations": [cite("c1", filename)], "stats": {}, "usage": {}}))
    return lambda _req: httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})


def _wakeup_starts(frames):
    return [f["data"] for f in frames if f["type"] == "turn.started" and f["data"]["trigger"] == "subagent"]


@pytest.mark.parametrize("raw", [
    {}, {"mode": "unknown"}, {"mode": "selected"}, {"mode": "selected", "knowledge_base_ids": []},
    {"mode": "selected", "knowledge_base_ids": ["a", " "]},
    {"mode": "off", "knowledge_base_ids": ["a"]}, {"mode": "auto", "knowledge_base_ids": []},
])
def test_invalid_knowledge_scope_is_not_auto(raw):
    """AC-P1-01: invalid selections must never become unrestricted AKS requests."""
    with pytest.raises(ValueError):
        KnowledgeScope.model_validate(raw)


async def test_inline_knowledge_position_and_snapshot(env):
    """AC-P2-01/02/03: original interleaving, not an appended list or a model-selected scope."""
    raw = r"根据 [@A\[1\]](kb://team/file/a) 检查 [@B](kb://public/folder/b)，再对照 [@C](kb://team/file/a)"
    requests = []

    def aks(req):
        assert req.url.path == "/api/chat/turns/scoped"
        requests.append(json.loads(req.content))
        return _fast_result("A", "A.pdf")(req)

    env.aks_handlers = [aks]
    call = ("p1", "ask_knowledge_agent", json.dumps({"question": "rewrite"}))
    _QueueScriptedRunner.reset([("", [call]), ("started", [])], [("A[c1]", [])])
    rt, frames, _ = make_runtime(env)
    try:
        await rt.start_user_turn(message=raw)
        await wait_until(lambda: len(env.persisted_turns) == 2)
        assert requests == [{"query": raw, "knowledge_base_ids": ["team", "public"], "inline_knowledge": True}]
        assert env.persisted_turns[0][1].user_item["content"] == raw
        assert _QueueScriptedRunner.seen_inputs[0] == raw
        assert rt.state_payload()["knowledge_scope"] == {"mode": "auto"}
    finally:
        await rt.shutdown()


@pytest.mark.parametrize("answer", ["无依据", "错误来源[c4]", "证据[c1]", "证据[c1]\n\n额外推测"])
async def test_evidence_only(env, answer, monkeypatch):
    """AC-P2-06: no unrelated chat history, no external tools or unvalidated streamed answer."""
    scope = KnowledgeScope(mode="selected", knowledge_base_ids=("team",), strict=True)
    requests = []

    def aks(req):
        requests.append(json.loads(req.content))
        citation = {**cite("c1", "a.pdf"), "knowledge_base_id": "team"}
        return httpx.Response(200, text=sse(("result", {"answer": answer, "citations": [citation]})))

    async def review(agent, items, *, context, max_turns):
        assert [t.name for t in agent.tools] == ["code_execute"]
        assert context.session_id == context.auth_token == ""
        assert len(items) == 2 and items[0] == {"role": "user", "content": "查资料"}
        return SimpleNamespace(final_output=answer)

    monkeypatch.setattr(_QueueScriptedRunner, "run", staticmethod(review), raising=False)

    env.aks_handlers = [aks]
    rt, frames, _ = make_runtime(env)
    try:
        await rt.start_user_turn(message="查资料", knowledge_scope=scope)
        await wait_until(lambda: len(env.persisted_turns) == 1)
        assert requests == [{"query": "查资料", "knowledge_base_ids": ["team"], "strict": True}]
        text = "".join(f["data"]["text"] for f in frames if f["type"] == "content.delta")
        assert text == env.persisted_turns[0][1].assistant_content
        if answer == "证据[c1]":
            assert text == answer
        else:
            assert answer not in text and "资料不足" in text
    finally:
        await rt.shutdown()


def test_inline_constraints():
    ref = "[@A](kb://team/file/a)"
    for scope in [KnowledgeScope(mode="off"), KnowledgeScope(mode="selected", knowledge_base_ids=("other",))]:
        with pytest.raises(ValueError):
            scope.inline_ids(ref)
    with pytest.raises(ValueError):
        KnowledgeScope(mode="auto").inline_ids(ref + "[@B](kb://other/file/)")
    with pytest.raises(ValueError):
        KnowledgeScope(mode="auto", strict=True).inline_ids("no refs")
    with pytest.raises(ValueError):
        KnowledgeScope(mode="off", strict=True)


async def test_selected_knowledge_then_off_during_background_run(env, monkeypatch):
    """AC-P1-02: the task retains its selection; the next turn has no knowledge tool."""
    requests, tools = [], []
    release = asyncio.Event()

    async def aks(req):
        requests.append(json.loads(req.content))
        await release.wait()
        return _fast_result("A", "A.pdf")(req)

    original = _QueueScriptedRunner.run_streamed

    def capture(agent, *args, **kwargs):
        tools.append({t.name for t in agent.tools})
        return original(agent, *args, **kwargs)

    monkeypatch.setattr(_QueueScriptedRunner, "run_streamed", staticmethod(capture))
    env.aks_handlers = [aks]
    call = ("p1", "ask_knowledge_agent", json.dumps({"question": "compare", "knowledge_base_ids": ["C"]}))
    _QueueScriptedRunner.reset([("", [call]), ("started", [])], [("hello", [])], [("A[c1]", [])])
    rt, frames, _ = make_runtime(env)
    raw = {"mode": "selected", "knowledge_base_ids": ["A", "B"]}
    try:
        await rt.start_user_turn(message="compare", knowledge_scope=KnowledgeScope.model_validate(raw))
        assert rt.state_payload()["knowledge_scope"] == raw
        await wait_until(lambda: len(env.persisted_turns) == 1 and bool(requests))
        await rt.start_user_turn(message="hello", knowledge_scope=KnowledgeScope(mode="off"))
        await wait_until(lambda: len(env.persisted_turns) == 2)
        release.set()
        await wait_until(lambda: len(env.persisted_turns) == 3)
        assert requests == [{"query": "compare", "knowledge_base_ids": ["A", "B"]}]
        assert "ask_knowledge_agent" not in tools[1] and "ask_research_agent" in tools[1]
        assert [record.knowledge_scope for _, record in env.persisted_turns] == [raw, {"mode": "off"}, raw]
        assert rt.state_payload()["knowledge_scope"] == {"mode": "off"}
        assert [f["data"]["knowledge_scope"] for f in frames if f["type"] == "turn.started"] == [
            raw, {"mode": "off"}, raw,
        ]
    finally:
        await rt.shutdown()


async def test_user_message_preempts_wakeup_reply_and_the_report_follows_afterwards(env):
    """用户发言撞上自动唤醒回复：抢占它（不拒绝用户），没汇报完的结果在这一轮之后重新汇报"""
    gate_wakeup = asyncio.Event()
    gate_user = asyncio.Event()
    env.aks_handlers = [_fast_result("结论", "A.pdf")]
    c1 = ("p1", "ask_knowledge_agent", json.dumps({"question": "查 A"}, ensure_ascii=False))
    _QueueScriptedRunner.reset(
        [("", [c1]), ("已派后台。", [])],
        [("被用户打断的汇报", [], gate_wakeup)],  # 唤醒轮卡在这里
        [("先回答你这句。", [], gate_user)],  # 用户抢占的这一轮（也卡住，便于中途断言）
        [("后台查好了：结论[c1]。", [])],  # 用户轮结束后重新汇报
    )

    rt, frames, _ = make_runtime(env)
    assert await rt.start_user_turn(message="查 A") is True
    await wait_until(lambda: sum(1 for f in frames if f["type"] == "turn.done") == 1)
    await wait_until(lambda: len(_wakeup_starts(frames)) == 1 and rt._active_turn_trigger == "subagent")

    assert await rt.start_user_turn(message="先聊别的") is True, "不能因为唤醒回复在跑就拒绝用户"
    assert rt._active_turn_trigger == "user", "唤醒轮已取消，当前是用户那一轮"
    assert any(f["type"] == "error" and f["data"].get("cancelled") for f in frames)
    await asyncio.sleep(0.05)
    assert len(_wakeup_starts(frames)) == 1, "用户轮进行中不插播汇报"

    gate_wakeup.set()
    gate_user.set()
    await wait_until(lambda: sum(1 for f in frames if f["type"] == "turn.done") == 3)
    await asyncio.sleep(0.05)
    assert len(_wakeup_starts(frames)) == 2, "用户轮结束后补上那次汇报"
    assert _wakeup_starts(frames)[1]["subagent_ids"] == ["p1"], "汇报的还是原来那个任务的结果"
    last = [f["data"] for f in frames if f["type"] == "message.done"][-1]
    assert [c["alias"] for c in last["citations"]] == ["c1"]
    await rt.shutdown()


async def test_stopping_the_wakeup_reply_keeps_results_for_the_next_user_message(env):
    """用户手动停掉自动汇报：不落库、不再自动重播；结果并入下一次用户发言的上下文（不丢给模型）"""
    gate = asyncio.Event()
    env.aks_handlers = [_fast_result("结论", "A.pdf")]
    c1 = ("p1", "ask_knowledge_agent", json.dumps({"question": "查 A"}, ensure_ascii=False))
    _QueueScriptedRunner.reset(
        [("", [c1]), ("已派后台。", [])],
        [("被用户停掉的汇报", [], gate)],
        [("好的，接着聊。", [])],
    )

    rt, frames, _ = make_runtime(env)
    assert await rt.start_user_turn(message="查 A") is True
    await wait_until(lambda: sum(1 for f in frames if f["type"] == "turn.done") == 1)
    await wait_until(lambda: len(_wakeup_starts(frames)) == 1)

    assert rt.stop_main_turn() is True
    await wait_until(lambda: any(f["type"] == "error" and f["data"].get("cancelled") for f in frames))
    await wait_until(lambda: not rt.is_turn_running())
    await asyncio.sleep(0.05)
    assert len(_wakeup_starts(frames)) == 1, "停掉之后不再自动重播"
    assert len(env.persisted_turns) == 1, "被停掉的唤醒轮不落库"

    assert await rt.start_user_turn(message="继续") is True
    await wait_until(lambda: sum(1 for f in frames if f["type"] == "turn.done") == 2)
    last_input = _QueueScriptedRunner.seen_inputs[-1][-1]
    assert "[后台任务结果]" in last_input["content"] and "结论[c1]" in last_input["content"]
    assert AgentMessageRepository._user_text(last_input) == "继续", "气泡里只有用户原文"
    await asyncio.sleep(0.05)
    assert len(_wakeup_starts(frames)) == 1, "结果已并入上下文，不再另起汇报"
    assert rt.bg_manager.has_running() is False
    await rt.shutdown()


async def test_message_sent_right_after_stop_is_accepted(env):
    """点完停止立刻发下一条：旧轮还在收尾也不能被"a turn is already running"拒绝"""
    gate = asyncio.Event()
    _QueueScriptedRunner.reset([("卡住的长回复", [], gate)], [("好了。", [])])

    rt, frames, _ = make_runtime(env)
    assert await rt.start_user_turn(message="第一条") is True
    await asyncio.sleep(0.02)
    assert rt.stop_main_turn() is True
    assert await rt.start_user_turn(message="第二条") is True
    assert rt.is_turn_running() is True

    gate.set()
    await wait_until(lambda: sum(1 for f in frames if f["type"] == "turn.done") == 1)
    await wait_until(lambda: not rt.is_turn_running())
    # 旧轮的收尾不能把新一轮的登记清掉：最后一条 turn.done 属于第二轮
    #（第一轮被取消、没有推进 history，所以第二轮的输入就是裸字符串）
    assert _QueueScriptedRunner.seen_inputs[-1] == "第二条"
    await rt.shutdown()


def test_replay_overlay_prefers_a_just_finished_record_over_downgrading():
    """任务刚结束、落库回写还没完成的那一小段：回放要给终态，不能降级成「已停止」"""
    rt = SessionRuntime(SessionState(session_id="s-o", user_id="u-1"))
    running = {"name": "ask_knowledge_agent", "question": "q", "status": "running", "steps": []}

    rt.bg_manager._remember_final("p-done", {**running, "status": "done", "answer": "结论"})
    (msg,) = rt.overlay_replay_messages([{"tool_calls": [{"id": "p-done", "subagent": dict(running)}]}])
    assert msg["tool_calls"][0]["subagent"]["status"] == "done"

    # 内存里确实没有（进程重启过）：降级为 cancelled，界面上不留永远转圈的行
    (msg,) = rt.overlay_replay_messages([{"tool_calls": [{"id": "p-ghost", "subagent": dict(running)}]}])
    assert msg["tool_calls"][0]["subagent"]["status"] == "cancelled"

    # 结束态的记录原样不动
    (msg,) = rt.overlay_replay_messages([{"tool_calls": [{"id": "x", "subagent": {**running, "status": "done"}}]}])
    assert msg["tool_calls"][0]["subagent"]["status"] == "done"


def test_display_text_strips_all_injected_blocks():
    """气泡只显示用户原文：存根块 / 后台任务状态 / 后台任务结果 三种注入文本都要剥掉"""
    assert AgentMessageRepository._user_text({"content": "问一下\n\n[后台任务状态]\n- task_id=p1：…"}) == "问一下"
    assert AgentMessageRepository._user_text({"content": "继续\n\n[后台任务结果]\n### 后台任务 p1"}) == "继续"
    assert AgentMessageRepository._user_text({"content": "纯问题"}) == "纯问题"
