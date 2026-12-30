#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""=================================================
@PROJECT_NAME: agent_apps
@File    : session_runtime.py
@Author  : caixiongjiang
@Date    : 2026/12/08
@Function:
    会话级运行时与注册表（SessionRuntime / SessionRuntimeRegistry）：
    将主 turn 执行、后台子智能体（BackgroundSubagentManager）、WS 广播扇出、
    完成通知收件箱（inbox）与自动唤醒、以及落库屏障全部收口到 session_id 维度，
    与单条 WebSocket 连接的生命周期彻底解耦：
    - WS 断连 / 刷新 / 切会话只取消订阅，不中断进行中的后台子智能体或主 turn；
    - 后台子智能体完成后投递通知进 inbox：主对话空闲立刻自动唤醒新 turn 汇报，
      主对话正忙则排队等待并在结束后合并唤醒；
    - 自动唤醒回复优先级低于用户：用户发言可抢占（结果放回收件箱，稍后再汇报），
      用户手动停掉唤醒回复则那批结果不再自动重播，改为并入下一次用户发言的上下文；
    - 会话删除 / 清空消息 / 应用关闭时统一取消全部活跃任务并清理内存态；
    - HTTP 回放叠加内存实时快照，并把进程重启残留的 running 状态安全降级为 cancelled。
    注意：注册表是进程内的（单 worker 部署）；多 worker 时 WS 重连落到别的进程会看不到
    内存里的运行时，回放会把 running 降级为 cancelled。
@Modify History:

