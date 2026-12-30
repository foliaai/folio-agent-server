"""Answer verification only. No transport, reasoning, tool dispatch or session writes."""

import re
from collections.abc import Iterator

from src.runtime.citations import cited_evidence
from src.subagent.runner import TurnContext

_INCOMPLETE_MARK = re.compile(r"\[(?:c\d{0,6})?\Z", re.IGNORECASE)
_INSUFFICIENT = "指定资料不足，无法依据当前资料确认。"


def _chunks(sources: list[dict]) -> list[dict]:
    return [s for s in sources if not s.get("source_type") and not s["chunk_id"].startswith("catalog:")]


class AnswerEvidence:
    def __init__(self, turn: TurnContext, *, report: bool, seed: list[dict] | None):
        self.turn = turn
        self.root = turn.knowledge_root
        self.strict = turn.deps.knowledge_scope.strict
        self.seed = seed or []
        self._required = bool(report or self.strict or (self.root and turn.inline_question))
        self.rejected = False
        self.restart()

    @property
    def denied(self) -> bool:
        return bool(self.root and self.root.blocked)

    @property
    def requires_check(self) -> bool:
        return self._required or self.denied

    @property
    def has_pending(self) -> bool:
        return bool(self._pending) or self._invalid

    @property
    def web_sources(self) -> list[dict]:
        return list(self.turn.deps.web_sources.values())

    def _covered(self) -> bool:
        return self.root.coverage.issuperset(range(len(self.root.payload["targets"])))

    def _sources(self) -> list[dict]:
        if self.root:
            return [] if self.denied else list(self.root.sources)
        # Results of unrelated jobs finishing during this turn are not evidence.
        if self.turn.bg_manager is not None:
            return self.seed
        return self.turn.session.citations.turn_citations()

    def ordinary_message(self, text: str, *, final: bool) -> tuple[str, list[dict]]:
        sources = self._sources()
        if not self._invalid and not self.turn.session.citations.has_marks(text):
            return text, sources if final else []
        cited = [] if self._invalid else cited_evidence(text, _chunks(sources))
        if not cited:
            self.rejected = True
            return _INSUFFICIENT, []
        return text, cited

    def restart(self) -> None:
        self._invalid = False
        self._pending: list[str] = []
        self._used: list[dict] = []
        self._hold = self.strict or not self.root

    def _ordinary_delta(self, text: str) -> Iterator[dict]:
        # Keep only a possible split marker until its closing bracket arrives.
        if self._pending:
            text = self._pending.pop() + text
        if tail := _INCOMPLETE_MARK.search(text):
            self._pending.append(tail.group())
            text = text[:tail.start()]
        if not text:
            return
        if not self.turn.session.citations.has_marks(text):
            yield {"text": text}
            return
        cited = cited_evidence(text, _chunks(self._sources()))
        if not cited:
            self._invalid = True
            return
        yield self._cited_delta(text, cited)

    def _cited_delta(self, text: str, cited: list[dict]) -> dict:
        for source in cited:
            if source not in self._used:
                self._used.append(source)
        return {"text": text, "citations": list(self._used)}

    def draft(self, candidate: str | None, streamed: list[str]) -> str:
        if candidate:
            return candidate
        return "".join(streamed + self._pending)

    def release(self, text: str) -> Iterator[dict]:
        if not self.requires_check:
            if not self._invalid:
                yield from self._ordinary_delta(text)
            return
        if self._hold or self.root.failure or self.root.delegated or not self._covered() or not self.root.sources:
            self._hold = True
            return
        self._pending.append(text)
        if "\n" not in text:
            return
        pending = "".join(self._pending)
        start = 0
        for boundary in re.finditer(r"\r?\n[ \t]*\r?\n", pending):
            block = pending[start:boundary.end()]
            if all(not line.strip() or re.match(r"^#{1,6}\s+", line) for line in block.splitlines()):
                continue
            sources = cited_evidence(block, _chunks(self.root.sources), check_paragraphs=True)
            if not sources:
                # Never skip an unsupported block and publish a later one out of context.
                self._hold = True
                self._pending.clear()
                return
            yield self._cited_delta(block, sources)
            start = boundary.end()
        self._pending = [pending[start:]]

    async def finalize(self, draft: str, review) -> tuple[str, list[dict], object | None]:
        if not self.requires_check:
            return *self.ordinary_message(draft, final=True), None
        sources = self._sources()
        insufficient = (_INSUFFICIENT, [], None)
        root = self.root
        if root:
            if root.failure == "UNAUTHENTICATED":
                return "资料授权已失效，请重新登录后再试。", [], None
            if root.failure in {"FORBIDDEN", "SCOPE_DENIED", "TARGET_UNAVAILABLE"}:
                return "指定资料不可用或超出读取权限，请检查所选资料范围。", [], None
            if root.failure == "BUDGET_EXHAUSTED":
                return "本次资料查询已达到服务端预算上限，请缩小查询范围后重试。", [], None
            if root.failure == "TIMEOUT":
                return "本次资料查询超时，请缩小查询范围后重试。", [], None
            if self.denied:
                return "本次资料查询未完成，请稍后重试。", [], None
            if root.delegated and self.turn.bg_manager is not None:
                return "已委托知识助手查证，完成后会汇报结果。", [], None
            if not self._covered():
                return insufficient
        if not sources or not draft.strip():
            return insufficient
        chunks = _chunks(sources)
        if not chunks:
            if self.turn.session.citations.has_marks(draft):
                return insufficient
            answer = root.catalog_text() if self.strict and root else draft
            return (answer, sources, None) if answer else insufficient
        cited = cited_evidence(draft, chunks, check_paragraphs=self.strict)
        if not cited:
            return insufficient
        used = cited + [s for s in sources if s not in chunks]
        if not self.strict:
            return draft, used, None
        result = await review(draft, used)
        if result and str(result.final_output).strip() == "PASS":
            return draft, used, result
        return insufficient[0], [], result
