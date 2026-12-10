"""最小启动门：仅父进程的一个授权字节允许导入Agent运行入口。"""

import os
import select
import signal
import sys
import time
from pathlib import Path


def _enable_subreaper() -> None:
    """Linux 收养脱离父进程的后代；不可用时保留原停止路径。"""
    if not sys.platform.startswith("linux"):
        return
    import ctypes

    from web_agent_governance.evidence.export import write_json
    from web_agent_governance.worker.processes import NONCE_ENV, _linux_birth

    control = Path(os.environ["WKG_CONTROL_PATH"])
    try:
        enabled = False
        if hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"):
            try:
                fd = os.pidfd_open(os.getpid())
                os.close(fd)
                enabled = ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) == 0
            except OSError:
                pass
        birth = _linux_birth(os.getpid()) if enabled else None
        write_json(
            control.with_name(control.name + ".subreaper.json"),
            {
                "enabled": enabled,
                "pid": os.getpid(),
                "nonce": os.environ.get(NONCE_ENV),
                "birth": list(birth) if birth is not None else None,
            },
        )
    except (OSError, ValueError, AttributeError):
        # 标记不可写时不影响执行，停止仍使用原有路径。
        pass


def main() -> int:
    lock_fd = os.environ.pop("WKG_INSTANCE_LOCK_FD", None)
    if lock_fd is not None:
        descriptor = int(lock_fd)
        os.set_inheritable(descriptor, False)
        inherited = [descriptor]

        def close_in_child() -> None:
            if inherited:
                os.close(inherited.pop())

        os.register_at_fork(after_in_child=close_in_child)
    gate = int(sys.argv[2])
    try:
        readable, _, _ = select.select([gate], [], [], 30)
        granted = bool(readable) and os.read(gate, 1) == b"G"
        if granted:
            deadline = os.read(gate, 128).decode()
            if deadline:
                os.environ["WKG_OUTER_DEADLINE"] = deadline
    finally:
        os.close(gate)
    if not granted:
        return 75
    _enable_subreaper()
    from web_agent_governance.evidence.export import write_json
    from web_agent_governance.provenance import runner_provenance

    runner_provenance(Path(sys.argv[1]), Path(os.environ["WKG_CONTROL_PATH"]))

    code = 1
    try:
        import json

        run_dir = Path(sys.argv[1])
        config_path = run_dir / "resolved_config.json"
        purpose = (
            json.loads(config_path.read_bytes()).get("purpose") if config_path.exists() else None
        )
        if (run_dir / "operation.json").exists() and purpose != "miniwob_oku_replay":
            from web_agent_governance.runtime.workarena import run_operation

            code = run_operation(run_dir)
        else:
            from web_agent_governance.runtime.runner import run

            code = run(run_dir)
    except Exception as error:
        # 上游异常同时打印到 worker.log 供运维定位；证据仍以原始产物为准。
        import traceback

        traceback.print_exc()
        try:
            from web_agent_governance.evidence.export import write_json as _write

            _write(
                Path(sys.argv[1]) / "worker-error.json",
                {
                    "type": type(error).__name__,
                    "code": getattr(error, "code", None),
                    "message": str(error)[:2000],
                    "traceback": traceback.format_exc()[-4000:],
                },
            )
        except Exception:
            # 定位文件写失败不得改变上游失败语义。
            pass
        code = 1
    finally:
        # run已返回才表明上游finally及自有导出结束；祖先保持存活供父进程补树与停止。
        write_json(
            Path(sys.argv[3]),
            {
                "returncode": code,
                "nonce": os.environ.get("WKG_RUN_ATTEMPT_ID"),
                "completed_monotonic": time.monotonic(),
            },
        )
    while True:
        time.sleep(0.1)


if __name__ == "__main__":
    raise SystemExit(main())
