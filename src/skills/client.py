#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""=================================================
@PROJECT_NAME: agent_apps
@File    : client.py（src/skills）
@Author  : caixiongjiang
@Date    : 2026/12/09
@Function:
    技能服务（skill-server）只读客户端：skill_view 工具从这里取技能正文
    （用户在消息里引用了技能、模型调用 skill_view 时，见 src/skills/mentions.py）。

    首页不做第三套技能数据源（架构方案 §5.2 / ADR-0006）：内置技能与自定义技能
    都由 skill-service 经同一套 /skills 接口提供，这里只读、不引入 skill_core。
    与 src/tools/external.py 的网关客户端同一套约定：
      - 读接口开放（不带凭证），全程异步 httpx + 超时，不阻塞事件循环；
      - 技能是增强能力：取不到时以可读原因交回调用方，任何失败都不阻断对话。
    只有模型调用 skill_view 时才会发请求，普通回合不碰技能服务。
    环境变量：SKILL_SERVICE_URL（技能服务地址）
@Modify History:

@Copyright：Copyright(c) 2024-2026. All Rights Reserved
=================================================="""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from loguru import logger

from src.utils.http_env import trust_env

# 取正文是本轮对话的前置动作，必须很快返回
BODY_TIMEOUT_SECONDS = 5.0
# 正文上限：防止异常大的技能撑爆上下文（现有技能正文约三四千字符）
MAX_BODY_CHARS = 40_000
# 技能名：小写字母开头，字母 / 数字 / 下划线 / 连字符（与 skill-service 的校验一致）。
# 也是拼 URL 前的防线——名字里不允许出现路径分隔符和点
SKILL_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")


@dataclass(frozen=True)
class SkillBody:
    """一个技能的正文（完整 SKILL.md，含 frontmatter）"""

    name: str
    body: str
    description: str = ""


class SkillFetchError(Exception):
    """技能取不到。message 是可读原因（停用 / 不存在 / 服务不可达），会进日志与模型上下文"""


class SkillServiceClient:
    """技能服务只读客户端。一个进程一个实例（见 get_skill_client）。"""

    def __init__(
        self,
        base_url: str,
        *,
        body_timeout: float = BODY_TIMEOUT_SECONDS,
        transport: Optional[object] = None,
    ) -> None:
        self._base = (base_url or "").rstrip("/")
        self._body_timeout = body_timeout
        # transport 仅供测试注入（httpx.MockTransport 模拟技能服务的各类响应）；生产走默认传输
        self._transport = transport
        self._trust_env = trust_env(self._base) if self._base else False

    @property
    def enabled(self) -> bool:
        return bool(self._base)

    @property
    def base_url(self) -> str:
        return self._base

    async def fetch_body(self, name: str) -> SkillBody:
        """取一个技能的正文。取不到（停用 / 不存在 / 服务不可达）抛 SkillFetchError。"""
        if not self.enabled:
            raise SkillFetchError("平台未配置技能服务")
        if not SKILL_NAME_PATTERN.match(name or ""):
            raise SkillFetchError("技能名不合法")

        try:
            import httpx

            async with httpx.AsyncClient(
                timeout=self._body_timeout, transport=self._transport, trust_env=self._trust_env
            ) as http:
                resp = await http.get(f"{self._base}/skills/{name}")
        except Exception as e:  # noqa: BLE001 —— 技能是增强能力，失败原因交回调用方处理
            raise SkillFetchError(f"技能服务暂不可达（{type(e).__name__}）") from e

        if resp.status_code == 404:
            raise SkillFetchError("技能不存在或已被删除")
        if resp.status_code != 200:
            raise SkillFetchError(f"技能服务返回 HTTP {resp.status_code}")
        try:
            data = (resp.json() or {}).get("data") or {}
            descriptor = data.get("descriptor") or {}
            body = str(data.get("body") or "")
        except ValueError as e:
            raise SkillFetchError("技能服务返回了无法解析的内容") from e
        if not descriptor.get("enabled", True):
            raise SkillFetchError("技能已停用")
        if not body.strip():
            raise SkillFetchError("技能没有正文")

        logger.debug(f"已加载技能正文: {name} ({len(body)} 字符)")
        return SkillBody(
            name=name,
            body=body[:MAX_BODY_CHARS],
            description=str(descriptor.get("description") or ""),
        )


_client: Optional[SkillServiceClient] = None


def get_skill_client() -> SkillServiceClient:
    """进程级技能服务客户端（惰性创建；环境变量只在这里读一次）"""
    global _client
    if _client is None:
        from src.utils.env_manager import get_env_manager

        _client = SkillServiceClient(get_env_manager().get_skill_service_url())
        logger.info(f"技能服务客户端已就绪 (skill_service={_client.base_url})")
    return _client
