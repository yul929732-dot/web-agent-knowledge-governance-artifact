"""CLI和worker共用唯一执行监督；不在此函数发布Episode。"""

import fcntl
import json
import os
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psutil

from web_agent_governance.evidence.export import utc_now, write_json
from web_agent_governance.worker.processes import (
    NONCE_ENV,
    RecoveryBlocked,
    append_stop_confirmation_event,
    identity,
    sidecar_dir,
    stop_owned,
)

# 固定 flush 宽限：外层预算到点先等内层写完 completed.json 的 budget_exceeded
# 终结事件，超时才 break + 后续 SIGKILL。supervisor 侧取不到 request_timeout_seconds
# （execute 只接收 wall_seconds），默认用 DEFAULT_FLUSH_GRACE_SECONDS 常量；生产路径
# 由 service.py 显式传 min(FLUSH_GRACE_CAP_SECONDS, request_timeout_seconds)。
# 不改变 wall_seconds 配置或 budget_basis 冻结契约。entry.py 无信号处理器，因此「先 cancel」体现为
# 延迟硬杀、给内层 finally 一个落盘窗口，不额外发信号打断它。
DEFAULT_FLUSH_GRACE_SECONDS = 2.0
FLUSH_GRACE_CAP_SECONDS = 30.0


def _stop_event(sidecar: Path, record: dict[str, Any], stage: str, reason: str) -> None:
    """停止链路异常单列成结构化事件（阶段 + 原因类型，不含环境内容与凭据）。
    C-6：统一走 processes 的公共 schema 入口（去重 + 有界 + 写失败降级），
    绝不抛新异常打断收尾。"""
    append_stop_confirmation_event(
        sidecar,
        record,
        "stop_stage_failed",
        reason=reason,
        stage=stage,
    )


def _error_reason(error: BaseException) -> str:
    """：异常类型 + 原因码/消息分别记录（AGENTS.md 第 10 条），不再只留类型名。"""
    code = getattr(error, "code", None)
    name = type(error).__name__
    detail = str(code) if code else (str(error) or name)
    return f"{name}:{detail}"


@dataclass(frozen=True)
class ExecutionOutcome:
    returncode: int
    stopped: bool
    management_reason: str | None
    execution_seconds: float = 0
    stop_confirmation_seconds: float = 0


def execute(
    run_dir: Path,
    control: Path,
    attempt: str,
    owner: str,
    wall_seconds: float,
    tick: Callable[[], bool] = lambda: False,
    fault: Callable[[str], None] = lambda stage: None,
    entry_command: tuple[str, ...] | None = None,
    on_stopping: Callable[[str], None] = lambda reason: None,
    flush_grace_seconds: float | None = None,
    instance_lock_fd: int | None = None,
) -> ExecutionOutcome:
    control.parent.mkdir(parents=True, exist_ok=True)
    with control.with_suffix(control.suffix + ".stop.lock").open("a") as writer:
        fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _execute(
            run_dir,
            control,
            attempt,
            owner,
            wall_seconds,
            tick,
            fault,
            entry_command,
            on_stopping,
            flush_grace_seconds,
            instance_lock_fd,
        )


