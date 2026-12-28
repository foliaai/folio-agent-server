#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""=================================================
@PROJECT_NAME: agent_apps
@File    : sessions.py（api/routes/v1）
@Author  : caixiongjiang
@Date    : 2026/10/04
@Function:
    通用 Agent 会话 REST 路由（前端历史会话侧栏数据源，接口形状与 AKS 的
    /api/chat/sessions 对齐——分页字段 / 软删语义 / 回放正序分页）。

    POST   /api/v1/sessions                       建会话
    GET    /api/v1/sessions?page&page_size        会话列表（活跃度倒序）
    GET    /api/v1/sessions/{sid}                 会话详情
    PATCH  /api/v1/sessions/{sid}                 重命名
    DELETE /api/v1/sessions/{sid}                 软删
    GET    /api/v1/sessions/{sid}/messages        消息回放（正序分页）
    DELETE /api/v1/sessions/{sid}/messages        清空消息（会话保留）

    repository 为同步 SQLAlchemy，路由层统一 asyncio.to_thread 包装。
@Modify History:
@Copyright：Copyright(c) 2024-2026. All Rights Reserved
=================================================="""

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, Field

from api.dependencies.auth import get_current_user_id
from db.mongodb.repositories import agent_message_repo
from db.mysql.repositories import agent_session_repo
from src.runtime.session_runtime import session_runtime_registry

router = APIRouter(tags=["Sessions"])


def _reasoning_text(item: dict) -> str:
    """reasoning item 正文：summary/content 列表里的 text part 拼接（缺形状返回空）"""
    parts: list[str] = []
    for key in ("summary", "content"):
        v = item.get(key)
        if isinstance(v, str):
            if v:
                parts.append(v)
        elif isinstance(v, list):
            for p in v:
                if isinstance(p, dict) and p.get("text"):
                    parts.append(str(p["text"]))
    return "".join(parts)


def _message_text(item: dict) -> str:
    """assistant message item 正文：content 是字符串，或 output_text part 列表
    （取法与落库 content 的 _extract_assistant_text 一致）"""
    content = item.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    return ""


def _build_segments(m) -> list | None:
    """
    assistant 行：从 items（SDK 原生 input items，按发生顺序）派生一轮的有序段，
    供前端按发生顺序渲染（思考 / 工具 / 文字消息各就各位，而非整轮思考固定在
    首行、工具固定在正文之上）。
    - reasoning item → {"kind": "thinking", "text": …}
    - function_call item → {"kind": "tool", "id": call_id, "name": …}
      （id 与 tool_calls[].id 同为 call_id，前端据此取参数/结果/耗时）
    - assistant message item → {"kind": "text", "id": "msg-<items 序号>", "text": …}
      调用工具之前 / 之间说的话是过程旁白；最后一条文字消息是最终回答，
      只打 {"final": true} 不重复下发正文（与行上的 content 相同，前端取 content）
    无 items 或派生为空 → None，前端按无轨迹渲染。
    """
    if m.role != "assistant":
        return None
    segs: list[dict] = []
    final_idx: int | None = None
    for i, it in enumerate(m.items or []):
        if not isinstance(it, dict):
            continue
        it_type = it.get("type")
        if it_type == "reasoning":
            text = _reasoning_text(it)
            if text:
                segs.append({"kind": "thinking", "text": text})
        elif it_type == "function_call":
            call_id = it.get("call_id") or it.get("id") or ""
            if call_id:
                segs.append({"kind": "tool", "id": call_id, "name": it.get("name") or ""})
        elif it_type == "message" and it.get("role") == "assistant":
            text = _message_text(it)
            if text.strip():
                final_idx = len(segs)
                # id 用 items 里的序号：SDK 给没带 id 的消息项补的是同一个占位符，直接用会撞
                segs.append({"kind": "text", "id": f"msg-{i}", "text": text})
    if final_idx is not None:
        segs[final_idx] = {"kind": "text", "id": segs[final_idx]["id"], "final": True}
    # Guarded turns retain only the approved message in SDK history.
    if getattr(m, "knowledge_version", None) == "mcp_v1" and not any(s["kind"] == "tool" for s in segs):
        segs[:0] = [{"kind": "tool", "id": tc.id, "name": tc.name} for tc in m.tool_calls or []]
    return segs or None


def _to_message_item(m) -> dict:
    """Mongo AgentMessage → 前端字段（与旧 MySQL 版响应同形，前端零改动）"""
    return {
        "message_id": m.id,
        "session_id": m.session_id,
        "role": m.role,
        "trigger": getattr(m, "trigger", None),
        "knowledge_scope": getattr(m, "knowledge_scope", None),
        "root_turn_id": getattr(m, "root_turn_id", None),
        "knowledge_version": getattr(m, "knowledge_version", None),
        "web_sources": getattr(m, "web_sources", []),
        "content": m.content or "",
        "thinking": m.thinking,
        "thinking_ms": m.thinking_ms,
        # 子 agent 的记录去掉空字段：回放时的形状与实时的 subagent.done 帧一致
        "tool_calls": [
            {**tc.model_dump(), "subagent": tc.subagent.model_dump(exclude_none=True) if tc.subagent else None}
            for tc in (m.tool_calls or [])
        ],
        "usage": m.usage.model_dump() if m.usage else None,
        "attachments": m.attachments or [],
        "finish_reason": m.finish_reason,
        "citations": m.citations or [],
        "create_time": m.create_time.isoformat() if m.create_time else None,
        "segments": _build_segments(m),
    }


class CreateSessionBody(BaseModel):
    title: str = Field(default="新会话", max_length=255)
    model: str | None = None
    thinking_level: str = "off"


class RenameSessionBody(BaseModel):
    title: str = Field(min_length=1, max_length=255)


def _owned_or_404(session_id: str, user_id: str) -> dict:
    info = agent_session_repo.get_session(session_id)
    if info is None or info["user_id"] != user_id:
        raise HTTPException(status_code=404, detail="session not found")
    return info


@router.post("", summary="创建会话")
async def create_session(
    body: CreateSessionBody,
    user_id: str = Depends(get_current_user_id),
):
    info = await asyncio.to_thread(
        agent_session_repo.create_session,
        user_id=user_id,
        title=body.title,
        model=body.model or None,
        thinking_level=body.thinking_level,
    )
    return {"code": 0, "message": "ok", "data": info}


@router.get("", summary="会话列表（活跃度倒序）")
async def list_sessions(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    user_id: str = Depends(get_current_user_id),
):
    items, total = await asyncio.to_thread(
        agent_session_repo.list_sessions,
        user_id=user_id,
        page=page,
        page_size=page_size,
    )
    return {
        "code": 0,
        "message": "ok",
        "data": {"items": items, "total": total, "page": page, "page_size": page_size},
    }


@router.get("/{session_id}", summary="会话详情")
async def get_session(
    session_id: str = Path(min_length=1, max_length=64),
    user_id: str = Depends(get_current_user_id),
):
    info = await asyncio.to_thread(_owned_or_404, session_id, user_id)
    return {"code": 0, "message": "ok", "data": info}


@router.patch("/{session_id}", summary="重命名会话")
async def rename_session(
    body: RenameSessionBody,
    session_id: str = Path(min_length=1, max_length=64),
    user_id: str = Depends(get_current_user_id),
):
    await asyncio.to_thread(_owned_or_404, session_id, user_id)
    info = await asyncio.to_thread(
        agent_session_repo.rename_session,
        session_id=session_id,
        title=body.title,
        user_id=user_id,
    )
    return {"code": 0, "message": "ok", "data": info}


@router.delete("/{session_id}", summary="软删会话")
async def delete_session(
    session_id: str = Path(min_length=1, max_length=64),
    user_id: str = Depends(get_current_user_id),
):
    await asyncio.to_thread(_owned_or_404, session_id, user_id)
    ok = await asyncio.to_thread(
        agent_session_repo.soft_delete_session,
        session_id=session_id,
        user_id=user_id,
    )
    if not ok:
        raise HTTPException(status_code=404, detail="session not found")
    # 取消该会话活跃主 turn 与后台子智能体，避免写回已删会话
    await session_runtime_registry.close_session(session_id)
    return {"code": 0, "message": "ok", "data": {"session_id": session_id}}


@router.get("/{session_id}/messages", summary="消息回放（正序分页）")
async def list_messages(
    session_id: str = Path(min_length=1, max_length=64),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    user_id: str = Depends(get_current_user_id),
):
    await asyncio.to_thread(_owned_or_404, session_id, user_id)
    rows = await agent_message_repo.list_by_session(
        session_id, limit=page_size, skip=(page - 1) * page_size
    )
    total = await agent_message_repo.count_by_session(session_id)
    items = session_runtime_registry.overlay_replay(
        session_id, [_to_message_item(m) for m in rows]
    )
    return {
        "code": 0,
        "message": "ok",
        "data": {"items": items, "total": total, "page": page, "page_size": page_size},
    }


@router.delete("/{session_id}/messages", summary="清空消息（会话保留）")
async def clear_messages(
    session_id: str = Path(min_length=1, max_length=64),
    user_id: str = Depends(get_current_user_id),
):
    await asyncio.to_thread(_owned_or_404, session_id, user_id)
    await session_runtime_registry.reset_session(session_id)
    await agent_message_repo.soft_delete_by_session(session_id, updater=user_id)
    await asyncio.to_thread(
        agent_session_repo.reset_message_count,
        session_id=session_id,
        user_id=user_id,
    )
    return {"code": 0, "message": "ok", "data": {"session_id": session_id}}
