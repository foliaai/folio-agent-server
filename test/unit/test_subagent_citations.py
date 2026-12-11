#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""单元测试：会话级引用编号登记（src/runtime/citations.py）。

知识系统每次调用给出的编号都从 c1 重新开始；首页按会话重排成连续编号。
"""

import pytest

from src.runtime.citations import CitationRegistry, drop_nav_marks


def cite(alias: str, file_name: str) -> dict:
    """一条知识系统产出的引用对象（只留和编号有关的字段）"""
    return {"alias": alias, "file_name": file_name, "page_index": 4, "section_title": "4.2 付款条款"}


def test_second_call_is_renumbered_after_the_first():
    reg = CitationRegistry()
    reg.begin_turn()
    first = reg.register([cite("c1", "FRT075-33F.pdf"), cite("c2", "B合同.pdf"), cite("c3", "C合同.pdf")])
    assert first.renumber("A 见 [c1]，B 见 [c2]。") == "A 见 [c1]，B 见 [c2]。"

    second = reg.register([cite("c1", "D合同.pdf"), cite("c2", "E合同.pdf")])
    assert second.renumber("对比 [c1]、[c2] 和 [c1]") == "对比 [c4]、[c5] 和 [c4]"
    assert [c["alias"] for c in second.items] == ["c4", "c5"]
    assert [c["file_name"] for c in second.items] == ["D合同.pdf", "E合同.pdf"]


def test_markers_are_matched_case_insensitively_and_only_when_bracketed():
    reg = CitationRegistry()
    reg.begin_turn()
    reg.register([cite("c1", "A.pdf")])
    later = reg.register([cite("c1", "B.pdf")])
    assert later.renumber("见 [C1]、[c1]；c1 和 [1] 不动") == "见 [c2]、[c2]；c1 和 [1] 不动"


def test_unmatched_markers_are_left_alone():
    reg = CitationRegistry()
    reg.begin_turn()
    batch = reg.register([cite("c1", "A.pdf")])
    assert batch.renumber("见 [c7]。") == "见 [c7]。"


def test_resolve_follows_markers_in_order_and_dedupes():
    reg = CitationRegistry()
    reg.begin_turn()
    reg.register([cite("c1", "A.pdf"), cite("c2", "B.pdf"), cite("c3", "C.pdf")])
    out = reg.resolve("先看 [c3]，再看 [c1]，又提到 [C3]；[c9] 和 [c12] 查不到")
    assert [c["file_name"] for c in out] == ["C.pdf", "A.pdf"]
    assert reg.resolve("没有标记") == []


def test_begin_turn_clears_only_this_turn():
    reg = CitationRegistry()
    reg.begin_turn()
    reg.register([cite("c1", "A.pdf")])
    reg.begin_turn()
    assert reg.turn_citations() == [], "新的一轮不带上一轮的引用"
    reg.register([cite("c1", "B.pdf")])
    assert [c["alias"] for c in reg.turn_citations()] == ["c2"], "会话级编号不回退"


def test_rebuild_after_restart_keeps_objects_and_continues_numbering():
    # 已落库的引用是登记时重排过的：会话内编号不重复，各批接在一起
    reg = CitationRegistry()
    reg.rebuild([[cite("c1", "A.pdf"), cite("c2", "B.pdf")], [cite("c3", "C.pdf")], [], None])
    assert [c["file_name"] for c in reg.resolve("[c2] 和 [c3]")] == ["B.pdf", "C.pdf"]
    reg.begin_turn()
    again = reg.register([cite("c1", "D.pdf")])
    assert again.items[0]["alias"] == "c4"


def test_has_marks():
    reg = CitationRegistry()
    assert reg.has_marks("见 [c1]。") and reg.has_marks("见 [C12]。")
    assert not reg.has_marks("见 c1。") and not reg.has_marks("")


@pytest.mark.parametrize(
    "raw, expected",
    [
        # 纯导航编号：删掉，后面的行尾 / 标点前的空白一并带走
        ("骨干网络见 [s17]。", "骨干网络见。"),
        ("骨干网络见[s17]。", "骨干网络见。"),
        ("蒸馏策略[s19][s20][s21]", "蒸馏策略"),
        ("文档 [d2] 和 [S18] 大小写都算", "文档 和 大小写都算"),
        # 片段标记留下，只去掉旁边的章节编号
        ("特征提取 [s18][c6] 都有依据。", "特征提取 [c6] 都有依据。"),
        ("解码器见 [c1][s15]。", "解码器见 [c1]。"),
        ("片段标记 [c1] 原样保留。", "片段标记 [c1] 原样保留。"),
        # 句中：后面还有字时只删标记，词与词之间的空格留着
        ("the MSP module [s18] uses parallel convs", "the MSP module uses parallel convs"),
        ("MSP 模块 [s18]通过并行卷积", "MSP 模块 通过并行卷积"),
        # 片段号和章节号拼在一起的：只留片段号
        ("残差块见 [c14-s15]、[C3-S3]", "残差块见 [c14]、[c3]"),
        # 表格单元格里的
        ("| [s17] |", "| |"),
        # 代码里的方括号不是引用：行内代码和围栏代码块都不动
        (
            "下标 `x[d1]` 和代码块里的 [s1]\n```\narr[s1] = a[d1]\n```\n不动",
            "下标 `x[d1]` 和代码块里的\n```\narr[s1] = a[d1]\n```\n不动",
        ),
        ("", ""),
    ],
)
def test_drop_nav_marks(raw, expected):
    assert drop_nav_marks(raw) == expected


def test_drop_nav_marks_runs_before_renumbering():
    """并出来的片段号还是知识系统那边的编号，得跟着这一批引用一起重排"""
    reg = CitationRegistry()
    reg.begin_turn()
    reg.register([cite("c1", "A.pdf"), cite("c2", "B.pdf")])
    batch = reg.register([cite("c1", "C.pdf")])
    assert batch.renumber(drop_nav_marks("见 [c1-s3] 与 [s3]")) == "见 [c3] 与"
