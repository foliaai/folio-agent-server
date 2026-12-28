#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""=================================================
@PROJECT_NAME: agent_apps
@File    : client.py
@Author  : caixiongjiang
@Date    : 2026/12/07
@Function:
    知识系统"对话轮"接口的 HTTP 客户端（AKS 的 POST /api/chat/turns，SSE）。
    只管传输：发请求、读事件流、把步骤级事件交给回调、汇总最终结果。
    不解释检索内容，也不生成给人看的文字。
    身份：带用户的登录令牌，知识库的按人可见由知识系统现有判权保证。
    不设读超时：一轮开到知识系统给出 result 或 error 为止；用户点停止时
    整个任务被取消，连接随之断开。
@Modify History:

@Copyright：Copyright(c) 2024-2026. All Rights Reserved
=================================================="""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, Optional, Tuple

import httpx

from src.tools.knowledge_mcp import BASE, KnowledgeRoot, client
from src.subagent.guardrails import SubagentError
from src.utils.http_env import trust_env

TURN_PATH = "/api/chat/turns"

# 建连阶段限时；读不设超时（D11），只有客户端断开才会停
TIMEOUT = httpx.Timeout(connect=10.0, read=None, write=30.0, pool=10.0)

# 回调：(事件名, 事件数据)。步骤级事件与阶段提示都走这里，result / error 不走
EventFn = Callable[[str, Dict[str, Any]], Awaitable[None]]


@dataclass
class AksTurnResult:
    """一轮对话的最终结果（来自流末尾的 result 事件）"""

    answer: str = ""
    answer_kind: str = ""
    citations: List[Dict[str, Any]] = field(default_factory=list)
    stats: Dict[str, Any] = field(default_factory=dict)
    usage: Dict[str, int] = field(default_factory=dict)
    catalog_results: list[dict] = field(default_factory=list)
    coverage: list[int] = field(default_factory=list)


class AksTurnError(SubagentError):
    """连不上知识系统、HTTP 非 200、事件流异常结束——不是知识系统自己的业务错误"""


class AksTurnFailed(SubagentError):
    """知识系统在处理过程中报错（事件流里的 error 帧）"""

    def __init__(self, phase: str, error: str, *, trace_id: str = "") -> None:
        hint = f"知识系统在处理时出错（{phase or '未知阶段'}: {error}）"
        if trace_id:
            hint += f" [trace_id={trace_id}]"
        super().__init__(hint)
        self.phase = phase
        self.error = error
        self.trace_id = trace_id


class AksChatTurnClient:
    """每次调用新建一个（地址与令牌来自构造参数）"""

    def __init__(
        self,
        base_url: Optional[str] = None,
        *,
        token: str = "",
        transport: Optional[Any] = None,
    ) -> None:
        if base_url is None:
            from src.utils.env_manager import get_env_manager

            base_url = get_env_manager().get_aks_base_url()
        self._base = (base_url or "").rstrip("/")
        self._token = (token or "").strip()
        # transport 仅供测试注入（httpx.MockTransport 模拟知识系统的各类响应）
        self._transport = transport
        self._trust_env = trust_env(self._base)

    async def task(self, root: KnowledgeRoot, question: str, call_id: str, on_event: EventFn):
        payload = dict(root.payload, task=question, original_query=root.query, call_id=call_id,
                       prior_refs=[v for k, v in root.refs.items() if k.startswith("k")][:10])
        headers = {"Authorization": f"Bearer {self._token}"}
        if root.grant:
            headers["X-Folio-Knowledge-Grant"] = root.grant
        async with client("AKS", 120) as http, http.stream(
            "POST", BASE + "/tasks", json=payload, headers=headers,
        ) as resp:
            if resp.status_code != 200:
                raise AksTurnError("指定资料任务不可用")
            async for event, data in _iter_sse(resp.aiter_lines()):
                if event == "error":
                    raise AksTurnError("指定资料任务未完成")
                if event == "result":
                    if (data.get("v"), data.get("turn_id"), data.get("call_id")) != (1, root.id, call_id):
                        raise AksTurnError("资料任务结果不匹配")
                    result = _parse_result(data)
                    result.catalog_results = data.get("catalog_results", [])
                    result.coverage = data["coverage"]
                    return result
                if event == "phase" or not root.payload["scope"].get("strict"):
                    await on_event(event, data)
        raise AksTurnError("资料任务未返回结果")

    async def stream(
        self, query: str, on_event: EventFn, *, knowledge_base_ids: Tuple[str, ...] = (),
        inline_knowledge: bool = False, strict: bool = False, trace_id: str = "",
    ) -> AksTurnResult:
        """跑一轮对话。步骤级事件经 on_event 交出去，返回最终结果。

        知识系统报错抛 AksTurnFailed；连不上、协议不对抛 AksTurnError。
        """
        headers = {"Authorization": f"Bearer {self._token}"} if self._token else {}
        if trace_id:
            headers["X-Trace-Id"] = trace_id
        payload: Dict[str, Any] = {"query": query}
        if knowledge_base_ids:
            payload["knowledge_base_ids"] = list(knowledge_base_ids)
        if inline_knowledge:
            payload["inline_knowledge"] = True
        if strict:
            payload["strict"] = True
        # Older AKS versions ignore unknown JSON keys. Never send a narrowed request to that route.
        path = f"{TURN_PATH}/scoped" if strict or inline_knowledge else TURN_PATH
        result: Optional[AksTurnResult] = None
        try:
            async with httpx.AsyncClient(
                timeout=TIMEOUT, transport=self._transport, trust_env=self._trust_env
            ) as http:
                async with http.stream(
                    "POST", f"{self._base}{path}", json=payload, headers=headers
                ) as resp:
                    if resp.status_code != 200:
                        body = (await resp.aread())[:300].decode("utf-8", errors="replace").strip()
                        raise AksTurnError(
                            f"知识系统返回 HTTP {resp.status_code}" + (f"（{body}）" if body else "")
                        )
                    async for event, data in _iter_sse(resp.aiter_lines()):
                        if event == "error":
                            raise AksTurnFailed(
                                str(data.get("phase") or ""), str(data.get("error") or ""),
                                trace_id=str(data.get("trace_id") or trace_id),
                            )
                        if event == "result":
                            result = _parse_result(data)
                            continue
                        await on_event(event, data)
        except SubagentError:
            raise
        except httpx.HTTPError as e:
            raise AksTurnError(f"连不上知识系统（{_first_line(e)}）") from e

        if result is None:
            raise AksTurnError("知识系统没有给出结果就结束了")
        return result


async def _iter_sse(lines: AsyncIterator[str]) -> AsyncIterator[Tuple[str, Dict[str, Any]]]:
    """把 SSE 文本流切成 (事件名, 数据)。

    每帧以空行结束；`event:` 是事件名，`data:` 是一行 JSON（多行按规范用换行拼起来）；
    没写事件名按 `message`；以冒号开头的注释行（心跳）跳过。没有数据的帧不产出。
    """
    event = "message"
    data_lines: List[str] = []

    async def flush() -> Optional[Tuple[str, Dict[str, Any]]]:
        """一帧结束：取走事件名与数据（事件名复位，供下一帧用）"""
        nonlocal event, data_lines
        name, event = event, "message"
        raw_lines, data_lines = data_lines, []
        if not raw_lines:
            return None
        try:
            data = json.loads("\n".join(raw_lines))
        except ValueError as e:
            raise AksTurnError("知识系统发来了无法解析的数据") from e
        if not isinstance(data, dict):
            raise AksTurnError("知识系统发来了无法解析的数据")
        return name, data

    async for line in lines:
        line = line.rstrip("\r")
        if not line:
            frame = await flush()
            if frame is not None:
                yield frame
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event = line[len("event:"):].strip()
        elif line.startswith("data:"):
            data_lines.append(line[len("data:"):].lstrip())

    frame = await flush()
    if frame is not None:
        yield frame


def _parse_result(data: Dict[str, Any]) -> AksTurnResult:
    citations = [c for c in (data.get("citations") or []) if isinstance(c, dict)]
    stats = _stats(data.get("stats"))
    usage = {key: int(value) for key, value in _numbers(data.get("usage")).items()}
    return AksTurnResult(
        answer=str(data.get("answer") or ""),
        answer_kind=str(data.get("answer_kind") or ""),
        citations=citations,
        stats=stats,
        usage=usage,
    )


def _stats(raw: Any) -> Dict[str, Any]:
    """保留结果统计里的数值、短字符串与一层数值字典。

    早期版本只有 rounds/tool_calls/time_ms 三个数字；现在的耗时拆解包含
    budget_stop_reason / trace_id 等字符串，检索阶段统计也可能是小字典。
    这里只做传输保真，不把未知字段扩展成协议对象。
    """
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, Any] = {}
    for key, value in raw.items():
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            out[str(key)] = value
        elif isinstance(value, str) and value:
            out[str(key)] = value
        elif isinstance(value, dict):
            nested = _numbers(value)
            if nested:
                out[str(key)] = nested
    return out


def _numbers(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    return {str(key): value for key, value in raw.items() if isinstance(value, (int, float)) and not isinstance(value, bool)}


def _first_line(exc: BaseException) -> str:
    text = str(exc).strip() or type(exc).__name__
    return (text.splitlines()[0] if text else type(exc).__name__)[:200]
