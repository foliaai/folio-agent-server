#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""=================================================
@PROJECT_NAME: agent_apps
@File    : citations.py
@Author  : caixiongjiang
@Date    : 2026/12/07
@Function:
    会话级引用编号登记（CitationRegistry）。
    知识系统每次调用给出的引用编号都从 c1 重新开始。首页按会话维护一个连续
    计数器，把各次调用带回的引用重排成会话内不重复的编号，回答正文里的
    [cN] 标记随之改写——同一会话里并行调用、多轮追问都不会撞号。
    引用对象由知识系统产出、自带展示信息，这里只改 alias，不解析内容。
    进程重启后从已落库的引用重建，编号不回退。
@Modify History:

@Copyright：Copyright(c) 2024-2026. All Rights Reserved
=================================================="""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional

# 回答正文里的引用标记：[c1]、[c12]；大小写不敏感
_CITATION_MARK = re.compile(r"\[c(\d{1,6})\]", re.IGNORECASE)
_ALIAS = re.compile(r"^c(\d{1,6})$", re.IGNORECASE)


@dataclass
class RegisteredCitations:
    """一批引用登记之后的结果：重排过的引用对象，以及正文标记的改写规则"""

    items: List[Dict[str, Any]]
    _renaming: Dict[str, str] = field(default_factory=dict)

    def renumber(self, text: str) -> str:
        """把正文里的 [cN]（登记前的编号）改写成登记后的编号；对不上的标记原样保留"""

        def swap(match: "re.Match[str]") -> str:
            alias = self._renaming.get(match.group(1).lower())
            return f"[{alias}]" if alias else match.group(0)

        return _CITATION_MARK.sub(swap, text)


# 回答里没法渲染成引用 chip 的标记：章节 / 文档的导航编号 [s3] / [d2]，
# 以及片段号和章节号拼在一起的 [c14-s15]（大小写不敏感）
_COMPOSITE_MARK = re.compile(r"\[\s*c(\d{1,6})\s*-\s*[sd]\d{1,6}\s*\]", re.IGNORECASE)
_NAV_MARK = re.compile(r"\[\s*[sd]\d{1,6}\s*\]", re.IGNORECASE)
# 后面是行尾 / 空白 / 标点的导航编号：连同它前面的空白一起删，不留"词 + 空格 + 句号"
_NAV_MARK_AT_BREAK = re.compile(
    r"[ \t]*\[\s*[sd]\d{1,6}\s*\](?=\s|$|[.,;:!?)\]）】》。，、；：！？…])",
    re.IGNORECASE,
)
# 代码不动（与前端一致：代码里的方括号不是引用，`x[d1]` 这类下标要保持原样）。
# 带捕获组是必须的：re.split 只在模式有捕获组时才把匹配到的代码留在结果里（奇数位）
_FENCED_CODE = re.compile(r"(```[\s\S]*?(?:```|$))")
_INLINE_CODE = re.compile(r"(`[^`\n]*`)")


def drop_nav_marks(text: str) -> str:
    """去掉回答里没法渲染成引用的导航编号标记。

    知识系统的模型有时把章节 / 文档的导航编号（``s3`` / ``d2``）当引用号写进回答，
    或把片段号和章节号拼成 ``[c14-s15]``。前端只认 ``[cN]``，这些会原样露在正文里。
    片段号留下（``[c14-s15]`` → ``[c14]``），纯导航编号删掉；代码里的不动。

    要在 ``renumber`` 之前调用：并出来的片段号还是知识系统那边的编号，
    得跟着这一批引用一起重排。
    """
    text = _COMPOSITE_MARK.sub(lambda m: f"[c{m.group(1).lower()}]", text or "")
    pieces: List[str] = []
    for i, chunk in enumerate(_FENCED_CODE.split(text)):
        if i % 2:  # 切出来的奇数位是围栏代码块
            pieces.append(chunk)
        else:
            pieces.append(
                "".join(
                    part if j % 2 else _drop_nav_marks_in_text(part)
                    for j, part in enumerate(_INLINE_CODE.split(chunk))
                )
            )
    return "".join(pieces)


def _drop_nav_marks_in_text(text: str) -> str:
    """删掉一段不含代码的文本里的导航编号"""
    while True:
        text, removed = _NAV_MARK_AT_BREAK.subn("", text)
        if not removed:
            return _NAV_MARK.sub("", text)


def _alias_no(alias: Any) -> int:
    """`c12` → 12；不是这个形状返回 0"""
    match = _ALIAS.match(str(alias or "").strip())
    return int(match.group(1)) if match else 0


class CitationRegistry:
    """一个会话一个实例（挂在 SessionState.citations 上）"""

    def __init__(self) -> None:
        self._next: int = 1
        self._by_alias: Dict[str, Dict[str, Any]] = {}
        self._turn: List[Dict[str, Any]] = []

    def begin_turn(self, seed: Optional[Iterable[Any]] = None) -> None:
        """新的一轮开始：重置"本轮带回的引用"（唤醒轮可预置本批后台子任务带回的引用）。
        会话级的编号与已登记的引用都保留。"""
        self._turn = [dict(c) for c in (seed or []) if isinstance(c, dict)]

    def register(self, citations: Iterable[Any]) -> RegisteredCitations:
        """登记一批引用并重排编号。

        每个引用对象拿到会话内下一个编号，alias 改写为新编号；登记前的 alias
        记进改写规则，供调用方改写回答正文。
        """
        items: List[Dict[str, Any]] = []
        renaming: Dict[str, str] = {}
        for raw in citations or []:
            if not isinstance(raw, dict):
                continue
            item = dict(raw)
            old_no = _alias_no(item.get("alias"))
            new_alias = f"c{self._next}"
            self._next += 1
            item["alias"] = new_alias
            if old_no:
                renaming[str(old_no)] = new_alias
            self._by_alias[new_alias] = item
            self._turn.append(item)
            items.append(item)
        return RegisteredCitations(items=items, _renaming=renaming)

    def resolve(self, text: str) -> List[Dict[str, Any]]:
        """正文里引用到的引用对象，按标记出现的顺序（同一个编号只取一次）；查不到的标记跳过"""
        out: List[Dict[str, Any]] = []
        seen: set = set()
        for no in _alias_numbers_in(text):
            if no in seen:
                continue
            item = self._by_alias.get(f"c{no}")
            if item is None:
                continue
            seen.add(no)
            out.append(item)
        return out

    def has_marks(self, text: str) -> bool:
        """正文里有没有 [cN] 标记"""
        return _CITATION_MARK.search(text or "") is not None

    def turn_citations(self) -> List[Dict[str, Any]]:
        """本轮各次子 agent 调用带回的全部引用（按登记顺序）"""
        return list(self._turn)

    def rebuild(self, lists: Iterable[Iterable[Any]]) -> None:
        """从已落库的引用恢复登记（进程重启后）：编号接着已有的往后排"""
        for citations in lists or []:
            for raw in citations or []:
                if not isinstance(raw, dict):
                    continue
                no = _alias_no(raw.get("alias"))
                if not no:
                    continue
                self._by_alias[f"c{no}"] = raw
                self._next = max(self._next, no + 1)


def cited_evidence(text: str, citations: List[Dict[str, Any]], *, check_paragraphs: bool = False) -> List[Dict[str, Any]]:
    """Validate against this call only; older session aliases must not satisfy the check."""
    available = {str(item.get("alias", "")).lower(): item for item in citations if item.get("chunk_id")}
    used = list(dict.fromkeys(f"c{n}" for n in _alias_numbers_in(text)))
    if not used or any(key not in available for key in used):
        return []
    if check_paragraphs:
        for block in re.split(r"\n\s*\n", text.strip()):
            lines = [line for line in block.splitlines() if not re.match(r"^#{1,6}\s+", line)]
            if lines and not _CITATION_MARK.search("\n".join(lines)):
                return []
    return [available[key] for key in used]


def _alias_numbers_in(text: str) -> List[int]:
    return [int(match.group(1)) for match in _CITATION_MARK.finditer(text or "")]
