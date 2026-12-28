#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""=================================================
@PROJECT_NAME: agent_apps
@File    : chat.py（api/routes/ws）
@Author  : caixiongjiang
@Date    : 2026/10/03
@Function:
    首页 agent WebSocket（/api/v1/chat/ws，经 Caddy 网关 WS 透传）。
    帧协议见 src/runtime/ws_protocol.py（平台协议，对齐 AKS）。
    鉴权：握手 query ?token=<JWT>（auth-core 的 ws 依赖）；
    每连接至多一个进行中 turn（start 期间再 start 会被拒，先 stop）。

    会话（v1.0.0 落库版）：
    - LLM 上下文：进程内存缓存（SessionState.history）+ agent_message 表；
      进程重启后按 session_id 从库重建（load_items）
    - 落库：turn 正常结束后 persist_turn（user + assistant 两行）；
      中断不落（items 可能不完整，persisted_count 不推进）
    - 归属：内存与库两侧都校验 user_id，防跨用户续聊
@Modify History:
    2026-10-04 会话落库（agent_session/agent_message，同构不共表）
    2026-12-10 技能 / MCP 的选中项改成写进 message 的引用（docs/adr/0006），
    start 帧不再带 forced_skill_names / forced_tool_names
    2026-12-10 消息里的文件 / 分组引用（[@名字](file://…) / [@名字](folder://…)）并入
    本轮的附件装配，协议不变

@Copyright：Copyright(c) 2024-2026. All Rights Reserved
=================================================="""

import base64
import uuid

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from loguru import logger

from api.dependencies.auth import get_current_user_id_ws
from src.runtime.knowledge_scope import KNOWLEDGE_REF, KnowledgeScope
from src.runtime.session_runtime import SessionRuntime, session_runtime_registry
from src.runtime.ws_protocol import (
    ClientFrameType,
    ServerFrameType,
    make_error_frame,
    make_frame,
    parse_client_frame,
)
from src.service.workspace.file_mentions import (
    MAX_REF_FILES,
    attachment_error_text,
    merge_file_ids,
    resolve_file_mentions,
    strip_file_refs,
)
from src.skills.mentions import strip_mentions

router = APIRouter()

# start 帧一次最多带多少个附件
MAX_FRAME_ATTACHMENTS = 20


def _has_question(message: str) -> bool:
    """消息里除了引用，还有没有用户自己打的字。

    引用（[$名字](skill://…) / [@名字](mcp://…) / [@名字](file://…) / [@名字](folder://…)）
    只是标明这条消息用哪些技能与工具、点名哪些文件，单有引用不成问题——与空消息同样拒绝。
    """
    return bool(strip_file_refs(strip_mentions(KNOWLEDGE_REF.sub("", message))).strip())


def _dev_bypass_enabled() -> bool:
    """本地联调旁路：DEV_AUTH_BYPASS=1 且非 production 环境才生效（auth-server 不在身边的开发机用）"""
    from api.dependencies._env_file_flag import env_file_flag

    # 同 HTTP 侧：唯一事实源 .env 文件（os.environ 有 dotenv 只加不清的残留坑）
    if env_file_flag("DEV_AUTH_BYPASS") not in ("1", "true", "yes"):
        return False
    from src.utils.env_manager import get_env_manager

    if get_env_manager().get_app_env() == "production":
        logger.error("DEV_AUTH_BYPASS is set but APP_ENV=production — refusing")
        return False
    logger.warning("DEV_AUTH_BYPASS active: WS auth bypassed (dev only, identity-aware)")
    return True


async def _dev_bypass_ws_user(ws: WebSocket) -> str | None:
    """
    身份感知旁路（WS 版），与 HTTP 侧同语义：
    - 无 token → dev-user（旁路本职）；
    - 有效 token → 真实 user_id；
    - 带了 token 但无效 → None（调用方 close 4401，静默降级会污染 dev-user）。
    """
    token = (ws.query_params.get("token") or "").strip()
    if not token:
        return "dev-user"
    try:
        from auth_core.verifier import get_verifier

        user = await get_verifier().verify(token)
        return user.user_id
    except Exception as e:  # noqa: BLE001 —— 带了无效凭证：交给调用方拒绝握手
        logger.warning(f"dev bypass ws: token 验签失败，拒绝握手: {e}")
        return None


def _model_supports_vision(model: str) -> bool:
    """registry 能力标记查主模型是否支持视觉（路线 A 判定，设计 §5）"""
    try:
        from src.client.llm import get_litellm_registry
        from src.client.llm.registry import LiteLLMRegistry
        from src.runtime.model_client import DEFAULT_MODEL

        target = LiteLLMRegistry._strip_gateway_prefix(model or DEFAULT_MODEL)
        for m in get_litellm_registry().list_models():
            if LiteLLMRegistry._strip_gateway_prefix(m.id) == target:
                return bool(m.supports_multimodal)
    except Exception as e:  # noqa: BLE001 —— 查不到按路线 B（工具看图）兜底
        logger.warning(f"vision 能力查询失败，按路线 B: {e}")
    return False


async def _prepare_attachments(
    file_ids: list[str],
    user_id: str,
    session_id: str,
    model: str,
    *,
    mentioned: set[str] | None = None,
    note: str = "",
) -> tuple[bool, str | tuple[list, str, list]]:
    """
    start 帧附件（含消息里引用到的文件）就绪检查 + 装配（设计 §6.2/§6.3，D1/D2/D12/D18）。

    mentioned：其中由消息里的引用带来的文件 ID——同样校验、注入存根，但元数据上打
    mentioned 标记，落库时不记进消息行的 attachments（气泡里显示的是行内引用）。
    note：追加到存根块末尾的一行说明（分组里有文件没能带入时）。

    Returns:
        (False, 错误文本) 或 (True, (attachments_meta, stubs_block, image_parts))
    """
    import asyncio as _aio

    from db.mysql.repositories import agent_session_file_repo as file_repo
    from src.service.workspace import upload_service
    from src.service.workspace.file_views import (
        build_attachments_block,
        build_file_stub,
        build_md_toc,
    )
    from src.service.workspace.upload_service import read_workspace_object

    # D1：临时区文件绑定到（可能刚生成的）会话 id，对象搬运归位
    try:
        await upload_service.bind_temp_attachments(
            file_ids=file_ids, user_id=user_id, session_id=session_id
        )
    except Exception as e:  # noqa: BLE001 —— 绑定失败按文件校验错误暴露
        return False, f"附件绑定失败: {e}"

    infos = []
    for fid in file_ids:
        info = await _aio.to_thread(file_repo.get_file, fid)
        if info is None or info["user_id"] != user_id:
            return False, f"附件不存在: {fid}"
        if info["session_id"] != session_id:
            return False, f"附件 {info['name']} 不属于当前会话"
        infos.append(info)

    # D2：服务端拒非 ready（防绕过前端锁定）
    for info in infos:
        if info["parse_status"] != "ready":
            why = info["parse_error"] or "解析未完成"
            return False, f"附件 {info['name']} 不可用（{why}），请等解析完成或删除后重传"

    # D18：存根只随本轮注入一次（文件名/类型/大小/字数/摘要）
    vision = _model_supports_vision(model)
    stubs, metas, image_parts = [], [], []
    for info in infos:
        route = "image" if info["kind"] == "image" else ("mineru" if info.get("md_object_key") else "raw")
        md_head = None
        toc = None
        if info.get("md_object_key") and info.get("md_chars"):
            try:
                md = await read_workspace_object(info, "md")
                text = md.decode("utf-8", errors="replace")
                md_head = text[:400]
                toc = build_md_toc(text)
            except Exception:  # noqa: BLE001 —— 摘要/目录失败不影响注入
                md_head = None
        stubs.append(build_file_stub(dict(info, route=route), md_head=md_head, toc=toc))
        meta = {k: info[k] for k in ("file_id", "kind", "name", "size", "mime") if k in info}
        if mentioned and info["file_id"] in mentioned:
            meta["mentioned"] = True
        metas.append(meta)
        if vision and info["kind"] == "image":
            try:
                data = await read_workspace_object(info, "raw")
                image_parts.append(
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{info['mime'] or 'image/png'};base64,"
                            f"{base64.b64encode(data).decode('ascii')}"
                        },
                    }
                )
            except Exception as e:  # noqa: BLE001 —— 单图读取失败不阻断整轮，退工具路径
                logger.warning(f"图片读取失败（改走 understand_image）: {info['file_id']}, {e}")

    if note:
        stubs.append(note)
    return True, (metas, build_attachments_block(stubs), image_parts)


@router.websocket("/chat/ws")
async def chat_ws(ws: WebSocket):
    # 鉴权：query token → auth-core 验签；None 时由本方关闭（auth-core 约定）
    if _dev_bypass_enabled():
        user_id = await _dev_bypass_ws_user(ws)
        if user_id is None:
            await ws.close(code=4401, reason="invalid token")
            return
    else:
        user_id = await get_current_user_id_ws(ws)
        if user_id is None:
            await ws.close(code=4401, reason="unauthorized")
            return
    await ws.accept()
    auth_token = ws.query_params.get("token", "")
    if not _dev_bypass_enabled():
        auth_token = auth_token or ws.query_params.get("user_id", "")
        if not auth_token.strip():
            for item in ws.headers.get("sec-websocket-protocol", "").split(","):
                candidate = item.strip().partition(".")[2]
                if candidate:
                    auth_token = candidate
                    break
        auth_token = auth_token.strip()
    logger.info(f"ws chat connected: user={user_id}")

    subscribed_runtime: SessionRuntime | None = None

    async def send(frame: dict) -> None:
        await ws.send_json(frame)

    async def send_safe(frame: dict) -> None:
        try:
            await ws.send_json(frame)
        except Exception:  # noqa: BLE001 —— 断连时静默，由主循环感知
            pass

    def bind_runtime(rt: SessionRuntime) -> None:
        nonlocal subscribed_runtime
        if subscribed_runtime is not None and subscribed_runtime is not rt:
            subscribed_runtime.unsubscribe(send)
        subscribed_runtime = rt
        rt.subscribe(send, auth_token=auth_token)

    try:
        while True:
            raw = await ws.receive_text()
            frame = parse_client_frame(raw)
            if frame is None:
                await send_safe(make_error_frame("protocol", "malformed frame"))
                continue

            ftype, data = frame["type"], frame["data"]

            if ftype == ClientFrameType.PING:
                await send_safe(make_frame(ServerFrameType.PONG))
                continue

            if ftype == ClientFrameType.SESSION_SUBSCRIBE:
                sid = str(data.get("session_id") or "").strip()
                if not sid:
                    await send_safe(make_error_frame("session.subscribe", "missing session_id"))
                    continue
                rt, err = await session_runtime_registry.get_or_load(
                    sid, user_id, auth_token=auth_token
                )
                if err or rt is None:
                    await send_safe(make_error_frame("session.subscribe", err or "session unavailable"))
                    continue
                bind_runtime(rt)
                await send_safe(make_frame(ServerFrameType.SESSION_STATE, **rt.state_payload()))
                continue

            if ftype == ClientFrameType.STOP:
                sid = str(data.get("session_id") or "").strip()
                target = session_runtime_registry.get(sid) if sid else subscribed_runtime
                if target is not None and target.user_id and target.user_id != user_id:
                    await send_safe(make_error_frame("stop", "session owned by another user"))
                    continue
                if target is None or not target.stop_main_turn():
                    await send_safe(make_error_frame("stop", "no active turn to stop"))
                continue

            if ftype == ClientFrameType.SUBAGENT_STOP:
                sid = str(data.get("session_id") or "").strip()
                call_id = str(data.get("id") or "").strip()
                target = session_runtime_registry.get(sid) if sid else subscribed_runtime
                if not call_id:
                    await send_safe(make_error_frame("subagent.stop", "missing subagent id"))
                    continue
                if target is not None and target.user_id and target.user_id != user_id:
                    await send_safe(make_error_frame("subagent.stop", "session owned by another user"))
                    continue
                if target is None or not target.stop_subagent(call_id):
                    await send_safe(make_error_frame("subagent.stop", "no running subagent to stop"))
                continue

            # START
            # 技能 / MCP 的选中项以引用的形式写在 message 里（[$名字](skill://…) / [@名字](mcp://…)），
            # 由 run_turn 解析；文件 / 分组引用（[@名字](file://…) / [@名字](folder://…)）在下面
            # 并入附件装配；只有引用、没有问题文字的消息与空消息同样拒绝
            message = (data.get("message") or "").strip()
            if not _has_question(message):
                await send_safe(make_error_frame("start", "empty message"))
                continue

            try:
                scope = KnowledgeScope.model_validate(data.get("knowledge_scope", {"mode": "auto"}))
            except ValueError:
                await send_safe(make_error_frame("start", "知识库范围无效，请重新选择"))
                continue
            try:
                scope.inline_ids(message)
                if scope.strict and (data.get("attachments") or strip_file_refs(message) != message
                                     or strip_mentions(message) != message):
                    raise ValueError("仅依据资料回答时不使用工作区、技能或 MCP，请移除这些引用或关闭该模式")
            except ValueError as exc:
                await send_safe(make_error_frame("start", str(exc)))
                continue

            # 模型白名单：清单外模型直接拒（不透传——DIY/前端的模型边界在服务端强制）
            model = (data.get("model") or "").strip()
            if model:
                from src.runtime.model_client import is_model_allowed, normalize_model_id

                normalized = normalize_model_id(model)
                if normalized is None or not is_model_allowed(normalized):
                    await send_safe(make_error_frame("start", f"model not available: {model}"))
                    continue

            session_id = data.get("session_id") or uuid.uuid4().hex[:16]
            rt, err = await session_runtime_registry.get_or_load(
                session_id, user_id, auth_token=auth_token
            )
            if err or rt is None:
                await send_safe(make_error_frame("start", err or "session unavailable"))
                continue
            bind_runtime(rt)

            # ===== 附件（§6.2 start 帧扩展）与消息里的文件引用 =====
            raw_attachments = data.get("attachments") or []
            fids: list[str] = []
            if raw_attachments:
                if (
                    not isinstance(raw_attachments, list)
                    or len(raw_attachments) > MAX_FRAME_ATTACHMENTS
                ):
                    await send_safe(make_error_frame("start", "invalid attachments"))
                    continue
                for a in raw_attachments:
                    if not isinstance(a, dict):
                        continue
                    fid = str(a.get("file_id") or "").strip()
                    if fid and fid not in fids:
                        fids.append(fid)
                if not fids:
                    await send_safe(make_error_frame("start", "invalid attachments"))
                    continue
            # 消息里 @ 的文件 / 分组：与帧里的附件并成一份清单，走同一套校验与装配（协议不变）
            try:
                mentioned = await resolve_file_mentions(message, session_id)
            except Exception as e:  # noqa: BLE001 —— 读不到工作区清单：回错误帧，不掐断连接
                logger.warning(f"解析消息里的文件引用失败: {e}")
                await send_safe(make_error_frame("start", "工作区读取失败，请稍后重试"))
                continue
            fids = merge_file_ids(fids, mentioned.file_ids)
            if fids is None:
                await send_safe(
                    make_error_frame(
                        "start", f"引用的文件超过 {MAX_REF_FILES} 个，请减少后再发送"
                    )
                )
                continue
            attachments_meta: list = []
            stubs_block = ""
            image_parts: list = []
            if fids:
                ok, prepared = await _prepare_attachments(
                    fids,
                    user_id,
                    session_id,
                    model,
                    mentioned=set(mentioned.file_ids),
                    note=mentioned.note,
                )
                if not ok:
                    await send_safe(
                        make_error_frame(
                            "start", attachment_error_text(str(prepared), mentioned.labels)
                        )
                    )
                    continue
                attachments_meta, stubs_block, image_parts = prepared

            started = await rt.start_user_turn(
                message=message,
                knowledge_scope=scope,
                model=model,
                thinking_level=(data.get("thinking_level") or "").strip(),
                auth_token=auth_token,
                attachments=attachments_meta,
                stubs_block=stubs_block,
                image_parts=image_parts,
            )
            if not started:
                await send_safe(make_error_frame("start", "a turn is already running; send stop first"))

    except WebSocketDisconnect:
        logger.info(f"ws chat disconnected: user={user_id}")
    finally:
        # 断连只取消当前 WS 订阅，不杀会话里的后台子智能体或活跃主 turn
        if subscribed_runtime is not None:
            subscribed_runtime.unsubscribe(send)
