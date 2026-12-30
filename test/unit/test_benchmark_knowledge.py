"""AC-B1: measure the answer, not the acknowledgement or summed tool costs."""

from functools import partial

import httpx2
import pytest

from scripts.benchmark_knowledge import Timeline
from src.runtime import model_client


@pytest.mark.asyncio
async def test_model_http_retries(monkeypatch):
    """AC-AGT-006: a real SDK retry counts twice even with one completion."""
    statuses = iter([503, 200])

    def handle(request):
        return httpx2.Response(next(statuses), headers={"retry-after-ms": "1"},
                               json={"id": "ok", "choices": [], "model": "fixture", "created": 1})

    monkeypatch.setattr(model_client, "_client", None)
    monkeypatch.setattr(model_client, "get_llm_gateway_full_config", lambda: {"api_base": "http://model.test"})
    monkeypatch.setattr(model_client, "DefaultAsyncHttpxClient", partial(
        model_client.DefaultAsyncHttpxClient, transport=httpx2.MockTransport(handle)))
    async with model_client.get_openai_client() as client:
        with model_client.measure_http() as counts:
            await client.chat.completions.create(model="fixture", messages=[{"role": "user", "content": "private"}])
            assert counts == {"attempts": 2, "retries": 1}
        assert model_client.http_counts.get() is None


@pytest.mark.parametrize("strict", [True, False])
def test_direct_sample(strict):
    """AC-E2E-007: a direct lookup ends without a wakeup; totals include review once."""
    t = Timeline()
    t.feed("turn.started", {"trigger": "user", "knowledge_scope": {"strict": strict}}, 1)
    t.feed("tool_call.started", {"name": "mcp_folio_knowledge__list_documents"}, 2)
    if not strict:
        t.feed("content.delta", {"text": "not final"}, 3)
        t.feed("content.reset", {}, 4)
    t.feed("content.delta", {"text": "private"}, 5)
    t.feed("message.done", {"citations": [{"preview": "private"}]}, 6)
    t.feed("usage", {"input_tokens": 8, "output_tokens": 2, "total_tokens": 10}, 7)
    m = t.feed("turn.done", {"model_requests": 2, "http_attempts": 3}, 8)
    assert (m["path"], m["sources"], m["total_ms"], m["final_first_text_ms"]) == ("direct", 1, 8, 5)
    assert (m["model_requests"], m["http_attempts"], m["total_tokens"]) == (2, 3, 10)
    assert "private" not in repr(m)


@pytest.mark.parametrize("done_at", [50, 120])
def test_wait_for_matching_wakeup(done_at):
    timeline = Timeline()
    timeline.feed("turn.started", {"trigger": "user"}, 1)
    timeline.feed("subagent.started", {"name": "ask_knowledge_agent", "id": "k"}, 30)
    result = {
        "id": "k", "status": "done", "answer": "private answer",
        "stats": {"trace_id": "k", "aks_time_ms": 10, "tool_time_ms": 6, "llm_round_ms": {"1": 4}},
        "steps": [
            {"kind": "tool", "name": "search_knowledge_base", "time_ms": 5, "args": {"q": "private"}},
            {"kind": "tool", "name": "roll_up", "time_ms": 5, "result_brief": "private"},
        ],
    }
    if done_at < 100:
        timeline.feed("subagent.done", result, done_at)
    assert timeline.feed("turn.done", {}, 100) is None
    if done_at > 100:
        timeline.feed("subagent.done", result, done_at)
    timeline.feed("turn.started", {"trigger": "subagent", "subagent_ids": ["other"]}, 124)
    assert timeline.feed("turn.done", {}, 125) is None
    timeline.feed("turn.started", {"trigger": "subagent", "subagent_ids": ["k"]}, 130)
    timeline.feed("content.delta", {"text": "private"}, 156)
    metrics = timeline.feed("turn.done", {}, 200)
    assert metrics["total_ms"] == 200
    assert metrics["first_turn_ms"] == 99
    assert metrics["wakeup_ms"] == 70
    assert metrics["final_first_text_ms"] == 156
    assert metrics["aks"]["tool_time_ms"] == 6
    assert metrics["aks"]["llm_round_ms"] == {"1": 4}
    assert metrics["ready_wait_ms"] == 130 - done_at
    assert len(metrics["tools"]) == 2
    assert "private" not in repr(metrics)


def test_failed_or_duplicate_dispatch_is_not_a_successful_sample():
    for event, data in [
        ("subagent.done", {"id": "k", "status": "failed"}),
        ("subagent.started", {"id": "other", "name": "ask_knowledge_agent"}),
    ]:
        timeline = Timeline()
        timeline.feed("subagent.started", {"name": "ask_knowledge_agent", "id": "k"}, 1)
        with pytest.raises(ValueError):
            timeline.feed(event, data, 2)
