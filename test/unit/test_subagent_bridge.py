#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""单元测试：子 agent 的过程 → 帧 + 记录（src/subagent/bridge.py）。"""

from src.subagent.bridge import SubagentBridge


async def make_bridge():
    frames = []

    async def send(frame):
        frames.append(frame)

    return SubagentBridge(send), frames


def progress(step=None, phase=None, call_id="p1"):
    data = {"id": call_id}
    if step is not None:
        data["step"] = step
    if phase is not None:
        data["phase"] = phase
    return {"type": "subagent.progress", "data": data}


async def test_steps_are_upserted_and_each_change_is_sent():
    bridge, frames = await make_bridge()
    bridge.begin("p1", "ask_knowledge_agent", "对比两份合同的付款条款")

    await bridge.on_step("p1", {"id": "t1", "kind": "tool", "name": "search_knowledge_base", "status": "running"})
    await bridge.on_step("p1", {"id": "t1", "stage": "searching"})
    await bridge.on_step("p1", {"kind": "note", "status": "done", "text": "我先查两份合同的付款章节"})
    await bridge.on_step("p1", {"id": "t1", "status": "done", "items_added": 8, "time_ms": 1900})

    tool = {"id": "t1", "kind": "tool", "name": "search_knowledge_base"}
    assert frames == [
        progress({**tool, "status": "running"}),
        progress({**tool, "status": "running", "stage": "searching"}),
        progress({"kind": "note", "status": "done", "text": "我先查两份合同的付款章节"}),
        progress({**tool, "status": "done", "stage": "searching", "items_added": 8, "time_ms": 1900}),
    ]


async def test_phase_is_reported_only_when_it_changes():
    bridge, frames = await make_bridge()
    bridge.begin("p1", "ask_knowledge_agent", "q")
    await bridge.on_phase("p1", "thinking")
    await bridge.on_phase("p1", "thinking")
    await bridge.on_phase("p1", "writing")
    assert frames == [progress(phase="thinking"), progress(phase="writing")]


async def test_finish_produces_the_record_and_take_hands_it_over_once():
    bridge, _ = await make_bridge()
    bridge.begin("p1", "ask_knowledge_agent", "对比两份合同的付款条款")
    await bridge.on_step("p1", {"id": "t1", "kind": "tool", "name": "search_knowledge_base", "status": "running"})
    await bridge.on_step("p1", {"id": "t1", "status": "done", "items_added": 8})

    citations = [{"alias": "c1", "file_name": "A.pdf"}]
    record = bridge.finish(
        "p1", status="done", answer="A 约定 30 天付款[c1]。", citations=citations,
        stats={"rounds": 2, "tool_calls": 1, "time_ms": 9000, "tokens": 1234},
    )
    assert record == {
        "name": "ask_knowledge_agent",
        "question": "对比两份合同的付款条款",
        "status": "done",
        "steps": [{"id": "t1", "kind": "tool", "name": "search_knowledge_base", "status": "done", "items_added": 8}],
        "answer": "A 约定 30 天付款[c1]。",
        "citations": citations,
        "stats": {"rounds": 2, "tool_calls": 1, "time_ms": 0, "tokens": 1234},  # 总耗时由桥算
    }
    assert "id" not in record, "id 是父侧工具调用的 id，随帧单独给"
    # 总耗时由桥按"父模型发起调用的时刻"算，不取执行器给的 time_ms
    assert {k: v for k, v in record["stats"].items() if k != "time_ms"} == {
        "rounds": 2, "tool_calls": 1, "tokens": 1234
    }
    assert isinstance(record["stats"]["time_ms"], int) and record["stats"]["time_ms"] < 9000
    assert bridge.take("p1") == record
    assert bridge.take("p1")["answer"] == "", "同一个调用只取到一次"


async def test_failure_closes_running_steps():
    bridge, _ = await make_bridge()
    bridge.begin("p1", "ask_knowledge_agent", "q")
    await bridge.on_step("p1", {"id": "t1", "kind": "tool", "name": "grep_chunks", "status": "running"})
    record = bridge.finish("p1", status="failed")
    assert record["status"] == "failed" and record["answer"] == "" and record["citations"] == []
    assert record["steps"][0]["status"] == "done", "界面上不留转圈的行"
    assert set(record["stats"]) == {"time_ms"}


async def test_parallel_calls_keep_separate_records():
    bridge, frames = await make_bridge()
    bridge.begin("p1", "ask_knowledge_agent", "查 A")
    bridge.begin("p2", "ask_research_agent", "调研 B")
    await bridge.on_step("p1", {"id": "t1", "kind": "tool", "name": "search_knowledge_base", "status": "running"})
    await bridge.on_step("p2", {"id": "t1", "kind": "tool", "name": "web_search", "status": "running"})
    first, second = bridge.finish("p1", answer="A 的结论"), bridge.finish("p2", answer="B 的结论")
    assert first["name"] == "ask_knowledge_agent" and first["answer"] == "A 的结论"
    assert first["steps"][0]["name"] == "search_knowledge_base"
    assert second["name"] == "ask_research_agent" and second["steps"][0]["name"] == "web_search"
    assert [f["data"]["id"] for f in frames] == ["p1", "p2"], "步骤帧各归各的调用"


async def test_steps_without_a_known_call_are_dropped_and_take_synthesizes_a_record():
    bridge, frames = await make_bridge()
    await bridge.on_step("ghost", {"kind": "note", "status": "done", "text": "无人认领"})
    assert frames == []
    record = bridge.take("p9")
    assert record["status"] == "done" and record["steps"] == [] and set(record["stats"]) == {"time_ms"}


async def test_ensure_creates_the_record_if_run_turn_did_not_begin():
    from src.subagent.profile import KNOWLEDGE_PROFILE

    bridge, _ = await make_bridge()
    bridge.ensure("p1", KNOWLEDGE_PROFILE, "补建的问题")
    assert bridge.finish("p1")["question"] == "补建的问题"


def test_outer_timing_subtracts_temporary_session_creation_from_transport_overhead():
    from src.subagent.bridge import with_outer_timing_stats

    stats = with_outer_timing_stats(
        {
            "aks_time_ms": 326.0,
            "aks_client_time_ms": 824.0,
            "session_create_time_ms": 490.0,
            "subagent_queue_ms": 1.0,
            "subagent_result_processing_ms": 2.0,
        },
        828.0,
    )

    assert stats["aks_transport_overhead_ms"] == 8.0
    assert stats["subagent_dispatch_overhead_ms"] == 1.0
