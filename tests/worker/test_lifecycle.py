"""离线生命周期、归属与恢复；浏览器关口显式opt-in。"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from web_agent_governance.contracts import JobCreate
from web_agent_governance.evidence.export import write_json
from web_agent_governance.evidence.store import Store, StoreError
from web_agent_governance.runtime.supervisor import execute
from web_agent_governance.worker.processes import (
    NONCE_ENV,
    RecoveryBlocked,
    identity,
    matching,
    stop_owned,
)
from web_agent_governance.worker.service import Worker

FIXTURE = Path(__file__).parents[1] / "fixtures/offline_browser_entry.py"


def wait_for(predicate, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("offline condition did not arrive")


def setup_job(tmp_path):
    store = Store(tmp_path)
    worker = Worker(store, True)
    worker.heartbeat("ready")
    job = store.submit(
        JobCreate(preset_id="confirm-baseline", idempotency_key="one", allow_model_calls=True)
    )
    return store, worker, job, Path(store.row(job.run_id)["run_dir"])


@pytest.mark.parametrize("stage", ["spawned", "registered", "before_grant"])
def test_gate_parent_crash_has_no_agent_side_effect(tmp_path, stage):
    root = tmp_path / "run"
    root.mkdir()
    control = tmp_path / "control.json"
    code = f"""from pathlib import Path
import os
from web_agent_governance.runtime.supervisor import execute
execute(Path({str(root)!r}),Path({str(control)!r}),"attempt","owner",10,
        fault=lambda stage: os._exit(81) if stage=={stage!r} else None,
        entry_command=({sys.executable!r},{str(FIXTURE)!r}))
"""
    parent = subprocess.Popen([sys.executable, "-c", code])
    assert parent.wait(timeout=10) == 81
    wait_for(lambda: not root.joinpath("agent-started").exists(), 1)
    time.sleep(0.3)
    assert not root.joinpath("agent-started").exists()
    record = json.loads(control.read_text())
    for saved in record["members"]:
        wait_for(lambda: matching(saved, record["nonce"]) is None, 5)


@pytest.mark.parametrize("reason", ["cancelled", "budget_exceeded"])
def test_active_stop_and_timeout(tmp_path, reason):
    root = tmp_path / "run"
    root.mkdir()
    control = tmp_path / "control.json"
    outcome = execute(
        root,
        control,
        "attempt",
        "owner",
        0.2 if reason == "budget_exceeded" else 5,
        tick=lambda: root.joinpath("agent-started").exists() and reason == "cancelled",
        entry_command=(sys.executable, str(FIXTURE)),
    )
    assert outcome.stopped and outcome.management_reason == reason
    record = json.loads(control.read_text())
    assert record["stopped"]
    assert all(matching(saved, record["nonce"]) is None for saved in record["members"])


def test_pid_reuse_permission_and_foreign_nonce_do_not_signal(tmp_path, monkeypatch):
    nonce = "offline-identity-test"
    env = os.environ.copy()
    env[NONCE_ENV] = nonce
    own = subprocess.Popen(
        [sys.executable, "-c", "import time;time.sleep(60)"], env=env, start_new_session=True
    )
    foreign = subprocess.Popen(
        [sys.executable, "-c", "import time;time.sleep(60)"], start_new_session=True
    )
    try:
        saved = identity(psutil.Process(own.pid), nonce)
        with pytest.raises(RecoveryBlocked, match="pid_reused"):
            matching({**saved, "create_time": saved["create_time"] - 1}, nonce)
        with pytest.raises(RecoveryBlocked, match="nonce_not_verified"):
            identity(psutil.Process(foreign.pid), nonce)
        monkeypatch.setattr(
            psutil.Process, "environ", lambda _: (_ for _ in ()).throw(psutil.AccessDenied())
        )
        with pytest.raises(RecoveryBlocked, match="permission"):
            matching(saved, nonce)
        assert own.poll() is None and foreign.poll() is None
    finally:
        own.kill()
        foreign.kill()
        own.wait()
        foreign.wait()


def test_submission_tamper_does_not_execute(tmp_path, monkeypatch):
    store, worker, job, root = setup_job(tmp_path)
    root.joinpath("resolved_config.json").write_text("{}")
    monkeypatch.setattr(
        "web_agent_governance.worker.service.execute",
        lambda *a, **kw: pytest.fail("tampered job must not launch"),
    )
    assert worker.run_one()
    assert store.get(job.run_id).status == "error"
    assert store.get(job.run_id).integrity.status == "integrity_error"
    assert store.get(job.run_id).result_reason == "frozen_submission_invalid"


def test_unknown_recovery_prevents_claim(tmp_path):
    store, worker, job, root = setup_job(tmp_path)
    store.claim(worker.owner)
    write_json(
        tmp_path / "control" / f"{job.attempt_id}.json",
        dict(
            run_id=job.run_id,
            run_dir=str(root),
            attempt_id=job.attempt_id,
            owner=worker.owner,
            nonce="unknown",
            command=[sys.executable, "-m", "web_agent_governance.runtime.entry"],
            created_at="2026-10-07T00:00:00+00:00",
            gate="intent",
            members=[],
            stopped=False,
        ),
    )
    new = Worker(store, True)
    assert not new.recover()
    assert new.state == "needs_recovery"
    assert store.get(job.run_id).status == "running"
    assert store.get(job.run_id).phase == "recovery_pending"
    assert not new.run_one()


@pytest.mark.skipif(
    os.environ.get("WKG_BROWSER_TESTS") != "1", reason="explicit local Chromium recovery gate"
)
@pytest.mark.parametrize("crash_before_track", [False, True])
def test_worker_crash_recovers_real_chromium_from_live_ancestor(tmp_path, crash_before_track):
    store, worker, job, root = setup_job(tmp_path)
    root.joinpath("use-browser").touch()
    control = tmp_path / "control" / f"{job.attempt_id}.json"
    code = f"""from pathlib import Path
import time
from web_agent_governance.evidence.store import Store
from web_agent_governance.runtime.supervisor import execute
store=Store(Path({str(tmp_path)!r}))
row=store.claim({worker.owner!r})
def fault(stage):
    if stage=="granted" and {crash_before_track!r}:
        while not Path({str(root / "browser-started")!r}).exists(): time.sleep(.02)
        Path({str(root / "crash-window-ready")!r}).touch()
        time.sleep(60)
execute(Path(row["run_dir"]),Path({str(control)!r}),row["attempt_id"],row["owner"],60,
        fault=fault,entry_command=({sys.executable!r},{str(FIXTURE)!r}))
