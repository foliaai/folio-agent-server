#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""消息里的文件 / 分组引用单测（src/service/workspace/file_mentions.py）。

覆盖：写法的解析与剥离（含显示名转义、非法标识）、分组展开（跳过未就绪的文件）、
清单合并与上限、start 帧处理里的装配（校验 / mentioned 标记 / 说明行）。
"""

import pytest

from api.routes.ws.chat import _prepare_attachments
from src.service.workspace.file_mentions import (
    MAX_REF_FILES,
    attachment_error_text,
    build_folder_note,
    extract_file_refs,
    merge_file_ids,
    resolve_file_mentions,
    split_ready_files,
    strip_file_refs,
)

FILE_REF = "[@销售数据.xlsx](file://a1b2c3d4e5f60718)"
FOLDER_REF = "[@上传文件](folder://upload)"


def _info(file_id, name, origin="upload", status="ready", kind="file", session_id="s1", **extra):
    return {
        "file_id": file_id,
        "name": name,
        "origin": origin,
        "parse_status": status,
        "parse_error": None,
        "kind": kind,
        "session_id": session_id,
        "user_id": "u1",
        "size": 10,
        "mime": "text/plain",
        **extra,
    }


# ---------------------------------------------------------------- 解析与剥离


def test_extract_keeps_order_and_dedupes():
    files, folders = extract_file_refs(f"对比 {FILE_REF}、{FOLDER_REF} 和 {FILE_REF}")

    assert [(f.file_id, f.label) for f in files] == [("a1b2c3d4e5f60718", "销售数据.xlsx")]
    assert [(f.origin, f.label) for f in folders] == [("upload", "上传文件")]


def test_extract_unescapes_brackets_in_label():
    files, _ = extract_file_refs(r"看 [@报告\[终版\] v2\\b.pdf](file://abc123def4567890)")

    assert files[0].label == "报告[终版] v2\\b.pdf"


def test_extract_ignores_invalid_targets():
    files, folders = extract_file_refs(
        "看 [@a](file://has space) [@b](file://bad!id) [@c](folder://tmp) "
        "[@d](skill://x) [普通链接](https://example.com)"
    )

    assert files == [] and folders == [], "标识不合法的引用当普通文字"


def test_extract_rejects_newline_in_label():
    assert extract_file_refs("[@第一行\n第二行](file://abc123def4567890") == ([], [])


def test_extract_empty():
    assert extract_file_refs("") == ([], [])


def test_strip_file_refs():
    text = f"对比 {FILE_REF} 和 {FOLDER_REF}"

    assert strip_file_refs(text) == "对比  和 ", "引用前后的文字与空白原样保留"
    assert strip_file_refs(f"  {text}\n 结束 ", collapse=True) == "对比 和 结束"
    assert strip_file_refs("") == ""


# ---------------------------------------------------------------- 分组展开


def test_split_ready_files_skips_unready():
    infos = [
        _info("f1", "a.pdf"),
        _info("f2", "b.pdf", status="parsing"),
        _info("f3", "c.pdf", status="failed"),
        _info("f4", "d.pdf", status="pending"),
    ]

    assert split_ready_files(infos) == (
        ["f1"],
        ["b.pdf（解析中）", "c.pdf（解析失败）", "d.pdf（解析中）"],
    )


def test_build_folder_note():
    assert build_folder_note("上传文件", total=3, ready=3, skipped=[]) == ""
    assert build_folder_note("上传文件", total=0, ready=0, skipped=[]) == "- 分组「上传文件」里没有文件"

    note = build_folder_note("上传文件", total=2, ready=1, skipped=["b.pdf（解析失败）"])
    assert note.startswith("- 分组「上传文件」里有 1 个文件没能带入：b.pdf（解析失败）。")
    assert "不要凭空猜测" in note

    empty = build_folder_note("上传文件", total=1, ready=0, skipped=["b.pdf（解析中）"])
    assert "本次没有带入任何文件" in empty


def test_merge_file_ids_dedupes_and_caps():
    assert merge_file_ids(["a", "b"], ["b", "c"]) == ["a", "b", "c"], "帧里的在前，去重保序"
    assert merge_file_ids([], []) == []
    many = [f"f{i}" for i in range(MAX_REF_FILES + 1)]
    assert merge_file_ids(many, []) is None, "合起来超过上限返回 None"


def test_attachment_error_text_uses_label():
    labels = {"abc123def4567890": "季度报告.pdf"}

    assert attachment_error_text("附件不存在: abc123def4567890", labels) == "引用的文件不存在或已删除：季度报告.pdf"
    assert attachment_error_text("附件不存在: ffffffffffffffff", labels) == "附件不存在: ffffffffffffffff"
    assert attachment_error_text("附件绑定失败: x", labels) == "附件绑定失败: x"


@pytest.mark.asyncio
async def test_resolve_direct_files_only():
    got = await resolve_file_mentions(f"看 {FILE_REF} 和 {FILE_REF}", "s1")

    assert got.file_ids == ["a1b2c3d4e5f60718"]
    assert got.labels == {"a1b2c3d4e5f60718": "销售数据.xlsx"}
    assert got.note == ""


@pytest.mark.asyncio
async def test_resolve_expands_folders_after_direct_files():
    calls = []

    def list_folder(session_id, origin):
        calls.append((session_id, origin))
        if origin == "upload":
            return [_info("f1", "a.pdf"), _info("f2", "b.pdf", status="failed"), _info("a1b2c3d4e5f60718", "销售数据.xlsx")]
        return [_info("g1", "out.md", origin="agent")]

    got = await resolve_file_mentions(f"{FOLDER_REF} {FILE_REF} [@agent 执行产物](folder://agent)", "s1", list_folder=list_folder)

    assert calls == [("s1", "upload"), ("s1", "agent")]
    assert got.file_ids == ["a1b2c3d4e5f60718", "f1", "g1"], "直接引用的在前，分组里未就绪的跳过，去重"
    assert "b.pdf（解析失败）" in got.note


@pytest.mark.asyncio
async def test_resolve_reports_empty_folder():
    got = await resolve_file_mentions(FOLDER_REF, "s1", list_folder=lambda sid, origin: [])

    assert got.file_ids == [] and got.note == "- 分组「上传文件」里没有文件"


@pytest.mark.asyncio
async def test_resolve_without_refs_never_reads_workspace():
    def boom(sid, origin):  # pragma: no cover —— 不该被调用
        raise AssertionError("no folder ref, must not query")

    got = await resolve_file_mentions("你好 [@x](mcp://svc) [$y](skill://s)", "s1", list_folder=boom)

    assert got.file_ids == [] and got.note == ""


# ---------------------------------------------------------------- start 帧处理里的装配


def _patch_prepare(monkeypatch, infos):
    """把装配里的库与对象存储读换成内存数据：infos 按 file_id 索引"""
    from db.mysql.repositories import agent_session_file_repo as file_repo
    from src.service.workspace import upload_service

    monkeypatch.setattr(upload_service, "bind_temp_attachments", _no_bind)
    monkeypatch.setattr(file_repo, "get_file", lambda fid: infos.get(fid))
    monkeypatch.setattr(upload_service, "read_workspace_object", _read_object)


async def _no_bind(*, file_ids, user_id, session_id):
    return None


async def _read_object(info, which):
    return b""


@pytest.mark.asyncio
async def test_prepare_marks_mentioned_and_keeps_others_plain(monkeypatch):
    monkeypatch.setattr("api.routes.ws.chat._model_supports_vision", lambda model: False)
    _patch_prepare(
        monkeypatch,
        {
            "f0": _info("f0", "附件.txt"),
            "f1": _info("f1", "点名.txt"),
        },
    )

    ok, prepared = await _prepare_attachments(
        ["f0", "f1"], "u1", "s1", "m", mentioned={"f1"}, note="- 分组说明"
    )

    assert ok
    metas, stubs_block, image_parts = prepared
    assert [m["file_id"] for m in metas] == ["f0", "f1"]
    assert "mentioned" not in metas[0], "随帧带的附件不带标记"
    assert metas[1]["mentioned"] is True, "引用带来的文件带标记"
    assert "点名.txt" in stubs_block and "附件.txt" in stubs_block
    assert stubs_block.rstrip().endswith("- 分组说明"), "说明行在存根块末尾"
    assert image_parts == []


@pytest.mark.asyncio
async def test_prepare_rejects_unready_mentioned_file(monkeypatch):
    monkeypatch.setattr("api.routes.ws.chat._model_supports_vision", lambda model: False)
    _patch_prepare(monkeypatch, {"f1": _info("f1", "扫描件.pdf", status="parsing")})

    ok, err = await _prepare_attachments(["f1"], "u1", "s1", "m", mentioned={"f1"})

    assert not ok and "扫描件.pdf 不可用" in err, "点名的文件没就绪：与随帧附件同样拒绝整轮"


@pytest.mark.asyncio
async def test_prepare_rejects_file_of_another_user_or_session(monkeypatch):
    monkeypatch.setattr("api.routes.ws.chat._model_supports_vision", lambda model: False)
    _patch_prepare(
        monkeypatch,
        {
            "other-user": _info("other-user", "a.txt", user_id="u2"),
            "other-session": _info("other-session", "b.txt", session_id="s2"),
        },
    )

    assert (await _prepare_attachments(["other-user"], "u1", "s1", "m"))[1] == "附件不存在: other-user"
    ok, err = await _prepare_attachments(["other-session"], "u1", "s1", "m")
    assert not ok and err == "附件 b.txt 不属于当前会话"
