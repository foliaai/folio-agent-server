#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""=================================================
@PROJECT_NAME: agent_apps
@File    : runner.py
@Author  : caixiongjiang
@Date    : 2026/12/07
@Function:
    知识子 agent 的执行器（KnowledgeRunner）：把一次工具调用变成
    "知识系统跑一轮对话"——传输交给 client，事件转步骤交给 steps，
    记录与发帧交给 bridge，引用编号交给会话的 CitationRegistry，
    额度 / 并发 / 失败文案交给 run_guarded。这里只做组装。
@Modify History:

@Copyright：Copyright(c) 2024-2026. All Rights Reserved
=================================================="""

from __future__ import annotations

import asyncio
import re
import time

from typing import Any, Awaitable, Callable, Dict, List, Tuple

from src.runtime.citations import cited_evidence, drop_nav_marks
from src.subagent.guardrails import SubagentError
from src.subagent.knowledge.client import AksChatTurnClient
from src.subagent.knowledge.steps import frame_to_phase, frame_to_step
from src.subagent.profile import KNOWLEDGE_PROFILE, SubagentProfile
from src.subagent.runner import TurnContext, make_tool, run_guarded


_METADATA_SOURCE_TYPES = {"file_metadata", "catalog_metadata"}
_CITATION_MARK = re.compile(r"\[c(\d{1,6})\]", re.IGNORECASE)


def _is_metadata_citation(citation: Dict[str, Any]) -> bool:
    return str(citation.get("source_type") or "") in _METADATA_SOURCE_TYPES


def _is_catalog_result(result: Any) -> bool:
    """Whether this AKS result is a deterministic catalog-metadata answer.

    Current AKS versions say so explicitly; during rolling deployment an older
    fast-path build can still be recognised by zero model/tool rounds plus an
    all-metadata citation set.
    """
    if getattr(result, "answer_kind", "") == "catalog":
        return True
    citations = list(getattr(result, "citations", []) or [])
    stats = getattr(result, "stats", {}) or {}
    return bool(citations) and all(_is_metadata_citation(c) for c in citations) and (
        int(stats.get("rounds") or 0) == 0 and int(stats.get("tool_calls") or 0) == 0
    )


def _drop_metadata_marks(text: str, citations: List[Dict[str, Any]]) -> str:
    """Remove inline marks that point only at file/catalog metadata.

    New catalog answers do not contain these marks. This keeps rolling out
    compatible with the first fast-path build, which still emitted ``[cN]``
    after every filename. Marks for real content chunks are untouched.
    """
    metadata_aliases = {
        str(c.get("alias") or "").lower()
        for c in citations
        if _is_metadata_citation(c) and c.get("alias")
    }
    if not metadata_aliases:
        return text

    def swap(match: "re.Match[str]") -> str:
        alias = f"c{match.group(1)}".lower()
        return "" if alias in metadata_aliases else match.group(0)

    cleaned = _CITATION_MARK.sub(swap, text or "")
    # Removing a mark can leave a harmless space just before punctuation or a line break.
    cleaned = re.sub(r"[ \t]+(?=[。，、；：！？…,.;:!?\n])", "", cleaned)
    return "\n".join(line.rstrip() for line in cleaned.splitlines())


class KnowledgeRunner:
    """把 profile 装配成 ask_knowledge_agent 工具"""

    @staticmethod
    async def run_body(
        turn: TurnContext,
        question: str,
        on_step: Callable[[Dict[str, Any]], Awaitable[None]],
        on_phase: Callable[[str], Awaitable[None]],
        *,
        trace_id: str = "",
        call_id: str = "",
    ) -> Tuple[str, List[Dict[str, Any]], Dict[str, Any], str]:
        """执行知识系统一轮对话，返回 (清洗重排后的回答, 登记后的引用, 统计, 给父模型的格式化文本)"""
        body_started = time.monotonic()
        bridge_started = None
        if call_id and turn.bg_manager is not None:
            bridge_started = turn.bg_manager.invocation_started_at(call_id)
        if bridge_started is None and call_id:
            bridge_started = turn.bridge.started_at(call_id)
        subagent_queue_ms = (
            max(0.0, (body_started - bridge_started) * 1000)
            if bridge_started is not None
            else 0.0
        )

        async def on_event(event: str, data: Dict[str, Any]) -> None:
            step = frame_to_step(event, data)
            if step is not None:
                await on_step(step)
                return
            phase = frame_to_phase(event, data)
            if phase:
                await on_phase(phase)

        client = AksChatTurnClient(token=turn.deps.auth_token)
        scope = turn.deps.knowledge_scope
        ids = scope.inline_ids(turn.inline_question) if turn.inline_question else scope.knowledge_base_ids
        stream_started = time.monotonic()
        root = turn.knowledge_root
        if root:
            try:
                async with asyncio.timeout(root.deadline - time.time()):
                    if root.blocked or not root.token:
                        raise SubagentError("知识通道不可用")
                    result = await client.task(root, question, call_id, on_event)
                    if ids and any(c.get("knowledge_base_id") not in ids for c in result.citations):
                        raise SubagentError("知识引用范围不匹配")
                    if result.answer_kind == "catalog":
                        if not result.catalog_results or not all(map(_is_metadata_citation, result.citations)):
                            raise SubagentError("目录依据不足")
                        root.catalog.extend(result.catalog_results)
                    root.coverage.update(result.coverage)
                    if not root.coverage.issuperset(range(len(root.payload["targets"]))):
                        raise SubagentError("任务未覆盖指定资料")
            except Exception:
                root.fail("TASK_FAILED")
                raise SubagentError("指定资料任务未完成") from None
        else:
            result = await client.stream(
                question, on_event, knowledge_base_ids=ids,
                inline_knowledge=bool(turn.inline_question), strict=scope.strict,
                trace_id=trace_id,
            )
        aks_client_time_ms = (time.monotonic() - stream_started) * 1000
        result_processing_started = time.monotonic()

        base_stats: Dict[str, Any] = dict(result.stats)
        if result.stats.get("time_ms") is not None:
            # bridge.finish 会用外层排队 + AKS + 结果处理的墙钟覆盖 time_ms；
            # 这里保留知识系统内部耗时，两个口径可以同时审计。
            base_stats["aks_time_ms"] = result.stats["time_ms"]
        base_stats["subagent_queue_ms"] = subagent_queue_ms
        base_stats["aks_client_time_ms"] = aks_client_time_ms
        if trace_id:
            base_stats["trace_id"] = trace_id
        if result.usage.get("total_tokens"):
            base_stats["tokens"] = result.usage["total_tokens"]
        is_catalog = _is_catalog_result(result)
        if is_catalog:
            base_stats["answer_kind"] = "catalog"

        def finish_stats() -> Dict[str, Any]:
            stats = dict(base_stats)
            stats["subagent_result_processing_ms"] = (
                time.monotonic() - result_processing_started
            ) * 1000
            return stats

        # 引用编号在会话内重排：回答正文里的标记和引用对象的 alias 一起改。
        # 重排之前先把没法渲染的导航编号标记清掉（[c14-s15] 并成 [c14] 再跟着重排）
        text = drop_nav_marks(result.answer)
        citations = result.citations
        if is_catalog:
            text = _drop_metadata_marks(text, citations)
        if scope.strict or root:
            scoped = [c for c in citations if not ids or c.get("knowledge_base_id") in ids]
            if is_catalog:
                # A catalog answer is produced deterministically from permission-filtered
                # relational metadata. Requiring paragraph-style [cN] evidence would
                # reject correct empty/list answers for no reason.
                citations = [c for c in scoped if _is_metadata_citation(c)]
            else:
                citations = cited_evidence(text, scoped)
            if not citations:
                return (
                    "指定资料不足，无法依据当前资料确认。",
                    [],
                    finish_stats(),
                    "",
                )
        registered = turn.session.citations.register(citations)
        answer = registered.renumber(text)
        if root and turn.bg_manager is None:
            root.sources.extend(registered.items)
            root.excerpts.extend(c.get("preview") for c in registered.items)

        formatted = format_tool_result(answer, registered.items, catalog=is_catalog)
        stats = finish_stats()
        return answer, registered.items, stats, formatted

    def make_tool(self, turn: TurnContext, profile: SubagentProfile = KNOWLEDGE_PROFILE) -> Any:
        async def invoke(ctx: Any, question: str) -> str:
            # The model may paraphrase or reorder arguments. Only the real user message fixes scope.
            root = turn.knowledge_root
            if not root:
                question = turn.inline_question or question
            # 父侧工具调用 id：步骤帧、记录、时间线上的那一行都靠它对应
            call_id = str(getattr(ctx, "tool_call_id", "") or "")
            if root:
                if root.inflight:
                    await asyncio.gather(*list(root.inflight.values()))
                if root.blocked or root.delegated or not root.token or not root.remaining_calls:
                    return "知识查询已停止或已委托。"
                root.delegated = call_id

            # 后台非阻塞路径（生产会话）：立刻派发并返回 task_id 句柄，不卡主对话
            if turn.bg_manager is not None:
                text, accepted = turn.bg_manager.dispatch(
                    call_id=call_id,
                    profile=profile,
                    question=question,
                    body=lambda on_step, on_phase: self.run_body(
                        turn, question, on_step, on_phase,
                        trace_id=call_id, call_id=call_id,
                    ),
                    limits=turn.limits,
                    session=turn.session,
                    knowledge_scope=turn.deps.knowledge_scope,
                    root_turn_id=root.id if root else None,
                    prior_sources=root.sources if root else None,
                    persist_barrier=turn.persist_barrier,
                )
                if root and not accepted:
                    root.fail("TASK_REJECTED")
                return text

            # 同步兜底路径（仅无 bg_manager 的独立单测使用）
            turn.bridge.ensure(call_id, profile, question)

            async def body() -> str:
                answer, citations, stats, formatted = await self.run_body(
                    turn,
                    question,
                    lambda step: turn.bridge.on_step(call_id, step),
                    lambda phase: turn.bridge.on_phase(call_id, phase),
                    trace_id=call_id,
                    call_id=call_id,
                )
                turn.bridge.finish(
                    call_id, status="done", answer=answer, citations=citations, stats=stats
                )
                return formatted

            return await run_guarded(turn, call_id, profile, body)

        return make_tool(profile, invoke)


def format_tool_result(answer: str, citations: List[Dict[str, Any]], *, catalog: bool = False) -> str:
    """回给父模型的文本：知识系统的回答原文 + 来源清单 + 引用标记规则。

    正文证据引用需要父模型保留 ``[cN]``；目录元数据引用只用于底部来源和审计，
    明确不要让父模型把这种伪证据标写进用户可见正文。
    """
    lines: List[str] = [answer.rstrip()] if answer and answer.strip() else []
    if citations:
        if catalog:
            lines += [
                "",
                "以上回答由知识目录元数据直接生成；不要添加 [cN] 引用标记或额外来源清单，"
                "系统会把真实文件来源附在最终答案后。",
            ]
        else:
            lines += ["", "【来源】"] + [f"[{c.get('alias')}] {_source_line(c)}" for c in citations]
            lines += ["", "引用了上面的资料时，在对应位置原样保留它的 [cN] 标记。"]
    return "\n".join(lines) or "知识系统没有返回内容。"


def _source_line(citation: Dict[str, Any]) -> str:
    parts = [str(citation.get("file_name") or "未命名文档")]
    page = citation.get("page_index")
    if page is not None:
        parts.append(f"第 {page} 页")
    if citation.get("section_title"):
        parts.append(str(citation["section_title"]))
    return " · ".join(parts)
