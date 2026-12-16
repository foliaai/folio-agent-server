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

from typing import Any, Awaitable, Callable, Dict, List, Tuple

from src.runtime.citations import cited_evidence, drop_nav_marks
from src.subagent.knowledge.client import AksChatTurnClient
from src.subagent.knowledge.steps import frame_to_phase, frame_to_step
from src.subagent.profile import KNOWLEDGE_PROFILE, SubagentProfile
from src.subagent.runner import TurnContext, make_tool, run_guarded


class KnowledgeRunner:
    """把 profile 装配成 ask_knowledge_agent 工具"""

    @staticmethod
    async def run_body(
        turn: TurnContext,
        question: str,
        on_step: Callable[[Dict[str, Any]], Awaitable[None]],
        on_phase: Callable[[str], Awaitable[None]],
    ) -> Tuple[str, List[Dict[str, Any]], Dict[str, Any], str]:
        """执行知识系统一轮对话，返回 (清洗重排后的回答, 登记后的引用, 统计, 给父模型的格式化文本)"""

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
        result = await client.stream(
            question, on_event, knowledge_base_ids=ids,
            inline_knowledge=bool(turn.inline_question), strict=scope.strict,
        )

        # 引用编号在会话内重排：回答正文里的标记和引用对象的 alias 一起改。
        # 重排之前先把没法渲染的导航编号标记清掉（[c14-s15] 并成 [c14] 再跟着重排）
        text = drop_nav_marks(result.answer)
        citations = result.citations
        if scope.strict:
            citations = cited_evidence(text, [c for c in citations if c.get("knowledge_base_id") in ids])
            if not citations:
                return "指定资料不足，无法依据当前资料确认。", [], result.stats, ""
        registered = turn.session.citations.register(citations)
        answer = registered.renumber(text)

        stats: Dict[str, Any] = dict(result.stats)
        if result.usage.get("total_tokens"):
            stats["tokens"] = result.usage["total_tokens"]
        formatted = format_tool_result(answer, registered.items)
        return answer, registered.items, stats, formatted

    def make_tool(self, turn: TurnContext, profile: SubagentProfile = KNOWLEDGE_PROFILE) -> Any:
        async def invoke(ctx: Any, question: str) -> str:
            # The model may paraphrase or reorder arguments. Only the real user message fixes scope.
            question = turn.inline_question or question
            # 父侧工具调用 id：步骤帧、记录、时间线上的那一行都靠它对应
            call_id = str(getattr(ctx, "tool_call_id", "") or "")

            # 后台非阻塞路径（生产会话）：立刻派发并返回 task_id 句柄，不卡主对话
            if turn.bg_manager is not None:
                text, _ = turn.bg_manager.dispatch(
                    call_id=call_id,
                    profile=profile,
                    question=question,
                    body=lambda on_step, on_phase: self.run_body(turn, question, on_step, on_phase),
                    limits=turn.limits,
                    session=turn.session,
                    knowledge_scope=turn.deps.knowledge_scope,
                    persist_barrier=turn.persist_barrier,
                )
                return text

            # 同步兜底路径（仅无 bg_manager 的独立单测使用）
            turn.bridge.ensure(call_id, profile, question)

            async def body() -> str:
                answer, citations, stats, formatted = await self.run_body(
                    turn,
                    question,
                    lambda step: turn.bridge.on_step(call_id, step),
                    lambda phase: turn.bridge.on_phase(call_id, phase),
                )
                turn.bridge.finish(
                    call_id, status="done", answer=answer, citations=citations, stats=stats
                )
                return formatted

            return await run_guarded(turn, call_id, profile, body)

        return make_tool(profile, invoke)


def format_tool_result(answer: str, citations: List[Dict[str, Any]]) -> str:
    """回给父模型的文本：知识系统的回答原文（标记已重排）+ 来源清单 + 保留标记的提醒"""
    lines: List[str] = [answer.rstrip()] if answer and answer.strip() else []
    if citations:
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
