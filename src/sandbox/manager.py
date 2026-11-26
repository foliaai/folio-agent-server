#!/usr/bin/env python
# -*- coding: UTF-8 -*-
"""=================================================
@PROJECT_NAME: agent_apps
@File    : manager.py
@Author  : caixiongjiang
@Date    : 2026/10/02
@Function:
    SidecarManager：sidecar 进程池（API 服务器侧）。
    - spawn python -m src.sandbox.sidecar（asyncio subprocess，行协议）
    - 每实例单飞（asyncio.Lock）：一个 sidecar 同时只处理一个请求
    - 崩溃检测（stdout EOF / 非零退出）：pending 请求收到 SidecarCrashedError，
      槽位自动重启（fuel 耗尽会触发 wasmtime C API panic 杀死 sidecar，
      这是上游已知行为，重启兜底）
    - 优雅关闭：drain 后 terminate
    - 子进程环境只透传白名单（privilege.build_sidecar_env）：API 进程的数据库密码、
      模型网关 key 不进 sidecar，也就到不了沙箱代码手上
    - 身份核验：ready 帧的 uid 应为低权限（Linux 上由 root 拉起时 sidecar 自己
      降到 nobody）；仍是 root 则按启动失败处理（fail-closed）
@Modify History:
    2026-11-26 子进程环境白名单 + ready 帧身份核验 + stats 透出 sidecar_uid；
               启动即死改为立刻报错（原先白等 30s）且启动期 stderr 提到 WARNING

@Copyright：Copyright(c) 2024-2026. All Rights Reserved
=================================================="""

import asyncio
import sys
from typing import Optional

from loguru import logger

from src.sandbox.contracts import (
    SandboxRequest,
    SandboxResponse,
    decode_line,
)
from src.sandbox.privilege import build_sidecar_env, privilege_drop_expected


class SidecarCrashedError(RuntimeError):
    """sidecar 进程在处理期间死亡（panic/被杀/OOM）"""


