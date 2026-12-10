"""Linux进程归属使用内核启动tick，保留nonce和PID复用检查。"""

import os
import signal
import subprocess
import sys
import time

import psutil
import pytest

from web_agent_governance.worker.processes import NONCE_ENV, RecoveryBlocked, identity, matching

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux /proc identity")


def test_owned_process_survives_wall_clock_correction(monkeypatch):
    nonce = "offline-wsl-clock-test"
    child = subprocess.Popen(
        [sys.executable, "-c", "import time;time.sleep(30)"],
        env=os.environ | {NONCE_ENV: nonce},
        start_new_session=True,
    )
    try:
        saved = identity(psutil.Process(child.pid), nonce)
        original = psutil.Process.create_time
        monkeypatch.setattr(psutil.Process, "create_time", lambda p: original(p) - 4.0)
        assert matching(saved, nonce).pid == child.pid
        with pytest.raises(RecoveryBlocked, match="pid_reused"):
            matching(saved | {"linux_start_ticks": saved["linux_start_ticks"] + 1}, nonce)
        with pytest.raises(RecoveryBlocked, match="pid_reused"):
            matching(saved | {"create_time": saved["create_time"] - 1}, nonce)
        with pytest.raises(RecoveryBlocked, match="nonce_not_verified"):
            matching(saved, "foreign-nonce")
    finally:
        child.kill()
        child.wait()


def test_legacy_identity_keeps_strict_creation_time(monkeypatch):
    nonce = "offline-legacy-clock-test"
    child = subprocess.Popen(
        [sys.executable, "-c", "import time;time.sleep(30)"],
        env=os.environ | {NONCE_ENV: nonce},
        start_new_session=True,
    )
    try:
        saved = {
            k: v
            for k, v in identity(psutil.Process(child.pid), nonce).items()
            if not k.startswith("linux_")
        }
        original = psutil.Process.create_time
        monkeypatch.setattr(psutil.Process, "create_time", lambda p: original(p) - 4.0)
        with pytest.raises(RecoveryBlocked, match="pid_reused"):
            matching(saved, nonce)
    finally:
        child.kill()
        child.wait()


def test_owned_linux_process_can_exec_without_losing_identity(tmp_path):
    nonce = "offline-exec-test"
    gate = tmp_path / "exec-now"
    code = (
        "import os,sys,time; from pathlib import Path; "
        "gate=Path(sys.argv[1]); "
        "exec('while not gate.exists(): time.sleep(.01)'); "
        "os.execv(sys.executable,[sys.executable,'-c','import time;time.sleep(30)'])"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", code, str(gate)],
        env=os.environ | {NONCE_ENV: nonce},
        start_new_session=True,
    )
    try:
        saved = identity(psutil.Process(child.pid), nonce)
        gate.touch()
        deadline = time.monotonic() + 5
        while psutil.Process(child.pid).cmdline() == saved["cmdline"]:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert matching(saved, nonce).pid == child.pid
    finally:
        child.kill()
        child.wait()


