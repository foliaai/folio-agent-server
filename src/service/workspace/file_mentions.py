#!/usr/bin/env python
# -*- coding: UTF-8 -*-
r"""=================================================
@PROJECT_NAME: agent_apps
@File    : file_mentions.py（src/service/workspace）
@Author  : caixiongjiang
@Date    : 2026/12/10
@Function:
    用户消息里的文件引用：在输入框里用「@」选中工作区的文件 / 分组后，选中项以 Markdown 链接
    写进消息正文随消息发出，服务端在这里解析并并入本轮的附件装配。

        文件    [@显示名](file://<file_id>)
        分组    [@显示名](folder://<origin>)    origin：upload（上传文件）/ agent（执行产物）

    - 显示名只给人看，以链接里的标识为准；标识不合法的引用当普通文字，不报错。
      显示名里的 \\ \[ \] 是转义（文件名里常有方括号），与前端 lib/mentions.ts 同一条规则；
    - 文件：与随 start 帧带上的附件走同一条装配（属主 / 会话 / 解析完成的校验、存根、图片直传）；
    - 分组：展开成该分组的全部文件；解析未完成 / 失败的跳过，并在存根块里写一行说明。
      工作空间只有按来源分的两组（D6 的 origin），没有自建的目录；
    - 引用带来的文件只注入存根，不记进消息行的 attachments：气泡里显示的是行内引用，
      不再画一排附件卡片；
    - 与技能 / MCP 的引用（src/skills/mentions.py）是两套写法，互不相干。

    纯函数无 IO，单测在 test/workspace/test_file_mentions.py；只有 resolve_file_mentions
    读库（分组展开），在 start 帧处理里调用（api/routes/ws/chat.py）。
@Modify History:

@Copyright：Copyright(c) 2024-2026. All Rights Reserved
=================================================="""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

# 文件引用的写法：[@名字](file://文件ID) / [@名字](folder://来源)。
# 显示名里不能换行；\ 后面跟的那个字符按原样取（文件名里的方括号靠它写进链接）
FILE_MENTION_RE = re.compile(
    r"\[@((?:\\.|[^\\\]\n])+)\]\((file|folder)://([A-Za-z0-9_-]{1,64})\)"
)
_ESCAPE_RE = re.compile(r"\\(.)")

# 分组引用的标识 = 文件表里的 origin；其余值当普通文字（不展开、不报错）
FOLDER_ORIGINS = ("upload", "agent")
# 一条消息里引用到的文件上限（与 start 帧的附件上限 20 一致：存根块的大小由它兜底）
MAX_REF_FILES = 20

_NOT_READY_LABEL = {"pending": "解析中", "parsing": "解析中", "failed": "解析失败"}


@dataclass(frozen=True)
class FileRef:
    """消息里的一个文件引用"""

    file_id: str
    # 给人看的名字（已去转义）
    label: str


@dataclass(frozen=True)
class FolderRef:
    """消息里的一个分组引用"""

    origin: str
    label: str


@dataclass(frozen=True)
class MentionedFiles:
    """一条消息引用到的全部文件（解析结果，start 帧处理用）"""

    # 文件 ID：直接引用的在前、分组展开的在後，去重保序
    file_ids: List[str] = field(default_factory=list)
    # 文件 ID → 消息里写的名字（文件找不到时错误提示里用）
    labels: Dict[str, str] = field(default_factory=dict)
    # 写进存根块末尾的说明（分组里有文件没能带入时），没有则空串
    note: str = ""


def _unescape(label: str) -> str:
    return " ".join(_ESCAPE_RE.sub(r"\1", label).split())


def extract_file_refs(message: str) -> Tuple[List[FileRef], List[FolderRef]]:
    """解析一条消息里的文件与分组引用：保持出现顺序、按标识去重"""
    files: List[FileRef] = []
    seen_files: set = set()
    folders: List[FolderRef] = []
    seen_folders: set = set()
    for label, kind, key in FILE_MENTION_RE.findall(message or ""):
        if kind == "file":
            if key not in seen_files:
                seen_files.add(key)
                files.append(FileRef(key, _unescape(label)))
        elif key in FOLDER_ORIGINS and key not in seen_folders:
            seen_folders.add(key)
            folders.append(FolderRef(key, _unescape(label)))
    return files, folders