@Copyright：Copyright(c) 2024-2026. All Rights Reserved
=================================================="""

from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

from loguru import logger

from src.runtime.agent_loop import SessionState, TurnRecord, run_turn
from src.runtime.knowledge_scope import AUTO_SCOPE, KNOWLEDGE_REF, KnowledgeScope
from src.runtime.model_client import measure_http
from src.runtime.ws_protocol import ServerFrameType, make_error_frame, make_frame
from src.service.workspace.file_mentions import strip_file_refs
from src.skills.mentions import strip_mentions
from src.subagent import (
    BackgroundSubagentManager,
    SubagentNotification,
    TurnPersistBarrier,
    format_results_context,
    format_status_note,
    format_wakeup_prompt,
    restore_session_state,
)
from src.tools.registry import ToolDeps

WsSendFn = Callable[[dict], Awaitable[None]]
PersistTurnFn = Callable[[TurnRecord], Awaitable[None]]
PersistPatchFn = Callable[[str, str, Dict[str, Any], Optional[float], str], Awaitable[None]]

# 空闲会话运行时回收阈值（秒）：无订阅者、无活跃 turn、无后台任务、收件箱为空时可驱逐
_IDLE_TTL_SECONDS = 1800.0


def _user_text(user_item: dict) -> str:
    """user item content → 展示用纯文本（剥离存根块 / 图片占位 / 后台任务注记）"""
    from db.mongodb.repositories.agent_message_repo import AgentMessageRepository

    return AgentMessageRepository._user_text(user_item)


def _title_text(user_item: dict) -> str:
    """会话标题用的文字：展示文本去掉消息里的技能 / MCP / 文件引用（空白压成单个空格）"""
    text = KNOWLEDGE_REF.sub("", _user_text(user_item))
    return strip_file_refs(strip_mentions(text, collapse=True), collapse=True)


async def default_persist_turn(record: TurnRecord) -> None:
    """默认双库落库：用户轮写 user + assistant 两行，唤醒轮写单条 assistant 行"""
    try:
        from db.mongodb.repositories import agent_message_repo
        from db.mysql.repositories import agent_session_repo

        if record.trigger == "subagent":
            added = await agent_message_repo.insert_assistant_message(
                session_id=record.session_id,
                user_id=record.user_id,
                assistant_items=record.assistant_items,
                assistant_content=record.assistant_content,
                trace=record.trace,
                thinking_ms=record.thinking_ms,
                tool_calls=record.tool_calls or None,
                usage=record.usage,
                finish_reason=record.finish_reason,
                citations=record.citations or None,
                trigger="subagent",
                knowledge_scope=record.knowledge_scope,
                root_turn_id=record.root_turn_id,
                knowledge_version=record.knowledge_version,
                web_sources=record.web_sources,
            )
            first_msg = ""
        else:
            added = await agent_message_repo.insert_turn(
                session_id=record.session_id,
                user_id=record.user_id,
                user_item=record.user_item,
                assistant_items=record.assistant_items,
                attachments=record.attachments or None,
                knowledge_scope=record.knowledge_scope,
                root_turn_id=record.root_turn_id,
                knowledge_version=record.knowledge_version,
                web_sources=record.web_sources,
                assistant_content=record.assistant_content,
                trace=record.trace,
                thinking_ms=record.thinking_ms,
                tool_calls=record.tool_calls or None,
                usage=record.usage,
                finish_reason=record.finish_reason,
                citations=record.citations or None,
            )
            first_msg = _title_text(record.user_item)

        await asyncio.to_thread(
            agent_session_repo.touch_turn,
            session_id=record.session_id,
            user_id=record.user_id,
            first_message=first_msg,
            added_count=added,
            model=record.model,
            thinking_level=record.thinking_level,
        )
    except Exception:
        logger.error(f"turn 持久化失败: session={record.session_id}, trigger={record.trigger}")
        raise


async def default_persist_patch(
    session_id: str,
    call_id: str,
    record: Dict[str, Any],
    time_ms: Optional[float],
    updater: str,
) -> None:
    """默认 MongoDB 原子回写 tool_calls.$.subagent"""
    from db.mongodb.repositories import agent_message_repo

    await agent_message_repo.update_subagent_record(
        session_id=session_id,
        call_id=call_id,
        record=record,
        time_ms=time_ms,
        updater=updater,
    )


class SessionRuntime:
    """单个 session_id 的运行时托管单元"""

    def __init__(
        self,
        session: SessionState,
        *,
        auth_token: str = "",
        persist_turn_fn: Optional[PersistTurnFn] = None,
        persist_patch_fn: Optional[PersistPatchFn] = None,
    ) -> None:
        self.session = session
        self.last_auth_token = auth_token
        self.last_model: Optional[str] = None
        self.last_thinking_level: Optional[str] = None
        self.last_active_mono: float = time.monotonic()
        self.closed: bool = False

        self._persist_turn_fn: PersistTurnFn = persist_turn_fn or default_persist_turn
        self._persist_patch_fn: PersistPatchFn = persist_patch_fn or default_persist_patch

        self._subscribers: Set[WsSendFn] = set()
        self._active_turn_task: Optional[asyncio.Task] = None
        self._active_turn_trigger: Optional[str] = None
        # 首轮落库前也能通过 session.state 恢复；进程重启后以消息回放为准。
        self._last_user_scope: Optional[KnowledgeScope] = None
        # 刚被 stop、还在收尾的那一轮：不再算"进行中"，不能挡住用户紧接着的新发言
        self._stopping_task: Optional[asyncio.Task] = None
        # 正在进行的那一轮唤醒所汇报的通知（被打断 / 被停掉时据此放回）
        self._active_wakeup_batch: Optional[List[SubagentNotification]] = None
        self._preempting_wakeup: bool = False
        self._inbox: List[SubagentNotification] = []
        # 用户手动停掉过自动汇报的那批结果：并入下一次用户发言的上下文，不再自动唤醒
        self._held_results: List[SubagentNotification] = []
        self._cancelled_notes: List[Tuple[str, str]] = []
        self._persist_tasks: Set[asyncio.Task] = set()
        self._persist_lock = asyncio.Lock()

        self.bg_manager = BackgroundSubagentManager(
            session_id=session.session_id,
            send=self.broadcast,
            on_notify=self._on_subagent_notify,
            on_cancelled=self._on_subagent_cancelled,
            persist_patch=self._patch_subagent_record,
        )

    @property
    def session_id(self) -> str:
        return self.session.session_id

    @property
    def user_id(self) -> str:
        return self.session.user_id

    def touch(self, *, auth_token: str = "") -> None:
        self.last_active_mono = time.monotonic()
        if auth_token:
            self.last_auth_token = auth_token

    # ==================== WS 订阅与广播 ====================

    def subscribe(self, send_fn: WsSendFn, *, auth_token: str = "") -> None:
        self._subscribers.add(send_fn)
        self.touch(auth_token=auth_token)

    def unsubscribe(self, send_fn: WsSendFn) -> None:
        self._subscribers.discard(send_fn)
        self.last_active_mono = time.monotonic()

    async def broadcast(self, frame: dict) -> None:
        """向本会话全部在线 WS 订阅者扇出帧，并自动附加 session_id"""
        self.last_active_mono = time.monotonic()
        if not self._subscribers:
            return
        ftype = frame.get("type")
        if ftype != ServerFrameType.PONG.value:
            data = frame.get("data")
            if isinstance(data, dict) and "session_id" not in data:
                frame = {"type": ftype, "data": {**data, "session_id": self.session_id}}
        dead: List[WsSendFn] = []
        for sub in list(self._subscribers):
            try:
                await sub(frame)
            except Exception:  # noqa: BLE001 —— 断连的订阅者静默移除
                dead.append(sub)
        for sub in dead:
            self._subscribers.discard(sub)

    def state_payload(self) -> Dict[str, Any]:
        """构造 session.state 快照（供 session.subscribe 应答）"""
        running = self.is_turn_running()
        payload: Dict[str, Any] = {
            "session_id": self.session_id,
            "turn_running": running,
            "subagents": self.bg_manager.active_snapshots(),
        }
        if running and self._active_turn_trigger:
            payload["turn_trigger"] = self._active_turn_trigger
        if self._last_user_scope is not None:
            payload["knowledge_scope"] = self._last_user_scope.snapshot()
        return payload

    def is_turn_running(self) -> bool:
        """有没有一个"算数"的主 turn 在跑（刚被 stop、还在收尾的那个不算：不能挡住紧接着的新发言）"""
        task = self._active_turn_task
        return task is not None and not task.done() and task is not self._stopping_task

    def is_idle(self) -> bool:
        return (
            not self._subscribers
            and not self.is_turn_running()
            and not self.bg_manager.has_running()
            and not self._inbox
            and not self._persist_tasks
        )

    # ==================== 用户轮 / 停止 / 唤醒 ====================

    async def start_user_turn(
        self,
        *,
        message: str,
        knowledge_scope: KnowledgeScope = AUTO_SCOPE,
        model: str = "",
        thinking_level: str = "",
        auth_token: str = "",
        attachments: Optional[List[Dict[str, Any]]] = None,
        stubs_block: str = "",
        image_parts: Optional[List[Dict[str, Any]]] = None,
    ) -> bool:
        """发起一轮用户对话；已有用户主 turn 在跑返回 False（后台子任务不阻塞）。

        正在跑的是自动唤醒回复时由用户发言抢占：取消它、未汇报完的结果放回收件箱，
        等这一轮用户对话结束后再汇报。
        """
        if self.closed:
            return False
        if self.is_turn_running():
            if self._active_turn_trigger != "subagent":
                return False
            await self._cancel_wakeup_turn(preempt=True)

        self.touch(auth_token=auth_token)
        if model:
            self.last_model = model
        if thinking_level:
            self.last_thinking_level = thinking_level

        # 用户停掉过自动汇报的结果并入本轮上下文（只作参考，不进展示气泡）
        results_context = ""
        if self._held_results and not knowledge_scope.strict and not KNOWLEDGE_REF.search(message):
            results_context = format_results_context(list(self._held_results))
            self._held_results.clear()
        # 把当前仍在跑的任务和刚被手动停止的任务编成尾部注记，只进本轮 LLM 输入；
        # cancelled 注记等本轮成功结束后再消费，避免本轮中途取消导致注记丢失
        running_runs = self.bg_manager.running_runs()
        cancelled_snapshot = list(self._cancelled_notes)
        status_note = "\n\n".join(
            part
            for part in (results_context, format_status_note(running_runs, cancelled_snapshot))
            if part
        )

        self._active_turn_trigger = "user"
        self._last_user_scope = knowledge_scope
        self._active_turn_task = asyncio.create_task(
            self._run_turn_task(
                trigger="user",
                message=message,
                turn_token=auth_token,
                knowledge_scope=knowledge_scope,
                model=model or None,
                thinking_level=thinking_level or None,
                attachments=attachments,
                stubs_block=stubs_block,
                image_parts=image_parts,
                status_note=status_note,
                consumed_cancelled_count=0 if knowledge_scope.strict else len(cancelled_snapshot),
            ),
            name=f"turn-user-{self.session_id}",
        )
        return True

    def stop_main_turn(self) -> bool:
        """只停止当前主 turn（用户轮或自动唤醒回复），不动后台子智能体。

        只发取消、不等收尾（不阻塞 WS 接收循环）；收尾在该任务自己的取消分支里。
        """
        if not self.is_turn_running():
            return False
        task = self._active_turn_task
        assert task is not None
        self._stopping_task = task
        task.cancel()
        return True

    async def _cancel_wakeup_turn(self, *, preempt: bool) -> None:
        """取消正在进行的自动唤醒回复并等它收尾。preempt=True 表示被用户发言抢占。"""
        task = self._active_turn_task
        if task is None or self._active_turn_trigger != "subagent":
            return
        self._stopping_task = task
        self._preempting_wakeup = preempt
        try:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        finally:
            self._preempting_wakeup = False

    def stop_subagent(self, call_id: str) -> bool:
        """单独停止一个后台子智能体，不影响主 turn 和其他子智能体"""
        self.touch()
        return self.bg_manager.stop_one(call_id)

    async def _on_subagent_notify(self, note: SubagentNotification) -> None:
        if self.closed:
            return
        self.touch()
        self._inbox.append(note)
        if not self.is_turn_running():
            self._schedule_wakeup()

    def _on_subagent_cancelled(self, call_id: str, question: str) -> None:
        if not self.closed:
            self._cancelled_notes.append((call_id, question))

    def _schedule_wakeup(self) -> None:
        """把收件箱里所有已就绪的后台完成通知合并为一轮自动唤醒 turn"""
        if (
            self.closed
            or self._preempting_wakeup
            or self.is_turn_running()
            or not self._inbox
        ):
            return
        root_id = self._inbox[0].root_turn_id
        batch = [note for note in self._inbox if note.root_turn_id == root_id]
        self._inbox = [note for note in self._inbox if note.root_turn_id != root_id]
        self._active_wakeup_batch = batch

        prompt = format_wakeup_prompt(batch)
        seed_citations: List[Dict[str, Any]] = []
        for note in batch:
            seed_citations.extend(note.citations)
        # 唤醒时若仍有其他后台任务在跑，附上当前运行清单避免主模型重复派发
        status_note = format_status_note(self.bg_manager.running_runs(), [])
        subagent_ids = [note.call_id for note in batch]
        # 合并汇报时不能借下一轮或另一个任务的权限范围重新查库。
        scope = batch[0].knowledge_scope
        if root_id or any(note.knowledge_scope != scope or KNOWLEDGE_REF.search(note.question) for note in batch):
            scope = KnowledgeScope(mode="off")

        self._active_turn_trigger = "subagent"
        self._active_turn_task = asyncio.create_task(
            self._run_turn_task(
                trigger="subagent",
                message=prompt,
                wakeup_root=root_id,
                knowledge_scope=scope,
                model=self.last_model,
                thinking_level=self.last_thinking_level,
                seed_citations=seed_citations,
                seed_web_sources={s["url"]: s for note in batch for s in note.web_sources},
                status_note=status_note,
                subagent_ids=subagent_ids,
            ),
            name=f"turn-wakeup-{self.session_id}",
        )

    async def _patch_subagent_record(
        self, call_id: str, record: Dict[str, Any], time_ms: Optional[float]
    ) -> None:
        await self._persist_patch_fn(self.session_id, call_id, record, time_ms, self.user_id)

    async def _run_turn_task(
        self,
        *,
        trigger: str,
        message: str,
        knowledge_scope: KnowledgeScope = AUTO_SCOPE,
        model: Optional[str] = None,
        thinking_level: Optional[str] = None,
        attachments: Optional[List[Dict[str, Any]]] = None,
        stubs_block: str = "",
        image_parts: Optional[List[Dict[str, Any]]] = None,
        seed_citations: Optional[List[Dict[str, Any]]] = None,
        seed_web_sources: Optional[Dict[str, Dict[str, str]]] = None,
        status_note: str = "",
        subagent_ids: Optional[List[str]] = None,
        consumed_cancelled_count: int = 0,
        turn_token: str = "",
        wakeup_root: Optional[str] = None,
    ) -> None:
        barrier = TurnPersistBarrier()
        persisting_scheduled = False
        owner = asyncio.current_task()

        async def send_turn(frame: dict) -> None:
            # A provider may consume cancellation and deliver a final buffered chunk.
            # Background tasks have their own call IDs and outlive this foreground lease.
            if self.closed or owner is not self._active_turn_task or owner is self._stopping_task:
                raise asyncio.CancelledError
            await self.broadcast(frame)

        try:
            if trigger == "user":
                await send_turn(make_frame(ServerFrameType.SESSION_READY, session_id=self.session_id))
            started_payload: Dict[str, Any] = {"session_id": self.session_id, "trigger": trigger}
            if knowledge_scope != AUTO_SCOPE:
                started_payload["knowledge_scope"] = knowledge_scope.snapshot()
            if subagent_ids:
                started_payload["subagent_ids"] = subagent_ids
            await send_turn(make_frame(ServerFrameType.TURN_STARTED, **started_payload))

            deps = ToolDeps(
                user_id=self.user_id,
                auth_token=turn_token if trigger == "user" else self.last_auth_token,
                agent_id="homepage",
                knowledge_scope=knowledge_scope,
                web_sources=seed_web_sources or {},
                session_id=self.session_id,
            )
            with measure_http():
                record = await run_turn(
                    send_turn, self.session, message, deps,
                    model=model, thinking_level=thinking_level,
                    attachments=attachments, stubs_block=stubs_block, image_parts=image_parts,
                    bg_manager=self.bg_manager, persist_barrier=barrier, trigger=trigger,
                    seed_citations=seed_citations, wakeup_root=wakeup_root, status_note=status_note,
                )
            if consumed_cancelled_count > 0:
                del self._cancelled_notes[:consumed_cancelled_count]
            if trigger == "subagent":
                self._active_wakeup_batch = None

            async def _persist_and_signal() -> None:
                ok = False
                try:
                    # 同一会话的落库严格按轮次顺序串行：防止后续唤醒轮抢在派发轮之前入库
                    async with self._persist_lock:
                        await self._persist_turn_fn(record)
                    ok = True
                except Exception as exc:
                    logger.warning("会话未落库，跳过子任务回写: {}", type(exc).__name__)
                finally:
                    barrier.mark(persisted=ok)

            ptask = asyncio.create_task(_persist_and_signal())
            self._persist_tasks.add(ptask)
            ptask.add_done_callback(self._persist_tasks.discard)
            persisting_scheduled = True
        except asyncio.CancelledError:
            barrier.mark(persisted=False)
            if trigger == "subagent" and self._active_wakeup_batch and not self.closed:
                # 后台的真实结果只经由唤醒提示词进入主模型上下文：汇报没发出去就不能丢
                batch = self._active_wakeup_batch
                self._active_wakeup_batch = None
                if self._preempting_wakeup:
                    self._inbox[:0] = batch
                else:
                    self._held_results[:0] = batch
            if not self.closed and owner is self._active_turn_task:
                # 被用户发言抢占的那一轮带上 preempted：前端不动状态，紧接着的 turn.started 收拾现场
                extra = {"cancelled": True, "preempted": True} if (
                    trigger == "subagent" and self._preempting_wakeup
                ) else {"cancelled": True}
                await self.broadcast(make_error_frame("chat_stream", "turn cancelled", extra))
            raise
        except Exception as e:  # noqa: BLE001
            barrier.mark(persisted=False)
            logger.error("turn crashed: session={} trigger={} error={}", self.session_id, trigger, type(e).__name__)
            if not self.closed and owner is self._active_turn_task:
                await self.broadcast(make_error_frame("chat_stream", "本轮对话未完成，请稍后重试。"))
        finally:
            me = asyncio.current_task()
            if not persisting_scheduled:
                barrier.mark(persisted=False)
            # 只清理自己这一轮的登记：被 stop 后用户紧接着发言时，这里登记的已经是新一轮的任务
            if self._stopping_task is me:
                self._stopping_task = None
            if self._active_turn_task is me:
                self._active_turn_task = None
                self._active_turn_trigger = None
            self.last_active_mono = time.monotonic()
            # 当前轮刚结束，如收件箱里已有待汇报的后台完成通知，立即续跑唤醒轮
            #（被用户发言抢占时不动：紧接着就是用户的那一轮）
            if self._inbox and not self.closed and not self._preempting_wakeup:
                self._schedule_wakeup()

    # ==================== 回放叠加与生命周期清理 ====================

    def overlay_replay_messages(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """HTTP 回放时把内存实时状态叠加到 running 记录上；内存中不存在则降级为 cancelled"""
        for msg in items:
            for tc in msg.get("tool_calls") or []:
                sub = tc.get("subagent")
                if not isinstance(sub, dict) or sub.get("status") != "running":
                    continue
                live = self.bg_manager.live_record(str(tc.get("id") or ""))
                if live is not None:
                    tc["subagent"] = live
                else:
                    tc["subagent"] = {**sub, "status": "cancelled"}
        return items

    async def shutdown(self, *, clear_history: bool = False) -> None:
        """停止本会话活跃主 turn 与全部后台子智能体（会话删除/清空/应用关闭）"""
        self.closed = True
        self._inbox.clear()
        self._held_results.clear()
        self._cancelled_notes.clear()
        task = self._active_turn_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._active_turn_task = None
        self._active_turn_trigger = None
        self._active_wakeup_batch = None
        await self.bg_manager.cancel_all(silent=True)
        if self._persist_tasks:
            await asyncio.gather(*list(self._persist_tasks), return_exceptions=True)
        if clear_history:
            from src.runtime.citations import CitationRegistry

            self.session.history = []
            self.session.persisted_count = 0
            self.session.citations = CitationRegistry()
            self.session.spawn_count = 0
            self.closed = False


class SessionRuntimeRegistry:
    """进程级会话运行时注册表（按 session_id 索引）"""

    def __init__(self) -> None:
        self._runtimes: Dict[str, SessionRuntime] = {}

    def get(self, session_id: str) -> Optional[SessionRuntime]:
        return self._runtimes.get(session_id)

    def _evict_idle(self) -> None:
        now = time.monotonic()
        stale = [
            sid
            for sid, rt in self._runtimes.items()
            if rt.is_idle() and (now - rt.last_active_mono) > _IDLE_TTL_SECONDS
        ]
        for sid in stale:
            self._runtimes.pop(sid, None)

    async def get_or_load(
        self,
        session_id: str,
        user_id: str,
        *,
        auth_token: str = "",
    ) -> Tuple[Optional[SessionRuntime], Optional[str]]:
        """获取或从库重建会话运行时，返回 (runtime, error_message)"""
        self._evict_idle()
        rt = self._runtimes.get(session_id)
        if rt is not None:
            if rt.user_id and rt.user_id != user_id:
                return None, "session owned by another user"
            rt.touch(auth_token=auth_token)
            return rt, None

        # 进程重启 / 首次接入：校验归属并从库重建 LLM 上下文
        try:
            from db.mongodb.repositories import agent_message_repo
            from db.mysql.repositories import agent_session_repo

            info = await asyncio.to_thread(agent_session_repo.get_session, session_id)
            if info is not None and info["user_id"] != user_id:
                return None, "session owned by another user"
            items = await agent_message_repo.list_items(session_id)
        except Exception:  # noqa: BLE001 —— 库不可达时按新会话继续（不阻断）
            items = []

        session = SessionState(
            session_id=session_id,
            user_id=user_id,
            history=items,
            persisted_count=len(items),
        )
        try:
            await restore_session_state(session, items)
        except Exception:  # noqa: BLE001
            pass

        rt = SessionRuntime(session, auth_token=auth_token)
        self._runtimes[session_id] = rt
        return rt, None

    def overlay_replay(self, session_id: str, message_items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """给 HTTP 回放结果叠加实时状态；进程重启后无内存运行时，把残留 running 降级为 cancelled"""
        rt = self._runtimes.get(session_id)
        if rt is not None:
            return rt.overlay_replay_messages(message_items)
        for msg in message_items:
            for tc in msg.get("tool_calls") or []:
                sub = tc.get("subagent")
                if isinstance(sub, dict) and sub.get("status") == "running":
                    tc["subagent"] = {**sub, "status": "cancelled"}
        return message_items

    async def close_session(self, session_id: str) -> None:
        """会话被删除：停止全部任务并从注册表移除"""
        rt = self._runtimes.pop(session_id, None)
        if rt is not None:
            await rt.shutdown(clear_history=False)

    async def reset_session(self, session_id: str) -> None:
        """会话消息被清空：停止全部任务并重置内存上下文"""
        rt = self._runtimes.get(session_id)
        if rt is not None:
            await rt.shutdown(clear_history=True)

    async def shutdown_all(self) -> None:
        """应用关闭时优雅取消全部会话的活跃任务"""
        runtimes = list(self._runtimes.values())
        self._runtimes.clear()
        if runtimes:
            await asyncio.gather(
                *(rt.shutdown(clear_history=False) for rt in runtimes), return_exceptions=True
            )


session_runtime_registry = SessionRuntimeRegistry()
