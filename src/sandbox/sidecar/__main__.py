#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""=================================================
@PROJECT_NAME: agent_apps
@File    : __main__.py（sidecar 入口）
@Author  : caixiongjiang
@Date    : 2026/10/02
@Function:
    python -m src.sandbox.sidecar
    启动第一步降权（Linux 且由 root 拉起时 → nobody/nogroup），随后向 stdout
    打 ready 帧（宣告可用引擎与运行身份），进入协议主循环。
    降权放在 sidecar 自己手里而不是拉起方：uvloop 的子进程接口不接受
    user=/group= 参数，而 uvicorn 默认就是 uvloop；且这里单线程、尚无不可信
    代码，没有多线程进程里 preexec_fn 的 fork 安全问题。
@Modify History:
    2026-11-26 启动即降权 + ready 帧携带 uid/gid（ADR-0001 低权限运行要求落地）

@Copyright：Copyright(c) 2024-2026. All Rights Reserved
=================================================="""

import sys

from src.sandbox.privilege import SIDECAR_UID, drop_privileges, identity

# 降权失败的退出码（EX_CONFIG）：manager 的死亡日志里 rc=78 直接对应这一种故障
_EXIT_PRIVILEGE_DROP_FAILED = 78


def main() -> None:
    # 第一步：降权。必须早于 engines/server 的 import——那之后才有第三方库进内存，
    # 而 wasmtime / Pyodide 一旦开始执行，进程里就有了不可信代码。
    # 非 root（macOS 开发机）或非 Linux 时是空操作。
    try:
        drop_privileges()
    except OSError as e:
        sys.stderr.write(
            f"[folio-sandbox] privilege drop to uid {SIDECAR_UID} failed, refusing to start: {e}\n"
        )
        sys.stderr.flush()
        raise SystemExit(_EXIT_PRIVILEGE_DROP_FAILED) from None

    # 降权之后才 import：依赖读不到（如 venv 非 world-readable）就在这里以 nobody 失败
    from src.sandbox.sidecar import engines, server

    ready = {"type": "ready", "engines": engines.available_engines(), **identity()}
    sys.stdout.write(_json_line(ready))
    sys.stdout.flush()
    server.run()


def _json_line(obj: dict) -> str:
    import json

    return json.dumps(obj, ensure_ascii=False) + "\n"


if __name__ == "__main__":
    main()