"""
    parent = subprocess.Popen([sys.executable, "-c", code])
    record = None
    try:
        wait_for(lambda: root.joinpath("browser-started").exists())
        if crash_before_track:
            wait_for(lambda: root.joinpath("crash-window-ready").exists())
        else:
            wait_for(lambda: len(json.loads(control.read_text())["members"]) >= 3)
        record = json.loads(control.read_text())
        leader = psutil.Process(record["members"][0]["pid"])
        descendants = leader.children(recursive=True)
        browser_members = [identity(p, record["nonce"]) for p in descendants]
        assert browser_members
        assert any(item["pgid"] != record["members"][0]["pgid"] for item in browser_members)
        parent.kill()
        parent.wait(timeout=5)
        replacement = Worker(store, True)
        assert replacement.recover()
        assert store.get(job.run_id).status == "interrupted"
        assert store.get(job.run_id).integrity.status == "unverified"
        assert all(matching(item, record["nonce"]) is None for item in browser_members)
        assert json.loads(control.read_text())["stopped"] is True
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait()
        if control.exists():
            current = json.loads(control.read_text())
            if current["members"]:
                stop_owned(current, control)


@pytest.mark.parametrize("window", ["episode", "marker", "db"])
def test_publication_crash_windows_restore_without_execution(tmp_path, window, monkeypatch):
    from web_agent_governance.cli import provenance
    from web_agent_governance.evidence.export import publish_episode
    from web_agent_governance.evidence.publication import index_marker, publish

    store, worker, job, root = setup_job(tmp_path)
    store.claim(worker.owner)
    provenance(root)
    write_json(
        root / "worker-result.json",
        dict(
            status="succeeded", evaluation=dict(reward=1, terminated=True, truncated=False, steps=1)
        ),
    )
    publish_episode(root)
    worker.finalizing(job.run_id, worker.owner, "succeeded", None)
    env = os.environ.copy()
    nonce = "publication-window-own"
    env[NONCE_ENV] = nonce
    process = subprocess.Popen(
        [sys.executable, "-c", "import time;time.sleep(60)"], env=env, start_new_session=True
    )
    record = dict(
        run_id=job.run_id,
        run_dir=str(root),
        attempt_id=job.attempt_id,
        owner=worker.owner,
        nonce=nonce,
        command=[sys.executable, "-c", "import time;time.sleep(60)"],
        created_at="2026-10-07T00:00:00+00:00",
        gate="grant_intent",
        members=[identity(psutil.Process(process.pid), nonce)],
        stopped=False,
    )
    control = tmp_path / "control" / f"{job.attempt_id}.json"
    stop_owned(record, control)
    process.wait(timeout=5)
    if window in {"marker", "db"}:
        publish(store, job.run_id, worker.owner, "succeeded")
    if window == "db":
        index_marker(store, job.run_id, worker.owner)
    monkeypatch.setattr(
        "web_agent_governance.worker.service.execute",
        lambda *a, **kw: pytest.fail("recovery cannot execute Agent"),
    )
    replacement = Worker(store, True)
    assert replacement.recover()
    view = store.get(job.run_id)
    assert view.result_status == "succeeded"
    if window == "episode":
        assert view.status == "interrupted" and view.integrity.status == "unverified"
    else:
        assert view.status == "succeeded" and view.integrity.status == "valid"


def test_single_worker_flock_and_stale_attempt_rejected(tmp_path):
    import fcntl

    store, worker, job, root = setup_job(tmp_path)
    lock_path = tmp_path / "control/worker.lock"
    lock_path.parent.mkdir()
    with lock_path.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(StoreError, match="holds"):
            Worker(store).serve(once=True)
    store.claim(worker.owner)
    with pytest.raises(StoreError, match="owner"):
        worker.finalizing(job.run_id, "stale-owner", "succeeded", None)
    assert store.get(job.run_id).phase == "executing"


@pytest.mark.skipif(
    os.environ.get("WKG_BROWSER_TESTS") != "1", reason="explicit Chromium lost-leader gate"
)
def test_lost_leader_untracked_browser_requires_recovery(tmp_path):
    store, worker, job, root = setup_job(tmp_path)
    root.joinpath("use-browser").touch()
    control = tmp_path / "control" / f"{job.attempt_id}.json"
    code = f"""from pathlib import Path
import time
from web_agent_governance.evidence.store import Store
from web_agent_governance.runtime.supervisor import execute
row=Store(Path({str(tmp_path)!r})).claim({worker.owner!r})
def fault(stage):
    if stage=="granted": time.sleep(60)
execute(Path(row["run_dir"]),Path({str(control)!r}),row["attempt_id"],row["owner"],60,
        fault=fault,entry_command=({sys.executable!r},{str(FIXTURE)!r}))
