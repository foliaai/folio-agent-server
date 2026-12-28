#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""单元测试：知识子 agent（src/subagent/knowledge/）。

- client：SSE 解析与各类失败（httpx.MockTransport 模拟知识系统，不发真实请求）
- runner：一次调用 = 知识系统跑一轮 → 步骤帧、引用重排、回给父模型的文本
样本取自 docs/子agent设计与实施方案.md §4.3 / §4.4。
"""

import json

import httpx
import pytest

from src.runtime.agent_loop import SessionState
from src.subagent.bridge import SubagentBridge
from src.subagent.guardrails import SubagentLimits
from src.subagent.knowledge import client as client_mod
from src.subagent.knowledge import runner as runner_mod
from src.subagent.knowledge.client import AksChatTurnClient, AksTurnError, AksTurnFailed, _iter_sse
from src.subagent.knowledge.runner import KnowledgeRunner, format_tool_result
from src.subagent.profile import KNOWLEDGE_PROFILE
from src.subagent.runner import TurnContext
from src.tools.registry import ToolDeps

BASE = "http://aks.test"

CITATIONS = [
    {"alias": "c1", "file_name": "FRT075-33F.pdf", "page_index": 4, "section_title": "4.2 付款条款", "chunk_id": "ck1"},
    {"alias": "c2", "file_name": "FRT075-33F.pdf", "page_index": 5, "section_title": "5.1 违约责任", "chunk_id": "ck2"},
]
ANSWER = "A 合同约定 30 天内付款[c1]；逾期按日计违约金[c2]。"
RESULT = {
    "answer": ANSWER,
    "citations": CITATIONS,
    "stats": {"rounds": 2, "tool_calls": 1, "time_ms": 9400.0},
    "usage": {"prompt_tokens": 900, "completion_tokens": 300, "total_tokens": 1200, "cached_tokens": 100},
}
TOOL_DONE = {
    "id": "call_1",
    "name": "search_knowledge_base",
    "args": {"query_text": "合同 付款条款"},
    "result_brief": "检索到 8 个片段",
    "items_added": 8,
    "time_ms": 1900,
    "retrieval_timing": {
        "execution_time_ms": 1800.0,
        "phase_timings": {
            "planning_ms": 100.0,
            "recall_ms": 1200.0,
            "alignment_ms": 200.0,
            "fusion_ms": 50.0,
            "rerank_ms": 250.0,
        },
    },
}


def sse(*frames):
    return "".join(f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n" for name, data in frames)


def sample_frames():
    return [
        ("phase", {"value": "thinking"}),
        ("phase", {"value": "writing"}),
        ("note", {"text": "我先查两份合同的付款章节。"}),
        ("tool_call.started", {"index": 0, "id": "call_1", "name": "search_knowledge_base"}),
        ("retrieval.progress", {"stage": "searching", "tool_call_id": "call_1"}),
        ("tool_call.completed", TOOL_DONE),
        ("result", RESULT),
    ]


def transport_for(respond):
    """把知识系统换成一个假的：respond(request) → httpx.Response；返回 (transport, 收到的请求)"""
    requests = []

    def handler(request):
        requests.append(request)
        return respond(request)

    return httpx.MockTransport(handler), requests


def ok(content, status=200):
    return lambda request: httpx.Response(
        status, text=content, headers={"content-type": "text/event-stream"}
    )


class Ctx:
    """父侧工具调用上下文的最小替身（执行器只用到 tool_call_id）"""

    def __init__(self, call_id):
        self.tool_call_id = call_id


def make_turn():
    frames = []

    async def send(frame):
        frames.append(frame)

    session = SessionState(session_id="s")
    session.citations.begin_turn()
    turn = TurnContext(
        send=send,
        bridge=SubagentBridge(send),
        deps=ToolDeps(user_id="u-alice", auth_token="tok-alice"),
        session=session,
        limits=SubagentLimits(),
    )
    return turn, frames


def install_aks(monkeypatch, respond):
    """执行器里的客户端 → 指向假知识系统（沿用执行器给的 token 等参数）"""
    transport, requests = transport_for(respond)
    monkeypatch.setattr(
        runner_mod, "AksChatTurnClient", lambda **kw: AksChatTurnClient(BASE, transport=transport, **kw)
    )
    return requests


# ---------------------------------------------------------------------------
# client：传输
# ---------------------------------------------------------------------------


async def test_stream_delivers_steps_and_returns_the_result():
    transport, requests = transport_for(ok(sse(*sample_frames())))
    seen = []

    async def on_event(event, data):
        seen.append((event, data))

    result = await AksChatTurnClient(BASE, token="tok-123", transport=transport).stream(
        "对比 A、B 两份合同的付款条款", on_event
    )

    req = requests[0]
    assert req.method == "POST" and str(req.url) == f"{BASE}/api/chat/turns"
    assert req.headers["authorization"] == "Bearer tok-123", "带用户的登录令牌"
    assert json.loads(req.content) == {"query": "对比 A、B 两份合同的付款条款"}, "请求里没有轮数上限和超时参数"
    assert seen == [(name, data) for name, data in sample_frames() if name != "result"], "result 不走回调"
    assert result.answer == ANSWER
    assert result.citations == CITATIONS
    assert result.stats == {"rounds": 2, "tool_calls": 1, "time_ms": 9400.0}
    assert result.usage == {"prompt_tokens": 900, "completion_tokens": 300, "total_tokens": 1200, "cached_tokens": 100}


async def test_no_token_means_no_authorization_header_and_result_fields_tolerate_gaps():
    transport, requests = transport_for(ok(sse(("result", {"answer": "只有回答"}))))
    client = AksChatTurnClient(BASE, transport=transport)

    async def on_event(event, data):
        pass

    result = await client.stream("q", on_event)
    assert "authorization" not in requests[0].headers
    assert (result.answer, result.citations, result.stats, result.usage) == ("只有回答", [], {}, {})


def test_there_is_no_read_timeout():
    """D11：一轮开到知识系统给出 result 或 error 为止，只有客户端断开才会停"""
    assert client_mod.TIMEOUT.read is None
    assert client_mod.TIMEOUT.connect == 10.0


async def test_sse_parser_tolerates_comments_crlf_multiline_data_and_a_missing_final_blank_line():
    async def lines(*items):
        for item in items:
            yield item

    frames = [
        f
        async for f in _iter_sse(
            lines(
                ": ping", "",  # 心跳注释
                "event: phase", 'data: {"value": "writing"}\r', "", "  ", "",
                "event: note", 'data: {"text": "第一行",', 'data: "extra": 1}', "",  # 多行 data 用换行拼起来
                "event: only-name", "",  # 只有事件名没有数据：不产出
                'data: {"value": "tail"}',  # 没有结尾空行、没有 event 名
            )
        )
    ]
    assert frames == [
        ("phase", {"value": "writing"}),
        ("note", {"text": "第一行", "extra": 1}),
        ("message", {"value": "tail"}),
    ]


async def test_error_frame_raises_turn_failed_and_stops_the_stream():
    content = sse(("phase", {"value": "thinking"}), ("error", {"phase": "chat_stream", "error": "模型调用失败"}), ("result", RESULT))
    transport, _ = transport_for(ok(content))
    seen = []

    async def on_event(event, data):
        seen.append(event)

    with pytest.raises(AksTurnFailed) as info:
        await AksChatTurnClient(BASE, transport=transport).stream("q", on_event)
    assert (info.value.phase, info.value.error) == ("chat_stream", "模型调用失败")
    assert info.value.hint == "知识系统在处理时出错（chat_stream: 模型调用失败）"
    assert seen == ["phase"], "出错即收尾，后面的帧不再处理"


@pytest.mark.parametrize(
    "respond, fragment",
    [
        (lambda request: httpx.Response(401, json={"detail": "token expired"}), "知识系统返回 HTTP 401（{\"detail\":\"token expired\"}）"),
        (lambda request: httpx.Response(404, text="Not Found"), "知识系统返回 HTTP 404"),
        (lambda request: httpx.Response(503, text="   "), "知识系统返回 HTTP 503"),
    ],
)
async def test_http_error_status_raises_turn_error(respond, fragment):
    transport, _ = transport_for(respond)

    async def on_event(event, data):
        pass

    with pytest.raises(AksTurnError) as info:
        await AksChatTurnClient(BASE, transport=transport).stream("q", on_event)
    assert info.value.hint.startswith(fragment)


async def test_connection_failure_raises_turn_error():
    def refuse(request):
        raise httpx.ConnectError("Connection refused", request=request)

    transport, _ = transport_for(refuse)

    async def on_event(event, data):
        pass

    with pytest.raises(AksTurnError) as info:
        await AksChatTurnClient(BASE, transport=transport).stream("q", on_event)
    assert info.value.hint == "连不上知识系统（Connection refused）"


@pytest.mark.parametrize(
    "content, hint",
    [
        (sse(("phase", {"value": "thinking"})), "知识系统没有给出结果就结束了"),
        ("event: note\ndata: {not json\n\n", "知识系统发来了无法解析的数据"),
        ('data: "[1, 2]"\n\n', "知识系统发来了无法解析的数据"),
    ],
)
async def test_broken_streams_raise_turn_error(content, hint):
    transport, _ = transport_for(ok(content))

    async def on_event(event, data):
        pass

    with pytest.raises(AksTurnError) as info:
        await AksChatTurnClient(BASE, transport=transport).stream("q", on_event)
    assert info.value.hint == hint



async def test_trace_id_header_and_non_numeric_stats_are_preserved():
    enriched = dict(RESULT)
    enriched["answer_kind"] = "catalog"
    enriched["stats"] = {
        **RESULT["stats"],
        "trace_id": "aks-trace",
        "budget_stop_reason": "max_tool_rounds",
        "retrieval": {"recall_ms_total": 1200.0, "calls": 1},
    }
    transport, requests = transport_for(ok(sse(("result", enriched))))

    async def on_event(event, data):
        pass

    result = await AksChatTurnClient(BASE, transport=transport).stream(
        "q", on_event, trace_id="call_abc",
    )
    assert requests[0].headers["x-trace-id"] == "call_abc"
    assert result.stats["trace_id"] == "aks-trace"
    assert result.stats["budget_stop_reason"] == "max_tool_rounds"
    assert result.stats["retrieval"] == {"recall_ms_total": 1200.0, "calls": 1}
    assert result.answer_kind == "catalog"


# ---------------------------------------------------------------------------
# runner：一次调用
# ---------------------------------------------------------------------------


def test_tool_shape_comes_from_the_profile():
    tool = KnowledgeRunner().make_tool(make_turn()[0])
    assert tool.name == "ask_knowledge_agent"
    assert tool.description == KNOWLEDGE_PROFILE.description
    assert tool.params_json_schema == {
        "type": "object",
        "properties": {"question": {"type": "string", "description": "要查的完整问题，自包含，一次只问一件事"}},
        "required": ["question"],
        "additionalProperties": False,
    }


@pytest.mark.parametrize("args_json", ["{}", "not json", '{"question": "   "}', '{"query": "字段名不对"}'])
async def test_missing_question_is_reported_without_calling_knowledge(monkeypatch, args_json):
    requests = install_aks(monkeypatch, ok(sse(("result", RESULT))))
    turn, frames = make_turn()
    tool = KnowledgeRunner().make_tool(turn)

    assert await tool.on_invoke_tool(Ctx("p1"), args_json) == (
        "没有收到要交给知识子 agent的问题（参数 question）。请补上后再调用。"
    )
    assert requests == [] and frames == []


async def test_one_call_reports_steps_renumbers_citations_and_formats_the_tool_result(monkeypatch):
    requests = install_aks(monkeypatch, ok(sse(*sample_frames())))
    turn, frames = make_turn()
    # run_turn 在 tool_called 时会先做这一步（父模型发起调用）
    turn.bridge.begin("p1", "ask_knowledge_agent", "对比 A、B 两份合同的付款条款")
    tool = KnowledgeRunner().make_tool(turn)

    out = await tool.on_invoke_tool(Ctx("p1"), json.dumps({"question": "对比 A、B 两份合同的付款条款"}))

    assert json.loads(requests[0].content) == {"query": "对比 A、B 两份合同的付款条款"}
    assert requests[0].headers["authorization"] == "Bearer tok-alice", "带用户自己的登录令牌"
    assert requests[0].headers["x-trace-id"] == "p1"
    assert out == (
        f"{ANSWER}\n\n【来源】\n"
        "[c1] FRT075-33F.pdf · 第 4 页 · 4.2 付款条款\n"
        "[c2] FRT075-33F.pdf · 第 5 页 · 5.1 违约责任\n\n"
        "引用了上面的资料时，在对应位置原样保留它的 [cN] 标记。"
    )

    # 6 帧过程：先两次阶段提示，再是旁白、工具开始、进度、工具完成
    assert [f["type"] for f in frames] == ["subagent.progress"] * 6
    assert [f["data"]["id"] for f in frames] == ["p1"] * 6
    assert [f["data"].get("phase") for f in frames] == ["thinking", "writing", None, None, None, None]
    steps = [f["data"]["step"] for f in frames if "step" in f["data"]]
    assert steps[0] == {"kind": "note", "status": "done", "text": "我先查两份合同的付款章节。"}
    assert steps[1] == {"id": "call_1", "kind": "tool", "name": "search_knowledge_base", "status": "running"}
    assert steps[2] == {"id": "call_1", "kind": "tool", "name": "search_knowledge_base", "status": "running", "stage": "searching"}
    assert steps[3] == {
        "id": "call_1", "kind": "tool", "name": "search_knowledge_base", "status": "done", "stage": "searching",
        "args": {"query_text": "合同 付款条款"}, "result_brief": "检索到 8 个片段", "items_added": 8, "time_ms": 1900,
        "retrieval_timing": TOOL_DONE["retrieval_timing"],
    }

    record = turn.bridge.take("p1")
    assert {k: record[k] for k in ("name", "question", "status", "steps", "answer", "citations")} == {
        "name": "ask_knowledge_agent",
        "question": "对比 A、B 两份合同的付款条款",
        "status": "done",
        "steps": [steps[0], steps[3]],
        "answer": ANSWER,
        "citations": CITATIONS,
    }
    assert {k: record["stats"][k] for k in ("rounds", "tool_calls", "aks_time_ms", "tokens", "trace_id")} == {
        "rounds": 2,
        "tool_calls": 1,
        "aks_time_ms": 9400.0,
        "tokens": 1200,
        "trace_id": "p1",
    }
    for key in (
        "time_ms",
        "subagent_queue_ms",
        "aks_client_time_ms",
        "aks_transport_overhead_ms",
        "subagent_result_processing_ms",
        "subagent_dispatch_overhead_ms",
    ):
        assert isinstance(record["stats"][key], (int, float)), key
    assert isinstance(record["stats"]["time_ms"], int)
    assert turn.session.citations.turn_citations() == CITATIONS, "引用登记在会话上，父模型写最终回答时取用"


async def test_second_call_in_the_session_is_renumbered(monkeypatch):
    again = {"answer": ANSWER, "citations": [{"alias": "c1", "file_name": "B合同.pdf", "page_index": 1}], "stats": {}, "usage": {}}
    responses = iter([ok(sse(("result", RESULT))), ok(sse(("result", again)))])
    install_aks(monkeypatch, lambda request: next(responses)(request))
    turn, _ = make_turn()
    tool = KnowledgeRunner().make_tool(turn)

    await tool.on_invoke_tool(Ctx("p1"), json.dumps({"question": "第一问"}))
    out = await tool.on_invoke_tool(Ctx("p2"), json.dumps({"question": "第二问"}))

    # 知识系统又从 c1 开始编号：这批的 c1 接在会话里已有的两条后面成为 c3；
    # 这批里没有 c2，所以正文里的 [c2] 没有对应的改写规则，原样保留
    assert out.splitlines()[0] == "A 合同约定 30 天内付款[c3]；逾期按日计违约金[c2]。"
    assert "[c3] B合同.pdf · 第 1 页" in out and "[c4]" not in out
    record = turn.bridge.take("p2")
    assert [c["alias"] for c in record["citations"]] == ["c3"]
    assert turn.session.spawn_count == 2


async def test_section_marks_are_dropped_and_composites_keep_the_chunk_number(monkeypatch):
    """知识系统的模型把章节编号当引用号时：[sN] 删掉、[cN-sM] 并成 [cN]，
    存进记录和回给父模型的都是清洗 + 重排之后的正文"""
    dirty = {
        "answer": "骨干网络见 [s17]；残差块见 [c1-s18]；解码器见 [c1][s15]。",
        "citations": [{"alias": "c1", "file_name": "C合同.pdf", "page_index": 3}],
        "stats": {}, "usage": {},
    }
    responses = iter([ok(sse(("result", RESULT))), ok(sse(("result", dirty)))])
    install_aks(monkeypatch, lambda request: next(responses)(request))
    turn, _ = make_turn()
    tool = KnowledgeRunner().make_tool(turn)

    await tool.on_invoke_tool(Ctx("p1"), json.dumps({"question": "第一问"}))
    out = await tool.on_invoke_tool(Ctx("p2"), json.dumps({"question": "第二问"}))

    # 第二批的 c1 接在会话里已有的两条后面成为 c3
    cleaned = "骨干网络见；残差块见 [c3]；解码器见 [c3]。"
    assert out.splitlines()[0] == cleaned
    assert "[c3] C合同.pdf · 第 3 页" in out and "[s" not in out
    assert turn.bridge.take("p2")["answer"] == cleaned




async def test_catalog_answer_is_clean_provenance_and_does_not_ask_the_parent_to_cite(monkeypatch):
    """Catalog metadata is deterministic provenance, not paragraph evidence."""
    catalog_result = {
        "answer": "当前范围内共有 1 个文件条目（去重后 1 篇文档）：\n1. FastSegFormer.pdf（.pdf，2.0 MB，状态 chunked）",
        "answer_kind": "catalog",
        "citations": [{
            "alias": "c1",
            "chunk_id": "catalog:file:file-fast",
            "file_id": "file-fast",
            "file_name": "FastSegFormer.pdf",
            "knowledge_base_id": "team",
            "source_type": "file_metadata",
        }],
        "stats": {"rounds": 0, "tool_calls": 0, "time_ms": 12.0},
        "usage": {},
    }
    install_aks(monkeypatch, ok(sse(("result", catalog_result))))
    turn, _frames = make_turn()
    turn.deps.knowledge_scope = turn.deps.knowledge_scope.model_copy(update={
        "mode": "selected", "knowledge_base_ids": ("team",), "strict": True,
    })
    tool = KnowledgeRunner().make_tool(turn)

    out = await tool.on_invoke_tool(Ctx("p1"), json.dumps({"question": "有什么文档？"}))

    record = turn.bridge.take("p1")
    assert record["status"] == "done", "没有正文 [cN] 的确定性目录答案不应被严格资料校验误判为无依据"
    assert "[c" not in record["answer"]
    assert [c["source_type"] for c in record["citations"]] == ["file_metadata"]
    assert record["stats"]["answer_kind"] == "catalog"
    assert "不要添加 [cN] 引用标记" in out
    assert "【来源】" not in out, "目录来源由结构化 citations 传给界面，不让父模型复制一份文本来源清单"
    assert "[c1] FastSegFormer.pdf" not in out
    assert "原样保留它的 [cN] 标记" not in out


async def test_legacy_catalog_answer_has_metadata_marks_removed(monkeypatch):
    """Older AKS builds still put [cN] after metadata rows; strip only those aliases."""
    legacy_result = {
        "answer": "1. FastSegFormer.pdf（.pdf，2.0 MB）[c1]",
        "citations": [
            {"alias": "c1", "chunk_id": "catalog:file:file-fast", "file_id": "file-fast", "file_name": "FastSegFormer.pdf", "source_type": "file_metadata"},
        ],
        "stats": {"rounds": 0, "tool_calls": 0},
        "usage": {},
    }
    install_aks(monkeypatch, ok(sse(("result", legacy_result))))
    turn, _frames = make_turn()
    tool = KnowledgeRunner().make_tool(turn)

    out = await tool.on_invoke_tool(Ctx("p1"), json.dumps({"question": "有什么文档？"}))

    first_line = out.splitlines()[0]
    assert "FastSegFormer.pdf（.pdf，2.0 MB）" in first_line
    assert "[c1]" not in out


async def test_aks_failures_become_honest_text_and_a_failed_record(monkeypatch):
    install_aks(monkeypatch, lambda request: httpx.Response(503, text="upstream unavailable"))
    turn, frames = make_turn()
    tool = KnowledgeRunner().make_tool(turn)

    out = await tool.on_invoke_tool(Ctx("p1"), json.dumps({"question": "查一下"}))

    assert out == (
        "知识子 agent没能完成：知识系统返回 HTTP 503（upstream unavailable）。"
        "请如实告诉用户这一步没有查到，不要编造内容。"
    )
    assert turn.bridge.take("p1")["status"] == "failed"
    assert frames == [], "没有过程可给：不发 progress 帧"


def test_format_tool_result_without_citations_has_no_source_block():
    assert format_tool_result("查不到相关内容。", []) == "查不到相关内容。"
    assert format_tool_result("", []) == "知识系统没有返回内容。"
    assert format_tool_result("见 [c1]。", [{"alias": "c1"}]) == (
        "见 [c1]。\n\n【来源】\n[c1] 未命名文档\n\n引用了上面的资料时，在对应位置原样保留它的 [cN] 标记。"
    )

async def test_error_frame_preserves_trace_id_on_exception():
    transport, _ = transport_for(ok(sse(("error", {
        "phase": "llm_stream", "error": "模型失败", "trace_id": "trace-aks",
    }))))

    async def on_event(event, data):
        pass

    client = AksChatTurnClient("http://aks.test", transport=transport)
    with pytest.raises(AksTurnFailed) as info:
        await client.stream("q", on_event, trace_id="trace-agent")
    assert info.value.trace_id == "trace-aks"
    assert "trace-aks" in info.value.hint
