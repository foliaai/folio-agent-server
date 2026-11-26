#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""=================================================
@PROJECT_NAME: agent_apps
@File    : privilege.py
@Date    : 2026/11/26
@Function:
    子进程的身份与环境（API 侧与 sidecar 双端共用，与 contracts.py 同为
    只依赖标准库的可导入模块）——ADR-0001 两条部署要求的落地点：
      1. sidecar 以低权限 OS 用户运行（无 home、无 shell、只读二进制）；
      2. 不注入任何宿主环境——sidecar / runner 只拿白名单变量，
         API 进程里的数据库密码、模型网关 key 一律不出进程 A。
    这是 OS 级的一层。JS 层（runner.js 的 V8 开关）负责把"从沙箱代码
    拿到 node 能力"这条路堵在前面；本层是它失效时的下一道。
    背景：2026-11-26 实测 delete globalThis.process 可被
    js.Function("return import('node:process')") 绕回，沙箱内代码能
    child_process.execSync + 读全部环境变量（见 docs/沙箱实现详解.md §6.9）。
@Modify History:

@Copyright：Copyright(c) 2024-2026. All Rights Reserved
=================================================="""

import os
import sys
from typing import Dict

# nobody / nogroup：Debian 系镜像自带（python:*-slim 即是），无 home、shell 为 nologin。
# 用数字 id 而非用户名——setuid 不要求 /etc/passwd 里有条目，也就不依赖镜像是否建过用户。
SIDECAR_UID = 65_534
SIDECAR_GID = 65_534

# PATH 缺失时的兜底（白名单环境里没有 PATH 就找不到 node 与 python）
_DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

# API → sidecar（进程 B，宿主侧可信逻辑）：
#   - 解释器与定位可执行文件所需：PATH / PYTHONPATH / SANDBOX_NODE_BIN
#   - 编码与区域：LANG / LC_* / TZ
#   - http_fetch（hostfuncs 的 urllib）所需的 TLS 与代理配置
#   代理变量可能带凭据，止步于 sidecar，不进 runner。
SIDECAR_ENV_PASSTHROUGH = frozenset({
    "PATH", "PYTHONPATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ",
    "SANDBOX_NODE_BIN", "SSL_CERT_FILE", "SSL_CERT_DIR",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "no_proxy", "all_proxy",
})

# sidecar → node runner（进程 C，不可信代码所在）：只留定位与区域信息所需的最小集。
# 不含 PYTHON*、SANDBOX_*、代理、HOME——沙箱代码没有任何理由看到它们。
RUNNER_ENV_PASSTHROUGH = frozenset({"PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ"})

# 无论宿主环境如何都强制生效（不继承）：协议帧含中文且 ensure_ascii=False，
# stdio 必须确定是 UTF-8；user site 关闭，避免从家目录加载代码。
SIDECAR_ENV_FORCED: Dict[str, str] = {
    "PYTHONIOENCODING": "utf-8",
    "PYTHONUTF8": "1",
    "PYTHONNOUSERSITE": "1",
}


def _is_linux() -> bool:
    return sys.platform.startswith("linux")


def privilege_drop_expected() -> bool:
    """当前进程树是否应当做降权：Linux 上以 root 启动（生产容器的常态）。

    API 进程以普通用户运行时（macOS 开发机、compose 里显式指定了 user:）无法
    再降，sidecar 与 API 同用户——此时 JS 层是唯一的一层，/health 会如实上报 uid。
    """
    return _is_linux() and os.geteuid() == 0


def drop_privileges() -> None:
    """sidecar 侧：第一步就降到 nobody/nogroup（须在任何不可信代码之前调用）。

    root → 非 root 的 setuid 是不可逆的，内核同时清空 permitted/effective
    capabilities；补充组必须在 setuid 之前清，之后就没有机会了。
    任何一步失败都向上抛——调用方据此拒绝启动，绝不带 root 跑沙箱代码。
    """
    if not privilege_drop_expected():
        return
    os.setgroups([])
    os.setgid(SIDECAR_GID)
    os.setuid(SIDECAR_UID)


def identity() -> Dict[str, int]:
    """ready 帧里的运行身份（API 侧据此核验降权是否真的生效）"""
    return {"uid": os.getuid(), "gid": os.getgid(), "euid": os.geteuid()}


def _passthrough(names: frozenset) -> Dict[str, str]:
    env = {name: os.environ[name] for name in names if name in os.environ}
    env.setdefault("PATH", _DEFAULT_PATH)
    return env


def build_sidecar_env() -> Dict[str, str]:
    """API 侧拉起 sidecar 时传入的完整环境（白名单 + 强制项）"""
    return {**_passthrough(SIDECAR_ENV_PASSTHROUGH), **SIDECAR_ENV_FORCED}


def build_runner_env() -> Dict[str, str]:
    """sidecar 拉起 node runner 时传入的完整环境（不可信代码能看到的全部）"""
    return _passthrough(RUNNER_ENV_PASSTHROUGH)