def _execute(
    run_dir: Path,
    control: Path,
    attempt: str,
    owner: str,
    wall_seconds: float,
    tick: Callable[[], bool] = lambda: False,
    fault: Callable[[str], None] = lambda stage: None,
    entry_command: tuple[str, ...] | None = None,
    on_stopping: Callable[[str], None] = lambda reason: None,
    flush_grace_seconds: float | None = None,
    instance_lock_fd: int | None = None,
) -> ExecutionOutcome:
    grace = (
        DEFAULT_FLUSH_GRACE_SECONDS
        if flush_grace_seconds is None
        else min(FLUSH_GRACE_CAP_SECONDS, max(0.0, flush_grace_seconds))
    )
    # 宽限不超过主预算：只读取 wall_seconds 作上界，不修改任何配置值/契约。
    grace = min(grace, max(0.0, wall_seconds))
    nonce = str(uuid.uuid4())
    read_fd, write_fd = os.pipe()
    completed = control.with_name(control.name + ".completed.json")
    command = [
        *(entry_command or (sys.executable, "-m", "web_agent_governance.runtime.entry")),
        str(run_dir),
        str(read_fd),
        str(completed),
    ]
    record = dict(
        run_id=run_dir.name,
        run_dir=str(run_dir.resolve()),
        attempt_id=attempt,
        owner=owner,
        nonce=nonce,
        command=command,
        created_at=utc_now(),
        gate="intent",
        members=[],
        stopped=False,
    )
    control.parent.mkdir(parents=True, exist_ok=True)
    write_json(control, record)
    env = os.environ.copy()
    env[NONCE_ENV] = nonce
    env["WKG_CONTROL_PATH"] = str(control.resolve())
    if instance_lock_fd is not None:
        env["WKG_INSTANCE_LOCK_FD"] = str(instance_lock_fd)
    process: subprocess.Popen[bytes] | None = None
    reason = None
    cancel_during_grace = False
    logical_returncode: int | None = None
    execution_started: float | None = None
    execution_seconds = 0.0
    stop_confirmation_seconds = 0.0
    with (run_dir / "worker.log").open("w") as log:
        try:
            process = subprocess.Popen(
                command,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                pass_fds=(read_fd,) + ((instance_lock_fd,) if instance_lock_fd is not None else ()),
                env=env,
            )
            os.close(read_fd)
            read_fd = -1
            fault("spawned")
            record["members"] = [identity(psutil.Process(process.pid), nonce)]
            record["gate"] = "registered"
            write_json(control, record)
            fault("registered")
            # grant意图在授权字节前持久化；恢复把这个窗口保守视作已获授权。
            record["gate"] = "grant_intent"
            write_json(control, record)
            fault("before_grant")
            start = time.monotonic()
            execution_started = start
            os.write(write_fd, b"G" + str(start + wall_seconds).encode())
            os.close(write_fd)
            write_fd = -1
            fault("granted")
            while process.poll() is None:
                # 主循环只留 poll() / completed.json / tick() / 预算判定；
                # 逐 tick 的 track() 已从 50ms 热路径摘除（启动登记与最终停止核验保留）。
                if completed.exists():
                    completion = json.loads(completed.read_bytes())
                    if completion.get("nonce") != nonce or not isinstance(
                        completion.get("returncode"), int
                    ):
                        raise RecoveryBlocked("runtime_completion_invalid")
                    logical_returncode = completion["returncode"]
                    completed_at = completion.get("completed_monotonic", time.monotonic())
                    if not isinstance(completed_at, (int, float)):
                        raise RecoveryBlocked("runtime_completion_invalid")
                    if completed_at >= start + wall_seconds:
                        reason = "budget_exceeded"
                    break
                if tick():
                    reason = "cancelled"
                    break
                if time.monotonic() - start >= wall_seconds:
                    # tick 可能跨越截止，先消费它运行期间已完成的任务。
                    if completed.exists():
                        continue
                    # B-1：预算到点即锁定 reason；宽限内 tick() 只做 heartbeat /
                    # 响应 cancel，绝不覆盖已确定的 budget_exceeded。cancel 事实
                    # 单列 cancel_during_grace，由 finally 写结构化事件另记。
                    reason = "budget_exceeded"
                    # 外层到点不立即 break + SIGKILL，先给固定 flush 宽限等
                    # completed.json（内层写完 budget_exceeded 终结事件）。宽限内出现
                    # 按正常完成收口；超时才 break，之后仍走既定停止/SIGKILL 收尾。
                    grace_deadline = time.monotonic() + grace
                    while time.monotonic() < grace_deadline:
                        if completed.exists():
                            completion = json.loads(completed.read_bytes())
                            if completion.get("nonce") != nonce or not isinstance(
                                completion.get("returncode"), int
                            ):
                                raise RecoveryBlocked("runtime_completion_invalid")
                            logical_returncode = completion["returncode"]
                            completed_at = completion.get("completed_monotonic", time.monotonic())
                            if not isinstance(completed_at, (int, float)):
                                raise RecoveryBlocked("runtime_completion_invalid")
                            if completed_at < start + wall_seconds:
                                reason = None
                            break
                        # C-2/：宽限内层周期调 tick() —— 既响应 cancel，又刷新
                        # heartbeat，避免最长 30s 宽限内 cancel 不响应、worker 被判
                        # stale。grace 上界（FLUSH_GRACE_CAP_SECONDS / wall_seconds）
                        # 与外层预算口径都不动。B-1：True 时只记 cancel 事实，
                        # 不改 reason。
                        if tick():
                            cancel_during_grace = True
                            break
                        time.sleep(0.05)
                    break
                time.sleep(0.05)
        except KeyboardInterrupt:
            reason = "cancelled"
        finally:
            if execution_started is not None:
                execution_seconds = time.monotonic() - execution_started
            stop_started = time.monotonic()
            if write_fd >= 0:
                os.close(write_fd)
            if read_fd >= 0:
                os.close(read_fd)
            sidecar = sidecar_dir(control, record)
            if cancel_during_grace:
                # B-1：宽限内真的收到 cancel 时另记事实，不覆盖 budget_exceeded。
                append_stop_confirmation_event(
                    sidecar,
                    record,
                    "cancel_during_flush_grace",
                    reason="cancel_requested",
                    stage="flush_grace",
                )
            if process is not None and record["members"]:
                if (
                    process.poll() is not None
                    and record["gate"] == "grant_intent"
                    and logical_returncode is None
                ):
                    raise RecoveryBlocked("runner_exited_before_stop_discovery")
                # on_stopping / stop_owned / process.wait 各自独立 try/except：
                # 任一失败只写事件、不抛新异常，也不掩盖原终止原因。
                try:
                    if reason:
                        on_stopping(reason)
                except Exception as error:
                    _stop_event(sidecar, record, "on_stopping", _error_reason(error))
                try:
                    stop_owned(record, control)
                except Exception as error:
                    _stop_event(sidecar, record, "stop_owned", _error_reason(error))
                try:
                    process.wait(timeout=5)
                except Exception as error:
                    _stop_event(sidecar, record, "process_wait", _error_reason(error))
            elif process is not None:
                # 尚未登记入口只会收到EOF；没有授权就不可能启动Agent。
                try:
                    process.wait(timeout=5)
                except Exception as error:
                    _stop_event(sidecar, record, "process_wait", _error_reason(error))
            stop_confirmation_seconds = time.monotonic() - stop_started
    assert process is not None
    from web_agent_governance.provenance import bind_stopped_runner

    # 停止是否确认如实取 control["stopped"]：确认全停才 True，未确认就不写、
    # 让清理保守 unknown，绝不把硬编码 True 塞进 ExecutionOutcome。
    stop_confirmed = record.get("stopped") is True
    bind_stopped_runner(run_dir, record, sidecar)
    return ExecutionOutcome(
        logical_returncode if logical_returncode is not None else (process.returncode or 0),
        stop_confirmed,
        reason,
        execution_seconds,
        stop_confirmation_seconds,
    )
