#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""=================================================
@PROJECT_NAME: agent_apps
@File    : http_env.py
@Author  : caixiongjiang
@Date    : 2026/12/07
@Function:
    跨服务 HTTP 调用的公共判断：访问一个地址时是否沿用环境里的代理配置。
    MCP 网关客户端（src/tools/external.py）和知识系统客户端
    （src/subagent/knowledge/client.py）共用，谁都不必依赖对方。
@Modify History:

@Copyright：Copyright(c) 2024-2026. All Rights Reserved
=================================================="""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit


def trust_env(url: str) -> bool:
    """访问该地址时是否沿用环境里的代理配置。

    回环地址、内网地址、不带点的主机名（容器名，如 skill / skill-service）一律直连。
    不能放任默认行为：httpx 经 urllib 的 getproxies() 取代理，在 macOS 上会拿到
    **系统代理**，回环与内网地址也会被送进代理。
    """
    host = (urlsplit(url).hostname or "").lower().strip("[]")
    if not host:
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "." in host
    return not (ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_unspecified)