def test_process_exit_during_identity_refresh_is_normal(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from web_agent_governance.worker import processes

    saved = dict(pid=999999, pgid=999999, create_time=1.0, cmdline=["offline-child"])
    record = dict(
        run_id="offline",
        run_dir=str(tmp_path),
        attempt_id="offline",
        owner="offline",
        nonce="offline",
        command=["offline"],
        created_at="2026-11-05T00:00:00+00:00",
        gate="grant_intent",
        members=[saved],
        stopped=False,
    )
    monkeypatch.setattr(processes, "matching", lambda *args: SimpleNamespace(pid=saved["pid"]))
    monkeypatch.setattr(
        processes,
        "identity",
        lambda *args: (_ for _ in ()).throw(psutil.NoSuchProcess(saved["pid"])),
    )
    monkeypatch.setattr(psutil, "process_iter", lambda *args: [])
    assert processes.track(record, tmp_path / "control.json") == []


def test_stop_session_reaps_nonce_free_child_after_ancestor_exits(tmp_path):
    from web_agent_governance.worker.processes import stop_owned, track

    assert hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")
    nonce = "offline-session-test"
    ready = tmp_path / "ready"
    child_code = (
        "import os,signal,sys,time; from pathlib import Path; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(30)"
    )
    parent_code = (
        "import os,subprocess,sys,time; "
        "env=os.environ.copy(); env.pop('WKG_RUN_ATTEMPT_ID'); "
        "subprocess.Popen([sys.executable,'-c',sys.argv[1],sys.argv[2]],env=env); "
        "time.sleep(30)"
    )
    parent = subprocess.Popen(
        [sys.executable, "-c", parent_code, child_code, str(ready)],
        env=os.environ | {NONCE_ENV: nonce},
        start_new_session=True,
    )
    child_pid = None
    child_fd = None
    try:
        end = time.monotonic() + 5
        while not ready.exists():
            assert time.monotonic() < end
            time.sleep(0.01)
        child_pid = int(ready.read_text())
        child_fd = os.pidfd_open(child_pid)
        record = dict(
            run_id="offline",
            run_dir=str(tmp_path),
            attempt_id="offline",
            owner="offline",
            nonce=nonce,
            command=["offline"],
            created_at="2026-11-05T00:00:00+00:00",
            gate="grant_intent",
            members=[identity(psutil.Process(parent.pid), nonce)],
            stopped=False,
        )
        track(record, tmp_path / "control.json")
        assert any(x["pid"] == child_pid and x.get("nonce_ancestor") for x in record["members"])
        stop_owned(record, tmp_path / "control.json")
        assert record["stopped"]
        assert (
            not psutil.pid_exists(child_pid)
            or psutil.Process(child_pid).status() == psutil.STATUS_ZOMBIE
        )
    finally:
        if parent.poll() is None:
            parent.kill()
        parent.wait()
        if child_fd is not None:
            try:
                signal.pidfd_send_signal(child_fd, signal.SIGKILL)
            except ProcessLookupError:
                pass
            finally:
                os.close(child_fd)


def test_inherited_identity_cannot_open_handle_without_pidfd(tmp_path, monkeypatch):
    from web_agent_governance.worker import processes

    monkeypatch.delattr(processes.os, "pidfd_open", raising=False)
    with pytest.raises(RecoveryBlocked, match="pidfd_unavailable"):
        processes._open_session_handle({"pid": 1}, "offline")


def test_open_handle_rechecks_identity_and_closes_on_failure(monkeypatch):
    from web_agent_governance.worker import processes

    assert hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")
    calls = []
    monkeypatch.setattr(processes.os, "pidfd_open", lambda pid: 42)
    monkeypatch.setattr(processes.os, "close", lambda fd: calls.append(fd))
    monkeypatch.setattr(
        processes, "matching", lambda saved, nonce: psutil.Process() if not calls else None
    )
    monkeypatch.setattr(
        processes, "_session_match", lambda *args: (_ for _ in ()).throw(RecoveryBlocked("foreign"))
    )
    with pytest.raises(RecoveryBlocked, match="foreign"):
        processes._open_session_handle({"pid": os.getpid()}, "offline")
    assert calls == [42]


def test_session_handle_rejects_foreign_nonce_and_changed_birth():
    from web_agent_governance.worker import processes

    assert hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")
    child = subprocess.Popen(
        [sys.executable, "-c", "import time;time.sleep(30)"],
        env=os.environ | {NONCE_ENV: "foreign"},
        start_new_session=True,
    )
    fd = os.pidfd_open(child.pid)
    try:
        saved = identity(psutil.Process(child.pid), "foreign")
        with pytest.raises(RecoveryBlocked, match="nonce_not_verified"):
            processes._session_match(saved, "offline", fd)
        with pytest.raises(RecoveryBlocked, match="pid_reused"):
            processes._session_match(
                saved | {"linux_start_ticks": saved["linux_start_ticks"] + 1}, "foreign", fd
            )
        child.kill()
        child.wait()
        assert processes._session_match(saved, "foreign", fd) is None
    finally:
        os.close(fd)
        if child.poll() is None:
            child.kill()
            child.wait()


def test_handle_open_rechecks_birth_and_closes_on_reuse(monkeypatch):
    from web_agent_governance.worker import processes

    assert hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")
    checks = []
    closed = []

    def matching(saved, nonce):
        del saved, nonce
        checks.append(1)
        if len(checks) == 2:
            raise RecoveryBlocked("pid_reused")
        return psutil.Process()

    monkeypatch.setattr(processes, "matching", matching)
    monkeypatch.setattr(os, "pidfd_open", lambda pid: 42)
    monkeypatch.setattr(os, "close", lambda fd: closed.append(fd))
    with pytest.raises(RecoveryBlocked, match="pid_reused"):
        processes._open_session_handle({"pid": os.getpid()}, "offline")
    assert len(checks) == 2 and closed == [42]


def test_stop_closes_acquired_handles_when_later_open_fails(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from web_agent_governance.worker import processes

    members = [SimpleNamespace(pid=1), SimpleNamespace(pid=2)]
    record = {
        "nonce": "offline",
        "members": [{"pid": 1, "nonce_ancestor": {}}, {"pid": 2, "nonce_ancestor": {}}],
    }
    closed = []
    monkeypatch.setattr(processes, "track", lambda *args: members)

    def open_handle(saved, nonce):
        del nonce
        if saved["pid"] == 2:
            raise RecoveryBlocked("pidfd_open_failed")
        return 42

    monkeypatch.setattr(processes, "_open_session_handle", open_handle)
    monkeypatch.setattr(os, "close", lambda fd: closed.append(fd))
    with pytest.raises(RecoveryBlocked, match="pidfd_open_failed"):
        processes.stop_owned(record, tmp_path / "control.json")
    assert closed == [42]


def test_saved_orphan_and_undiscovered_group_member_never_authorize_signal(tmp_path, monkeypatch):
    from web_agent_governance.worker import processes

    assert hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")
    nonce = "offline-orphan"
    ready = tmp_path / "ready-orphan"
    child_code = (
        "import os,sys,time; from pathlib import Path; "
        "Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(30)"
    )
    parent_code = (
        "import os,subprocess,sys,time; env=os.environ.copy(); "
        "env.pop('WKG_RUN_ATTEMPT_ID'); "
        "subprocess.Popen([sys.executable,'-c',sys.argv[1],sys.argv[2]],env=env); time.sleep(30)"
    )
    parent = subprocess.Popen(
        [sys.executable, "-c", parent_code, child_code, str(ready)],
        env=os.environ | {NONCE_ENV: nonce},
        start_new_session=True,
    )
    fd = None
    try:
        end = time.monotonic() + 5
        while not ready.exists():
            assert time.monotonic() < end
            time.sleep(0.01)
        child_pid = int(ready.read_text())
        parent_saved = identity(psutil.Process(parent.pid), nonce)
        child_saved = identity(psutil.Process(child_pid), nonce)
        fd = os.pidfd_open(child_pid)
        assert matching(child_saved, nonce) is not None
        parent.kill()
        parent.wait()
        # 历史祖先字段可伪造；孤儿不能凭它恢复授权。
        with pytest.raises(RecoveryBlocked, match="nonce_not_verified"):
            matching(child_saved, nonce)
        forged = child_saved | {"nonce_ancestor": child_saved["nonce_ancestor"] | {"pid": 1}}
        with pytest.raises(RecoveryBlocked, match="nonce_not_verified"):
            matching(forged, nonce)
        record = dict(
            run_id="offline",
            run_dir=str(tmp_path),
            attempt_id="offline",
            owner="offline",
            nonce=nonce,
            command=["offline"],
            created_at="2026-11-05T00:00:00+00:00",
            gate="grant_intent",
            members=[parent_saved],
            stopped=False,
        )
        sent = []
        monkeypatch.setattr(signal, "pidfd_send_signal", lambda *args: sent.append(args))
        # 候选身份无法验证时不再直接抛 nonce_not_verified：track 把该 pid 单列进
        # unknown 账本并由停止确认独立兜底保守判有残留，最终以
        # owned_members_survived_stop 收口。孤儿仍不得获得信号授权、不得写 stopped。
        with pytest.raises(RecoveryBlocked, match="owned_members_survived_stop"):
            processes.stop_owned(record, tmp_path / "control.json")
        assert not sent and not record["stopped"]
    finally:
        if parent.poll() is None:
            parent.kill()
        parent.wait()
        if fd is not None:
            # 使用保存的原始调用，避免测试 monkeypatch 干扰兜底。
            monkeypatch.undo()
            try:
                signal.pidfd_send_signal(fd, signal.SIGKILL)
            except ProcessLookupError:
                pass
            finally:
                os.close(fd)