class SidecarProcess:
    """单个 sidecar 实例：spawn、读写循环、单飞锁"""

    _seq = 0

    def __init__(self, on_death):
        SidecarProcess._seq += 1
        self.name = f"sidecar-{SidecarProcess._seq}"
        self.on_death = on_death
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.lock = asyncio.Lock()  # 单飞：一次一个请求
        self._ready = asyncio.Event()
        self.engines: list[str] = []
        self._pending: dict[str, asyncio.Future] = {}
        self._reader_task: Optional[asyncio.Task] = None
        self._stderr_task: Optional[asyncio.Task] = None
        self.alive = False
        self._dead = asyncio.Event()
        self.uid: Optional[int] = None  # ready 帧上报的运行身份（降权后应为非 root）

    async def start(self) -> None:
        # limit：协议帧含 stdout/result，可达数 MB——asyncio StreamReader 默认 64KB
        # 行上限会在大帧上抛 LimitOverrunError，误判 sidecar 死亡
        # env 只透传白名单：不传 env 就是把 API 进程的整套环境变量（含密钥）交给
        # sidecar，再原样继承给跑不可信代码的 node 孙进程
        self.proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "src.sandbox.sidecar",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,  # sidecar 日志不混入协议通道
            env=build_sidecar_env(),
            limit=32 * 1024 * 1024,
        )
        self.alive = True
        # stderr 消费循环：防管道积压阻塞 sidecar，同时给崩溃诊断留痕（曾因 rc=1 无 stderr 排查困难）
        self._stderr_task = asyncio.create_task(self._drain_stderr())
        self._reader_task = asyncio.create_task(self._read_loop())
        # 等 ready 帧（引擎探测完成）；进程提前死亡（降权失败、依赖读不到）立刻报错，超时视为启动失败
        try:
            await asyncio.wait_for(self._await_ready_or_dead(), timeout=30.0)
        except asyncio.TimeoutError:
            await self._kill()
            raise RuntimeError(f"{self.name} failed to become ready in 30s")
        try:
            self._verify_identity()
        except Exception:
            await self._kill()
            raise
        logger.bind(name="sandbox").info(f"{self.name} ready, engines={self.engines}, uid={self.uid}")

    async def _await_ready_or_dead(self) -> None:
        """等 ready 帧或进程死亡（二者先到为准）"""
        ready_task = asyncio.ensure_future(self._ready.wait())
        dead_task = asyncio.ensure_future(self._dead.wait())
        try:
            await asyncio.wait({ready_task, dead_task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            ready_task.cancel()
            dead_task.cancel()
        if self._dead.is_set():
            rc = self.proc.returncode if self.proc else "?"
            raise RuntimeError(f"{self.name} exited before ready (rc={rc}), see its stderr above")

    def _verify_identity(self) -> None:
        """fail-closed：本应降权的 sidecar 若仍是 root，按启动失败处理——
        绝不带 root 跑不可信代码"""
        if self.uid is None:
            logger.bind(name="sandbox").warning(f"{self.name} did not report uid; privilege level unverified")
            return
        if self.uid == 0:
            if privilege_drop_expected():
                raise RuntimeError(
                    f"{self.name} came up as root although a privilege drop was expected; "
                    "refusing to run untrusted code as root"
                )
            logger.bind(name="sandbox").warning(f"{self.name} runs as root (no privilege drop on this platform)")

    async def _drain_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        try:
            while True:
                line = await self.proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    # ready 之前的 stderr 是启动失败的原因（降权失败、依赖读不到），必须在
                    # INFO 级别可见；ready 之后是逐请求的引擎诊断，留在 DEBUG
                    log = logger.bind(name="sandbox")
                    if self._ready.is_set():
                        log.debug(f"{self.name} stderr: {text}")
                    else:
                        log.warning(f"{self.name} stderr: {text}")
        except asyncio.CancelledError:
            pass

    async def _read_loop(self) -> None:
        assert self.proc and self.proc.stdout
        try:
            while True:
                line = await self.proc.stdout.readline()
                if not line:
                    break
                data = decode_line(line.decode("utf-8", errors="replace").strip())
                if data is None:
                    continue
                ftype = data.get("type")
                if ftype == "ready":
                    self.engines = data.get("engines", [])
                    uid = data.get("uid")
                    self.uid = uid if isinstance(uid, int) else None
                    self._ready.set()
                elif ftype == "result":
                    fut = self._pending.pop(data.get("id", ""), None)
                    if fut is not None and not fut.done():
                        fut.set_result(SandboxResponse.model_validate(data))
        except asyncio.CancelledError:
            pass
        finally:
            await self._handle_death()

    async def _handle_death(self) -> None:
        """stdout EOF 或读循环异常：sidecar 已死，failed 所有 pending"""
        self.alive = False
        self._dead.set()
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(SidecarCrashedError(f"{self.name} died during execution"))
        self._pending.clear()
        logger.bind(name="sandbox").warning(f"{self.name} exited (rc={self.proc.returncode if self.proc else '?'})")
        self.on_death(self)

    async def execute(self, request: SandboxRequest, timeout_s: float) -> SandboxResponse:
        """单飞执行一个请求（调用方应持有 self.lock）"""
        if not self.alive or self.proc is None or self.proc.stdin is None:
            raise SidecarCrashedError(f"{self.name} not alive")

        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[request.id] = fut
        try:
            frame = request.model_dump()
            frame["type"] = "exec"
            self.proc.stdin.write((__import__("json").dumps(frame, ensure_ascii=False) + "\n").encode("utf-8"))
            await self.proc.stdin.drain()
            return await asyncio.wait_for(fut, timeout=timeout_s)
        except asyncio.TimeoutError:
            # sidecar 串行执行模型下超时意味着引擎卡死（epoch/kill 机制失效）——重启该实例
            logger.bind(name="sandbox").error(f"{self.name} timed out, killing")
            await self._kill()
            raise
        finally:
            self._pending.pop(request.id, None)

    async def _kill(self) -> None:
        self.alive = False
        if self.proc and self.proc.returncode is None:
            try:
                self.proc.kill()
            except ProcessLookupError:
                pass
        for task in (self._reader_task, self._stderr_task):
            if task and not task.done():
                task.cancel()

    async def stop(self) -> None:
        """优雅关闭：关闭 stdin → 等待退出 → 强杀兜底"""
        if self.proc and self.proc.stdin and self.proc.returncode is None:
            try:
                self.proc.stdin.close()
                await asyncio.wait_for(self.proc.wait(), timeout=5.0)
            except (asyncio.TimeoutError, ProcessLookupError):
                await self._kill()
        self.alive = False


class SidecarManager:
    """sidecar 进程池：固定大小、轮询取空闲、死亡自动重启"""

    def __init__(self, pool_size: int = 2, audit_logger=None):
        self._pool_size = max(1, pool_size)
        self._audit = audit_logger
        self._slots: list[Optional[SidecarProcess]] = []
        self._rr = 0  # 轮询游标
        self._started = False
        self._respawn_failures = 0  # 连续 respawn 失败计数（crash-loop 熔断）

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        for i in range(self._pool_size):
            try:
                sp = await self._spawn()
                self._slots.append(sp)
            except Exception as e:  # noqa: BLE001 —— 单槽启动失败不阻断整体
                logger.bind(name="sandbox").error(f"sidecar slot {i} failed to start: {e}")
                self._slots.append(None)

    async def _spawn(self) -> SidecarProcess:
        sp = SidecarProcess(on_death=self._on_death)
        await sp.start()
        return sp

    def _on_death(self, dead: SidecarProcess) -> None:
        """槽位重填（延迟 spawn，避免 crash-loop 打满 CPU；连续失败达到阈值后熔断冷却）"""
        if not self._started:
            return

        async def _respawn() -> None:
            await asyncio.sleep(0.5)
            # crash-loop 熔断：连续 5 次 respawn 失败 → 冷却 60s（依赖缺失等环境问题不该刷日志刷 CPU）
            if self._respawn_failures >= 5:
                logger.bind(name="sandbox").error(
                    f"respawn circuit broken ({self._respawn_failures} consecutive failures), cooling down 60s"
                )
                await asyncio.sleep(60)
                self._respawn_failures = 0
            try:
                fresh = await self._spawn()
                self._respawn_failures = 0
                for i, cur in enumerate(self._slots):
                    if cur is dead:
                        self._slots[i] = fresh
                        break
                else:
                    self._slots.append(fresh)
                if self._audit:
                    self._audit.log_sidecar_event("respawned", {"name": dead.name})
            except Exception as e:  # noqa: BLE001
                self._respawn_failures += 1
                logger.bind(name="sandbox").error(f"respawn failed ({self._respawn_failures}): {e}")

        asyncio.create_task(_respawn())

    async def acquire(self, timeout_s: float = 30.0) -> SidecarProcess:
        """轮询获取一个存活且空闲的 sidecar（全部忙时等待）"""
        deadline = asyncio.get_event_loop().time() + timeout_s
        while True:
            live = [s for s in self._slots if s is not None and s.alive]
            if not live:
                if asyncio.get_event_loop().time() > deadline:
                    raise RuntimeError("no live sidecar available")
                await asyncio.sleep(0.2)
                continue
            # 轮询找锁未占用的实例（返回后调用方再加锁；竞态下最多重复排队，单飞语义不受影响）
            for _ in range(len(live)):
                idx = self._rr % len(live)
                self._rr += 1
                candidate = live[idx]
                if not candidate.lock.locked():
                    return candidate
            if asyncio.get_event_loop().time() > deadline:
                raise TimeoutError("all sidecars busy")
            await asyncio.sleep(0.1)

    async def stop(self) -> None:
        self._started = False
        for s in self._slots:
            if s is not None:
                await s.stop()
        self._slots.clear()

    @property
    def stats(self) -> dict:
        live = [s for s in self._slots if s is not None and s.alive]
        uids = sorted({s.uid for s in live if s.uid is not None})
        return {
            "pool_size": self._pool_size,
            "alive": len(live),
            "busy": sum(1 for s in live if s.lock.locked()),
            # 运行身份（/health 透出）：Linux 上由 root 拉起时正常是 65534（nobody）
            "sidecar_uid": uids[0] if len(uids) == 1 else uids,
        }
