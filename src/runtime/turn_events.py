"""One foreground turn. Only published events contribute to the replay trace."""

import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from agents import RawResponsesStreamEvent, RunItemStreamEvent

from src.runtime.answer_evidence import AnswerEvidence
from src.runtime.ws_protocol import ServerFrameType as Frame, make_frame
from src.subagent import message_text

if TYPE_CHECKING:
    from src.runtime.tool_events import ToolEvents


class TurnEvents:
    def __init__(self, send: Callable[[dict], Awaitable[None]], *, strict: bool, started: float):
        self._send = send
        self._started = started
        self._strict = strict
        self._closed = False
        self._phase = None
        self._thinking_since: float | None = None
        self.thinking_ms: float | None = None
        self.reasoning_events = 0
        self.trace: list[dict] = []
        self._thought: list[str] = []
        self._open_text: list[str] = []
        self._candidate: str | None = None
        self.answer = ""
        self.citations: list[dict] = []

    @property
    def elapsed_ms(self) -> int:
        return int((time.monotonic() - self._started) * 1000)

    def end_thinking(self) -> None:
        if self._thinking_since is not None:
            elapsed = (time.monotonic() - self._thinking_since) * 1000
            self.thinking_ms = (self.thinking_ms or 0) + elapsed
            self._thinking_since = None

    def _flush_thought(self) -> None:
        if self._thought:
            self.trace.append({"kind": "thinking", "text": "".join(self._thought)})
            self._thought.clear()

    async def publish(self, frame: dict) -> None:
        """Fold the same ordered, public frames sent to the socket. Never store raw SDK items here."""
        if self._closed:
            raise RuntimeError("event after turn.done")
        kind, data = frame["type"], frame["data"]
        if self._strict and kind == Frame.SUBAGENT_PROGRESS and "step" in data:
            # Steps may include tool arguments or unreviewed child narration.
            return
        if kind == Frame.THINKING_DELTA:
            self._thought.append(data["text"])
        elif kind == Frame.TOOL_CALL_STARTED:
            self._flush_thought()
            self.trace.append({"kind": "tool", "id": data["id"]})
            self._phase = None
        elif kind == Frame.CONTENT_DELTA:
            self._flush_thought()
            self._open_text.append(data["text"])
        elif kind == Frame.CONTENT_RESET:
            self._open_text.clear()
        elif kind == Frame.MESSAGE_DONE:
            self._flush_thought()
            self.answer = "".join(self._open_text)
            self._open_text.clear()
            self.citations = data.get("citations", [])
            self._phase = None
        elif kind == Frame.TURN_DONE:
            self._flush_thought()
            self._closed = True
        await self._send(frame)

    async def emit(self, kind: Frame, **data: Any) -> None:
        await self.publish(make_frame(kind, **data))

    async def phase(self, phase: str) -> None:
        if self._phase != phase:
            self._phase = phase
            await self.emit(Frame.TURN_PHASE, phase=phase)

    async def reasoning(self, text: str, *, denied: bool = False) -> None:
        if not text:
            return
        self.reasoning_events += 1
        if self._thinking_since is None:
            self._thinking_since = time.monotonic()
        if self._strict or denied:
            await self.phase("thinking")
        else:
            await self.emit(Frame.THINKING_DELTA, text=text)

    async def _delta(self, data, evidence: AnswerEvidence) -> None:
        event = data.type
        if event in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
            if data.delta and (self._open_text or self._candidate is not None or evidence.has_pending):
                await self._before_next(evidence)
            await self.reasoning(data.delta, denied=evidence.denied)
        elif event == "response.output_text.delta" and data.delta:
            self.end_thinking()
            if self._candidate is not None:
                await self._before_next(evidence)
            if evidence.requires_check:
                await self.phase("answering")
            for part in evidence.release(data.delta):
                await self.emit(Frame.CONTENT_DELTA, **part)
        elif event in ("response.function_call_arguments.delta", "response.completed",
                       "response.reasoning_text.done", "response.reasoning_summary_text.done"):
            # Raw argument chunks can precede tool_called and carry an SDK placeholder, not a call ID.
            self.end_thinking()

    async def _before_next(self, evidence: AnswerEvidence) -> None:
        """A tool or another message turns the preceding message into narration."""
        if evidence.requires_check:
            if self._open_text:
                await self.emit(Frame.CONTENT_RESET)
        elif self._candidate or self._open_text or evidence.has_pending:
            text = evidence.draft(self._candidate, self._open_text)
            await self.commit(*evidence.ordinary_message(text, final=False))
            segment = {"kind": "text", "text": self.answer}
            if self.citations:
                segment["citations"] = self.citations
            self.trace.append(segment)
            self.answer, self.citations = "", []
        evidence.restart()
        self._candidate = None

    async def consume(self, result, tools: "ToolEvents", evidence: AnswerEvidence, review) -> Any:
        """Normalize all SDK events before applying channel-specific publication rules."""
        async for event in result.stream_events():
            if isinstance(event, RawResponsesStreamEvent):
                await self._delta(event.data, evidence)
            elif isinstance(event, RunItemStreamEvent):
                if event.name == "tool_called":
                    self.end_thinking()
                    await self._before_next(evidence)
                    await tools.start(event.item)
                elif event.name == "tool_output":
                    await tools.complete(event.item)
                elif event.name == "message_output_created":
                    if self._candidate is not None:
                        await self._before_next(evidence)
                    self._candidate = message_text(event.item)

        self.end_thinking()
        draft = evidence.draft(self._candidate, self._open_text)
        if evidence.requires_check:
            await self.phase("checking")
        answer, citations, audit = await evidence.finalize(draft, review)
        if answer or self._open_text or self._candidate is not None:
            await self.commit(answer, citations, evidence.web_sources)
        else:
            self.citations = citations
        return audit

    async def commit(self, text: str, citations: list[dict], web_sources: list[dict] | None = None) -> None:
        prefix = "".join(self._open_text)
        if not text.startswith(prefix):
            await self.emit(Frame.CONTENT_RESET)
            prefix = ""
        if len(text) > len(prefix):
            await self.emit(Frame.CONTENT_DELTA, text=text[len(prefix):])
        data = {}
        if citations:
            data["citations"] = citations
        if web_sources:
            data["web_sources"] = web_sources
        await self.emit(Frame.MESSAGE_DONE, role="assistant", finish_reason="stop", time_ms=self.elapsed_ms, **data)

    async def finish(self, usage: dict | None, **stats: Any) -> None:
        self.end_thinking()
        if usage is not None:
            await self.emit(Frame.USAGE, thinking_ms=self.thinking_ms, **usage)
        await self.emit(Frame.TURN_DONE, time_ms=self.elapsed_ms, **stats)
