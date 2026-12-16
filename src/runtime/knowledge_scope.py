"""Immutable, per-turn homepage knowledge selection. AKS owns read permissions."""

import re
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, StrictBool, model_validator


KNOWLEDGE_REF = re.compile(
    r"\[@(?:\\.|[^\\\]\n])+\]\(kb://([A-Za-z0-9_-]{1,64})(?:/(file|folder)/([A-Za-z0-9_-]{1,64}))?\)"
)


class KnowledgeScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: Literal["auto", "selected", "off"]
    knowledge_base_ids: tuple[str, ...] = ()
    strict: StrictBool = False

    @model_validator(mode="after")
    def validate_selection(self) -> Self:
        if self.strict and self.mode == "off":
            raise ValueError("关闭知识库后不能开启仅依据资料回答")
        if self.mode == "selected":
            if not self.knowledge_base_ids or any(not k.strip() for k in self.knowledge_base_ids):
                raise ValueError("请选择至少一个有效知识库")
        elif "knowledge_base_ids" in self.model_fields_set:
            raise ValueError("仅指定模式可传知识库 ID")
        return self

    def inline_ids(self, message: str) -> tuple[str, ...]:
        targets = dict.fromkeys(m.groups() for m in KNOWLEDGE_REF.finditer(message))
        if len(targets) > 20 or "](kb://" in KNOWLEDGE_REF.sub("", message):
            raise ValueError("知识引用无效或超过 20 项，请重新选择")
        ids = tuple(dict.fromkeys(kb for kb, _, _ in targets))
        if ids and (self.mode == "off" or (
            self.mode == "selected" and not set(ids).issubset(self.knowledge_base_ids)
        )):
            raise ValueError("引用不在当前知识库范围内，请调整范围或移除引用")
        if self.strict and self.mode == "auto" and not ids:
            raise ValueError("仅依据资料回答时，请先指定知识库或使用 @ 引用资料")
        return ids

    def snapshot(self) -> dict:
        return self.model_dump(mode="json", exclude_defaults=True)


AUTO_SCOPE = KnowledgeScope(mode="auto")
