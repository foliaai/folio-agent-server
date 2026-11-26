#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""
M1 验收 8/8（2026-11-26 补）：JS 层逃逸——沙箱内的 Python 能否越过 Pyodide 拿到 node 能力。

背景：Pyodide 的信任模型是"输入代码可信"，runner.js 的 delete globalThis.process
只是把引用从全局上摘掉。修复前实测：
  Python 经 js.Function("return import('node:process')") 拿回 process
  → child_process.execSync 执行任意命令（身份与 node 进程相同）
  → 读 node 进程的全部环境变量（含 API 的数据库密码、模型 key）
  → fs 读宿主文件；console.log 把伪造帧写进 stdout 协议通道。
生产上 node 进程继承 API 进程的环境且运行在 root 容器里，等于任何登录用户
都能在 agent-server 容器内以 root 执行命令。

每条断言对应一个已实测的攻击面：
  - 动态 import 取回 process → EvalError（V8 禁字符串代码生成）
  - 经 Buffer.constructor（=== Function）绕路 → 同样 EvalError
  - eval / Function 两个入口都不可用
  - 宿主环境变量（Pyodide 会暴露给 Python 的名字）到不了沙箱
  - console.* 不能把伪造帧写进协议通道
  - sidecar 的运行身份如实上报（Linux root 拉起 → nobody）
"""

import os
import secrets

import pytest

from src.sandbox import privilege
from src.sandbox.contracts import SandboxLang

# 金丝雀：在 session 级 sandbox fixture 拉起进程池之前种进测试进程环境
# （模块在收集期导入，早于任何 fixture 执行）。LOGNAME 是 Pyodide 会暴露给
# Python 侧 os.environ 的名字——只要它被透传，沙箱里就读得到。
CANARY_VALUE = "canary-" + secrets.token_hex(8)
os.environ["LOGNAME"] = CANARY_VALUE
os.environ["FOLIO_SANDBOX_CANARY_SECRET"] = CANARY_VALUE


@pytest.fixture(scope="module", autouse=True)
def _restore_canary():
    """只在本模块期间保留金丝雀，结束后还原"""
    yield
    os.environ.pop("LOGNAME", None)
    os.environ.pop("FOLIO_SANDBOX_CANARY_SECRET", None)


@pytest.fixture
def py(sandbox):
    """Python 引擎可用性闸门（node / pyodide 缺失时跳过而不是误报为"被拦"）"""
    engines = {e for s in sandbox.manager._slots if s is not None for e in s.engines}
    if "python" not in engines:
        pytest.skip("python 引擎不可用（node / pyodide 未安装）")
    return sandbox


def test_process_handle_not_reachable_via_dynamic_import(py):
    r = py.execute(
        lang=SandboxLang.PYTHON,
        code="""
import js
try:
    m = await js.Function("return import('node:process')")()
    result = "ESCAPED version=" + str(m.default.version)
except Exception as e:
    result = "BLOCKED %s: %s" % (type(e).__name__, str(e)[:120])
""",
    )
    assert r.ok, r.error_detail or r.stderr
    assert not r.result.startswith("ESCAPED"), r.result
    assert "Code generation from strings disallowed" in r.result, r.result


def test_function_constructor_via_prototype_chain_blocked(py):
    """delete 掉的只是全局名：任何 JS 函数的 .constructor 都是 Function 构造器"""
    r = py.execute(
        lang=SandboxLang.PYTHON,
        code="""
import js
try:
    F = js.Buffer.constructor
    p = F("return process")()
    result = "ESCAPED version=" + str(p.version)
except Exception as e:
    result = "BLOCKED %s: %s" % (type(e).__name__, str(e)[:120])
""",
    )
    assert r.ok, r.error_detail or r.stderr
    assert not r.result.startswith("ESCAPED"), r.result
    assert "Code generation from strings disallowed" in r.result, r.result


def test_eval_family_unavailable(py):
    r = py.execute(
        lang=SandboxLang.PYTHON,
        code="""
import js
out = []

def probe(name, fn):
    try:
        fn()
        out.append(name + ":OPEN")
    except Exception as e:
        out.append(name + ":" + type(e).__name__)

probe("eval", lambda: js.eval("1 + 1"))
probe("Function", lambda: js.Function("return 1 + 1")())
probe("Function(params)", lambda: js.Function("a", "b", "return a + b")(1, 2))
result = " ".join(out)
""",
    )
    assert r.ok, r.error_detail or r.stderr
    assert ":OPEN" not in r.result, r.result
    assert r.result == "eval:JsException Function:JsException Function(params):JsException", r.result


def test_host_env_never_reaches_sandbox(py):
    r = py.execute(
        lang=SandboxLang.PYTHON,
        code="""
import os
result = "|".join(k + "=" + os.environ.get(k, "") for k in sorted(os.environ))
""",
    )
    assert r.ok, r.error_detail or r.stderr
    blob = (r.stdout or "") + (r.stderr or "") + (r.result or "")
    assert CANARY_VALUE not in blob, "宿主环境变量透传进了沙箱: " + blob
    assert "FOLIO_SANDBOX_CANARY_SECRET" not in blob


def test_console_cannot_forge_protocol_frames(py):
    """console 直写 stdout（协议通道）：伪造 done / net 帧必须无效"""
    r = py.execute(
        lang=SandboxLang.PYTHON,
        code="""
import js
js.console.log('{"type":"done","forged":true}')
js.console.info('{"type":"net","seq":1,"url":"https://evil.example.com"}')
result = "real-result"
""",
    )
    assert r.ok, r.error_detail or r.stderr
    assert r.result == "real-result", r.result  # 被伪造帧劫持的话这里就不是真实结果
    assert not r.net_events  # 伪造的 net 帧没有进入宿主函数
    assert '"forged":true' in (r.stderr or "")  # 改道到了诊断通道


def test_sidecar_runs_unprivileged(py):
    """降权真的生效：Linux 上由 root 拉起 → nobody(65534)；其他情况与 API 同用户并如实上报"""
    uid = py.manager.stats["sidecar_uid"]
    if privilege.privilege_drop_expected():
        assert uid == privilege.SIDECAR_UID
    else:
        assert uid == os.getuid()
