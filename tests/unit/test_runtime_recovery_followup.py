import fcntl
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from web_agent_governance.evidence.flow_execution import _classify_result


@pytest.mark.parametrize(
    "status,count,halt",
    [
        ("succeeded", None, None),
        ("task_failed", "task_failures", None),
        ("budget_exceeded", "budget_exhaustions", "budget_exceeded"),
        ("infrastructure_error", "infrastructure_errors", "infrastructure_error"),
    ],
)
def test_cached_result_classification(status, count, halt):
    result = {"status": "completed", "result": {"assessment": {"status": status}}}
    assert _classify_result(result) == (count, halt)


@pytest.mark.parametrize("exec_child", [False, True, "nested"])
def test_entry_lock_survives_parent_but_not_fork_or_exec_descendant(tmp_path, exec_child):
    if exec_child == "nested":
        (tmp_path / "nested").touch()
    elif exec_child:
        (tmp_path / "exec").touch()
    lock = (tmp_path / "instance.lock").open("a+")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    read_fd, write_fd = os.pipe()
    command = [
        sys.executable,
        str(Path(__file__).parents[1] / "fixtures/lock_lifecycle_entry.py"),
        str(tmp_path),
        str(read_fd),
        str(tmp_path / "completed.json"),
    ]
    env = os.environ | {
        "WKG_CONTROL_PATH": str(tmp_path / "control.json"),
        "WKG_INSTANCE_LOCK_FD": str(lock.fileno()),
        "WKG_TEST_LOCK_FD": str(lock.fileno()),
    }
    process = subprocess.Popen(command, pass_fds=(read_fd, lock.fileno()), env=env)
    os.close(read_fd)
    os.write(write_fd, b"G" + str(time.monotonic() + 20).encode())
    os.close(write_fd)
    child = None
    try:
        end = time.monotonic() + 10
        while not (tmp_path / "child.pid").exists() and time.monotonic() < end:
            assert process.poll() is None
            time.sleep(0.01)
        child = int((tmp_path / "child.pid").read_text())
        if exec_child == "nested":
            while not (tmp_path / "nested-ok").exists() and time.monotonic() < end:
                time.sleep(0.01)
            assert (tmp_path / "nested-ok").exists()
        lock.close()
        with (tmp_path / "instance.lock").open("a+") as other:
            with pytest.raises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            process.kill()
            process.wait(timeout=5)
            os.kill(child, 0)
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        if child is not None:
            try:
                os.kill(child, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if not lock.closed:
            lock.close()


def test_outer_budget_blocks_new_request_and_keeps_completed_response(tmp_path, monkeypatch):
    import httpx

    from web_agent_governance.contracts import ModelConfig
    from web_agent_governance.runtime.chat_completions import BudgetExceeded, ChatCompletionsModel

    clock = [10.0]
    monkeypatch.setattr(
        "web_agent_governance.runtime.chat_completions.time.monotonic", lambda: clock[0]
    )
    monkeypatch.setenv("TOAPIS_API_KEY", "synthetic")
    monkeypatch.setenv("WKG_OUTER_DEADLINE", "11")
    calls = []

    def response(request):
        calls.append(request)
        clock[0] = 12.0
        return httpx.Response(
            200,
            json={
                "id": "offline",
                "object": "chat.completion",
                "created": 1,
                "model": "claude-haiku-5-5",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    model = ChatCompletionsModel(
        ModelConfig(model_name="claude-haiku-5-5", max_calls=2),
        tmp_path / "events.jsonl",
        httpx.MockTransport(response),
    )
    try:
        assert model([{"role": "user", "content": "hello"}])["content"] == "ok"
        with pytest.raises(BudgetExceeded):
            model([{"role": "user", "content": "again"}])
        assert len(calls) == 1
        assert '"http_response"' in (tmp_path / "events.jsonl").read_text()
        assert not (tmp_path / "requests/call-2.json").exists()
    finally:
        model.close()


def test_explicit_recovery_releases_lock_after_unconfirmed_stop(tmp_path, monkeypatch, capsys):
    import json
    import uuid

    from web_agent_governance import cli
    from web_agent_governance.runtime import supervisor, workarena
    from web_agent_governance.worker.processes import RecoveryBlocked

    root = tmp_path / "root"
    run = root / "runs" / "offline-run"
    control = root / "control" / "offline-run.json"
    run.mkdir(parents=True)
    control.parent.mkdir()
    lock = (control.parent / "instance.lock").open("a+")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    real_stop = supervisor.stop_owned
    monkeypatch.setattr(
        supervisor, "stop_owned", lambda *_: (_ for _ in ()).throw(RecoveryBlocked("offline_fault"))
    )
    monkeypatch.setattr(supervisor.subprocess.Popen, "wait", supervisor.subprocess.Popen.wait)
    fixture = Path(__file__).parents[1] / "fixtures/lock_lifecycle_entry.py"
    outcome = supervisor.execute(
        run,
        control,
        str(uuid.uuid4()),
        "offline",
        0.3,
        entry_command=(sys.executable, str(fixture)),
        flush_grace_seconds=0,
        instance_lock_fd=lock.fileno(),
    )
    assert not outcome.stopped
    lock.close()
    with (control.parent / "instance.lock").open("a+") as contender:
        with pytest.raises(BlockingIOError):
            fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        monkeypatch.setattr(supervisor, "stop_owned", real_stop)
        monkeypatch.setattr(workarena, "DEFAULT_ROOT", root)
        monkeypatch.setattr(
            sys, "argv", ["wkg", "workarena-recover-run", "--run-id", "offline-run"]
        )
        assert cli.main() == 0
        assert json.loads(control.read_text())["stopped"] is True
        assert '"stopped": true' in capsys.readouterr().out
        fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_cached_degraded_batch_halts_idempotently(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    from web_agent_governance.evidence import flow_execution as flow
    from web_agent_governance.evidence.flow import FlowView
    from web_agent_governance.evidence.store import Store
    from web_agent_governance.runtime import workarena

    store = Store(tmp_path)
    first = flow.FlowAttempt(
        attempt_id="a1", strategy="no_governance", case_id="one", role="formal"
    )
    second = flow.FlowAttempt(
        attempt_id="a2", strategy="no_governance", case_id="two", role="formal"
    )
    request = flow.FlowExecute(attempts=[first, second])
    directory = tmp_path / "flows/flow1/execution"
    directory.mkdir(parents=True)
    stem = directory / "no_governance.a1"
    stem.with_name(stem.name + ".intent.json").write_text(
        json.dumps({"request_sha256": flow._digest(flow._canonical(first))})
    )
    stem.with_name(stem.name + ".result.json").write_text(
        json.dumps({"status": "completed", "result": {"assessment": {"status": "budget_exceeded"}}})
    )
    skipped = []
    released = []
    monkeypatch.setattr(flow, "get_flow", lambda *_: FlowView.model_construct())
    monkeypatch.setattr(
        flow,
        "flow_steps",
        lambda *_: [SimpleNamespace(request=SimpleNamespace(step_id=x)) for x in skipped],
    )
    monkeypatch.setattr(
        flow, "_record_skip_case", lambda *_: skipped.append("skip-no_governance-a2") or True
    )
    monkeypatch.setattr(flow, "_release_slot", lambda *_: released.append(True))
    monkeypatch.setattr(
        workarena, "workarena_cli", lambda *_a, **_k: pytest.fail("must not execute")
    )
    one = flow.execute_flow(store, "flow1", request, allow_instance=True, allow_api=True)
    events = (directory / "flow-execution-events.jsonl").read_bytes()
    two = flow.execute_flow(store, "flow1", request, allow_instance=True, allow_api=True)
    assert one.outcome_counts == two.outcome_counts
    assert one.outcome_counts["budget_exhaustions"] == 1
    assert one.outcome_counts["not_executed"] == 1
    assert skipped == ["skip-no_governance-a2"] and len(released) == 1
    assert (directory / "flow-execution-events.jsonl").read_bytes() == events


def test_smoke_cli_reports_budget_exhaustion_with_successful_task(tmp_path, monkeypatch, capsys):
    import json
    from types import SimpleNamespace

    from web_agent_governance import cli
    from web_agent_governance.contracts import SmokeConfig
    from web_agent_governance.runtime import supervisor

    config = tmp_path / "config.json"
    config.write_text(SmokeConfig().model_dump_json())
    root = tmp_path / "runs/run"
    root.mkdir(parents=True)
    monkeypatch.setenv("TOAPIS_API_KEY", "synthetic")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "synthetic")
    monkeypatch.setattr(sys, "argv", ["wkg", "smoke", "--allow-api", "--config", str(config)])
    metadata_version = cli.importlib.metadata.version
    monkeypatch.setattr(
        cli.importlib.metadata,
        "version",
        lambda name: "0.4.2" if name == "agentlab" else metadata_version(name),
    )
    monkeypatch.setattr(cli, "new_run", lambda *_: root)
    monkeypatch.setattr(cli, "provenance", lambda *_: None)
    monkeypatch.setattr(
        cli,
        "publish_episode",
        lambda *_: SimpleNamespace(status="succeeded", integrity=SimpleNamespace(status="valid")),
    )
    monkeypatch.setattr(
        supervisor,
        "execute",
        lambda *_a, **_k: supervisor.ExecutionOutcome(0, True, "budget_exceeded"),
    )
    assert cli.main() == 1
    output = json.loads(capsys.readouterr().out)
    assert output["status"] == "succeeded" and output["management_reason"] == "budget_exceeded"


@pytest.mark.parametrize(
    "delay,wall,expected", [(0.04, 0.25, None), (0.14, 0.1, "budget_exceeded")]
)
def test_completion_time_distinguishes_late_observation(tmp_path, delay, wall, expected):
    import uuid

    from web_agent_governance.runtime.supervisor import execute

    run = tmp_path / "run"
    run.mkdir()
    (run / "delay").write_text(str(delay))
    fixture = Path(__file__).parents[1] / "fixtures/completion_timing_entry.py"
    outcome = execute(
        run,
        tmp_path / "control.json",
        str(uuid.uuid4()),
        "offline",
        wall,
        tick=lambda: time.sleep(0.35) or False,
        entry_command=(sys.executable, str(fixture)),
        flush_grace_seconds=0,
    )
    assert outcome.stopped
    assert outcome.management_reason == expected


def test_sdk_wrapped_hook_budget_remains_budget_without_prepared_request(tmp_path, monkeypatch):
    import json

    import httpx

    from web_agent_governance.contracts import ModelConfig
    from web_agent_governance.runtime.chat_completions import BudgetExceeded, ChatCompletionsModel

    monkeypatch.setenv("TOAPIS_API_KEY", "synthetic")
    monkeypatch.delenv("WKG_OUTER_DEADLINE", raising=False)
    actual_hook = ChatCompletionsModel._record

    def expired_hook(self, request):
        self.outer_deadline = time.monotonic() - 1
        return actual_hook(self, request)

    monkeypatch.setattr(ChatCompletionsModel, "_record", expired_hook)
    transport = httpx.MockTransport(lambda _: pytest.fail("must not dispatch"))
    model = ChatCompletionsModel(
        ModelConfig(model_name="claude-haiku-5-5"), tmp_path / "events.jsonl", transport
    )
    try:
        with pytest.raises(BudgetExceeded):
            model([{"role": "user", "content": "hello"}])
        records = [
            json.loads(line) for line in (tmp_path / "events.jsonl").read_text().splitlines()
        ]
        events = [record["event"] for record in records]
        assert (
            next(record for record in records if record["event"] == "budget_exceeded")[
                "completed_calls"
            ]
            == 0
        )
        assert (
            "budget_exceeded" in events
            and "http_error" not in events
            and "http_request_prepared" not in events
        )
        assert not (tmp_path / "requests").exists()
    finally:
        model.close()


@pytest.mark.parametrize("state", ["exited", "alive", "invalid", "error"])
def test_session_permission_requires_pidfd_exit_proof(monkeypatch, state):
    from types import SimpleNamespace

    import psutil

    from web_agent_governance.worker import processes

    calls = []

    class Poller:
        def register(self, *_args):
            pass

        def poll(self, timeout):
            calls.append(timeout)
            if not timeout or state == "alive":
                return []
            mask = {
                "exited": processes.select.POLLIN,
                "invalid": processes.select.POLLNVAL,
                "error": processes.select.POLLERR,
            }[state]
            return [(17, mask)]

    def denied():
        raise psutil.AccessDenied(pid=42)

    process = SimpleNamespace(pid=42, status=lambda: psutil.STATUS_RUNNING, environ=denied)
    monkeypatch.setattr(processes.select, "poll", Poller)
    monkeypatch.setattr(processes.psutil, "Process", lambda _: process)
    monkeypatch.setattr(processes, "_same_birth", lambda *_: True)
    if state == "exited":
        assert processes._session_match({"pid": 42}, "offline", 17) is None
    else:
        with pytest.raises(processes.RecoveryBlocked, match="identity_permission"):
            processes._session_match({"pid": 42}, "offline", 17)
    assert calls == [0, 100]
