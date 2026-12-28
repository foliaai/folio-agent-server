#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""=================================================
@PROJECT_NAME: agent_apps
@File    : agent_message_repo.py
@Author  : caixiongjiang
@Date    : 2026/10/04
@Function:
    AgentMessage Repository（MongoDB，对齐 AKS chat_message_repo 的访问面）

    - ``insert_turn``     : 一轮两行（user + assistant）原子写入
    - ``list_by_session`` : 回放（按 create_time/_id 正序分页）
    - ``list_items``      : LLM 上下文装配（正序拉行展开 items）
    - ``list_citations``  : 会话里已落库的引用（重建会话的引用编号用）
    - ``count_by_session``: 会话内活跃消息数
    - ``soft_delete_by_session``: 清空消息（软删，会话保留在 MySQL 侧）
@Modify History:
@Copyright：Copyright(c) 2024-2026. All Rights Reserved
=================================================="""

import time
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

from loguru import logger

from db.mongodb.models.agent_message import AgentMessage, SubagentRecordEntry, ToolCallEntry, UsageRecord
from db.mongodb.repositories.base_repository import BaseRepository


def _message_id() -> str:
    # 纳秒时间前缀：同一秒内写入的多行按 _id 字典序即时间序
    return f"agentmsg_{int(time.time() * 1e9):019d}_{uuid.uuid4().hex[:8]}"


class AgentMessageRepository(BaseRepository[AgentMessage]):
    """AgentMessage Repository（异步）"""

    def __init__(self) -> None:
        super().__init__(AgentMessage)

    # ==================== 写入 ====================

    @staticmethod
    def _user_text(user_item: Dict[str, Any]) -> str:
        """
        user item content → 展示用纯文本（发送时用户输入的原文）。

        清洗两类注入文本（LLM 上下文专用，不该给用户看，回放一致性）：
        - 存根块：message 后拼接的 ``\n\n[本次会话附件]...``（§4.3 首轮注入）；
        - 图片占位：D12 净化替换出的 ``[图片附件 ...]`` text part；
        - 消息里引用了、但本轮不可用的 MCP 服务 / 工具：尾部拼接的 ``[指定技能与工具]...``
          隐藏注记（ADR-0006）。消息里的技能 / MCP 引用本身是用户发出的原文，保留。
        注意 items 原样保留（LLM 装配依赖存根），只清洗 content 展示字段。
        """
        content = user_item.get("content", "")
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = "".join(
                part.get("text", "")
                for part in content
                if isinstance(part, dict) and not str(part.get("text", "")).startswith("[图片附件")
            )
        else:
            text = str(content or "")
        for marker_text in (
            "[本次会话附件]",
            "[后台任务状态]",
            "[后台任务结果]",
            "[指定技能与工具]",
        ):
            marker = text.find(marker_text)
            if marker >= 0:
                text = text[:marker]
        return text.strip()

    async def insert_turn(
        self,
        *,
        session_id: str,
        user_id: str,
        user_item: Dict[str, Any],
        assistant_items: List[Dict[str, Any]],
        assistant_content: str,
        thinking: Optional[str] = None,
        thinking_ms: Optional[float] = None,
        tool_calls: Optional[List[Dict[str, Any]]] = None,
        usage: Optional[Dict[str, Any]] = None,
        finish_reason: Optional[str] = None,
        attachments: Optional[List[Dict[str, Any]]] = None,
        knowledge_scope: Optional[Dict[str, Any]] = None,
        root_turn_id: Optional[str] = None,
        knowledge_version: Optional[str] = None,
        web_sources: Optional[List[Dict[str, str]]] = None,
        citations: Optional[List[Dict[str, Any]]] = None,
    ) -> int:
        """
        落一轮对话（user + assistant 两行，同时间戳写入保持 _id 有序）。

        Returns:
            写入条数（正常为 2）
        """
        try:
            docs = [
                AgentMessage(
                    _id=_message_id(),
                    session_id=session_id,
                    user_id=user_id,
                    role="user",
                    content=self._user_text(user_item),
                    items=[user_item],
                    attachments=attachments or [],
                    creator=user_id,
                    updater=user_id,
                ),
                AgentMessage(
                    _id=_message_id(),
                    session_id=session_id,
                    user_id=user_id,
                    role="assistant",
                    knowledge_scope=knowledge_scope,
                    root_turn_id=root_turn_id,
                    knowledge_version=knowledge_version,
                    web_sources=web_sources or [],
                    content=assistant_content,
                    thinking=thinking,
                    thinking_ms=thinking_ms,
                    tool_calls=[ToolCallEntry(**tc) for tc in (tool_calls or [])],
                    usage=UsageRecord(**usage) if usage else None,
                    finish_reason=finish_reason,
                    citations=citations or [],
                    items=assistant_items,
                    creator=user_id,
                    updater=user_id,
                ),
            ]
            await AgentMessage.insert_many(docs)
            return len(docs)
        except Exception as e:  # noqa: BLE001
            logger.error(f"落库 turn 失败: session={session_id}, err={e}", exc_info=True)
            raise

    async def insert_assistant_message(
        self,
        *,
        session_id: str,
        user_id: str,
        assistant_items: List[Dict[str, Any]],
        assistant_content: str,
        thinking: Optional[str] = None,
        thinking_ms: Optional[float] = None,
        tool_calls: Optional[List[Dict[str, Any]]] = None,
        usage: Optional[Dict[str, Any]] = None,
        finish_reason: Optional[str] = None,
        citations: Optional[List[Dict[str, Any]]] = None,
        trigger: str = "subagent",
        knowledge_scope: Optional[Dict[str, Any]] = None,
        root_turn_id: Optional[str] = None,
        knowledge_version: Optional[str] = None,
        web_sources: Optional[List[Dict[str, str]]] = None,
    ) -> int:
        """
        落单条 assistant 行（后台子任务完成后的自动唤醒轮）。

        items 里保留系统通知 user item + 本轮 assistant items（list_items 重建
        LLM 上下文时保持合法交替结构），但表里不写假 user 气泡行，回放干净。
        """
        try:
            doc = AgentMessage(
                _id=_message_id(),
                session_id=session_id,
                user_id=user_id,
                role="assistant",
                knowledge_scope=knowledge_scope,
                root_turn_id=root_turn_id,
                knowledge_version=knowledge_version,
                web_sources=web_sources or [],
                trigger=trigger,  # type: ignore[arg-type]
                content=assistant_content,
                thinking=thinking,
                thinking_ms=thinking_ms,
                tool_calls=[ToolCallEntry(**tc) for tc in (tool_calls or [])],
                usage=UsageRecord(**usage) if usage else None,
                finish_reason=finish_reason,
                citations=citations or [],
                items=assistant_items,
                creator=user_id,
                updater=user_id,
            )
            await doc.insert()
            return 1
        except Exception as e:  # noqa: BLE001
            logger.error(f"落库唤醒 assistant 行失败: session={session_id}, err={e}", exc_info=True)
            raise

    async def update_subagent_record(
        self,
        *,
        session_id: str,
        call_id: str,
        record: Dict[str, Any],
        time_ms: Optional[float] = None,
        updater: str = "",
    ) -> bool:
        """
        原子回写已落库消息里指定 tool_calls[i].subagent（后台子任务终态回填）。

        使用 MongoDB 位置操作符 `$` 按 call_id 定位，并行完成的多个子智能体互不覆盖。
        """
        try:
            validated = SubagentRecordEntry(**record).model_dump(exclude_none=True)
            patch: Dict[str, Any] = {
                "tool_calls.$.subagent": validated,
                "update_time": datetime.now(),
            }
            if time_ms is not None:
                patch["tool_calls.$.time_ms"] = time_ms
            if updater:
                patch["updater"] = updater
            coll = self.model.get_pymongo_collection()
            res = await coll.update_one(
                {"session_id": session_id, "deleted": 0, "tool_calls.id": call_id},
                {"$set": patch},
            )
            return bool(res.matched_count)
        except Exception as e:  # noqa: BLE001
            logger.error(
                f"回写子 agent 记录失败: session={session_id}, call_id={call_id}, err={e}",
                exc_info=True,
            )
            return False

    # ==================== 读取 ====================

    async def list_by_session(
        self,
        session_id: str,
        *,
        limit: int = 50,
        skip: int = 0,
        ascending: bool = True,
        include_deleted: bool = False,
    ) -> List[AgentMessage]:
        """回放：按 create_time/_id 正序分页（user 行在前，轮内顺序稳定）"""
        try:
            sort_dir = 1 if ascending else -1
            return await self.find(
                limit=limit,
                skip=skip,
                include_deleted=include_deleted,
                sort=[("create_time", sort_dir), ("_id", sort_dir)],
                session_id=session_id,
            )
        except Exception as e:  # noqa: BLE001
            logger.error(f"拉取会话历史失败: {e}", exc_info=True)
            return []

    async def list_items(self, session_id: str, *, limit: int = 200) -> List[Dict[str, Any]]:
        """
        LLM 上下文装配：按时间正序拉行展开 items 拼接（零转换）。
        以行为原子单位截断，永不破坏 function_call 与其 output 的配对。
        """
        rows = await self.list_by_session(session_id, limit=limit)
        items: List[Dict[str, Any]] = []
        for r in rows:
            items.extend(r.items or [])
        return items

    async def list_citations(self, session_id: str, *, limit: int = 200) -> List[List[Dict[str, Any]]]:
        """
        会话里已落库的引用，按时间正序，一批一个元素（进程重启后重建会话的引用编号用）。
        取两处：各次子 agent 调用带回的全部引用（最全），以及各行正文引用到的引用。
        """
        rows = await self.list_by_session(session_id, limit=limit)
        lists: List[List[Dict[str, Any]]] = []
        for r in rows:
            if r.role != "assistant":
                continue
            for tc in r.tool_calls or []:
                if tc.subagent and tc.subagent.citations:
                    lists.append([c for c in tc.subagent.citations if isinstance(c, dict)])
            if r.citations:
                lists.append([c for c in r.citations if isinstance(c, dict)])
        return lists

    # ==================== 计数 / 删除 ====================

    async def count_by_session(self, session_id: str) -> int:
        return await self.count(session_id=session_id)

    async def soft_delete_by_session(self, session_id: str, *, updater: str = "") -> int:
        """软删会话内全部活跃消息（清空消息，会话保留）"""
        try:
            result = await self.model.find(
                {"session_id": session_id, "deleted": 0}
            ).update(
                {
                    "$set": {
                        "deleted": 1,
                        "updater": updater,
                        "update_time": datetime.now(),
                    }
                }
            )
            modified = result.modified_count if result else 0
            logger.debug(f"软删除会话 {session_id} 下的消息 {modified} 条")
            return modified
        except Exception as e:  # noqa: BLE001
            logger.error(f"批量软删除会话消息失败: {e}", exc_info=True)
            return 0


# 全局实例
agent_message_repo = AgentMessageRepository()
