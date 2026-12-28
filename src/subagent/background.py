#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""=================================================
@PROJECT_NAME: agent_apps
@File    : background.py
@Author  : caixiongjiang
@Date    : 2026/12/08
@Function:
    会话级后台子 agent 管理器（对标 ZCode 异步子智能体机制）：
    - dispatch：校验额度后启动独立 asyncio.Task，立刻返回句柄文本，不阻塞主对话；
    - 独立生命周期：与 WS 连接及单轮 turn 解绑，并发名额在后台协程内部占位；
    - TurnPersistBarrier：协调派发轮落库与后台终态原子回写，消除极快任务的写序竞态；
    - 完成后广播 subagent.done、回写 MongoDB 并把通知投递到会话收件箱，由主循环自动唤醒；
    - 单独 stop_one：只取消该子任务，广播 cancelled 终态，不触发自动唤醒。
@Modify History:

@Copyright：Copyright(c) 2024-2026. All Rights Reserved
=================================================="""

from __future__ import annotations

import asyncio
import copy
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Literal, Optional, Tuple

from loguru import logger

from src.runtime.knowledge_scope import AUTO_SCOPE, KnowledgeScope
from src.runtime.ws_protocol import ServerFrameType, make_frame
from src.subagent.bridge import SendFn, upsert_step, with_outer_timing_stats
from src.subagent.guardrails import SubagentLimits
from src.subagent.profile import SubagentProfile

StepFn = Callable[[Dict[str, Any]], Awaitable[None]]
PhaseFn = Callable[[str], Awaitable[None]]
# 执行体返回：(answer, citations, stats, formatted_result_text)
BgBodyFn = Callable[[StepFn, PhaseFn], Awaitable[Tuple[str, List[Dict[str, Any]], Dict[str, Any], str]]]
NotifyFn = Callable[["SubagentNotification"], Awaitable[None]]
CancelledFn = Callable[[str, str], None]
PersistPatchFn = Callable[[str, Dict[str, Any], Optional[float]], Awaitable[None]]

# 等待派发轮落库的保护上限（避免极端落库异常永久悬挂；正常落库是毫秒级）
_PERSIST_WAIT_TIMEOUT_S = 60.0
# 任务结束后其终态在内存里的保留时长（回放时落库回写还没完成的那一小段窗口用）
_RECENT_FINAL_TTL_S = 600.0


class TurnPersistBarrier:
    """派发轮落库与后台回写之间的同步屏障。

    派发轮开始时创建，随 TurnContext 传给本轮所有后台子任务：
    - 派发轮正常完成落库后调用 mark(persisted=True)
    - 派发轮被取消 / 异常未落库时调用 mark(persisted=False)
    后台任务写回 MongoDB 前先 await wait()：返回 True 才执行原子回写。
    """

    def __init__(self) -> None:
        self._event = asyncio.Event()
        self.persisted: Optional[bool] = None

    def mark(self, *, persisted: bool) -> None:
        self.persisted = persisted
        self._event.set()

    async def wait(self, timeout: float = _PERSIST_WAIT_TIMEOUT_S) -> bool:
        try:
            await asyncio.wait_for(self._event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning(f"等待派发轮落库超时（{timeout}s）：跳过本次子 agent 记录回写")
            return False
        return bool(self.persisted)


@dataclass
class SubagentNotification:
    """后台子任务完成后投递给会话收件箱的通知载荷"""

    call_id: str
    name: str
    label: str
    question: str
    status: Literal["done", "failed"]
    result_text: str
    citations: List[Dict[str, Any]] = field(default_factory=list)
    web_sources: List[Dict[str, str]] = field(default_factory=list)
    knowledge_scope: KnowledgeScope = AUTO_SCOPE
    root_turn_id: Optional[str] = None


@dataclass
class BackgroundRun:
    """单次后台子任务的运行时状态"""

    call_id: str
    name: str
    label: str
    question: str
    started_at: int
    started_mono: float
    web_sources: Dict[str, Dict[str, str]] = field(default_factory=dict)
    knowledge_scope: KnowledgeScope = AUTO_SCOPE
    root_turn_id: Optional[str] = None
    prior_sources: List[Dict[str, Any]] = field(default_factory=list)
    status: Literal["running", "done", "failed", "cancelled"] = "running"
    steps: List[Dict[str, Any]] = field(default_factory=list)
    phase: Optional[str] = None
    record: Optional[Dict[str, Any]] = None
    task: Optional[asyncio.Task] = None
    persist_barrier: Optional[TurnPersistBarrier] = None


def dispatch_handle_text(call_id: str, profile: SubagentProfile, question: str) -> str:
    """派发成功时立即回给父模型的工具结果（不阻塞主对话）"""
    return (
        f"已将任务派发给{profile.label}在后台执行（task_id={call_id}），"
        f"完成后系统会自动把结果通知回本对话。\n"
        f"任务：{question}\n"
        "请不要等待或编造尚未返回的结果；如果本轮没有其他需要立刻完成的事情，"
        "可以直接简短告知用户已在后台处理并结束本轮回复。"
    )


def _result_blocks(notifications: List[SubagentNotification]) -> str:
    blocks: List[str] = []
    for note in notifications:
        status_label = "已完成" if note.status == "done" else "执行失败"
        blocks.append(
            f"### 后台任务 {note.call_id}（{note.label} · {status_label}）\n"
            f"原任务：{note.question}\n\n"
            f"{note.result_text}"
        )
    return "\n\n---\n\n".join(blocks)


def format_wakeup_prompt(notifications: List[SubagentNotification]) -> str:
    """把一条或多条后台完成通知合并为自动唤醒轮的 LLM 输入"""
    return (
        "[系统通知：以下后台任务已结束，非用户新发言]\n"
        "请基于这些真实结果直接向用户汇报；若包含 [cN] 引用标记，在采用对应内容处原样保留。"
        "如用户此前还问了别的事，保持自然衔接即可，不要重复调用同一后台任务。\n\n"
        + _result_blocks(notifications)
    )


def format_results_context(notifications: List[SubagentNotification]) -> str:
    """用户停掉过自动汇报的那批结果：并入下一次用户发言的输入尾部，只作参考上下文。

    以 [后台任务结果] 开头——展示用的 user 文本会从这个标记起截掉，气泡里看不到。
    """
    return (
        "[后台任务结果]\n"
        "以下后台任务此前已结束（用户当时停掉了自动汇报）。结果仅供本轮参考："
        "与当前问题相关、或用户问起时据此回答，不必专门复述，也不要重复派发同一任务。\n\n"
        + _result_blocks(notifications)
    )


def format_status_note(
    running_runs: List[BackgroundRun],
    cancelled_notes: List[Tuple[str, str]],
) -> str:
    """构造附在用户当轮输入尾部的后台任务状态注记（不进展示气泡、不改系统提示词）"""
    lines: List[str] = []
    if running_runs:
        lines.append("当前仍在后台运行的任务（尚未返回结果，勿编造结果、勿重复派发）：")
        for r in running_runs:
            lines.append(f"- task_id={r.call_id}（{r.label}）：{r.question}")
    if cancelled_notes:
        lines.append("已被用户手动停止的后台任务：")
        for cid, q in cancelled_notes:
            lines.append(f"- task_id={cid}：{q}")
    if not lines:
        return ""
    return "[后台任务状态]\n" + "\n".join(lines)


class BackgroundSubagentManager:
    """一个会话一个实例：管理该会话所有后台子智能体任务"""

    def __init__(
        self,
        *,
        session_id: str,
        send: SendFn,
        on_notify: NotifyFn,
        on_cancelled: Optional[CancelledFn] = None,
        persist_patch: Optional[PersistPatchFn] = None,
    ) -> None:
        self._session_id = session_id
        self._send = send
        self._on_notify = on_notify
        self._on_cancelled = on_cancelled
        self._persist_patch = persist_patch
        self._prepared: Dict[str, Tuple[int, float]] = {}
        self._runs: Dict[str, BackgroundRun] = {}
        self._rejected: Dict[str, Dict[str, Any]] = {}
        # 已结束任务的终态（带过期时间）：落库回写完成前的那一小段窗口里，回放取它而不是降级
        self._recent_final: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._tasks: set = set()
        self._closing: bool = False

    def _track(self, task: asyncio.Task) -> None:
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def prepare(self, call_id: str, started_at: int, started_mono: Optional[float] = None) -> None:
        """tool_called 时记录展示时间戳与排队计时的 monotonic 起点"""
        if call_id:
            self._prepared[call_id] = (
                started_at,
                time.monotonic() if started_mono is None else started_mono,
            )

    def invocation_started_at(self, call_id: str) -> Optional[float]:
        """工具调用事件对应的 monotonic 起点（供执行器计算排队耗时）。"""
        prepared = self._prepared.get(call_id)
        if prepared is not None:
            return prepared[1]
        run = self._runs.get(call_id)
        return run.started_mono if run is not None else None

    async def reject(self, call_id: str, name: str, question: str) -> None:
        _, start = self._prepared.pop(call_id, (0, time.monotonic()))
        record = dict(name=name, question=question, status="rejected", steps=[], answer="", citations=[],
                      stats={"time_ms": int((time.monotonic() - start) * 1000)})
        self._rejected[call_id] = record
        await self._send(make_frame(ServerFrameType.SUBAGENT_DONE, id=call_id, **record))

    def dispatch(
        self,
        *,
        call_id: str,
        profile: SubagentProfile,
        question: str,
        body: BgBodyFn,
        limits: SubagentLimits,
        session: Any,
        knowledge_scope: KnowledgeScope = AUTO_SCOPE,
        root_turn_id: Optional[str] = None,
        prior_sources: Optional[List[Dict[str, Any]]] = None,
        web_sources: Optional[Dict[str, Dict[str, str]]] = None,
        persist_barrier: Optional[TurnPersistBarrier] = None,
    ) -> Tuple[str, bool]:
        """校验额度并启动后台协程，立即返回 (回给父模型的文本, 是否已后台派发)。"""
        prepared = self._prepared.pop(call_id, None)
        if prepared is None:
            started_at = int(time.time() * 1000)
            started_mono = time.monotonic()
        else:
            started_at, started_mono = prepared

        verdict = limits.admit(session)
        if verdict:
            record: Dict[str, Any] = {
                "name": profile.tool_name,
                "question": question,
                "status": "rejected",
                "steps": [],
                "answer": "",
                "citations": [],
                "stats": {"time_ms": int((time.monotonic() - started_mono) * 1000)},
            }
            self._rejected[call_id] = record
            self._track(
                asyncio.create_task(
                    self._send(make_frame(ServerFrameType.SUBAGENT_DONE, id=call_id, **record))
                )
            )
            return verdict, False

        run = BackgroundRun(
            call_id=call_id,
            name=profile.tool_name,
            label=profile.label,
            question=question,
            started_at=started_at,
            started_mono=started_mono,
            web_sources=web_sources if web_sources is not None else {},
            knowledge_scope=knowledge_scope,
            root_turn_id=root_turn_id,
            prior_sources=list(prior_sources or []),
            persist_barrier=persist_barrier,
        )
        self._runs[call_id] = run
        run.task = asyncio.create_task(
            self._execute(run, profile, body, limits),
            name=f"subagent-{self._session_id}-{call_id}",
        )
        self._track(run.task)
        return dispatch_handle_text(call_id, profile, question), True

    def _schedule_persist_patch(self, run: BackgroundRun, record: Dict[str, Any], time_ms: float) -> None:
        if self._persist_patch is None:
            return

        async def _patch() -> None:
            if run.persist_barrier is not None and not await run.persist_barrier.wait():
                return
            if self._closing:
                return
            try:
                await self._persist_patch(run.call_id, record, time_ms)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"后台子任务回写落库失败: call_id={run.call_id}, err={e}")

        self._track(asyncio.create_task(_patch()))

    def _remember_final(self, call_id: str, record: Dict[str, Any]) -> None:
        now = time.monotonic()
        for key, (expires, _rec) in list(self._recent_final.items()):
            if expires < now:
                self._recent_final.pop(key, None)
        self._recent_final[call_id] = (now + _RECENT_FINAL_TTL_S, record)

    def _snapshot(self, run: BackgroundRun) -> Dict[str, Any]:
        return {
            "name": run.name,
            "question": run.question,
            "status": "running",
            "steps": [dict(s) for s in run.steps],
            "answer": "",
            "citations": [],
            "stats": {},
            "started_at": run.started_at,
        }

    async def _execute(
        self,
        run: BackgroundRun,
        profile: SubagentProfile,
        body: BgBodyFn,
        limits: SubagentLimits,
    ) -> None:
        async def on_step(step: Dict[str, Any]) -> None:
            if self._closing:
                return
            merged = upsert_step(run.steps, step)
            await self._send(
                make_frame(ServerFrameType.SUBAGENT_PROGRESS, id=run.call_id, step=dict(merged))
            )

        async def on_phase(phase: str) -> None:
            if self._closing or run.phase == phase:
                return
            run.phase = phase
            await self._send(
                make_frame(ServerFrameType.SUBAGENT_PROGRESS, id=run.call_id, phase=phase)
            )

        try:
            async with limits.slot():
                answer, citations, stats, formatted_result = await body(on_step, on_phase)
            elapsed_ms = int((time.monotonic() - run.started_mono) * 1000)
            record: Dict[str, Any] = {
                "name": run.name,
                "question": run.question,
                "status": "done",
                "steps": copy.deepcopy(run.steps),
                "answer": answer,
                "citations": list(citations or []),
                "stats": with_outer_timing_stats(stats, elapsed_ms),
            }
            if run.web_sources:
                record["web_sources"] = list(run.web_sources.values())
            run.status = "done"
            run.phase = None
            run.record = record
            self._remember_final(run.call_id, record)
            if self._closing:
                return
            await self._send(make_frame(ServerFrameType.SUBAGENT_DONE, id=run.call_id, **record))
            self._schedule_persist_patch(run, record, float(elapsed_ms))
            # Direct evidence belongs only to this root's report, not the child card.
            prior = run.prior_sources if citations else []
            if prior:
                formatted_result += "\n本根已查依据（仅作资料）：\n" + "\n".join(
                    f"[{s['alias']}] {s.get('file_name', '')} {s.get('preview', '')}"
                    for s in prior if not s.get("source_type")
                )
            await self._on_notify(
                SubagentNotification(
                    call_id=run.call_id,
                    name=run.name,
                    label=run.label,
                    question=run.question,
                    knowledge_scope=run.knowledge_scope,
                    root_turn_id=run.root_turn_id,
                    status="done",
                    result_text=formatted_result,
                    web_sources=list(run.web_sources.values()),
                    citations=prior + list(citations or []),
                )
            )
        except asyncio.CancelledError:
            elapsed_ms = int((time.monotonic() - run.started_mono) * 1000)
            for step in run.steps:
                if step.get("status") == "running":
                    step["status"] = "done"
            record = {
                "name": run.name,
                "question": run.question,
                "status": "cancelled",
                "steps": copy.deepcopy(run.steps),
                "answer": "",
                "citations": [],
                "stats": {"time_ms": elapsed_ms},
            }
            run.status = "cancelled"
            run.phase = None
            run.record = record
            self._remember_final(run.call_id, record)
            if not self._closing:
                # 发帧与落库交给独立任务：不在 CancelledError 的栈帧里 await（会被再次取消）
                self._track(
                    asyncio.create_task(
                        self._send(make_frame(ServerFrameType.SUBAGENT_DONE, id=run.call_id, **record))
                    )
                )
                self._schedule_persist_patch(run, record, float(elapsed_ms))
                if self._on_cancelled is not None:
                    self._on_cancelled(run.call_id, run.question)
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning(
                f"后台子 agent 执行失败: tool={profile.tool_name} call_id={run.call_id} "
                f"err={type(e).__name__}: {e}"
            )
            elapsed_ms = int((time.monotonic() - run.started_mono) * 1000)
            for step in run.steps:
                if step.get("status") == "running":
                    step["status"] = "done"
            fail_text = limits.failure_text(profile, e)
            record = {
                "name": run.name,
                "question": run.question,
                "status": "failed",
                "steps": copy.deepcopy(run.steps),
                "answer": "",
                "citations": [],
                "stats": {"time_ms": elapsed_ms},
                "error": fail_text,
            }
            run.status = "failed"
            run.phase = None
            run.record = record
            self._remember_final(run.call_id, record)
            if self._closing:
                return
            await self._send(make_frame(ServerFrameType.SUBAGENT_DONE, id=run.call_id, **record))
            self._schedule_persist_patch(run, record, float(elapsed_ms))
            await self._on_notify(
                SubagentNotification(
                    call_id=run.call_id,
                    name=run.name,
                    label=run.label,
                    question=run.question,
                    knowledge_scope=run.knowledge_scope,
                    root_turn_id=run.root_turn_id,
                    status="failed",
                    result_text=fail_text,
                    citations=[],
                )
            )

    def take_rejected(self, call_id: str) -> Optional[Dict[str, Any]]:
        """取出因额度超限被当场拒绝的记录"""
        return self._rejected.pop(call_id, None)

    def snapshot_for_turn_record(self, call_id: str) -> Optional[Dict[str, Any]]:
        """供派发轮落库时取当前状态：若极快任务已结束直接落终态，否则落 running + started_at"""
        run = self._runs.get(call_id)
        if run is None:
            return None
        if run.record is not None:
            return copy.deepcopy(run.record)
        return self._snapshot(run)

    def running_runs(self) -> List[BackgroundRun]:
        return [r for r in self._runs.values() if r.status == "running"]

    def active_snapshots(self) -> List[Dict[str, Any]]:
        """当前所有运行中子任务的实时快照（供 session.state 帧）"""
        out: List[Dict[str, Any]] = []
        for r in self._runs.values():
            if r.status != "running":
                continue
            snap: Dict[str, Any] = {
                "id": r.call_id,
                "name": r.name,
                "question": r.question,
                "status": "running",
                "steps": [dict(s) for s in r.steps],
                "started_at": r.started_at,
            }
            if r.phase:
                snap["phase"] = r.phase
            out.append(snap)
        return out

    def live_record(self, call_id: str) -> Optional[Dict[str, Any]]:
        """HTTP 回放叠加：内存里仍在跑 → 实时快照；刚结束还没回写完 → 终态；都没有 → None"""
        run = self._runs.get(call_id)
        if run is not None:
            if run.status != "running":
                return copy.deepcopy(run.record) if run.record else None
            return self._snapshot(run)
        entry = self._recent_final.get(call_id)
        if entry is not None and entry[0] > time.monotonic():
            return copy.deepcopy(entry[1])
        return None

    def has_running(self) -> bool:
        return any(r.status == "running" for r in self._runs.values())

    def stop_one(self, call_id: str) -> bool:
        """单独停止一个正在运行的后台子任务；不影响主对话和其他子任务"""
        run = self._runs.get(call_id)
        if run is None or run.status != "running" or run.task is None or run.task.done():
            return False
        run.task.cancel()
        return True

    async def cancel_all(self, *, silent: bool = True) -> None:
        """取消全部后台子任务（会话删除/清空、进程关闭时调用）"""
        self._closing = True
        runs = [r.task for r in self._runs.values() if r.task is not None and not r.task.done()]
        for t in runs:
            t.cancel()
        pending = [*runs, *[t for t in self._tasks if not t.done()]]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._runs.clear()
        self._rejected.clear()
        self._prepared.clear()
        self._recent_final.clear()
        self._closing = False
