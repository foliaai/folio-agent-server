#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""单元测试：知识系统事件 → 步骤 / 阶段（src/subagent/knowledge/steps.py）。

样本取自开发环境里真实跑过的一轮（docs/子agent设计与实施方案.md §5.1）。
"""

from src.subagent.knowledge.steps import frame_to_phase, frame_to_step


def test_tool_call_started_adds_a_running_tool_step():
    assert frame_to_step("tool_call.started", {"index": 0, "id": "call_1", "name": "search_knowledge_base"}) == {
        "id": "call_1",
        "kind": "tool",
        "name": "search_knowledge_base",
        "status": "running",
    }


def test_tool_call_completed_marks_done_and_keeps_only_display_fields():
    step = frame_to_step(
        "tool_call.completed",
        {
            "id": "call_1",
            "name": "search_knowledge_base",
            "args": {"query_text": "FastSegFormer 网络结构特点 SegFormer 改进"},
            "result_brief": "检索到 10 个片段",
            "items_added": 10,
            "time_ms": 1234.5,
            "tool_message_id": "msg_1",
            "retrieval_chunks": [{"text": "很长的片段" * 500}],
            "retrieval_params": {"top_k": 10},
            "recall_stats": {"a": 1},
            "execution_model": "vision-model",
        },
    )
    assert step == {
        "id": "call_1",
        "status": "done",
        "name": "search_knowledge_base",
        "args": {"query_text": "FastSegFormer 网络结构特点 SegFormer 改进"},
        "result_brief": "检索到 10 个片段",
        "items_added": 10,
        "time_ms": 1234.5,
    }


def test_progress_only_carries_stage_of_that_tool_call():
    assert frame_to_step("retrieval.progress", {"stage": "searching", "tool_call_id": "call_1"}) == {
        "id": "call_1",
        "stage": "searching",
    }
    assert frame_to_step("retrieval.progress", {"stage": "reranking", "tool_call_id": "call_1"}) == {
        "id": "call_1",
        "stage": "reranking",
    }
    assert frame_to_step("tool.progress", {"stage": "loading_images", "tool_call_id": "call_9", "model": "m"}) == {
        "id": "call_9",
        "stage": "loading_images",
    }
    # 没有工具调用 id 的进度无处可挂
    assert frame_to_step("retrieval.progress", {"stage": "searching"}) is None


def test_note_is_a_step_without_id():
    text = "这些片段主要讲了性能表现，但没有详细展开网络结构。让我进一步搜索。"
    assert frame_to_step("note", {"text": text}) == {"kind": "note", "status": "done", "text": text}
    assert frame_to_step("note", {"text": ""}) is None


def test_missing_fields_do_not_crash():
    assert frame_to_step("tool_call.started", None) == {
        "id": "",
        "kind": "tool",
        "name": "",
        "status": "running",
    }
    step = frame_to_step("tool_call.completed", {"id": "call_1", "args": "not-a-dict", "result_brief": None})
    assert step["id"] == "call_1" and step["status"] == "done"
    assert step["args"] is None and step["result_brief"] is None


def test_non_step_events_are_ignored():
    for event in ("phase", "result", "error", "message", "turn.done", ""):
        assert frame_to_step(event, {"value": "thinking"}) is None


def test_phase_value():
    assert frame_to_phase("phase", {"value": "thinking"}) == "thinking"
    assert frame_to_phase("phase", {"value": "writing"}) == "writing"
    assert frame_to_phase("phase", {"value": "done"}) is None
    assert frame_to_phase("tool_call.started", {"value": "thinking"}) is None
    assert frame_to_phase("phase", None) is None


def test_retrieval_timing_and_skip_survive_persistence_model():
    from db.mongodb.models.agent_message import SubagentStepEntry

    timing = {"execution_time_ms": 100.0, "phase_timings": {"recall_ms": 80.0}}
    step = frame_to_step("tool_call.completed", {
        "id": "call_1",
        "name": "search_knowledge_base",
        "retrieval_timing": timing,
        "skipped": True,
    })
    assert step["retrieval_timing"] == timing
    persisted = SubagentStepEntry(**step)
    assert persisted.retrieval_timing == timing
    assert persisted.skipped is True