def strip_file_refs(message: str, *, collapse: bool = False) -> str:
    """去掉消息里的文件 / 分组引用，只留用户自己打的字（口径同 skills.mentions.strip_mentions）"""
    text = FILE_MENTION_RE.sub("", message or "")
    return " ".join(text.split()) if collapse else text


def split_ready_files(infos: Sequence[Dict[str, Any]]) -> Tuple[List[str], List[str]]:
    """一个分组里的文件 → ``(可带入的文件 ID, 没能带入的「名字（原因）」)``

    解析未完成 / 失败的文件不带入：分组引用的意思是「这一组里能用的文件」，
    不会因为其中一个文件解析失败就让整条消息发不出去。
    """
    ready: List[str] = []
    skipped: List[str] = []
    for info in infos:
        status = info.get("parse_status") or ""
        if status == "ready":
            ready.append(info.get("file_id") or info.get("id") or "")
        else:
            why = _NOT_READY_LABEL.get(status, "不可用")
            skipped.append(f"{info.get('name') or '未命名'}（{why}）")
    return [fid for fid in ready if fid], skipped


def build_folder_note(origin: str, total: int, ready: int, skipped: Sequence[str]) -> str:
    """分组展开情况写给模型的一行；分组完整带入时返回空串"""
    if total == 0:
        return f"- 分组「{origin}」里没有文件"
    if not skipped:
        return ""
    line = f"- 分组「{origin}」里有 {len(skipped)} 个文件没能带入：{'、'.join(skipped)}。"
    if ready == 0:
        line += "这一组本次没有带入任何文件，"
    return line + "用到它们时请如实告知用户，不要凭空猜测内容"


def merge_file_ids(frame_ids: Sequence[str], mentioned_ids: Sequence[str]) -> Optional[List[str]]:
    """start 帧的附件 + 消息里引用到的文件：去重保序（帧里的在前）。

    合起来超过 MAX_REF_FILES 个返回 None（由调用方回错误帧）。
    """
    merged = list(dict.fromkeys([*frame_ids, *mentioned_ids]))
    return merged if len(merged) <= MAX_REF_FILES else None


def attachment_error_text(text: str, labels: Dict[str, str]) -> str:
    """附件装配的错误提示：引用的文件找不到时，把文件 ID 换成消息里写的名字"""
    prefix = "附件不存在: "
    label = labels.get(text[len(prefix):].strip()) if text.startswith(prefix) else None
    return f"引用的文件不存在或已删除：{label}" if label else text


async def resolve_file_mentions(
    message: str,
    session_id: str,
    *,
    list_folder: Optional[Callable[[str, str], Sequence[Dict[str, Any]]]] = None,
) -> MentionedFiles:
    """消息里的文件 / 分组引用 → 这一轮要装配的文件清单。

    list_folder(session_id, origin) 返回该分组的文件信息（默认查文件表；测试里注入）。
    分组里没能带入的文件写进 note，随存根块一起给模型。
    """
    file_refs, folder_refs = extract_file_refs(message)
    file_ids = [ref.file_id for ref in file_refs]
    labels = {ref.file_id: ref.label for ref in file_refs}
    notes: List[str] = []
    if folder_refs:
        if list_folder is None:
            from db.mysql.repositories import agent_session_file_repo as file_repo

            def list_folder(sid: str, origin: str) -> Sequence[Dict[str, Any]]:
                return file_repo.list_by_session(sid, origin=origin)

        for ref in folder_refs:
            infos = await asyncio.to_thread(list_folder, session_id, ref.origin)
            ready, skipped = split_ready_files(infos)
            file_ids.extend(ready)
            note = build_folder_note(
                ref.label or ref.origin, len(infos), len(ready), skipped
            )
            if note:
                notes.append(note)
    return MentionedFiles(
        file_ids=list(dict.fromkeys(file_ids)),
        labels=labels,
        note="\n".join(notes),
    )
