"""Normalize tool calls for both the live timeline and persisted tool details."""

import json
import time
from typing import Any

from src.runtime.turn_events import TurnEvents
from src.runtime.ws_protocol import ServerFrameType as Frame
from src.subagent import is_subagent_tool, task_text
from src.subagent.runner import TurnContext
from src.tools import knowledge_mcp as km

_MAX_DISPLAY_ARGS = 16_384
_SENSITIVE_KEYS = ("password", "passwd", "secret", "token", "apikey", "authorization", "cookie", "privatekey")


def _redact_arguments(fields: dict) -> dict:
    # JSON object_hook visits nested objects too, including objects in arrays.
    for key in fields:
        if key.lower().replace("_", "").replace("-", "").endswith(_SENSITIVE_KEYS):
            fields[key] = "[REDACTED]"
    return fields


def _display_arguments(raw: str) -> tuple[dict, str]:
    try:
        if len(raw) > _MAX_DISPLAY_ARGS:
            parsed = {"_truncated": True, "_characters": len(raw)}
        else:
            parsed = json.loads(raw, object_hook=_redact_arguments)
            if not isinstance(parsed, dict):
                return {}, "{}"
        return parsed, json.dumps(parsed, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (ValueError, RecursionError):
        return {}, "{}"


class ToolEvents:
    def __init__(self, turn: TurnContext, events: TurnEvents, timings):
        self.turn = turn
        self.events = events
        self.timings = timings
        self.pending: dict[str, dict] = {}
        self.records: list[dict] = []
        self.dispatched: list[str] = []

    async def start(self, item) -> None:
        root, bg_manager = self.turn.knowledge_root, self.turn.bg_manager
        strict = self.turn.deps.knowledge_scope.strict
        # ToolCallItem 的 name/arguments 在 raw_item（FunctionCall）上
        raw = getattr(item, "raw_item", None)
        name = getattr(raw, "name", "") or "?"
        call_id = getattr(raw, "call_id", "") or getattr(item, "call_id", "")
        args = getattr(raw, "arguments", "") or ""
        if strict:
            args = "{}"
        elif root and name in km.NAMES:
            args = km.trace_args(args, root.validators.get(name))
        if call_id and call_id not in self.pending:
            self.pending[call_id] = {"name": name, "args": args, "t0": time.monotonic()}
            await self.events.emit(Frame.TOOL_CALL_STARTED, id=call_id, name=name)
            if is_subagent_tool(name):
                # 子 agent 的调用：时间线上多一行它的过程（吉祥物 + 步骤）
                task = ("核对资料" if strict else self.turn.inline_question if self.turn.inline_question and not root
                        and name == "ask_knowledge_agent" else task_text(name, args))
                started_payload: dict[str, Any] = {"id": call_id, "name": name, "task": task}
                if bg_manager is not None:
                    invocation_mono = time.monotonic()
                    started_at_ms = int(time.time() * 1000)
                    bg_manager.prepare(call_id, started_at_ms, invocation_mono)
                    started_payload["started_at"] = started_at_ms
                else:
                    self.turn.bridge.begin(call_id, name, task)
                await self.events.emit(Frame.SUBAGENT_STARTED, **started_payload)

    async def complete(self, item) -> None:
        root, bg_manager = self.turn.knowledge_root, self.turn.bg_manager
        strict = self.turn.deps.knowledge_scope.strict
        timings = self.timings
        raw = getattr(item, "raw_item", None)
        call_id = getattr(item, "call_id", "") or getattr(raw, "call_id", "")
        meta = self.pending.pop(call_id, None)
        if meta is None:
            return
        output = getattr(raw, "output", None) or getattr(item, "output", "")
        # UI and replay share one projection, independent of the model's next-turn history.
        direct = meta["name"] in km.NAMES
        if strict:
            brief = "严格模式已隐藏调用详情"
        elif direct:
            brief = km.trace_result(output, root.sources) if root else "知识操作结束"
        else:
            brief = str(output)[:2000]
        # 耗时取工具真正执行的时长（钩子记的）；没记到时退回"调用事件 → 结果事件"
        #（0 毫秒是有效值，不能用 or 判断）
        measured = timings.ms.pop(call_id, None)
        time_ms = measured if measured is not None else int((time.monotonic() - meta["t0"]) * 1000)
        start_offset_ms = timings.start_offsets_ms.pop(call_id, None)
        record_extra: dict[str, Any] = {}
        if is_subagent_tool(meta["name"]):
            if bg_manager is not None:
                if root and meta["name"] == "ask_knowledge_agent" and root.delegated != call_id:
                    await bg_manager.reject(call_id, meta["name"], "核对资料")
                rejected = bg_manager.take_rejected(call_id)
                if rejected is not None:
                    # 额度拒绝已在 dispatch 时发出 subagent.done，这里只随记录落库
                    record_extra["subagent"] = rejected
                else:
                    # 后台非阻塞：不发 subagent.done（由后台任务结束时异步发），
                    # 这里先落当前快照（running 或极快任务已完成的终态）
                    snap = bg_manager.snapshot_for_turn_record(call_id)
                    if snap is not None:
                        record_extra["subagent"] = snap
                        self.dispatched.append(call_id)
            else:
                # 同步模式：同一 id，先于 tool_call.completed 发
                record = self.turn.bridge.take(call_id)
                if strict:
                    record = {**record, "question": "核对资料", "answer": "", "steps": [], "citations": []}
                await self.events.emit(Frame.SUBAGENT_DONE, id=call_id, **record)
                record_extra["subagent"] = record
        arguments, args_text = _display_arguments(meta["args"])
        detail = dict(id=call_id, name=meta["name"], result_brief=brief, time_ms=time_ms,
                      start_offset_ms=start_offset_ms)
        self.records.append(dict(**detail, arguments=arguments, **record_extra))
        await self.events.emit(Frame.TOOL_CALL_COMPLETED, **detail, args=args_text)

    def refresh_background(self) -> None:
        if self.turn.bg_manager and self.dispatched:
            for record in self.records:
                if record["id"] in self.dispatched:
                    latest = self.turn.bg_manager.snapshot_for_turn_record(record["id"])
                    if latest is not None:
                        record["subagent"] = latest
