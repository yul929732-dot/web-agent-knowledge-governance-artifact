import json
import signal
from types import SimpleNamespace

import psutil
import pytest

from web_agent_governance.worker import processes


def test_unavailable_pidfd_uses_existing_stop_path(tmp_path, monkeypatch):
    from web_agent_governance.runtime import entry

    control = tmp_path / "control.json"
    monkeypatch.setenv("WKG_CONTROL_PATH", str(control))
    monkeypatch.setenv(processes.NONCE_ENV, "offline")
    monkeypatch.setattr(entry.sys, "platform", "linux")
    monkeypatch.setattr(
        entry.os,
        "pidfd_open",
        lambda *_: (_ for _ in ()).throw(OSError("pidfd unavailable")),
        raising=False,
    )
    monkeypatch.setattr(signal, "pidfd_send_signal", lambda *_: None, raising=False)
    entry._enable_subreaper()
    marker = json.loads(control.with_name(control.name + ".subreaper.json").read_text())
    assert marker["enabled"] is False


def test_failed_stop_resumes_entry_and_keeps_recovery_pending(tmp_path, monkeypatch):
    leader = {"pid": 42}
    record = {"members": [leader], "nonce": "offline", "stopped": False}
    signals = []
    closed = []
    monkeypatch.setattr(processes, "_open_session_handle", lambda *_: 17)
    monkeypatch.setattr(
        processes,
        "_session_match",
        lambda *_: SimpleNamespace(status=lambda: psutil.STATUS_STOPPED),
    )
    monkeypatch.setattr(
        processes,
        "track",
        lambda *_a, **_k: (_ for _ in ()).throw(processes.RecoveryBlocked("offline_failure")),
    )
    monkeypatch.setattr(
        signal, "pidfd_send_signal", lambda fd, sig: signals.append((fd, sig)), raising=False
    )
    monkeypatch.setattr(processes.os, "close", lambda fd: closed.append(fd))

    with pytest.raises(processes.RecoveryBlocked, match="offline_failure"):
        processes._stop_subreaper(record, tmp_path / "control.json")
    assert signals == [(17, signal.SIGSTOP), (17, signal.SIGCONT)]
    assert closed == [17]
    assert record["stopped"] is False


def test_reparented_zombie_is_not_an_executing_residual(monkeypatch):
    process = SimpleNamespace(status=lambda: psutil.STATUS_ZOMBIE)
    monkeypatch.setattr(processes.psutil, "Process", lambda _: process)
    monkeypatch.setattr(processes, "_same_birth", lambda *_: True)
    # zombie 在祖先链判定之前就短路返回 False，所以这里不需要（也不应该）patch
    # _ancestor_bound —— 它只决定要不要记 ancestor_unknown，不影响残留判定。
    assert not processes._probe_identity(42, {"create_time": 1.0}, "offline", [])
