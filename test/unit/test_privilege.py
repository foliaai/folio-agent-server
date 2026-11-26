#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""单元测试：子进程身份与环境（src/sandbox/privilege.py）。

两层断言：纯函数（白名单、降权规则），以及用真实子进程验证"白名单环境"
就是对方实际拿到的全部环境。降权本身在 Linux root 容器里才发生，
这里按平台规则做等价断言（见 test_real_sidecar_reports_identity）。
"""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from src.sandbox import privilege

PROJECT_ROOT = Path(__file__).parent.parent.parent

_HOST_SECRETS = ("MYSQL_PASSWORD", "MODEL_LAKE_API_KEY", "MINIO_SECRET_KEY", "TAVILY_API_KEY")


def _fake_host_env(monkeypatch, **extra):
    """模拟 API 进程的环境：密钥与运行所需变量混在一起（生产 .env.production 的形态）"""
    for name in list(os.environ):
        monkeypatch.delenv(name)
    values = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/root",
        "APP_ENV": "production",
        **{name: "secret-value" for name in _HOST_SECRETS},
    }
    values.update(extra)
    for name, value in values.items():
        monkeypatch.setenv(name, value)


# ==================== 环境白名单（纯函数） ====================


class TestSidecarEnv:
    def test_secrets_and_identity_never_leave_the_api_process(self, monkeypatch):
        _fake_host_env(monkeypatch, SANDBOX_NODE_BIN="/usr/local/bin/node", HTTPS_PROXY="http://proxy:3128")
        env = privilege.build_sidecar_env()
        leaked = set(env) & {*_HOST_SECRETS, "APP_ENV", "HOME"}
        assert not leaked, f"泄露到 sidecar 的变量: {sorted(leaked)}"

    def test_runtime_basics_survive(self, monkeypatch):
        _fake_host_env(monkeypatch, SANDBOX_NODE_BIN="/usr/local/bin/node", HTTPS_PROXY="http://proxy:3128")
        env = privilege.build_sidecar_env()
        assert env["PATH"] == "/usr/bin:/bin"
        assert env["SANDBOX_NODE_BIN"] == "/usr/local/bin/node"
        # http_fetch（hostfuncs 的 urllib）需要与 API 一致的出网配置
        assert env["HTTPS_PROXY"] == "http://proxy:3128"

    def test_forced_values_win_over_host(self, monkeypatch):
        _fake_host_env(monkeypatch, PYTHONUTF8="0", PYTHONIOENCODING="ascii")
        env = privilege.build_sidecar_env()
        assert env["PYTHONUTF8"] == "1"
        assert env["PYTHONIOENCODING"] == "utf-8"
        assert env["PYTHONNOUSERSITE"] == "1"


class TestRunnerEnv:
    def test_untrusted_process_gets_the_minimum(self, monkeypatch):
        _fake_host_env(
            monkeypatch,
            SANDBOX_NODE_BIN="/usr/local/bin/node",
            HTTPS_PROXY="http://user:pw@proxy:3128",  # 代理凭据止步于 sidecar
            PYTHONPATH="/opt/x",
            TZ="Asia/Shanghai",
        )
        env = privilege.build_runner_env()
        assert env == {"PATH": "/usr/bin:/bin", "TZ": "Asia/Shanghai"}

    def test_missing_path_falls_back_to_a_default(self, monkeypatch):
        for name in list(os.environ):
            monkeypatch.delenv(name)
        assert privilege.build_sidecar_env()["PATH"] == privilege._DEFAULT_PATH
        assert privilege.build_runner_env()["PATH"] == privilege._DEFAULT_PATH


# ==================== 降权规则（纯函数） ====================


class TestPrivilegeDropExpected:
    def test_linux_root_expects_drop(self, monkeypatch):
        monkeypatch.setattr(privilege, "_is_linux", lambda: True)
        monkeypatch.setattr(os, "geteuid", lambda: 0)
        assert privilege.privilege_drop_expected() is True

    def test_linux_unprivileged_cannot_drop(self, monkeypatch):
        monkeypatch.setattr(privilege, "_is_linux", lambda: True)
        monkeypatch.setattr(os, "geteuid", lambda: 1000)
        assert privilege.privilege_drop_expected() is False

    def test_non_linux_root_does_not_drop(self, monkeypatch):
        monkeypatch.setattr(privilege, "_is_linux", lambda: False)
        monkeypatch.setattr(os, "geteuid", lambda: 0)
        assert privilege.privilege_drop_expected() is False


class TestDropPrivileges:
    def test_order_and_values(self, monkeypatch):
        calls = []
        monkeypatch.setattr(privilege, "privilege_drop_expected", lambda: True)
        monkeypatch.setattr(os, "setgroups", lambda groups: calls.append(("setgroups", groups)))
        monkeypatch.setattr(os, "setgid", lambda gid: calls.append(("setgid", gid)))
        monkeypatch.setattr(os, "setuid", lambda uid: calls.append(("setuid", uid)))
        privilege.drop_privileges()
        # 补充组必须最先清（setuid 之后没机会），setuid 必须最后（不可逆）
        assert calls == [
            ("setgroups", []),
            ("setgid", privilege.SIDECAR_GID),
            ("setuid", privilege.SIDECAR_UID),
        ]

    def test_failure_propagates(self, monkeypatch):
        monkeypatch.setattr(privilege, "privilege_drop_expected", lambda: True)
        monkeypatch.setattr(os, "setgroups", lambda groups: None)

        def _denied(gid):
            raise PermissionError(1, "Operation not permitted")

        monkeypatch.setattr(os, "setgid", _denied)
        with pytest.raises(PermissionError):
            privilege.drop_privileges()  # 必须抛出：调用方据此拒绝启动

    def test_noop_when_not_expected(self, monkeypatch):
        monkeypatch.setattr(privilege, "privilege_drop_expected", lambda: False)

        def _must_not_call(*args):
            raise AssertionError("不该调用降权系统调用")

        monkeypatch.setattr(os, "setuid", _must_not_call)
        privilege.drop_privileges()


# ==================== 真实子进程 ====================


def test_real_runner_process_sees_only_allowlisted_env(monkeypatch):
    """不可信代码所在的 node 进程：用白名单环境拉起，让它自己报告看到了什么"""
    node = shutil.which(os.environ.get("SANDBOX_NODE_BIN", "node")) or shutil.which("node")
    if node is None:
        pytest.skip("node 不在 PATH 上")
    _fake_host_env(monkeypatch, HTTPS_PROXY="http://user:pw@proxy:3128")

    out = subprocess.run(
        [node, "-e", "console.log(JSON.stringify(Object.keys(process.env).sort()))"],
        env=privilege.build_runner_env(),
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    # macOS 的 exec 会由系统自行注入 __CF_USER_TEXT_ENCODING（用户文本编码），与白名单无关
    platform_injected = {"__CF_USER_TEXT_ENCODING"} if sys.platform == "darwin" else set()
    assert set(json.loads(out.stdout)) - platform_injected == {"PATH"}


def test_real_sidecar_reports_identity(monkeypatch):
    """真实 sidecar 进程：ready 帧带运行身份，且环境是白名单而不是继承。

    Linux 上由 root 拉起 → sidecar 自己降到 nobody/nogroup（生产容器的情形）；
    其他情况与当前进程同用户（macOS 开发机）。
    """
    _fake_host_env(monkeypatch, SANDBOX_NODE_BIN="/usr/local/bin/node")
    proc = subprocess.Popen(
        [sys.executable, "-m", "src.sandbox.sidecar"],
        cwd=str(PROJECT_ROOT),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=privilege.build_sidecar_env(),
        text=True,
    )
    try:
        line = proc.stdout.readline()
        assert line, f"sidecar 没有输出 ready 帧，stderr: {proc.stderr.read()[-500:]}"
        ready = json.loads(line)
    finally:
        proc.kill()
        proc.wait(timeout=5)

    assert ready["type"] == "ready"
    if privilege.privilege_drop_expected():
        assert ready["uid"] == privilege.SIDECAR_UID
        assert ready["gid"] == privilege.SIDECAR_GID
        assert ready["euid"] == privilege.SIDECAR_UID
    else:
        assert ready["uid"] == os.getuid()


def test_real_sidecar_startup_failure_is_immediate(tmp_path, monkeypatch):
    """sidecar 启动即死（降权失败 / 依赖读不到）时 manager 立刻报错，不白等 30s"""
    import asyncio

    from src.sandbox.manager import SidecarProcess

    _fake_host_env(monkeypatch)
    # 让 sidecar 在 import 阶段就失败：PYTHONPATH 指向一个同名的损坏包
    bad = tmp_path / "bad"
    (bad / "src").mkdir(parents=True)
    (bad / "src" / "__init__.py").write_text("raise RuntimeError('boom at startup')\n", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(bad))
    monkeypatch.chdir(tmp_path)  # 让 cwd 不再提供真正的 src 包

    async def _go() -> None:
        sp = SidecarProcess(on_death=lambda p: None)
        t0 = time.monotonic()
        with pytest.raises(RuntimeError, match="exited before ready"):
            await sp.start()
        assert time.monotonic() - t0 < 10.0
        assert sp.proc is not None
        assert await sp.proc.wait() != 0

    asyncio.run(_go())
