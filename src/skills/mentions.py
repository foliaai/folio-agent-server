#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""=================================================
@PROJECT_NAME: agent_apps
@File    : mentions.py（src/skills）
@Author  : caixiongjiang
@Date    : 2026/12/10
@Function:
    用户消息里的引用（写法照 ZCode）：在输入框里选中技能 / MCP 后，选中项以 Markdown 链接
    写进消息正文随消息发出，服务端在这里解析。

        技能        [$显示名](skill://<技能名>)
        MCP 服务    [@显示名](mcp://<服务>)
        MCP 工具    [@显示名/工具](mcp://<服务>/<工具>)

    - 显示名只给人看，以链接里的标识为准；标识不合法的引用当普通文字，不报错；
    - 技能正文不在这里取：由模型自己调 skill_view 加载（见 src/tools/builtin/skill_view.py）；
    - 引用了 MCP：本轮的外部工具只开放被引用的服务 / 工具；对不上可用工具的拼成隐藏注记
      （只进当轮用户消息尾部，界面按 FORCED_BLOCK_MARKER 剥离），让模型如实告知用户。
@Modify History:

@Copyright：Copyright(c) 2024-2026. All Rights Reserved
=================================================="""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

# 引用的写法：[$名字](skill://标识) / [@名字](mcp://标识)。显示名里不能有 ] 和换行，链接里不能有 ) 和空白
MENTION_RE = re.compile(r"\[(\$|@)([^\]\n]+)\]\(((?:skill|mcp)://[^)\s]+)\)")
# 技能名（与 skill-server 的校验一致，见 src/skills/client.py）
_SKILL_TARGET_RE = re.compile(r"^skill://([a-z][a-z0-9_-]{0,63})$")
# MCP 服务标识与工具名（与外部工具全名 mcp_<服务>__<工具> 的各段同一条规则，见 src/tools/external.py）
_MCP_SERVICE_RE = re.compile(r"^mcp://([a-z][a-z0-9_-]{0,39})$")
_MCP_TOOL_RE = re.compile(r"^mcp://([a-z][a-z0-9_-]{0,39})/([A-Za-z0-9_-]{1,64})$")

# 一条消息里最多认多少个引用（去重后）：输入框里是一个个选的，正常用不到上限；
# 挡住整段粘贴进来的异常消息把隐藏注记撑大
MAX_MENTIONS = 20
# 隐藏注记开头的标记：AgentMessageRepository._user_text 据此从展示文本里剥离
FORCED_BLOCK_MARKER = "[指定技能与工具]"
# 注入块里显示名的长度上限
LABEL_CHARS = 80


@dataclass(frozen=True)
class Mention:
    """消息里的一个引用。kind：skill（技能）/ mcp（MCP 服务）/ mcp_tool（MCP 单个工具）"""

    kind: str
    # 给人看的名字（不含开头的 $ / @）
    label: str
    # 技能名，或 MCP 服务标识
    name: str
    # MCP 工具名（只有 kind="mcp_tool" 时有）
    tool: str = ""

    @property
    def target(self) -> str:
        """链接里的标识（skill://… / mcp://…），也是注记里写给模型的样子"""
        if self.kind == "skill":
            return f"skill://{self.name}"
        return f"mcp://{self.name}/{self.tool}" if self.tool else f"mcp://{self.name}"


def _parse_mention(sign: str, label: str, target: str) -> Optional[Mention]:
    """把一处匹配解成引用；标识不合法返回 None（当普通文字）"""
    label = label.strip()
    if sign == "$":
        matched = _SKILL_TARGET_RE.match(target)
        return Mention("skill", label, matched.group(1)) if matched else None
    service = _MCP_SERVICE_RE.match(target)
    if service:
        return Mention("mcp", label, service.group(1))
    tool = _MCP_TOOL_RE.match(target)
    return Mention("mcp_tool", label, tool.group(1), tool.group(2)) if tool else None


def extract_mentions(message: str) -> List[Mention]:
    """解析一条消息里的全部引用：保持出现顺序、按标识去重，最多 MAX_MENTIONS 个"""
    found: List[Mention] = []
    seen = set()
    for sign, label, target in MENTION_RE.findall(message or ""):
        mention = _parse_mention(sign, label, target)
        if mention is None or mention.target in seen:
            continue
        seen.add(mention.target)
        found.append(mention)
        if len(found) >= MAX_MENTIONS:
            break
    return found


def strip_mentions(message: str, *, collapse: bool = False) -> str:
    """去掉消息里的引用，只留用户自己打的字。

    collapse=True：把连续的空白压成一个空格并去掉首尾空白（会话标题用）；
    否则引用前后的文字与空白原样保留。
    """
    text = MENTION_RE.sub("", message or "")
    return " ".join(text.split()) if collapse else text


def split_mcp_mentions(
    mentions: Sequence[Mention],
    loaded_tool_names: Sequence[str],
) -> Tuple[List[str], List[Mention]]:
    """按消息里的 MCP 引用挑出本轮可用的外部工具。

    返回 ``(可用的工具全名, 对不上可用工具的引用)``，都保持引用的出现顺序。
    - 引用整个服务（mcp://服务）：保留它名下的全部工具；一个可用工具都没有时算对不上；
    - 引用单个工具（mcp://服务/工具）：只保留这一个；
    - 同一个服务既被整体引用、又引用了它的某个工具时以整体为准。
    """
    loaded = list(dict.fromkeys(loaded_tool_names or []))
    service_names = {m.name for m in mentions if m.kind == "mcp"}
    kept: List[str] = []
    missing: List[Mention] = []
    for mention in mentions:
        if mention.kind == "skill":
            continue
        if mention.kind == "mcp":
            # 全名固定为 mcp_<服务>__<工具>：按前缀认这个服务名下的工具
            matched = [name for name in loaded if name.startswith(f"mcp_{mention.name}__")]
            kept.extend(matched)
            if not matched:
                missing.append(mention)
            continue
        if mention.name in service_names:
            continue
        full = f"mcp_{mention.name}__{mention.tool}"
        if full in loaded:
            kept.append(full)
        else:
            missing.append(mention)
    return kept, missing


def build_unavailable_note(missing: Sequence[Mention]) -> str:
    """被引用的 MCP 本轮不可用时的隐藏注记；没有对不上的引用时返回空串"""
    if not missing:
        return ""
    lines = []
    for mention in missing:
        label = " ".join(mention.label.split())[:LABEL_CHARS]
        lines.append(f"- {mention.target}" + (f"（{label}）" if label else ""))
    return (
        f"{FORCED_BLOCK_MARKER}\n"
        "用户在这条消息里引用了以下 MCP 服务 / 工具，但本轮不可用（已停用、已删除或服务不可达）。"
        "请如实告知用户，不要改用其他方式猜测结果：\n" + "\n".join(lines)
    )
