#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""=================================================
@PROJECT_NAME: agent_apps
@File    : skill_view.py（src/tools/builtin）
@Author  : caixiongjiang
@Date    : 2026/12/10
@Function:
    skill_view 工具：读取一个技能的完整正文（名字与 AKS 知识库对话的同名工具一致）。

    用户在消息里引用技能后（[$名字](skill://技能名)，见 src/skills/mentions.py），
    由模型自己调用本工具加载正文——服务端不再把正文拼进用户消息。
    只有模型调用时才请求技能服务；取不到时把可读原因交回模型（SkillFetchError.message）。
@Modify History:

@Copyright：Copyright(c) 2024-2026. All Rights Reserved
=================================================="""

from agents import function_tool
from loguru import logger

from src.skills.client import SkillFetchError, get_skill_client

# 技能正文多是按知识库对话写的：取到正文后附上在首页使用它的说明（只在这时发给模型，
# 不占系统提示词）。步数上限取 agent_loop.MAX_TURNS
_HOMEPAGE_NOTE = """


【在首页使用这个技能】
- 这个技能只针对引用它的那条消息，是这条消息的最高优先级要求：按它的 Procedure 与 Verification 执行。
- 技能要求的结构化长文 / 完整交付物不受「保持简洁」约束。
- 技能正文可能是按知识库对话写的：其中提到的知识库专用工具、skill_view 的模板文件在首页
  不存在时，用首页已有的工具（ask_knowledge_agent、web_search、code_execute 等）完成
  等价步骤；模板文件取不到就按正文要求自行组织结构。
- 首页一轮最多 {max_turns} 步（每步可并行调用多个工具），用完会被系统中断、本轮作废。
  取证要节制：每个子主题一两次检索即可，证据基本够用就开始写，不足之处按技能要求如实标注。"""


async def load_skill_text(name: str, *, client: object = None) -> str:
    """取技能正文并附上首页使用说明；取不到时返回以「加载失败」开头的可读原因。"""
    try:
        fetched = await (client or get_skill_client()).fetch_body(name)  # type: ignore[attr-defined]
    except SkillFetchError as e:
        logger.warning(f"skill_view 未能加载技能 {name}: {e}")
        return f"技能「{name}」加载失败：{e}。请如实告知用户，不要假装已按该技能执行。"
    except Exception as e:  # noqa: BLE001 —— 工具失败不拖垮 loop，返回可读错误
        logger.warning(f"skill_view 未能加载技能 {name}: {type(e).__name__}")
        return f"技能「{name}」加载失败（{type(e).__name__}）。请如实告知用户，不要假装已按该技能执行。"

    from src.runtime.agent_loop import MAX_TURNS

    return f"以下是技能「{name}」的正文：\n\n{fetched.body}" + _HOMEPAGE_NOTE.format(max_turns=MAX_TURNS)


@function_tool
async def skill_view(name: str) -> str:
    """读取一个技能的完整正文（SKILL.md）。用户在消息里用 [$名字](skill://技能名) 引用了技能时，先调用本工具加载它的正文，再按正文执行。

    Args:
        name: 技能名，取引用链接里 skill:// 后面的部分，原样传入。
    """
    return await load_skill_text(name)