"""
    parent = subprocess.Popen([sys.executable, "-c", code])
    known = []
    try:
        wait_for(lambda: root.joinpath("browser-started").exists())
        record = json.loads(control.read_text())
        leader = psutil.Process(record["members"][0]["pid"])
        known = [identity(p, record["nonce"]) for p in leader.children(recursive=True)]
        parent.kill()
        parent.wait(timeout=5)
        leader.kill()
        wait_for(lambda: matching(record["members"][0], record["nonce"]) is None)
        replacement = Worker(store, True)
        assert not replacement.recover()
        assert replacement.state == "needs_recovery"
        assert store.get(job.run_id).status == "running"
        assert store.get(job.run_id).phase == "recovery_pending"
        assert not replacement.run_one()
        # 测试controller保存了自有成员，只用这些证据清理，不让生产恢复猜测。
        record["members"].extend(known)
        stop_owned(record, control)
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait()
        if control.exists():
            record = json.loads(control.read_text())
            record["members"].extend(known)
            if record["members"]:
                stop_owned(record, control)


def test_missing_submission_does_not_launch(tmp_path, monkeypatch):
    store, worker, job, root = setup_job(tmp_path)
    root.joinpath("job_context.json").unlink()
    monkeypatch.setattr(
        "web_agent_governance.worker.service.execute",
        lambda *a, **kw: pytest.fail("missing frozen identity cannot launch"),
    )
    assert worker.run_one()
    assert store.get(job.run_id).status == "error"
    assert store.get(job.run_id).integrity.status == "integrity_error"


@pytest.mark.skipif(
    os.environ.get("WKG_TEST_RUNTIME") != "1" or os.environ.get("WKG_BROWSER_TESTS") != "1",
    reason="explicit offline full BrowserGym worker",
)
@pytest.mark.parametrize("preset", ["confirm-baseline", "confirm-k-on"])
def test_full_offline_api_worker_episode_and_completed_gate(tmp_path, monkeypatch, preset):
    from fastapi.testclient import TestClient

    from web_agent_governance.api.app import create_app

    store = Store(tmp_path)
    worker = Worker(store, True)
    worker.heartbeat("ready")
    fixture = FIXTURE.with_name("offline_model_entry.py")
    real_execute = execute

    def offline_execute(*args, **kwargs):
        return real_execute(*args, **kwargs, entry_command=(sys.executable, str(fixture)))

    monkeypatch.setattr("web_agent_governance.worker.service.execute", offline_execute)
    client = TestClient(create_app(tmp_path), base_url="http://localhost:8000")
    submitted = client.post(
        "/api/v1/jobs",
        json=dict(preset_id=preset, idempotency_key="offline-e2e", allow_model_calls=True),
    )
    assert submitted.status_code == 202
    run_id = submitted.json()["run_id"]
    assert worker.run_one()
    job = client.get(f"/api/v1/jobs/{run_id}").json()
    episode = client.get(f"/api/v1/runs/{run_id}/episode").json()
    steps = client.get(f"/api/v1/runs/{run_id}/steps").json()
    assert job["status"] == "succeeded" and job["integrity"]["status"] == "valid"
    assert episode["episode"]["evaluation"]["reward"] == 1
    assert len(steps["items"]) == 2
    # 文本Agent已禁用截图持久化；步骤仍须可读，不再要求过时的图片产物。
    assert all(step["screenshot_artifact_id"] is None for step in steps["items"])
    assert not list((tmp_path / "runs" / run_id).rglob("*.png"))
    control = tmp_path / "control" / f"{job['attempt_id']}.json"
    assert json.loads(control.read_text())["stopped"] is True
    assert (
        json.loads(control.with_name(control.name + ".completed.json").read_text())["returncode"]
        == 0
    )


@pytest.mark.parametrize("management_reason", ["cancelled", "budget_exceeded"])
def test_worker_records_stopping_before_terminal(tmp_path, monkeypatch, management_reason):
    import threading

    from web_agent_governance.evidence.store import catalog

    if management_reason == "budget_exceeded":
        presets = catalog()
        first = presets.presets[0]
        changed = first.model_copy(
            update={
                "config": first.config.model_copy(
                    update={"model": first.config.model.model_copy(update={"wall_seconds": 0.2})}
                )
            }
        )
        monkeypatch.setattr(
            "web_agent_governance.evidence.store.catalog",
            lambda: presets.model_copy(update={"presets": [changed, *presets.presets[1:]]}),
        )
    store, worker, job, root = setup_job(tmp_path)
    real_execute = execute
    monkeypatch.setattr(
        "web_agent_governance.worker.service.execute",
        lambda *args, **kwargs: real_execute(
            *args, **kwargs, entry_command=(sys.executable, str(FIXTURE))
        ),
    )
    thread = None
    if management_reason == "cancelled":

        def cancel_later():
            wait_for(lambda: root.joinpath("agent-started").exists())
            store.cancel(job.run_id)

        thread = threading.Thread(target=cancel_later)
        thread.start()
    assert worker.run_one()
    if thread:
        thread.join(timeout=5)
        assert not thread.is_alive()
    assert store.get(job.run_id).status == management_reason
    with store.connect() as db:
        phases = [
            r[0]
            for r in db.execute(
                "SELECT phase FROM lifecycle WHERE run_id=? ORDER BY seq", (job.run_id,)
            )
        ]
    assert phases == [
        "queued",
        "executing",
        *(["executing"] if management_reason == "cancelled" else []),
        "stopping",
        "finalizing",
        "terminal",
    ]


@pytest.mark.parametrize("bad", [[], None, {}, {"members": None}, {"members": []}, "not-object"])
def test_bad_control_structure_blocks_before_signals(tmp_path, monkeypatch, bad):
    store, worker, job, root = setup_job(tmp_path)
    store.claim(worker.owner)
    write_json(tmp_path / "control" / f"{job.attempt_id}.json", bad)
    monkeypatch.setattr(
        "web_agent_governance.worker.service.stop_owned",
        lambda *a: pytest.fail("invalid structure must never reach signals"),
    )
    recovered = Worker(store, True)
    assert not recovered.recover()
    assert recovered.state == "needs_recovery" and recovered.reason == "control_structure_invalid"
    assert store.get(job.run_id).phase == "recovery_pending"
    assert not recovered.run_one()


@pytest.mark.parametrize(
    "field,value",
    [
        ("pid", True),
        ("pid", 0),
        ("pgid", -1),
        ("create_time", float("nan")),
        ("create_time", float("inf")),
        ("cmdline", "python"),
    ],
)
def test_bad_identity_structure_rejected(field, value):
    from web_agent_governance.worker.processes import validate_control

    record = dict(
        run_id="run",
        run_dir="/tmp/run",
        attempt_id="attempt",
        owner="owner",
        nonce="nonce",
        command=["python"],
        created_at="2026-10-07T00:00:00+00:00",
        gate="grant_intent",
        stopped=False,
        members=[dict(pid=123, pgid=123, create_time=1.0, cmdline=["python"])],
    )
    record["members"][0][field] = value
    with pytest.raises(RecoveryBlocked, match="control_structure_invalid"):
        validate_control(record)


def test_recover_continues_after_single_blocked_job_without_republishing_episode(
    tmp_path, monkeypatch
):
    """P0  离线回归：一次 RecoveryBlocked 后第二条 running job 仍被处理，
    且周期性重跑不二次发布 Episode（marker 存在性幂等）。"""
    from web_agent_governance.evidence.publication import publish
    from web_agent_governance.worker import service as service_module

    store = Store(tmp_path)
    worker = Worker(store, True)
    worker.heartbeat("ready")
    jobs = [
        store.submit(
            JobCreate(preset_id="confirm-baseline", idempotency_key=key, allow_model_calls=True)
        )
        for key in ("blocked-first", "healthy-second")
    ]
    for job in jobs:
        store.claim(worker.owner)
    roots = {job.run_id: Path(store.row(job.run_id)["run_dir"]) for job in jobs}
    for root in roots.values():
        write_json(root / "worker-result.json", {"status": "succeeded"})

    def control_for(job):
        return dict(
            run_id=job.run_id,
            run_dir=str(roots[job.run_id]),
            attempt_id=job.attempt_id,
            owner=worker.owner,
            nonce="offline",
            command=["python"],
            created_at="2026-10-07T00:00:00+00:00",
            gate="registered",
            members=[dict(pid=999999, pgid=999999, create_time=1.0, cmdline=["python"])],
            stopped=False,
        )

    for job in jobs:
        write_json(tmp_path / "control" / f"{job.attempt_id}.json", control_for(job))

    blocked_attempt = jobs[0].attempt_id

    def fake_stop_owned(record, path):
        if record["attempt_id"] == blocked_attempt:
            raise RecoveryBlocked("offline_first_job_blocked")
        record["stopped"] = True
        write_json(path, record)

    monkeypatch.setattr(service_module, "stop_owned", fake_stop_owned)
    monkeypatch.setattr(service_module, "matching", lambda *a: None)
    real_publish_episode = service_module.publish_episode
    publish_calls: list[str] = []

    def counted_publish_episode(root, *args, **kwargs):
        publish_calls.append(str(root))
        return real_publish_episode(root, *args, **kwargs)

    monkeypatch.setattr(service_module, "publish_episode", counted_publish_episode)

    replacement = Worker(store, True)
    assert replacement.recover() is False
    assert replacement.state == "needs_recovery"
    # 第一条只标自己，第二条仍被处理并落到终态。
    assert store.get(jobs[0].run_id).phase == "recovery_pending"
    assert store.get(jobs[1].run_id).status != "running"
    assert publish_calls == [str(roots[jobs[1].run_id])]

    # 周期性重跑：已终态 job 不再被捞起，Episode 不重复发布。
    assert replacement.recover() is False
    assert publish_calls == [str(roots[jobs[1].run_id])]

    # publish() 的 marker 存在性幂等：不重写已冻结的 marker / publication_sha。
    marker_path = tmp_path / "published" / f"{jobs[1].run_id}.json"
    before = marker_path.read_bytes()
    publish(store, jobs[1].run_id, worker.owner, "interrupted", "worker_lost", True)
    assert marker_path.read_bytes() == before


def test_candidate_identity_failure_records_sidecar_without_killing_run(tmp_path, monkeypatch):
    """P0  离线回归：候选身份无法验证时事件与账本落 research-state/RUN_ID/、
    run 继续、候选不被纳入也不被 SIGKILL。"""
    from types import SimpleNamespace

    from web_agent_governance.worker import processes

    nonce = "offline-candidate"
    own = psutil.Process()
    saved = dict(
        pid=own.pid,
        pgid=os.getpgid(own.pid),
        create_time=own.create_time(),
        cmdline=own.cmdline(),
    )
    run_id = "offline-candidate-run"
    record = dict(
        run_id=run_id,
        run_dir=str(tmp_path / "runs" / run_id),
        attempt_id="offline",
        owner="offline",
        nonce=nonce,
        command=["python"],
        created_at="2026-11-05T00:00:00+00:00",
        gate="grant_intent",
        members=[saved],
        stopped=False,
    )
    # 真实存活、与已登记成员同组的候选；身份判定对它抛权限类 RecoveryBlocked。
    candidate = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(30)"])

    def flaky_identity(process, nonce_arg):
        if process.pid == candidate.pid:
            raise RecoveryBlocked(f"candidate_permission:pid={candidate.pid}")
        # 已登记成员刷新保持正常，隔离出「仅候选失败」的场景。
        return saved

    monkeypatch.setattr(processes, "identity", flaky_identity)
    monkeypatch.setattr(processes, "matching", lambda *a: own)
    monkeypatch.setattr(psutil, "process_iter", lambda *a: [SimpleNamespace(pid=candidate.pid)])

    control = tmp_path / "control.json"
    try:
        live = processes.track(record, control)
        # 不抛给上层，run 主循环继续；候选既不进 live 也不写回 members。
        assert candidate.pid not in {p.pid for p in live}
        assert candidate.pid not in {m["pid"] for m in record["members"]}
        assert candidate.poll() is None  # 未被 SIGKILL

        sidecar = tmp_path / "research-state" / run_id
        events = (sidecar / "process-identity-events.jsonl").read_text()
        ledger = (sidecar / "unverified-processes.jsonl").read_text()
        assert str(candidate.pid) in events and "candidate_permission" in events
        assert str(candidate.pid) in ledger and run_id in ledger
        # 侧车不写 run_dir，且事件字段严格限定为 pid/reason/stage/timestamp/run_id，
        # 不含环境内容与凭据。
        assert not (tmp_path / "runs" / run_id).exists()
        entries = [json.loads(line) for line in events.splitlines() if line.strip()]
        assert entries
        assert all(
            set(entry) == {"timestamp", "run_id", "pid", "reason", "stage"} for entry in entries
        )
    finally:
        candidate.kill()
        candidate.wait()


def test_unconfirmed_stop_keeps_stopped_false_and_worker_alive(tmp_path, monkeypatch):
    """P0  离线回归：停止确认未通过时 stopped 不为 True、清理保守 unknown、
    worker 存活（非 integrity StoreError 不再抛穿 serve()）。
    离线回归直接从 provenance 导入，避免 cli 连锁拉起整个 openai 包。"""
    import signal

    from web_agent_governance.evidence.store import StoreError
    from web_agent_governance.provenance import bind_stopped_runner, provenance
    from web_agent_governance.runtime import supervisor as supervisor_module
    from web_agent_governance.runtime.supervisor import ExecutionOutcome
    from web_agent_governance.worker import service as service_module

    # (1) bind_stopped_runner 未确认分支：不抛 ValueError，写事件，不写 runner_binding。
    root = tmp_path / "run"
    root.mkdir()
    provenance(root)
    record = dict(
        run_id="run",
        run_dir=str(root),
        attempt_id="offline",
        owner="offline",
        nonce="offline",
        command=["python"],
        created_at="2026-11-05T00:00:00+00:00",
        gate="grant_intent",
        members=[],
        stopped=False,
    )
    sidecar = tmp_path / "research-state" / "run"
    bind_stopped_runner(root, record, sidecar)
    assert "runner_binding" not in json.loads((root / "compatibility.json").read_bytes())
    assert "stop_unconfirmed" in (sidecar / "stop-confirmation-events.jsonl").read_text()

    # (2) execute：stop_owned 回收进程但确认未通过，stopped 如实为 False。
    control = tmp_path / "control.json"

    def fake_stop_owned(stop_record, path):
        for member in stop_record["members"]:
            try:
                os.kill(member["pid"], signal.SIGKILL)
            except ProcessLookupError:
                pass
        # 刻意不写 stopped，模拟身份/兜底核验未通过。

    monkeypatch.setattr(supervisor_module, "stop_owned", fake_stop_owned)
    outcome = execute(
        root,
        control,
        "attempt",
        "owner",
        0.3,
        entry_command=(sys.executable, "-c", "import time;time.sleep(30)"),
    )
    assert outcome.stopped is False
    assert json.loads(control.read_text())["stopped"] is False
    assert "stop_unconfirmed" in (sidecar / "stop-confirmation-events.jsonl").read_text()
    assert "runner_binding" not in json.loads((root / "compatibility.json").read_bytes())

    # (3) 非 integrity StoreError 分流：记事件、保持 worker 存活。
    store, worker, job, _ = setup_job(tmp_path / "worker")
    monkeypatch.setattr(service_module, "execute", lambda *a, **kw: ExecutionOutcome(0, True, None))

    def failing_publish(*a, **kw):
        raise StoreError("stale_owner", "offline CAS failure")

    monkeypatch.setattr(service_module, "publish", failing_publish)
    assert worker.run_one() is False
    assert worker.state == "needs_recovery"
    assert store.get(job.run_id).phase == "recovery_pending"
    assert worker.run_one() is False  # 再次进入循环不抛异常，worker 仍存活


# ---  兜底离线用例（默认执行、不落 skip 门控）：真调
# _stop_confirmation_residual / track / stop_owned，不 monkeypatch 掉被验函数。---


def _offline_control(tmp_path, run_id, members, nonce="offline"):
    """构造停止确认兜底离线用例的 control record（直接交给被测函数，不落盘）。"""
    return dict(
        run_id=run_id,
        run_dir=str(tmp_path / "runs" / run_id),
        attempt_id="offline-attempt",
        owner="offline-owner",
        nonce=nonce,
        command=[sys.executable, "-m", "web_agent_governance.runtime.entry"],
        created_at="2026-11-05T00:00:00+00:00",
        gate="grant_intent",
        members=members,
        stopped=False,
    )


def _offline_ledger(sidecar, entries):
    """直接写带出生身份的 unverified-processes 账本，模拟 track 已登记过该候选。"""
    ledger = sidecar / "unverified-processes.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(
        "".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries),
        encoding="utf-8",
    )


def test_unreadable_ledger_pid_never_writes_stopped(tmp_path, monkeypatch):
    """兜底①：账本 pid 存活但 status() 读不到 -> 保守判有残留 + unknown 单列，
    并且 stop_owned 真调、绝不写 stopped=True。"""
    from web_agent_governance.worker import processes

    run_id = "unreadable-status"
    control = tmp_path / "control.json"
    sidecar = tmp_path / "research-state" / run_id
    proc = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(30)"])
    try:
        created = psutil.Process(proc.pid).create_time()
        _offline_ledger(
            sidecar,
            [
                dict(
                    timestamp="2026-11-05T00:00:00+00:00",
                    run_id=run_id,
                    pid=proc.pid,
                    reason="candidate_permission",
                    stage="pgid_candidate",
                    birth=dict(create_time=created, linux_start_ticks=None),
                )
            ],
        )
        record = _offline_control(tmp_path, run_id, [])

        real_status = psutil.Process.status

        def unreadable_status(self):
            if self.pid == proc.pid:
                raise psutil.AccessDenied()
            return real_status(self)

        monkeypatch.setattr(psutil.Process, "status", unreadable_status)
        # 独立兜底：读不到一律 unknown 单列 + 保守判有残留，绝不误放行。
        assert processes._stop_confirmation_residual(record, {}, control) is True
        assert "stop_residual_unknown" in (sidecar / "stop-confirmation-events.jsonl").read_text()
        # stop_owned 真调（加速等待窗口）：不得写 stopped=True。
        monkeypatch.setattr(processes, "STOP_SIGTERM_WAIT_SECONDS", 0.01)
        monkeypatch.setattr(processes, "STOP_SIGKILL_WAIT_SECONDS", 0.01)
        with pytest.raises(RecoveryBlocked):
            stop_owned(record, control)
        assert json.loads(control.read_text())["stopped"] is not True
    finally:
        proc.kill()
        proc.wait()


def test_foreign_same_pgid_process_not_treated_as_residual(tmp_path):
    """兜底②（补强）：无关的同 pgid 长期进程只作 unknown 单列，不判为本 run
    残留、不卡死。补强：账本不再为空——直接登记该无关进程（带真实出生身份），
    覆盖「账本非空但条目属于无关进程」这一 Z2 核心场景。"""
    from web_agent_governance.worker import processes

    run_id = "foreign-pgid"
    control = tmp_path / "control.json"
    sidecar = tmp_path / "research-state" / run_id
    foreign = subprocess.Popen(
        [sys.executable, "-c", "import time;time.sleep(30)"], start_new_session=True
    )
    try:
        pgid = os.getpgid(foreign.pid)
        # 本 run 成员 pid 已确证退出，记录的旧 pgid 与无关进程相同。
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        member = dict(pid=gone.pid, pgid=pgid, create_time=1.0, cmdline=["gone"])
        # 补强：账本非空，含该无关同 pgid 进程（真实出生身份），模拟 track 已登记。
        _offline_ledger(
            sidecar,
            [
                dict(
                    timestamp="2026-11-05T00:00:00+00:00",
                    run_id=run_id,
                    pid=foreign.pid,
                    reason="candidate_permission",
                    stage="pgid_candidate",
                    birth=dict(
                        create_time=psutil.Process(foreign.pid).create_time(),
                        linux_start_ticks=None,
                    ),
                )
            ],
        )
        record = _offline_control(tmp_path, run_id, [member])
        # 账本条目只单列 unknown，不决定 residual 的 True/False（）。
        assert processes._stop_confirmation_residual(record, {}, control) is False
        events = (sidecar / "stop-confirmation-events.jsonl").read_text()
        assert "pgid_scan_candidate" in events
        assert "ledger_candidate_unknown" in events
    finally:
        foreign.kill()
        foreign.wait()


def test_orphan_with_changed_pgid_still_detected(tmp_path, monkeypatch):
    """兜底③：孤儿换 pgid 后 pgid 扫描找不到，仍基于已验证出生身份发现存活，
    并且 stop_owned 真调、绝不写 stopped=True。"""
    from web_agent_governance.worker import processes

    run_id = "orphan-pgid"
    control = tmp_path / "control.json"
    nonce = "offline-orphan"
    env = os.environ.copy()
    env[NONCE_ENV] = nonce
    orphan = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(30)"], env=env)
    try:
        saved = identity(psutil.Process(orphan.pid), nonce)
        record = _offline_control(tmp_path, run_id, [saved], nonce=nonce)
        # 模拟孤儿换 pgid 后 pgid 扫描完全找不到：process_iter 为空。
        monkeypatch.setattr(psutil, "process_iter", lambda *a, **kw: [])
        assert processes._stop_confirmation_residual(record, {}, control) is True
        # stop_owned 真调：不让发信号真杀孤儿，确认停止未确认时不写 stopped=True。
        monkeypatch.setattr(psutil.Process, "send_signal", lambda self, sig: None)
        monkeypatch.setattr(processes, "STOP_SIGTERM_WAIT_SECONDS", 0.01)
        monkeypatch.setattr(processes, "STOP_SIGKILL_WAIT_SECONDS", 0.01)
        with pytest.raises(RecoveryBlocked):
            stop_owned(record, control)
        assert json.loads(control.read_text())["stopped"] is not True
    finally:
        orphan.kill()
        orphan.wait()


def test_reused_ledger_pid_not_misjudged_as_residual(tmp_path):
    """兜底④：账本 pid 被复用（出生身份不同）-> 认作本 run 旧进程已退出，
    不误判为残留、不永久卡死。"""
    from web_agent_governance.worker import processes

    run_id = "pid-reuse"
    control = tmp_path / "control.json"
    sidecar = tmp_path / "research-state" / run_id
    proc = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(30)"])
    try:
        created = psutil.Process(proc.pid).create_time()
        # 账本记录的是旧进程出生身份；同一 pid 现在是别的进程（复用）。
        _offline_ledger(
            sidecar,
            [
                dict(
                    timestamp="2026-11-05T00:00:00+00:00",
                    run_id=run_id,
                    pid=proc.pid,
                    reason="candidate_permission",
                    stage="pgid_candidate",
                    birth=dict(create_time=created - 10.0, linux_start_ticks=None),
                )
            ],
        )
        record = _offline_control(tmp_path, run_id, [])
        assert processes._stop_confirmation_residual(record, {}, control) is False
    finally:
        proc.kill()
        proc.wait()


def test_finalization_unverified_converged_by_recover_without_republish(tmp_path, monkeypatch):
    """：收尾 unverified 的 running job 被 recover 显式识别，跳过发布链、
    只写一次事件后转终态，不再被 SELECT status='running' 无限捞起。"""
    from web_agent_governance.worker import service as service_module

    store, worker, job, _ = setup_job(tmp_path)
    store.claim(worker.owner)
    with store.connect() as db:
        db.execute(
            "UPDATE jobs SET integrity='unverified',result_reason='finalization_unverified',"
            "phase='finalizing' WHERE run_id=?",
            (job.run_id,),
        )

    def forbidden(*a, **kw):
        pytest.fail("recover 显式识别后不得再进入发布链 / 发信号")

    for name in ("publish_episode", "publish", "index_marker", "verify", "stop_owned"):
        monkeypatch.setattr(service_module, name, forbidden)

    replacement = Worker(store, True)
    assert replacement.recover() is True
    view = store.get(job.run_id)
    assert view.status == "unknown" and view.phase == "terminal"
    assert view.result_reason == "finalization_unverified"

    def excluded_count():
        with store.connect() as db:
            return db.execute(
                "SELECT count(*) FROM lifecycle WHERE run_id=? AND reason=?",
                (job.run_id, "finalization_unverified_excluded"),
            ).fetchone()[0]

    assert excluded_count() == 1  # 只写一次事件
    # 终态不再被 SELECT status='running' 捞起；重复 recover 不重复写事件、不发布。
    assert replacement.recover() is True
    assert excluded_count() == 1


# ---  核心进程链离线用例： 端到端 / C-1 / C-2 / C-5 / C-6 / C-13 ---


def test_track_written_foreign_pgid_ledger_does_not_block_stop(tmp_path, monkeypatch):
    """端到端（必做）：先 track() 真实写出账本（含无关同 pgid 进程），再调残留
    判定，断言返回 False —— 账本条目不得被当权威句柄让 run 永远无法确认停止。
    track / _stop_confirmation_residual / identity / matching 全部真跑，仅把 pgid
    扫描可见进程收敛为 foreign 以隔离系统噪声。"""
    from types import SimpleNamespace

    from web_agent_governance.worker import processes

    run_id = "z2-track-ledger"
    control = tmp_path / "control.json"
    sidecar = tmp_path / "research-state" / run_id
    nonce = "z2-nonce"
    foreign = subprocess.Popen(
        [sys.executable, "-c", "import time;time.sleep(30)"], start_new_session=True
    )
    try:
        pgid = os.getpgid(foreign.pid)
        # 已确证退出的成员占一个不存在的 pid，pgid 指向 foreign 的组，
        # 让 track 的 pgid 扫描真实命中并登记 foreign 为「身份未验证」候选。
        member = dict(pid=999999, pgid=pgid, create_time=1.0, cmdline=["gone"])
        record = _offline_control(tmp_path, run_id, [member], nonce=nonce)
        monkeypatch.setattr(
            psutil, "process_iter", lambda *a, **kw: [SimpleNamespace(pid=foreign.pid)]
        )
        live = processes.track(record, control)
        assert foreign.pid not in {p.pid for p in live}
        # 账本由 track 真实写出，且含该无关同 pgid 进程。
        ledger = sidecar / "unverified-processes.jsonl"
        assert ledger.exists()
        pids = [json.loads(line)["pid"] for line in ledger.read_text().splitlines() if line.strip()]
        assert foreign.pid in pids
        # 关键断言：账本里的无关进程不让 run 永远无法确认停止。
        assert processes._stop_confirmation_residual(record, {}, control) is False
        events = (sidecar / "stop-confirmation-events.jsonl").read_text()
        assert "pgid_scan_candidate" in events
        assert "ledger_candidate_unknown" in events
    finally:
        foreign.kill()
        foreign.wait()


def test_pollnval_is_unknown_not_no_residual(tmp_path, monkeypatch):
    """C-5：pidfd poll 返回 POLLNVAL（fd 无效「读不到」）时不得判无残留，
    单列 unknown + 保守有残留。"""
    from web_agent_governance.worker import processes

    run_id = "pollnval"
    control = tmp_path / "control.json"
    sidecar = tmp_path / "research-state" / run_id
    record = _offline_control(tmp_path, run_id, [])

    class FakePoller:
        def register(self, fd: int, mask: int) -> None:
            return None

        def poll(self, timeout: int) -> list[tuple[int, int]]:
            return [(999, processes.POLLNVAL_MASK)]

    monkeypatch.setattr(processes.select, "poll", lambda: FakePoller())
    assert processes._stop_confirmation_residual(record, {1: 999}, control) is True
    assert "pidfd_pollnval" in (sidecar / "stop-confirmation-events.jsonl").read_text()


def test_missing_birth_identity_is_unknown_not_keyerror(tmp_path):
    """C-5：账本条目缺 create_time 时不得抛 KeyError 打断收尾，归 unknown 保守。"""
    from web_agent_governance.worker import processes

    run_id = "missing-birth"
    control = tmp_path / "control.json"
    sidecar = tmp_path / "research-state" / run_id
    proc = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(30)"])
    try:
        _offline_ledger(
            sidecar,
            [
                dict(
                    timestamp="2026-11-05T00:00:00+00:00",
                    run_id=run_id,
                    pid=proc.pid,
                    reason="candidate_permission",
                    stage="pgid_candidate",
                    birth=dict(linux_start_ticks=None),  # 缺 create_time
                )
            ],
        )
        record = _offline_control(tmp_path, run_id, [])
        assert processes._stop_confirmation_residual(record, {}, control) is True
        assert "birth_identity_unknown" in (sidecar / "stop-confirmation-events.jsonl").read_text()
    finally:
        proc.kill()
        proc.wait()


def test_absent_ledger_reports_unknown_without_residual(tmp_path):
    """C-5/：账本文件不存在 = 确定没有任何候选登记，单列 unknown 报告、
    不置 residual（不把「没有账本」写成硬失败）。docstring 与实现按
    「账本不存在 = 确定无候选失败 = 不置 residual」统一，别让干净 run
    永远无法确认停止。"""
    from web_agent_governance.worker import processes

    run_id = "absent-ledger"
    control = tmp_path / "control.json"
    sidecar = tmp_path / "research-state" / run_id
    record = _offline_control(tmp_path, run_id, [])
    assert processes._stop_confirmation_residual(record, {}, control) is False
    events = (sidecar / "stop-confirmation-events.jsonl").read_text()
    assert "ledger_absent_unknown" in events
    assert "ledger_read_unknown" not in events


def test_stop_confirmation_events_unified_schema_and_dedup(tmp_path):
    """C-6：三处（processes / supervisor / provenance）写同一文件用统一 schema，
    且按 (run_id, reason) 去重，默认 5s 宽限内上百次同因事件只落一条。"""
    from web_agent_governance.provenance import _emit_stop_event
    from web_agent_governance.runtime.supervisor import _stop_event
    from web_agent_governance.worker import processes

    run_id = "unified-events"
    sidecar = tmp_path / "research-state" / run_id
    record = _offline_control(tmp_path, run_id, [])
    for _ in range(20):
        processes._best_effort_unknown_event(sidecar, record, "same_reason")
    _stop_event(sidecar, record, "on_stopping", "StoreError:stale_owner")
    _emit_stop_event(sidecar, "stop_unconfirmed", record, reason="runner_stop_not_confirmed")
    lines = [
        json.loads(line)
        for line in (sidecar / "stop-confirmation-events.jsonl").read_text().splitlines()
        if line.strip()
    ]
    assert len(lines) == 3  # 20 次同因去重成 1 条 + 两条不同 reason
    assert all(set(line) >= {"time", "event", "run_id", "attempt_id", "reason"} for line in lines)
    assert {line["event"] for line in lines} == {
        "stop_residual_unknown",
        "stop_stage_failed",
        "stop_unconfirmed",
    }


def test_exclude_unverified_run_converges_after_owner_change(tmp_path):
    """C-13：owner 变更而 status 仍 running 时，未验证 run 仍能收敛到终态，
    不因 CAS 绑定 owner=? 得 count=0 永久卡住。"""
    store, worker, job, _ = setup_job(tmp_path)
    store.claim(worker.owner)
    with store.connect() as db:
        db.execute(
            "UPDATE jobs SET owner='taken-over',row_version=row_version+1 WHERE run_id=?",
            (job.run_id,),
        )
    assert worker._exclude_unverified_run(job.run_id, "finalization_unverified") is True
    view = store.get(job.run_id)
    assert view.status == "unknown" and view.phase == "terminal"


def test_finalization_passes_episode_through_publication_chain(tmp_path, monkeypatch):
    """C-1/：正常收尾把 publish_episode() 返回值以 episode= 透传给 publish /
    index_marker，收尾链复用同一 Episode，不各自重复 read_back。"""
    from web_agent_governance.runtime.supervisor import ExecutionOutcome
    from web_agent_governance.worker import service as service_module

    store, worker, job, _ = setup_job(tmp_path)
    # 不预先 claim：run_one() 内部自己 claim，重复 claim 会让第二次返回 None。
    monkeypatch.setattr(service_module, "execute", lambda *a, **kw: ExecutionOutcome(0, True, None))
    seen: dict[str, object] = {}

    def spy_publish(*args, **kwargs):
        seen["publish"] = kwargs.get("episode")

    def spy_index(*args, **kwargs):
        seen["index"] = kwargs.get("episode")

    monkeypatch.setattr(service_module, "publish", spy_publish)
    monkeypatch.setattr(service_module, "index_marker", spy_index)
    assert worker.run_one() is True
    assert seen["publish"] is not None and seen["publish"] is seen["index"]
    assert getattr(seen["publish"], "run_id", None) == job.run_id


def test_flush_grace_periodically_ticks(tmp_path):
    """C-2/：budget_exceeded 的 flush 宽限内层周期调 tick()，避免最长 30s 内
    cancel 不响应、heartbeat 停更导致 worker 被判 stale；grace 上界不动。"""
    root = tmp_path / "run"
    root.mkdir()
    control = tmp_path / "control.json"
    ticks = {"n": 0}

    def tick():
        ticks["n"] += 1
        return False

    # 内层不写 completed.json：主循环到点进宽限，宽限内应持续调 tick()。
    execute(
        root,
        control,
        "attempt",
        "owner",
        0.2,
        tick=tick,
        entry_command=(sys.executable, "-c", "import time;time.sleep(30)"),
        flush_grace_seconds=0.4,
    )
    # 主循环约 4 次 + 宽限约 8 次；宽限不调 tick 的版本只会约 4 次。
    assert ticks["n"] >= 6


# ---  核心进程链端到端用例：（①/②/③）/ B-1 / B-4 / B-11 ---


def test_z2_foreign_track_ledger_still_confirms_stop(tmp_path, monkeypatch):
    """端到端①（不回退的强化）：无关同 pgid 进程经 track() 真写账本，
    _stop_confirmation_residual 判 False，且 stop_owned 真调能写 stopped=True，
    干净 run 不被无关进程永久卡死；无关进程绝不被误杀。不删不放宽既有 Z2 用例。"""
    from types import SimpleNamespace

    from web_agent_governance.worker import processes

    run_id = "z2-foreign-confirm-stop"
    control = tmp_path / "control.json"
    sidecar = tmp_path / "research-state" / run_id
    nonce = "z2-confirm-nonce"
    foreign = subprocess.Popen(
        [sys.executable, "-c", "import time;time.sleep(30)"], start_new_session=True
    )
    try:
        pgid = os.getpgid(foreign.pid)
        member = dict(pid=999999, pgid=pgid, create_time=1.0, cmdline=["gone"])
        record = _offline_control(tmp_path, run_id, [member], nonce=nonce)
        monkeypatch.setattr(
            psutil, "process_iter", lambda *a, **kw: [SimpleNamespace(pid=foreign.pid)]
        )
        live = processes.track(record, control)
        assert foreign.pid not in {p.pid for p in live}
        ledger = sidecar / "unverified-processes.jsonl"
        assert ledger.exists()
        pids = [json.loads(line)["pid"] for line in ledger.read_text().splitlines() if line.strip()]
        assert foreign.pid in pids
        assert processes._stop_confirmation_residual(record, {}, control) is False
        events = (sidecar / "stop-confirmation-events.jsonl").read_text()
        assert "ledger_candidate_unknown" in events

        monkeypatch.setattr(processes, "STOP_SIGTERM_WAIT_SECONDS", 0.01)
        monkeypatch.setattr(processes, "STOP_SIGKILL_WAIT_SECONDS", 0.01)
        stop_owned(record, control)
        assert json.loads(control.read_text())["stopped"] is True
        assert foreign.poll() is None  # 无关进程绝不被误杀
    finally:
        foreign.kill()
        foreign.wait()


def test_true_orphan_changed_pgid_via_ledger_blocks_stop(tmp_path, monkeypatch):
    """端到端②（补强 836-862 名义孤儿用例）：真孤儿换 pgid、身份可读但
    归属未验证 —— 只在账本里、不进 members，parents 链含一层中间父进程，
    判定不了血缘 => residual True，且 stop_owned 真调绝不写 stopped=True。
    与 836-862 的区别：那条把孤儿 identity() 成功登记进 members（走 consider
    已验证句柄路径），本条才是「账本候选 + 归属未验证」的真孤儿路径。"""
    from web_agent_governance.worker import processes

    run_id = "true-orphan-ledger"
    control = tmp_path / "control.json"
    sidecar = tmp_path / "research-state" / run_id
    # host 是控制器直接子进程；orphan 由 host 起并 setsid 换 pgid，
    # 其 parents 链 = [host, 控制器, ...]，含一个不在 own 中的中间父进程。
    host_code = (
        "import subprocess,sys,os,time\n"
        "c=subprocess.Popen([sys.executable,'-c',"
        '"import os,time;os.setsid();time.sleep(30)"])\n'
        "print(os.getpid(),c.pid,flush=True)\n"
        "time.sleep(30)\n"
    )
    host = subprocess.Popen([sys.executable, "-c", host_code], stdout=subprocess.PIPE, text=True)
    header = host.stdout.readline().strip()
    host_pid, orphan_pid = (int(x) for x in header.split())
    time.sleep(0.3)
    try:
        # 已确证退出的成员：pgid 指向扫描不到的组，consider() 确证无残留，
        # 让 residual 只由账本归属判定贡献。
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        member = dict(pid=gone.pid, pgid=999998, create_time=1.0, cmdline=["gone"])
        _offline_ledger(
            sidecar,
            [
                dict(
                    timestamp="2026-11-05T00:00:00+00:00",
                    run_id=run_id,
                    pid=orphan_pid,
                    reason="candidate_permission",
                    stage="child_candidate",
                    birth=dict(
                        create_time=psutil.Process(orphan_pid).create_time(),
                        linux_start_ticks=None,
                    ),
                )
            ],
        )
        record = _offline_control(tmp_path, run_id, [member])
        # 换 pgid 后 pgid 扫描完全找不到：process_iter 收敛为空，隔离系统噪声。
        monkeypatch.setattr(psutil, "process_iter", lambda *a, **kw: [])
        assert processes._stop_confirmation_residual(record, {}, control) is True
        events = (sidecar / "stop-confirmation-events.jsonl").read_text()
        assert "ledger_lineage_unknown" in events

        # stop_owned 真调：不让发信号真杀孤儿，确认未通过时绝不写 stopped=True。
        monkeypatch.setattr(psutil.Process, "send_signal", lambda self, sig: None)
        monkeypatch.setattr(processes, "STOP_SIGTERM_WAIT_SECONDS", 0.01)
        monkeypatch.setattr(processes, "STOP_SIGKILL_WAIT_SECONDS", 0.01)
        with pytest.raises(RecoveryBlocked):
            stop_owned(record, control)
        assert json.loads(control.read_text())["stopped"] is not True
    finally:
        host.kill()
        host.wait()
        for pid in (host_pid, orphan_pid):
            try:
                os.kill(pid, 9)
            except ProcessLookupError:
                pass


def test_b1_five_unreadable_signals_all_remain_residual(tmp_path, monkeypatch):
    """端到端③（不回退）：五种「读不到」在新增血缘归属判定后仍一律 True，
    绝不写 stopped=True：status 异常 / POLLNVAL / 缺 create_time / 账本读失败 /
    birth=None。逐段真调 _stop_confirmation_residual，独立 run_id 隔离账本事件。"""
    from web_agent_governance.worker import processes

    control = tmp_path / "control.json"
    results: dict[str, bool] = {}
    sidecar_root = tmp_path / "research-state"

    # (1) status() 读不到
    proc = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(30)"])
    try:
        created = psutil.Process(proc.pid).create_time()
        _offline_ledger(
            sidecar_root / "b1-status",
            [
                dict(
                    timestamp="2026-11-05T00:00:00+00:00",
                    run_id="b1-status",
                    pid=proc.pid,
                    reason="candidate_permission",
                    stage="pgid_candidate",
                    birth=dict(create_time=created, linux_start_ticks=None),
                )
            ],
        )
        real_status = psutil.Process.status

        def unreadable_status(self):
            if self.pid == proc.pid:
                raise psutil.AccessDenied()
            return real_status(self)

        with monkeypatch.context() as patch:
            patch.setattr(psutil.Process, "status", unreadable_status)
            results["status_exception"] = processes._stop_confirmation_residual(
                _offline_control(tmp_path, "b1-status", []), {}, control
            )
        assert (
            "ledger_status_unknown"
            in (sidecar_root / "b1-status" / "stop-confirmation-events.jsonl").read_text()
        )
    finally:
        proc.kill()
        proc.wait()

    # (2) pidfd POLLNVAL
    class FakePoller:
        def register(self, fd: int, mask: int) -> None:
            return None

        def poll(self, timeout: int) -> list[tuple[int, int]]:
            return [(999, processes.POLLNVAL_MASK)]

    with monkeypatch.context() as patch:
        patch.setattr(processes.select, "poll", lambda: FakePoller())
        results["pollnval"] = processes._stop_confirmation_residual(
            _offline_control(tmp_path, "b1-pollnval", []), {1: 999}, control
        )

    # (3) 账本条目缺 create_time
    _offline_ledger(
        sidecar_root / "b1-missing-create-time",
        [
            dict(
                timestamp="2026-11-05T00:00:00+00:00",
                run_id="b1-missing-create-time",
                pid=12345,
                reason="candidate_permission",
                stage="pgid_candidate",
                birth=dict(linux_start_ticks=None),
            )
        ],
    )
    results["missing_create_time"] = processes._stop_confirmation_residual(
        _offline_control(tmp_path, "b1-missing-create-time", []), {}, control
    )

    # (4) 账本读失败（损坏行 -> read_ok=False）
    bad = sidecar_root / "b1-read-failure" / "unverified-processes.jsonl"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("{not-json}\n", encoding="utf-8")
    results["ledger_read_failure"] = processes._stop_confirmation_residual(
        _offline_control(tmp_path, "b1-read-failure", []), {}, control
    )

    # (5) 账本条目 birth=None
    _offline_ledger(
        sidecar_root / "b1-birth-none",
        [
            dict(
                timestamp="2026-11-05T00:00:00+00:00",
                run_id="b1-birth-none",
                pid=12345,
                reason="candidate_permission",
                stage="pgid_candidate",
                birth=None,
            )
        ],
    )
    results["birth_none"] = processes._stop_confirmation_residual(
        _offline_control(tmp_path, "b1-birth-none", []), {}, control
    )

    assert results == {
        "status_exception": True,
        "pollnval": True,
        "missing_create_time": True,
        "ledger_read_failure": True,
        "birth_none": True,
    }


def test_grace_cancel_does_not_override_budget_exceeded(tmp_path):
    """B-1：预算到点锁定 reason；宽限内 tick() 第 8 次 True（cancel 事实）时
    management_reason 仍是 budget_exceeded，cancel 另记为结构化事件。旧实现
    第 8 次 True 会把 reason 覆写成 cancelled（技术复核实证）。"""
    root = tmp_path / "run"
    root.mkdir()
    control = tmp_path / "control.json"
    calls = {"n": 0}

    def tick():
        calls["n"] += 1
        return calls["n"] >= 8

    outcome = execute(
        root,
        control,
        "attempt",
        "owner",
        0.2,
        tick=tick,
        entry_command=(sys.executable, "-c", "import time;time.sleep(30)"),
        flush_grace_seconds=0.4,
    )
    assert calls["n"] >= 8
    assert outcome.management_reason == "budget_exceeded"
    events = (tmp_path / "research-state" / "run" / "stop-confirmation-events.jsonl").read_text()
    assert "cancel_during_flush_grace" in events


def test_stop_confirmation_events_same_reason_different_stage_kept(tmp_path):
    """B-4：去重键不再用会丢信息的 (run_id, reason)；同 reason 不同 stage
    的两条事件都保留，stage 信息不因去重丢失。"""
    from web_agent_governance.worker import processes

    sidecar = tmp_path / "research-state" / "events-stage"
    record = _offline_control(tmp_path, "events-stage", [])
    processes.append_stop_confirmation_event(
        sidecar, record, "stop_stage_failed", reason="same_reason", stage="on_stopping"
    )
    processes.append_stop_confirmation_event(
        sidecar, record, "stop_stage_failed", reason="same_reason", stage="stop_owned"
    )
    lines = [
        json.loads(line)
        for line in (sidecar / "stop-confirmation-events.jsonl").read_text().splitlines()
        if line.strip()
    ]
    assert len(lines) == 2
    assert {line["stage"] for line in lines} == {"on_stopping", "stop_owned"}


def test_stop_confirmation_events_interleaved_writes_not_lost(tmp_path, monkeypatch):
    """B-4：模拟「A 读回后、重写前 B 写入」的交错；写入全程持独立 .lock
    文件锁，B 的事件不丢失（旧的无锁读整文件 + 整文件重写会丢 B）。"""
    import threading

    from web_agent_governance.worker import processes

    sidecar = tmp_path / "research-state" / "events-race"
    record = _offline_control(tmp_path, "events-race", [])
    real_write = processes._write_jsonl
    gate = threading.Event()
    fired = {"done": False}

    def hook_write(path, payloads):
        # A 在「读回完成、即将重写」时放行 B；B 走同一把锁，事件不丢。
        if threading.current_thread().name == "writer-a" and not fired["done"]:
            fired["done"] = True
            gate.set()
            time.sleep(0.15)
        return real_write(path, payloads)

    monkeypatch.setattr(processes, "_write_jsonl", hook_write)
    errors: list[Exception] = []

    def write(event):
        try:
            processes.append_stop_confirmation_event(sidecar, record, event, reason="race_reason")
        except Exception as error:
            errors.append(error)

    writer_a = threading.Thread(target=write, args=("event_a",), name="writer-a")
    writer_a.start()
    assert gate.wait(timeout=5)
    writer_b = threading.Thread(target=write, args=("event_b",), name="writer-b")
    writer_b.start()
    writer_a.join(timeout=5)
    writer_b.join(timeout=5)
    assert not errors
    assert not writer_a.is_alive() and not writer_b.is_alive()
    lines = [
        json.loads(line)
        for line in (sidecar / "stop-confirmation-events.jsonl").read_text().splitlines()
        if line.strip()
    ]
    assert {line["event"] for line in lines} == {"event_a", "event_b"}


def test_stop_confirmation_event_field_allowlist(tmp_path):
    """B-11：显式字段白名单 —— 环境内容 / raw request 等非白名单字段不落盘；
    身份机制必需的 birth.linux_boot_id 等受控子字段保留，其他子键被过滤；
    birth 非 dict 时整体丢弃。"""
    from web_agent_governance.worker import processes

    sidecar = tmp_path / "research-state" / "events-allowlist"
    record = _offline_control(tmp_path, "events-allowlist", [])
    processes.append_stop_confirmation_event(
        sidecar,
        record,
        "stop_stage_failed",
        reason="allowlist",
        stage="on_stopping",
        environ={"SECRET": "do-not-leak"},
        raw_request="Authorization: Bearer xxx",
        birth={
            "linux_boot_id": "boot-123",
            "linux_start_ticks": 42,
            "create_time": 1.0,
            "evil": "environment-content",
        },
    )
    processes.append_stop_confirmation_event(
        sidecar,
        record,
        "stop_stage_failed",
        reason="allowlist_birth_string",
        birth="SECRET-birth-string",
    )
    lines = [
        json.loads(line)
        for line in (sidecar / "stop-confirmation-events.jsonl").read_text().splitlines()
        if line.strip()
    ]
    by_reason = {line["reason"]: line for line in lines}
    main = by_reason["allowlist"]
    assert main["stage"] == "on_stopping"
    assert "environ" not in main and "raw_request" not in main
    assert "do-not-leak" not in json.dumps(main)
    assert main["birth"] == {
        "linux_boot_id": "boot-123",
        "linux_start_ticks": 42,
        "create_time": 1.0,
    }
    other = by_reason["allowlist_birth_string"]
    assert "birth" not in other and "SECRET-birth-string" not in json.dumps(other)


def test_unconfirmed_stop_is_recovered_before_exclusion(tmp_path, monkeypatch):
    from web_agent_governance.runtime.supervisor import ExecutionOutcome
    from web_agent_governance.worker import service

    store, worker, job, root = setup_job(tmp_path)
    records = {}

    def execute_unconfirmed(run_dir, path, attempt, owner, *_args, **_kwargs):
        record = {
            "run_id": job.run_id,
            "attempt_id": attempt,
            "owner": owner,
            "run_dir": str(run_dir),
            "nonce": "offline",
            "gate": "registered",
            "members": [{"pid": 1}],
            "stopped": False,
        }
        records.update(record)
        write_json(path, record)
        write_json(run_dir / "worker-result.json", {"status": "succeeded"})
        return ExecutionOutcome(0, False, "budget_exceeded")

    monkeypatch.setattr(service, "execute", execute_unconfirmed)
    monkeypatch.setattr(service, "validate_control", lambda value: value)
    monkeypatch.setattr(service, "matching", lambda *_: object())
    monkeypatch.setattr(
        service, "stop_owned", lambda *_: (_ for _ in ()).throw(RecoveryBlocked("offline_busy"))
    )
    monkeypatch.setattr(service, "publish_episode", lambda *_: pytest.fail("must not republish"))
    assert worker.run_one()
    row = store.row(job.run_id)
    assert row["status"] == "running" and row["phase"] == "recovery_pending"
    assert json.loads((root / "management-result.json").read_text())["reason"] == "budget_exceeded"
    assert json.loads((root / "worker-result.json").read_text())["status"] == "succeeded"
    assert not worker.recover()
    with store.connect() as db:
        events = db.execute(
            "SELECT phase,reason FROM lifecycle WHERE run_id=? ORDER BY rowid", (job.run_id,)
        ).fetchall()
    assert events[-1]["reason"] == "offline_busy"
    assert not worker.recover()
    with store.connect() as db:
        assert len(
            db.execute("SELECT * FROM lifecycle WHERE run_id=?", (job.run_id,)).fetchall()
        ) == len(events)
    monkeypatch.setattr(service, "stop_owned", lambda *_: None)
    assert worker.recover()
    assert store.row(job.run_id)["status"] == "unknown"
    assert worker.state == "ready"


def test_recovery_continues_after_six_failures(tmp_path, monkeypatch):
    store = Store(tmp_path)
    worker = Worker(store)
    clock = [0.0]
    calls = []

    def recover():
        calls.append(clock[0])
        worker.state = "needs_recovery" if len(calls) < 9 else "ready"
        return worker.state == "ready"

    def sleep(seconds):
        clock[0] += seconds
        if len(calls) >= 9:
            raise RuntimeError("finished")

    monkeypatch.setattr(worker, "recover", recover)
    monkeypatch.setattr("web_agent_governance.worker.service.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("web_agent_governance.worker.service.time.sleep", sleep)
    with pytest.raises(RuntimeError, match="finished"):
        worker.serve(recovery_backoff_seconds=5)
    assert len(calls) == 9
    assert max(b - a for a, b in zip(calls, calls[1:])) <= 60
    assert worker.state == "stopped"
