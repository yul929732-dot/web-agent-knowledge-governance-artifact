"""私有 v2 身份、实际请求边界与一次性额度的失败分支。"""

import json
import os
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from web_agent_governance.contracts import WorkArenaConfig
from web_agent_governance.evidence.export import public_artifact, sha256_bytes, write_json
from web_agent_governance.runtime import workarena
from web_agent_governance.runtime import workarena_resources as resources
from web_agent_governance.runtime.workarena_resources import WorkArenaError

HOST = resources.APPROVED_HOST
ID = "a" * 32
MARKER = "wkg_" + "b" * 32
SECRET = "SENTINEL_PASSWORD_APIKEY_DO_NOT_PERSIST"


class Transport:
    def __init__(self, answers):
        self.answers = iter(answers)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        answer = next(self.answers)
        if isinstance(answer, Exception):
            raise answer
        status, body = answer
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        return SimpleNamespace(
            status_code=status, url=url, iter_content=lambda chunk_size: [raw], close=lambda: None
        )


@pytest.fixture
def config(monkeypatch):
    monkeypatch.setenv("SNOW_INSTANCE_URL", HOST)
    monkeypatch.setenv("SNOW_INSTANCE_UNAME", "original-approved-identity")
    monkeypatch.setenv("SNOW_INSTANCE_PWD", SECRET)
    return WorkArenaConfig.model_validate_json(Path("configs/workarena-sort.json").read_bytes())


def ledger_control(state="create_attempted"):
    attempt, nonce = str(uuid.uuid4()), str(uuid.uuid4())
    ledger = resources.new_ledger("own-run", attempt, nonce, os.environ["SNOW_INSTANCE_UNAME"])
    if state != "setup_intent":
        ledger.state, ledger.create_attempted = state, True
    if state == "own_user_recorded":
        ledger.user_sysid = ID
    return ledger.model_dump(mode="json"), {
        "run_id": "own-run",
        "attempt_id": attempt,
        "nonce": nonce,
        "stopped": True,
    }


def test_partial_create_exact_recovery_persisted_before_delete(tmp_path, config):
    ledger, control = ledger_control()
    path = tmp_path / "own.ledger.json"
    resources.private_write(path, ledger)
    transport = Transport(
        [
            (200, {"result": []}),
            (200, {"result": [{"sys_id": ID, "user_name": ledger["marker"]}]}),
            (200, {"result": {"sys_id": ID, "user_name": ledger["marker"]}}),
            (204, {}),
            (404, {}),
            (200, {"result": []}),
            (200, {"result": []}),
        ]
        + [(404, {}), (200, {"result": []}), (200, {"result": []})] * 2
    )
    result = workarena.cleanup_resources(config, ledger, control, transport, path)
    assert result["status"] == "resource_cleanup_confirmed"
    assert resources.load_ledger(path).user_sysid == ID
    assert [method for method, _, _ in transport.calls] == [
        "GET",
        "GET",
        "GET",
        "DELETE",
        "GET",
        "GET",
        "GET",
    ] + ["GET"] * 6
    assert [url for method, url, _ in transport.calls if method == "DELETE"] == [
        HOST + "/api/now/table/sys_user/" + ID
    ]
    for method, url, kwargs in transport.calls[:2]:
        assert url == HOST + "/api/now/table/sys_user"
        assert kwargs["params"] == {
            "sysparm_query": "user_name=" + ledger["marker"],
            "sysparm_fields": "sys_id,user_name",
            "sysparm_limit": "2",
        }
    assert SECRET not in json.dumps(result)


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [{"sys_id": ID}],
        [{"sys_id": ID, "user_name": "foreign"}],
        [{"sys_id": ID, "user_name": MARKER}] * 2,
    ],
)
def test_partial_ambiguous_or_absent_never_delete(config, rows):
    ledger, control = ledger_control()
    ledger["marker"] = MARKER
    ledger["authentication_sha256"] = resources.authentication_fingerprint(
        MARKER, os.environ["SNOW_INSTANCE_UNAME"]
    )
    transport = Transport([(200, {"result": rows})] * 2)
    result = workarena.cleanup_resources(config, ledger, control, transport)
    assert result["status"] == "remote_cleanup_unknown"
    assert not any(m == "DELETE" for m, _, _ in transport.calls)
    assert len(transport.calls) == (2 if not rows else 1)


@pytest.mark.parametrize(
    "field,value",
    [
        ("run_id", "foreign"),
        ("nonce", str(uuid.uuid4())),
        ("instance_host", "https://foreign.test"),
        ("attempt_id", str(uuid.uuid4())),
        ("marker", "x^ORactive=true"),
    ],
)
def test_binding_failure_makes_no_request(config, field, value):
    ledger, control = ledger_control()
    ledger[field] = value
    transport = Transport([])
    assert (
        workarena.cleanup_resources(config, ledger, control, transport)["status"]
        == "remote_cleanup_unknown"
    )
    assert not transport.calls


@pytest.mark.parametrize(
    "changes",
    [
        {"state": "create_attempted", "create_attempted": False},
        {"state": "setup_intent", "create_attempted": True},
        {"state": "no_resource_created", "create_attempted": True},
        {"state": "own_user_recorded", "create_attempted": True},
        {"native_teardown_attempted": True},
        {"user_sysid": ID},
        {"extra": SECRET},
    ],
)
def test_ledger_state_corruption_refuses_false_no_resource(config, changes):
    ledger, control = ledger_control("setup_intent")
    ledger.update(changes)
    transport = Transport([])
    assert (
        workarena.cleanup_resources(config, ledger, control, transport)["status"]
        == "remote_cleanup_unknown"
    )
    assert not transport.calls


def test_no_creation_private_terminal_public_not_started(config):
    ledger, control = ledger_control("setup_intent")
    transport = Transport([])
    result = workarena.cleanup_resources(config, ledger, control, transport)
    assert result["status"] == "not_started" and result["process_stopped"]
    assert not transport.calls and ledger["marker"] not in json.dumps(result)
    control["stopped"] = False
    assert (
        workarena.cleanup_resources(config, ledger, control, transport)["status"]
        == "remote_cleanup_unknown"
    )


def test_native_delete_lost_response_supervisor_observes_absence_without_second_delete(config):
    ledger, control = ledger_control("own_user_recorded")
    ledger["native_teardown_attempted"] = True
    transport = Transport([(404, {}), (200, {"result": []}), (200, {"result": []})] * 3)
    result = workarena.cleanup_resources(config, ledger, control, transport)
    assert result["status"] == "resource_cleanup_confirmed"
    assert all(m == "GET" for m, _, _ in transport.calls)


def test_v2_known_id_requires_exact_marker_before_delete(config):
    ledger, control = ledger_control("own_user_recorded")
    transport = Transport([(200, {"result": {"sys_id": ID, "user_name": "foreign"}})])
    assert (
        workarena.cleanup_resources(config, ledger, control, transport)["status"]
        == "remote_cleanup_unknown"
    )
    assert len(transport.calls) == 1


@pytest.mark.parametrize("body", [b"x" * 65537, b"notjson " + SECRET.encode(), {"wrong": SECRET}])
def test_stream_cap_shape_and_safe_errors(body):
    transport = Transport([(200, body)])
    with pytest.raises(WorkArenaError) as error:
        workarena.bounded_request(HOST, ("u", SECRET), "GET", "sys_user", transport=transport)
    assert SECRET not in str(error.value)
    kwargs = transport.calls[0][2]
    assert kwargs["verify"] is True and kwargs["stream"] is True
    assert kwargs["timeout"] == (5, 10) and kwargs["allow_redirects"] is False


def test_probe_exact_two_get_display_value_and_no_raw_records(config):
    transport = Transport(
        [
            (200, {"result": [{"sys_id": ID, "name": "admin"}]}),
            (200, {"result": [{"theme.name": "WorkArena", "style.sys_id": ID}]}),
        ]
    )
    result = workarena.configuration_probe(config, transport)
    assert result["status"] == "passed" and result["theme_count"] == 1
    assert [url.rsplit("/", 1)[1] for _, url, _ in transport.calls] == [
        "sys_user_role",
        "m2m_theme_style",
    ]
    assert all(m == "GET" for m, _, _ in transport.calls)
    assert transport.calls[1][2]["params"]["sysparm_display_value"] is True
    assert ID not in json.dumps(result) and SECRET not in json.dumps(result)


@pytest.mark.parametrize(
    "answer",
    [
        (403, {"error": SECRET}),
        RuntimeError(SECRET),
        (200, {"result": []}),
        (200, {"result": [{"name": "admin"}]}),
    ],
)
def test_probe_first_error_stops_without_theme_request(config, answer):
    transport = Transport([answer])
    result = workarena.configuration_probe(config, transport)
    assert result["status"] == "failed" and len(transport.calls) == 1
    assert result["http_status"] == (
        403 if isinstance(answer, tuple) and answer[0] == 403 else None
    )
    assert SECRET not in json.dumps(result)


def acceptance_fixture(tmp_path, monkeypatch):
    monkeypatch.setattr(resources, "DEFAULT_ROOT", tmp_path)
    # Synthetic fixture owns no production approval or historical files.
    monkeypatch.setattr(resources, "validate_historical", lambda *args: None)
    directory = tmp_path / "control/acceptance"
    directory.mkdir(parents=True)
    path = directory / "acceptance.json"
    manifest = resources.Acceptance(canonical_root=str(tmp_path), historical_file_sha256={})
    resources.private_write(path, manifest.model_dump(mode="json"))
    resources.private_write(
        directory / "budget.json",
        resources.Budget(acceptance_sha256=sha256_bytes(path.read_bytes())).model_dump(mode="json"),
    )
    return path


def test_each_episode_reserves_once_no_refund_copy_alias_or_reset(tmp_path, monkeypatch):
    path = acceptance_fixture(tmp_path, monkeypatch)
    first, second, run = [uuid.uuid4().hex for _ in range(3)]
    resources.reserve_episode(tmp_path, path, "check", first)
    resources.reserve_episode(tmp_path, path, "check", second)
    with pytest.raises(WorkArenaError, match="exhausted"):
        resources.reserve_episode(tmp_path, path, "check", uuid.uuid4().hex)
    write_json(
        path.parent / "preflight.json",
        {
            "status": "consistent",
            "checks": [str(tmp_path / "checks" / first), str(tmp_path / "checks" / second)],
        },
    )
    resources.reserve_episode(tmp_path, path, "run", run)
    with pytest.raises(WorkArenaError):
        resources.reserve_episode(tmp_path, path, "run", uuid.uuid4().hex)
    clone = tmp_path / "copied.json"
    clone.write_bytes(path.read_bytes())
    with pytest.raises(WorkArenaError, match="canonical"):
        resources.load_acceptance(tmp_path, clone)
    clone.unlink()
    clone.symlink_to(path)
    with pytest.raises(WorkArenaError, match="canonical"):
        resources.load_acceptance(tmp_path, clone)
    # Restoring the initial counter cannot restore the consumed reservations.
    resources.private_write(
        path.parent / "budget.json",
        resources.Budget(acceptance_sha256=sha256_bytes(path.read_bytes())).model_dump(mode="json"),
    )
    with pytest.raises(WorkArenaError, match="invalid"):
        resources.load_acceptance(tmp_path, path)


def test_missing_budget_failed_batch_wrong_root_and_run_before_checks(tmp_path, monkeypatch):
    path = acceptance_fixture(tmp_path, monkeypatch)
    with pytest.raises(WorkArenaError):
        resources.reserve_episode(tmp_path, path, "run", uuid.uuid4().hex)
    with pytest.raises(WorkArenaError, match="canonical"):
        resources.load_acceptance(tmp_path / "other", path)
    resources.fail_batch(path)
    with pytest.raises(WorkArenaError, match="failed"):
        resources.reserve_episode(tmp_path, path, "check", uuid.uuid4().hex)
    (path.parent / "budget.json").unlink()
    with pytest.raises(WorkArenaError, match="invalid"):
        resources.load_acceptance(tmp_path, path)


def test_approved_historical_mapping_cannot_be_edited(tmp_path):
    # 后 control/blocked.json 不再是验收最小键，但批准映射的哈希锁仍不可编辑。
    manifest = resources.Acceptance(
        canonical_root=str(tmp_path), historical_file_sha256={"control/preflight.json": "a" * 64}
    )
    with pytest.raises(WorkArenaError, match="mapping_not_approved"):
        resources.validate_historical(tmp_path, manifest)


@pytest.mark.parametrize(
    "name",
    [
        "acceptance.json",
        "budget.json",
        "x.ledger.json",
        "private-compatibility.json",
        "reservation-x.json",
    ],
)
def test_private_artifacts_never_exported(name):
    assert not public_artifact(Path("run") / name)
    assert public_artifact(Path("run/environment-evidence.json"))


def test_default_entry_cannot_switch_root_to_bypass_blocker(tmp_path, config, monkeypatch):
    monkeypatch.setattr(workarena, "DEFAULT_ROOT", tmp_path)
    with pytest.raises(WorkArenaError, match="canonical"):
        workarena.workarena_cli(config, "check", tmp_path / "alternate")
    assert not (tmp_path / "alternate").exists()


@pytest.mark.parametrize("mutation", ["false_stop", "nonce", "basename", "missing_control"])
def test_no_resource_terminal_requires_stopped_bound_control(tmp_path, config, mutation):
    """：历史 no_resource_created 账本的控制绑定不再熔断 run，改由显式审计
    单列为 unresolved；四种篡改都必须被检出，合法封存的账本不得误报。"""
    ledger, control = ledger_control("setup_intent")
    ledger["state"] = "no_resource_created"
    if mutation == "false_stop":
        control["stopped"] = False
    if mutation == "nonce":
        control["nonce"] = str(uuid.uuid4())
    path = (
        tmp_path
        / "control"
        / ("foreign.ledger.json" if mutation == "basename" else "own-run.ledger.json")
    )
    resources.private_write(path, ledger)
    if mutation != "missing_control":
        resources.private_write(tmp_path / "control/own-run.json", control)
    # 合法封存（stopped + 控制绑定一致）仍不算 unresolved，校验本身没有被删。
    valid_path = tmp_path / "control" / "valid-run.ledger.json"
    valid_ledger, _ = ledger_control("setup_intent")
    valid_ledger["state"] = "no_resource_created"
    valid_ledger["run_id"] = "valid-run"
    resources.private_write(valid_path, valid_ledger)
    resources.private_write(
        tmp_path / "control/valid-run.json",
        {
            "stopped": True,
            "run_id": "valid-run",
            "nonce": valid_ledger["nonce"],
            "attempt_id": valid_ledger["attempt_id"],
        },
    )
    result = resources.audit_historical_ledgers(tmp_path)
    assert result["unresolved"] == [path.name]
    assert result["scanned"] == 2


def test_stale_global_blocker_no_longer_fuses_new_run(tmp_path, config, monkeypatch):
    """：control/acceptance-blocked.json 不再作为每次 run 准入。存在旧标记时新 run
    仍能越过准入段进入准备阶段，且历史标记不被重写/删除。"""
    monkeypatch.setattr(workarena, "DEFAULT_ROOT", tmp_path)
    blocked = tmp_path / "control/acceptance-blocked.json"
    resources.private_write(blocked, {"run_id": "new", "reason": "unknown"})
    original = blocked.read_bytes()

    def reached_preparation(*args):
        # 越过准入段后的第一个可控点；若旧 blocked 熔断仍在，这里根本不会到达。
        raise WorkArenaError("reached_run_preparation")

    monkeypatch.setattr(workarena, "freeze_environment", reached_preparation)
    with pytest.raises(WorkArenaError, match="reached_run_preparation"):
        workarena.workarena_cli(config, "check", tmp_path)
    assert blocked.read_bytes() == original


def test_configuration_probe_once_and_supervisor_failure_latches_batch(
    tmp_path, config, monkeypatch
):
    from web_agent_governance.runtime import supervisor

    monkeypatch.setattr(workarena, "DEFAULT_ROOT", tmp_path)
    path = acceptance_fixture(tmp_path, monkeypatch)
    calls = []

    def execute(*args, **_kwargs):
        calls.append(args)
        raise RuntimeError(SECRET)

    monkeypatch.setattr(supervisor, "execute", execute)
    with pytest.raises(WorkArenaError) as raised:
        workarena.workarena_cli(config, "config-probe", tmp_path, acceptance=path)
    assert SECRET not in str(raised.value)
    assert calls[0][-1] == 60
    assert resources.load_acceptance(tmp_path, path)[1].failed
    with pytest.raises(WorkArenaError, match="failed"):
        workarena.workarena_cli(config, "config-probe", tmp_path, acceptance=path)
    assert len(calls) == 1
    for p in path.parent.glob("*.json"):
        assert SECRET not in p.read_text()


def test_worker_preparation_failure_keeps_deducted_check_and_latches_batch(
    tmp_path, config, monkeypatch
):
    monkeypatch.setattr(workarena, "DEFAULT_ROOT", tmp_path)
    path = acceptance_fixture(tmp_path, monkeypatch)
    resources.private_write(path.parent / "config-probe.json", {"status": "passed"})
    monkeypatch.setattr(
        workarena, "freeze_environment", lambda *args: (_ for _ in ()).throw(OSError(SECRET))
    )
    with pytest.raises(WorkArenaError) as raised:
        workarena.workarena_cli(config, "check", tmp_path, acceptance=path)
    assert SECRET not in str(raised.value)
    budget = resources.load_acceptance(tmp_path, path)[1]
    assert budget.check_used == 1 and budget.failed
    with pytest.raises(WorkArenaError, match="failed"):
        workarena.workarena_cli(config, "check", tmp_path, acceptance=path)
    assert resources.load_acceptance(tmp_path, path)[1].check_used == 1


def test_invalid_mode_does_not_check_credentials_or_create_files(tmp_path, monkeypatch):
    config = WorkArenaConfig.model_validate_json(Path("configs/workarena-sort.json").read_bytes())
    monkeypatch.delenv("SNOW_INSTANCE_PWD", raising=False)
    with pytest.raises(WorkArenaError, match="mode_invalid"):
        workarena.workarena_cli(config, "unknown", tmp_path)
    assert not list(tmp_path.iterdir())


def test_actual_instance_lock_prevents_concurrent_episode(tmp_path, config, monkeypatch):
    import fcntl

    monkeypatch.setattr(workarena, "DEFAULT_ROOT", tmp_path)
    control = tmp_path / "control"
    control.mkdir()
    with (control / "instance.lock").open("a") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(WorkArenaError, match="instance_locked"):
            workarena.workarena_cli(config, "check", tmp_path)
    assert not (tmp_path / "checks").exists()


def test_marker_uses_independent_128_bit_secrets(monkeypatch):
    called = []
    monkeypatch.setattr(resources.secrets, "token_hex", lambda n: called.append(n) or "b" * 32)
    ledger = resources.new_ledger("own", str(uuid.uuid4()), None, "offline-identity")
    assert ledger.marker == MARKER and called == [16]


def test_accepted_batch_two_checks_new_proof_old_bytes_and_one_run(tmp_path, config, monkeypatch):
    from web_agent_governance.contracts import ArtifactRef, CleanupEvidence, EnvironmentEvidence
    from web_agent_governance.evidence import export
    from web_agent_governance.runtime import supervisor

    monkeypatch.setattr(workarena, "DEFAULT_ROOT", tmp_path)
    path = acceptance_fixture(tmp_path, monkeypatch)
    write_json(tmp_path / "control/preflight.json", {"old": "unchanged"})
    # 的全局熔断标记：即使存在，也不再阻断下面 config-probe/check/run 三阶段；
    # 同时仍作为历史冻结产物被 originals 断言校验字节不变。
    write_json(
        tmp_path / "control/acceptance-blocked.json",
        {"run_id": resources.OLD_RUN, "reason": "unknown"},
    )
    originals = {p: p.read_bytes() for p in (tmp_path / "control").glob("*.json")}
    modes = []

    def freeze(root, config):
        evidence = EnvironmentEvidence(
            run_id=root.name,
            canonical_task_id=config.task_name,
            adapter_id=workarena.ADAPTER_ID,
            seed=0,
            fixed_config=config.fixed_config,
            fixed_config_sha256=config.fixed_config_sha256,
            source_config_sha256=config.source_config_sha256,
            instance_host=HOST,
            instance_label=config.instance_label,
            workarena_version="0.5.3",
            source_files={
                name: ArtifactRef(path=f"{name}.json", sha256=config.source_config_sha256)
                for name in ("task_config", "task_evaluator", "task_base", "instance")
            },
            setup_status="completed",
            cleanup_status="remote_cleanup_unknown",
            goal=config.fixed_config.goal,
            initial_sort=["asset_function", "asc"],
            initially_solved=False,
        )
        write_json(root / "environment-evidence.json", evidence.model_dump(mode="json"))
        return evidence

    def execute(root, control, attempt, owner, wall, **_kwargs):
        mode = workarena.operation(root)["mode"]
        modes.append(mode)
        if mode == "config-probe":
            assert wall == 60
            write_json(root / "configuration-probe.json", {"status": "passed"})
        else:
            assert wall == (120 if mode == "check" else 180)
            ledger_path = Path(workarena.operation(root)["ledger_path"])
            ledger = resources.load_ledger(ledger_path)
            ledger.state, ledger.create_attempted = "own_user_recorded", True
            ledger.user_sysid = f"{len(modes):032x}"
            ledger.nonce = str(uuid.uuid4())
            resources.save_ledger(ledger_path, ledger)
            write_json(
                control,
                {
                    "run_id": root.name,
                    "attempt_id": attempt,
                    "nonce": ledger.nonce,
                    "stopped": True,
                },
            )
            write_json(root / "check-result.json", {"status": "initialized", "model_calls": 0})
            if mode == "run":
                write_json(root / "worker-result.json", {"status": "task_failed"})
        return supervisor.ExecutionOutcome(0, True, None)

    def cleanup(root, config, *args):
        result = CleanupEvidence(
            run_id=root.name,
            instance_host=HOST,
            status="resource_cleanup_confirmed",
            reason="offline_absent",
            process_stopped=True,
            user_absent=True,
            roles_empty=True,
            preferences_empty=True,
        )
        write_json(root / "cleanup-summary.json", result.model_dump(mode="json"))
        workarena.environment_update(root, cleanup_status=result.status)
        return result

    monkeypatch.setattr(supervisor, "execute", execute)
    monkeypatch.setattr(workarena, "freeze_environment", freeze)
    monkeypatch.setattr(workarena, "supervised_cleanup", cleanup)
    monkeypatch.setattr(
        export,
        "publish_episode",
        lambda *args: SimpleNamespace(
            status="task_failed", integrity=SimpleNamespace(status="valid")
        ),
    )
    assert workarena.workarena_cli(config, "config-probe", tmp_path, acceptance=path) == 0
    assert workarena.workarena_cli(config, "check", tmp_path, acceptance=path) == 0
    proof = json.loads((path.parent / "preflight.json").read_bytes())
    assert proof["status"] == "consistent" and len(proof["checks"]) == 2
    assert workarena.workarena_cli(config, "run", tmp_path, acceptance=path) == 1
    budget = resources.load_acceptance(tmp_path, path)[1]
    assert (budget.check_used, budget.run_used) == (2, 1)
    assert modes == ["config-probe", "check", "check", "run"]
    assert all(p.read_bytes() == old for p, old in originals.items())
    with pytest.raises(WorkArenaError):
        workarena.workarena_cli(config, "run", tmp_path, acceptance=path)
    assert len(modes) == 4


def test_lock_rejection_preserves_current_batch_budget(tmp_path, config, monkeypatch):
    import fcntl

    monkeypatch.setattr(workarena, "DEFAULT_ROOT", tmp_path)
    path = acceptance_fixture(tmp_path, monkeypatch)
    before = (path.parent / "budget.json").read_bytes()
    with (tmp_path / "control/instance.lock").open("a") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(WorkArenaError, match="instance_locked"):
            workarena.workarena_cli(config, "config-probe", tmp_path, acceptance=path)
    assert (path.parent / "budget.json").read_bytes() == before
    assert not (path.parent / "config-probe-intent.json").exists()


def test_failed_budget_rejects_probe_before_intent_or_worker(tmp_path, config, monkeypatch):
    from web_agent_governance.runtime import supervisor

    monkeypatch.setattr(workarena, "DEFAULT_ROOT", tmp_path)
    path = acceptance_fixture(tmp_path, monkeypatch)
    resources.fail_batch(path)
    monkeypatch.setattr(supervisor, "execute", lambda *args: pytest.fail("must not start worker"))
    with pytest.raises(WorkArenaError, match="failed"):
        workarena.workarena_cli(config, "config-probe", tmp_path, acceptance=path)
    assert not (path.parent / "config-probe-intent.json").exists()


def test_changed_authentication_identity_rejected_before_any_cleanup_request(config, monkeypatch):
    for state in ("create_attempted", "own_user_recorded"):
        monkeypatch.setenv("SNOW_INSTANCE_UNAME", "original-approved-identity")
        ledger, control = ledger_control(state)
        monkeypatch.setenv("SNOW_INSTANCE_UNAME", "changed-identity")
        transport = Transport([])
        result = workarena.cleanup_resources(config, ledger, control, transport)
        assert result["status"] == "remote_cleanup_unknown"
        assert result["reason"] == "cleanup_authentication_changed"
        assert not transport.calls
        assert "original-approved-identity" not in json.dumps(ledger)
        assert "changed-identity" not in json.dumps(result)


def synthetic_initialization_approval(tmp_path, monkeypatch, *, include_control):
    """保留真正初始化与历史文件校验，只替换合成快照的预期固定摘要。"""
    # 与 validate_historical 同步：control/blocked.json 不再是验收绑定键。
    required = {
        "control/preflight.json",
        f"control/{resources.OLD_RUN}.ledger.json",
        f"checks/{resources.OLD_RUN}/cleanup-summary.json",
    }
    if include_control:
        required.add(f"control/{resources.OLD_RUN}.json")
    mapping = {}
    for relative in required:
        destination = tmp_path / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b'{"synthetic":"offline"}\n')
        mapping[relative] = sha256_bytes(destination.read_bytes())
    approval = {
        "plan_sha256": resources.PLAN_HASH,
        "canonical_root": str(tmp_path),
        "instance_host": HOST,
        "unresolved_run_id": resources.OLD_RUN,
        "budget": {"configuration_gets": 2, "checks": 2, "runs": 1, "model_calls": 8},
        "historical_file_sha256": mapping,
    }
    note = tmp_path / "synthetic-human-approval.json"
    write_json(note, approval)
    monkeypatch.setattr(resources, "DEFAULT_ROOT", tmp_path)
    monkeypatch.setattr(resources, "APPROVAL_HASH", sha256_bytes(note.read_bytes()))
    monkeypatch.setattr(
        resources,
        "HISTORICAL_MAPPING_HASH",
        sha256_bytes(json.dumps(mapping, sort_keys=True, separators=(",", ":")).encode()),
    )
    return note


def test_initialize_missing_required_control_rejected_before_mkdir_or_allowance(
    tmp_path, monkeypatch
):
    note = synthetic_initialization_approval(tmp_path, monkeypatch, include_control=False)
    with pytest.raises(WorkArenaError, match="historical_binding_missing"):
        resources.initialize_acceptance(note)
    assert not (tmp_path / "control/acceptance").exists()
    assert not list(tmp_path.rglob("budget.json"))
    assert not list(tmp_path.rglob("reservation-*.json"))


def test_initialize_real_validation_complete_mapping_once_no_budget_refill(tmp_path, monkeypatch):
    note = synthetic_initialization_approval(tmp_path, monkeypatch, include_control=True)
    path = resources.initialize_acceptance(note)
    manifest, budget = resources.load_acceptance(tmp_path, path)
    assert len(manifest.historical_file_sha256) == 4
    assert (budget.check_used, budget.run_used, budget.failed) == (0, 0, False)
    before = (path.parent / "budget.json").read_bytes()
    with pytest.raises(WorkArenaError, match="already_initialized"):
        resources.initialize_acceptance(note)
    assert (path.parent / "budget.json").read_bytes() == before


def test_audit_historical_ledgers_reports_unresolved_without_raising(tmp_path, config):
    """显式审计：未确认/损坏的历史账本被单列，绝不抛阻断，也不写盘改账本。"""
    control = tmp_path / "control"
    control.mkdir()
    pending, _ = ledger_control("create_attempted")
    pending["run_id"] = "pending-run"
    resources.private_write(control / "pending-run.ledger.json", pending)
    confirmed, _ = ledger_control("own_user_recorded")
    confirmed["run_id"] = "done-run"
    confirmed["state"] = "resource_cleanup_confirmed"
    resources.private_write(control / "done-run.ledger.json", confirmed)
    resources.private_write(
        control / "done-run.json",
        {
            "stopped": True,
            "run_id": "done-run",
            "nonce": confirmed["nonce"],
            "attempt_id": confirmed["attempt_id"],
        },
    )
    (control / "broken.ledger.json").write_bytes(b"not-json")
    before = (control / "pending-run.ledger.json").read_bytes()

    result = resources.audit_historical_ledgers(tmp_path)
    assert result["scanned"] == 3
    assert set(result["unresolved"]) == {"pending-run.ledger.json", "broken.ledger.json"}
    # 只读：不改账本、不生成任何熔断标记。
    assert (control / "pending-run.ledger.json").read_bytes() == before
    assert not (control / "acceptance-blocked.json").exists()


def test_record_cleanup_unknown_writes_event_and_uncleaned_resource(tmp_path, config):
    """cleanup unknown 写一条结构化事件 + 未清理账号登记，字段齐全且不含凭据。"""
    run_dir = tmp_path / "runs" / "r1"
    run_dir.mkdir(parents=True)
    ledger_path = tmp_path / "control" / "r1.ledger.json"
    ledger, _ = ledger_control("own_user_recorded")
    ledger["run_id"] = "r1"
    resources.private_write(ledger_path, ledger)

    workarena.record_cleanup_unknown(run_dir, tmp_path, ledger_path, "offline_unknown")

    sidecar = tmp_path / "research-state" / "r1"
    event_lines = (sidecar / "cleanup-events.jsonl").read_text().splitlines()
    events = [json.loads(line) for line in event_lines]
    assert len(events) == 1
    assert events[0]["event"] == "remote_cleanup_unknown"
    assert events[0]["run_id"] == "r1" and events[0]["reason"] == "offline_unknown"
    assert events[0]["time"]
    row_lines = (sidecar / "uncleaned-resources.jsonl").read_text().splitlines()
    rows = [json.loads(line) for line in row_lines]
    assert len(rows) == 1
    row = rows[0]
    assert row["run_id"] == "r1" and row["marker"] == ledger["marker"]
    assert row["reason"] == "offline_unknown" and row["time"]
    assert row["manual_review_required"] is True
    # C-15：记相对 data-root 路径，不落含用户目录的绝对路径。
    assert row["ledger_path"] == "control/r1.ledger.json"
    assert not Path(row["ledger_path"]).is_absolute()
    assert SECRET not in json.dumps(row) and SECRET not in json.dumps(events)
    # 不写 run_dir、不进 manifest、不写全局 blocked。
    assert not list(run_dir.iterdir())
    assert not (tmp_path / "control/acceptance-blocked.json").exists()
    assert not (tmp_path / "control/blocked.json").exists()


def test_record_cleanup_unknown_no_creation_writes_event_only(tmp_path, config):
    """未尝试创建账号时没有残留账号，只写事件、不写 uncleaned-resources.jsonl。"""
    run_dir = tmp_path / "runs" / "r2"
    run_dir.mkdir(parents=True)
    ledger_path = tmp_path / "control" / "r2.ledger.json"
    ledger, _ = ledger_control("setup_intent")
    ledger["run_id"] = "r2"
    resources.private_write(ledger_path, ledger)

    workarena.record_cleanup_unknown(run_dir, tmp_path, ledger_path, "offline_unknown")

    sidecar = tmp_path / "research-state" / "r2"
    assert (sidecar / "cleanup-events.jsonl").exists()
    assert not (sidecar / "uncleaned-resources.jsonl").exists()


@pytest.mark.parametrize("cleanup_raises", [False, True])
def test_cleanup_unknown_does_not_write_blocker_and_registers_sidecar(
    tmp_path, config, monkeypatch, cleanup_raises
):
    """集成：cleanup 非 confirmed 不再写全局 blocked、不熔断批次；只写本次
    run 的 cleanup-summary.json 与 research-state/<RUN_ID>/ 下的事件和账号登记。
    覆盖「返回 unknown」与「supervision 抛异常」两条路径，事件与登记都只写一次。"""
    from web_agent_governance.contracts import ArtifactRef, CleanupEvidence, EnvironmentEvidence
    from web_agent_governance.runtime import supervisor

    monkeypatch.setattr(workarena, "DEFAULT_ROOT", tmp_path)

    def freeze(root, config):
        evidence = EnvironmentEvidence(
            run_id=root.name,
            canonical_task_id=config.task_name,
            adapter_id=workarena.ADAPTER_ID,
            seed=0,
            fixed_config=config.fixed_config,
            fixed_config_sha256=config.fixed_config_sha256,
            source_config_sha256=config.source_config_sha256,
            instance_host=HOST,
            instance_label=config.instance_label,
            workarena_version="0.5.3",
            source_files={
                name: ArtifactRef(path=f"{name}.json", sha256=config.source_config_sha256)
                for name in ("task_config", "task_evaluator", "task_base", "instance")
            },
            setup_status="completed",
            cleanup_status="remote_cleanup_unknown",
            goal=config.fixed_config.goal,
            initial_sort=["asset_function", "asc"],
            initially_solved=False,
        )
        write_json(root / "environment-evidence.json", evidence.model_dump(mode="json"))
        return evidence

    def execute_stub(root, control, attempt, owner, wall, **_kwargs):
        ledger_path = Path(workarena.operation(root)["ledger_path"])
        ledger = resources.load_ledger(ledger_path)
        ledger.state, ledger.create_attempted = "own_user_recorded", True
        ledger.user_sysid = ID
        ledger.nonce = str(uuid.uuid4())
        resources.save_ledger(ledger_path, ledger)
        write_json(
            control,
            {
                "run_id": root.name,
                "attempt_id": attempt,
                "nonce": ledger.nonce,
                "stopped": True,
            },
        )
        write_json(root / "check-result.json", {"status": "initialized", "model_calls": 0})
        return supervisor.ExecutionOutcome(0, True, None)

    def cleanup_stub(root, config, *args):
        if cleanup_raises:
            raise RuntimeError("cleanup worker unavailable")
        result = CleanupEvidence(
            run_id=root.name,
            instance_host=HOST,
            status="remote_cleanup_unknown",
            reason="offline_unknown",
            process_stopped=True,
        )
        write_json(root / "cleanup-summary.json", result.model_dump(mode="json"))
        workarena.environment_update(root, cleanup_status=result.status)
        return result

    monkeypatch.setattr(supervisor, "execute", execute_stub)
    monkeypatch.setattr(workarena, "freeze_environment", freeze)
    monkeypatch.setattr(workarena, "supervised_cleanup", cleanup_stub)

    assert workarena.workarena_cli(config, "check", tmp_path, rounds=1) == 1
    assert not (tmp_path / "control/acceptance-blocked.json").exists()
    assert not (tmp_path / "control/blocked.json").exists()
    run_dir = next((tmp_path / "checks").iterdir())
    summary = json.loads((run_dir / "cleanup-summary.json").read_bytes())
    assert summary["status"] == "remote_cleanup_unknown"
    sidecar = tmp_path / "research-state" / run_dir.name
    events = (sidecar / "cleanup-events.jsonl").read_text().splitlines()
    assert len(events) == 1
    assert json.loads(events[0])["reason"] == (
        "cleanup_supervision_failed" if cleanup_raises else "offline_unknown"
    )
    rows = (sidecar / "uncleaned-resources.jsonl").read_text().splitlines()
    assert len(rows) == 1
    row = json.loads(rows[0])
    assert row["run_id"] == run_dir.name and row["marker"].startswith("wkg_")
    assert row["manual_review_required"] is True
    # C-15：记相对 data-root 路径，不落含用户目录的绝对路径。
    assert row["ledger_path"] == f"control/{run_dir.name}.ledger.json"
    assert not Path(row["ledger_path"]).is_absolute()
    assert SECRET not in json.dumps(row)


def _freeze_evidence(root: Path, frozen_config: WorkArenaConfig):
    """离线冻结 EnvironmentEvidence 替身，供 workarena_cli 的 check 路径读回。"""
    from web_agent_governance.contracts import ArtifactRef, EnvironmentEvidence

    evidence = EnvironmentEvidence(
        run_id=root.name,
        canonical_task_id=frozen_config.task_name,
        adapter_id=workarena.ADAPTER_ID,
        seed=0,
        fixed_config=frozen_config.fixed_config,
        fixed_config_sha256=frozen_config.fixed_config_sha256,
        source_config_sha256=frozen_config.source_config_sha256,
        instance_host=HOST,
        instance_label=frozen_config.instance_label,
        workarena_version="0.5.3",
        source_files={
            name: ArtifactRef(path=f"{name}.json", sha256=frozen_config.source_config_sha256)
            for name in ("task_config", "task_evaluator", "task_base", "instance")
        },
        setup_status="completed",
        cleanup_status="remote_cleanup_unknown",
        goal=frozen_config.fixed_config.goal,
        initial_sort=["asset_function", "asc"],
        initially_solved=False,
    )
    write_json(root / "environment-evidence.json", evidence.model_dump(mode="json"))
    return evidence


def test_cleanup_unknown_with_acceptance_does_not_latch_batch(tmp_path, config, monkeypatch):
    """：带 acceptance 的 check，cleanup 返回 unknown 时 budget.failed 必须为 False，
    且下一轮仍能启动（不抛 batch_failed）。同时校验 F12 宽限传参口径。"""
    from web_agent_governance.contracts import CleanupEvidence
    from web_agent_governance.runtime import supervisor

    monkeypatch.setattr(workarena, "DEFAULT_ROOT", tmp_path)
    path = acceptance_fixture(tmp_path, monkeypatch)
    resources.private_write(path.parent / "config-probe.json", {"status": "passed"})

    started: list[Path] = []
    graces: list[float | None] = []

    def execute(root, control, attempt, owner, wall, **kwargs):
        started.append(root)
        graces.append(kwargs.get("flush_grace_seconds"))
        ledger_path = Path(workarena.operation(root)["ledger_path"])
        ledger = resources.load_ledger(ledger_path)
        ledger.state, ledger.create_attempted = "own_user_recorded", True
        ledger.user_sysid = ID
        ledger.nonce = str(uuid.uuid4())
        resources.save_ledger(ledger_path, ledger)
        write_json(
            control,
            {
                "run_id": root.name,
                "attempt_id": attempt,
                "nonce": ledger.nonce,
                "stopped": True,
            },
        )
        write_json(root / "check-result.json", {"status": "initialized", "model_calls": 0})
        return supervisor.ExecutionOutcome(0, True, None)

    def cleanup_stub(root, _config, *args):
        result = CleanupEvidence(
            run_id=root.name,
            instance_host=HOST,
            status="remote_cleanup_unknown",
            reason="offline_unknown",
            process_stopped=True,
        )
        write_json(root / "cleanup-summary.json", result.model_dump(mode="json"))
        workarena.environment_update(root, cleanup_status=result.status)
        return result

    monkeypatch.setattr(supervisor, "execute", execute)
    monkeypatch.setattr(workarena, "freeze_environment", _freeze_evidence)
    monkeypatch.setattr(workarena, "supervised_cleanup", cleanup_stub)

    assert workarena.workarena_cli(config, "check", tmp_path, rounds=1, acceptance=path) == 1
    assert resources.load_acceptance(tmp_path, path)[1].failed is False
    # 下一轮仍能启动：不抛 batch_failed，worker 再次被执行、批次仍未熔断。
    assert workarena.workarena_cli(config, "check", tmp_path, rounds=1, acceptance=path) == 1
    assert resources.load_acceptance(tmp_path, path)[1].failed is False
    assert len(started) == 2
    # C-3：workarena.py:2266 显式传与 service.py 同口径的宽限，不退回默认 2s。
    assert graces == [min(30.0, float(config.model.request_timeout_seconds))] * 2


def test_stop_unconfirmed_with_acceptance_does_not_latch_batch(tmp_path, config, monkeypatch):
    """：execute 抛「明确的停止未确认」WorkArenaError 时，batch_guard 对
    停止类异常豁免 fail_batch，带 acceptance 也不熔断整批；绝不伪造 stopped=True。
    （基础设施异常不再走本豁免，另见下一条用例。）"""
    from web_agent_governance.runtime import supervisor

    monkeypatch.setattr(workarena, "DEFAULT_ROOT", tmp_path)
    path = acceptance_fixture(tmp_path, monkeypatch)
    resources.private_write(path.parent / "config-probe.json", {"status": "passed"})

    def execute(*args, **_kwargs):
        # 明确的停止未确认信号；泛化的 RuntimeError 已按  归入基础设施失败。
        raise WorkArenaError("runtime_stop_unconfirmed")

    monkeypatch.setattr(workarena, "freeze_environment", _freeze_evidence)
    monkeypatch.setattr(supervisor, "execute", execute)

    with pytest.raises(WorkArenaError, match="runtime_stop_unconfirmed"):
        workarena.workarena_cli(config, "check", tmp_path, rounds=1, acceptance=path)
    assert resources.load_acceptance(tmp_path, path)[1].failed is False
    # 停止未确认如实写入本次 run 的 unknown 证据，不写 stopped=True。
    run_dir = next((tmp_path / "checks").iterdir())
    summary = json.loads((run_dir / "cleanup-summary.json").read_bytes())
    assert summary["status"] == "remote_cleanup_unknown"
    assert summary["process_stopped"] is False


def test_execution_infrastructure_failure_latches_batch(tmp_path, config, monkeypatch):
    """：execute 抛基础设施异常（OSError/worker 崩溃）时不再被抹成
    runtime_stop_unconfirmed 豁免；保留带类型原因码、单列带类型事件，并由
    batch_guard 触发 fail_batch，budget.failed is True。绝不伪造 stopped=True。"""
    from web_agent_governance.runtime import supervisor

    monkeypatch.setattr(workarena, "DEFAULT_ROOT", tmp_path)
    path = acceptance_fixture(tmp_path, monkeypatch)
    resources.private_write(path.parent / "config-probe.json", {"status": "passed"})

    def execute(*args, **_kwargs):
        raise OSError("offline worker crash")

    monkeypatch.setattr(workarena, "freeze_environment", _freeze_evidence)
    monkeypatch.setattr(supervisor, "execute", execute)

    with pytest.raises(WorkArenaError) as raised:
        workarena.workarena_cli(config, "check", tmp_path, rounds=1, acceptance=path)
    reason = str(raised.value)
    assert reason != "runtime_stop_unconfirmed"
    assert "OSError" in reason
    # 基础设施异常按冻结契约锁存当前批次，执行失败不再被豁免。
    assert resources.load_acceptance(tmp_path, path)[1].failed is True
    run_dir = next((tmp_path / "checks").iterdir())
    summary = json.loads((run_dir / "cleanup-summary.json").read_bytes())
    assert summary["status"] == "remote_cleanup_unknown"
    assert summary["reason"] == reason
    assert summary["process_stopped"] is False
    # 带类型的执行失败事件单列，不与停止未确认混为一类。
    sidecar = tmp_path / "research-state" / run_dir.name
    events = [
        json.loads(line) for line in (sidecar / "cleanup-events.jsonl").read_text().splitlines()
    ]
    typed = [event for event in events if event["event"] == "runtime_execution_failed"]
    assert len(typed) == 1
    assert typed[0]["error_type"] == "OSError"
    assert typed[0]["reason"] == reason


def test_record_cleanup_unknown_write_failure_is_degraded(tmp_path, config, monkeypatch):
    """：侧车不可写时单列 event_write_failed 降级事件并回传失败结论，绝不静默吞。"""
    run_dir = tmp_path / "runs" / "r1"
    run_dir.mkdir(parents=True)
    ledger_path = tmp_path / "control" / "r1.ledger.json"
    ledger, _ = ledger_control("own_user_recorded")
    ledger["run_id"] = "r1"
    resources.private_write(ledger_path, ledger)

    original_append = workarena.append_event

    def failing_append(path, event, **fields):
        if path.name == "event-write-failures.jsonl":
            return original_append(path, event, **fields)
        raise OSError("offline disk full")

    monkeypatch.setattr(workarena, "append_event", failing_append)
    conclusion = workarena.record_cleanup_unknown(run_dir, tmp_path, ledger_path, "offline_unknown")

    assert conclusion["event_write_failed"] is True
    assert conclusion["registered"] is False
    sidecar = tmp_path / "research-state" / "r1"
    lines = (sidecar / "event-write-failures.jsonl").read_text().splitlines()
    events = [json.loads(line) for line in lines]
    assert len(events) == 2
    assert all(item["event"] == "event_write_failed" for item in events)
    assert {item["original_event"] for item in events} == {
        "remote_cleanup_unknown",
        "uncleaned_resource",
    }
    assert not (sidecar / "uncleaned-resources.jsonl").exists()


def test_record_cleanup_unknown_is_idempotent_per_run_and_marker(tmp_path, config):
    """C-14：同一 run_dir 重复调用只登记一条，不重复撑大账本。"""
    run_dir = tmp_path / "runs" / "r1"
    run_dir.mkdir(parents=True)
    ledger_path = tmp_path / "control" / "r1.ledger.json"
    ledger, _ = ledger_control("own_user_recorded")
    ledger["run_id"] = "r1"
    resources.private_write(ledger_path, ledger)

    for _ in range(3):
        workarena.record_cleanup_unknown(run_dir, tmp_path, ledger_path, "offline_unknown")

    sidecar = tmp_path / "research-state" / "r1"
    rows = (sidecar / "uncleaned-resources.jsonl").read_text().splitlines()
    assert len(rows) == 1
    assert json.loads(rows[0])["marker"] == ledger["marker"]


def test_uncleaned_resource_end_to_end_disposal(tmp_path, config):
    """：登记 → load_uncleaned_resources 读回 → 按 marker 清理 → 账本标记已处置。
    全程复用 cleanup_resources 的 marker recovery + DELETE 单次派发 + GET 重试一次。"""
    run_dir = tmp_path / "checks" / "r1"
    run_dir.mkdir(parents=True)
    (tmp_path / "control").mkdir(exist_ok=True)
    ledger_path = tmp_path / "control" / "r1.ledger.json"
    ledger, control = ledger_control("create_attempted")
    ledger["run_id"] = "r1"
    control["run_id"] = "r1"
    resources.private_write(ledger_path, ledger)
    write_json(tmp_path / "control" / "r1.json", control)
    marker = ledger["marker"]

    # 1) 登记未清理账号。
    conclusion = workarena.record_cleanup_unknown(run_dir, tmp_path, ledger_path, "offline_unknown")
    assert conclusion["registered"] is True

    # 2) 读入口读回，ledger_path 为相对 data-root 路径。
    rows = resources.load_uncleaned_resources(tmp_path)
    assert len(rows) == 1
    assert rows[0]["marker"] == marker
    assert rows[0]["ledger_path"] == "control/r1.ledger.json"
    assert not Path(rows[0]["ledger_path"]).is_absolute()
    assert not rows[0].get("disposed")

    # 3) 按 marker 清理：exact_marker_query 两次 → GET user → DELETE 单次 →
    # GET 重试 + 两轮空关联核验，全部走 cleanup_resources 既有删除链。
    transport = Transport(
        [
            (200, {"result": []}),
            (200, {"result": [{"sys_id": ID, "user_name": marker}]}),
            (200, {"result": {"sys_id": ID, "user_name": marker}}),
            (204, {}),
            (404, {}),
            (200, {"result": []}),
            (200, {"result": []}),
            (404, {}),
            (200, {"result": []}),
            (200, {"result": []}),
            (404, {}),
            (200, {"result": []}),
            (200, {"result": []}),
        ]
    )
    result = workarena.cleanup_uncleaned_by_marker(run_dir, config, transport)

    assert result["scanned"] == 1 and result["confirmed"] == 1
    assert result["unresolved"] == 0 and result["marker_mismatch"] == 0
    # 诚信红线：DELETE 单次派发、GET 有重试。
    assert len([call for call in transport.calls if call[0] == "DELETE"]) == 1
    assert len([call for call in transport.calls if call[0] == "GET"]) >= 2

    # 4) 账本标记已处置，且账本状态落为 resource_cleanup_confirmed。
    disposed = resources.load_uncleaned_resources(tmp_path)
    assert len(disposed) == 1 and disposed[0]["disposed"] is True
    assert resources.load_ledger(ledger_path).state == "resource_cleanup_confirmed"


def test_workarena_audit_ledgers_cli_dispatches(tmp_path, monkeypatch, capsys):
    """：workarena-audit-ledgers 子命令真实调用只读审计入口。"""
    import sys

    from web_agent_governance import cli

    control = tmp_path / "control"
    control.mkdir()
    resources.private_write(control / "broken.ledger.json", {"state": "setup_intent"})
    monkeypatch.setattr(
        sys,
        "argv",
        ["wkg", "workarena-audit-ledgers", "--data-root", str(tmp_path)],
    )
    assert cli.main() == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["scanned"] == 1
    assert payload["unresolved"] == ["broken.ledger.json"]


def test_research_run_uncleaned_resource_end_to_end_disposal(tmp_path, config):
    """：research-run（显式 Evidence Store 根 A）登记 → load_uncleaned_resources
    读回 → 按 marker 清理 → disposed 全链路。侧车基准必须统一到 run/control 所在
    的 B（sidecar_dir(control, record) 推导），绝不写到 A 造成「登记写 A、CLI 从
    B 读」的分裂；DELETE 单次派发 + GET 重试仍复用 cleanup_resources 既有链。"""
    B = tmp_path / "workarena"
    A = tmp_path / "evidence-store"
    run_dir = B / "runs" / "r1"
    run_dir.mkdir(parents=True)
    (B / "control").mkdir(parents=True)
    ledger_path = B / "control" / "r1.ledger.json"
    ledger, control = ledger_control("create_attempted")
    ledger["run_id"] = "r1"
    control["run_id"] = "r1"
    resources.private_write(ledger_path, ledger)
    write_json(B / "control" / "r1.json", control)
    marker = ledger["marker"]

    # 1) 模拟 research-run：显式 Evidence Store 根为 A，但登记不得落 A。
    evidence_store = SimpleNamespace(root=A)
    conclusion = workarena.record_cleanup_unknown(
        run_dir, B, ledger_path, "offline_unknown", evidence_store
    )
    assert conclusion["registered"] is True
    assert (B / "research-state" / "r1" / "uncleaned-resources.jsonl").exists()
    assert not (A / "research-state").exists()

    # 2) 读入口从同一基准 B 读回，ledger_path 为相对 B 的路径。
    rows = resources.load_uncleaned_resources(B)
    assert len(rows) == 1
    assert rows[0]["marker"] == marker
    assert rows[0]["ledger_path"] == "control/r1.ledger.json"
    assert not Path(rows[0]["ledger_path"]).is_absolute()

    # 3) 按 marker 清理：marker recovery 两次 → GET user → DELETE 单次 →
    # GET 重试 + 空关联核验，全部走 cleanup_resources 既有删除链。
    transport = Transport(
        [
            (200, {"result": []}),
            (200, {"result": [{"sys_id": ID, "user_name": marker}]}),
            (200, {"result": {"sys_id": ID, "user_name": marker}}),
            (204, {}),
            (404, {}),
            (200, {"result": []}),
            (200, {"result": []}),
            (404, {}),
            (200, {"result": []}),
            (200, {"result": []}),
            (404, {}),
            (200, {"result": []}),
            (200, {"result": []}),
        ]
    )
    result = workarena.cleanup_uncleaned_by_marker(run_dir, config, transport)
    assert result["scanned"] == 1 and result["confirmed"] == 1
    assert result["unresolved"] == 0 and result["not_found"] == 0
    assert len([call for call in transport.calls if call[0] == "DELETE"]) == 1
    assert len([call for call in transport.calls if call[0] == "GET"]) >= 2

    # 4) 账本标记已处置，且账本状态落为 resource_cleanup_confirmed。
    disposed = resources.load_uncleaned_resources(B)
    assert len(disposed) == 1 and disposed[0]["disposed"] is True
    assert resources.load_ledger(ledger_path).state == "resource_cleanup_confirmed"


def test_workarena_cleanup_uncleaned_cli_dispatches_two_data_roots(
    tmp_path, config, monkeypatch, capsys
):
    """/B-13：workarena-cleanup-uncleaned CLI 分发。research-run 登记统一到 B 后：
    --data-root B 能读回并真正清理（rc=0、confirmed=1、disposed）；
    --data-root A（旧的错误根）不再静默返回 0，显式 not_found 返回 1。
    全部登记已处置时重复执行仍返回 0（不误报阻断）。"""
    import sys

    from web_agent_governance import cli

    B = tmp_path / "workarena"
    A = tmp_path / "evidence-store"
    run_dir = B / "runs" / "r1"
    run_dir.mkdir(parents=True)
    (B / "control").mkdir(parents=True)
    ledger_path = B / "control" / "r1.ledger.json"
    ledger, control = ledger_control("own_user_recorded")
    ledger["run_id"] = "r1"
    control["run_id"] = "r1"
    resources.private_write(ledger_path, ledger)
    write_json(B / "control" / "r1.json", control)

    workarena.record_cleanup_unknown(
        run_dir, B, ledger_path, "offline_unknown", SimpleNamespace(root=A)
    )

    # 只替换 HTTP 删除层，保留 cleanup_uncleaned_by_marker 的侧车/control/标记全链。
    def cleanup_stub(_config, _ledger, _control, _transport=None, **_kwargs):
        return {"status": "resource_cleanup_confirmed"}

    monkeypatch.setattr(workarena, "cleanup_resources", cleanup_stub)

    def run_cli(root):
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "wkg",
                "workarena-cleanup-uncleaned",
                "--allow-instance",
                "--config",
                "configs/workarena-sort.json",
                "--data-root",
                str(root),
            ],
        )
        return cli.main(), json.loads(capsys.readouterr().out)

    rc_b, payload_b = run_cli(B)
    assert rc_b == 0
    assert len(payload_b["results"]) == 1
    assert payload_b["results"][0]["confirmed"] == 1
    assert payload_b["results"][0]["unresolved"] == 0
    assert resources.load_uncleaned_resources(B)[0]["disposed"] is True

    rc_a, payload_a = run_cli(A)
    assert rc_a == 1
    assert payload_a["results"][0]["status"] == "not_found"
    assert payload_a["results"][0]["not_found"] == 1
    assert payload_a["results"][0]["unresolved"] == 1

    # 全部已处置后再次执行：确有登记但无需动作，正常完成，不误报阻断。
    rc_clean, payload_clean = run_cli(B)
    assert rc_clean == 0
    assert payload_clean["results"][0]["status"] == "already_disposed"
    assert payload_clean["results"][0]["unresolved"] == 0


def test_uncleaned_marker_reports_not_found_when_ledger_absent(tmp_path, config):
    """：pending=0 / 侧车登记账本缺失时不得返回 unresolved=0 静默成功，
    必须显式 not_found 并置 unresolved，让 CLI 返回 1。"""
    run_dir = tmp_path / "checks" / "r1"
    run_dir.mkdir(parents=True)
    (tmp_path / "control").mkdir(exist_ok=True)
    ledger_path = tmp_path / "control" / "r1.ledger.json"
    ledger, control = ledger_control("own_user_recorded")
    ledger["run_id"] = "r1"
    control["run_id"] = "r1"
    resources.private_write(ledger_path, ledger)
    write_json(tmp_path / "control" / "r1.json", control)

    # 只建 control/ledger，完全不登记残留账号（等价于指错 --data-root）。
    result = workarena.cleanup_uncleaned_by_marker(run_dir, config, Transport([]))
    assert result["scanned"] == 0 and result["confirmed"] == 0
    assert result["not_found"] >= 1
    assert result["unresolved"] >= 1


def test_cleanup_uncleaned_by_marker_requires_stopped_control(tmp_path, config, monkeypatch):
    """B-8：control["stopped"] 非 True 时由显式前置断言拦截，绝不依赖
    cleanup_resources 内部双重前置，也绝不派发任何删除请求。"""
    run_dir = tmp_path / "checks" / "r1"
    run_dir.mkdir(parents=True)
    (tmp_path / "control").mkdir(exist_ok=True)
    ledger_path = tmp_path / "control" / "r1.ledger.json"
    ledger, control = ledger_control("own_user_recorded")
    ledger["run_id"] = "r1"
    control["run_id"] = "r1"
    resources.private_write(ledger_path, ledger)
    control["stopped"] = False
    write_json(tmp_path / "control" / "r1.json", control)
    assert (
        workarena.record_cleanup_unknown(run_dir, tmp_path, ledger_path, "offline_unknown")[
            "registered"
        ]
        is True
    )

    called = []

    def cleanup_spy(*_args, **_kwargs):
        called.append(True)
        return {"status": "resource_cleanup_confirmed"}

    monkeypatch.setattr(workarena, "cleanup_resources", cleanup_spy)
    result = workarena.cleanup_uncleaned_by_marker(run_dir, config, Transport([]))
    assert called == []
    assert result["unresolved"] == 1 and result["confirmed"] == 0
    assert not resources.load_uncleaned_resources(tmp_path)[0].get("disposed")


def test_audit_historical_ledgers_rejects_noncanonical_nonce(tmp_path, config):
    """B-6：resource_cleanup_confirmed 账本 nonce 为 None/非规范 UUID 时，
    审计必须单列 unresolved；补回原准入的 canonical_uuid(parsed.nonce) 校验。"""
    control = tmp_path / "control"
    control.mkdir()
    for run_id, nonce in (("bad-run", None), ("good-run", str(uuid.uuid4()))):
        ledger, ctl = ledger_control("own_user_recorded")
        ledger["run_id"] = run_id
        ledger["state"] = "resource_cleanup_confirmed"
        ledger["nonce"] = nonce
        resources.private_write(control / f"{run_id}.ledger.json", ledger)
        ctl["run_id"] = run_id
        ctl["nonce"] = nonce
        ctl["stopped"] = True
        write_json(control / f"{run_id}.json", ctl)

    result = resources.audit_historical_ledgers(tmp_path)
    assert result["scanned"] == 2
    assert result["unresolved"] == ["bad-run.ledger.json"]


def test_degrade_event_falls_back_to_private_when_sidecar_unwritable(tmp_path, config):
    """B-3：侧车目录整体 chmod 0o500 时，event-write-failures.jsonl 与主账本
    同目录一并不可写；降级事件回落到 run_dir/private/（已被 public_artifact
    排除出 manifest、不写 run_dir 公开产物），结论仍回传，绝不静默吞。"""
    run_dir = tmp_path / "runs" / "r1"
    run_dir.mkdir(parents=True)
    ledger_path = tmp_path / "control" / "r1.ledger.json"
    ledger, _ = ledger_control("own_user_recorded")
    ledger["run_id"] = "r1"
    resources.private_write(ledger_path, ledger)
    sidecar = tmp_path / "research-state" / "r1"
    sidecar.mkdir(parents=True)
    os.chmod(sidecar, 0o500)
    try:
        conclusion = workarena.record_cleanup_unknown(
            run_dir, tmp_path, ledger_path, "offline_unknown"
        )
    finally:
        os.chmod(sidecar, 0o700)

    assert conclusion["event_write_failed"] is True
    assert conclusion["registered"] is False
    fallback = run_dir / "private" / "event-write-failures.jsonl"
    events = [json.loads(line) for line in fallback.read_text().splitlines()]
    assert len(events) == 2
    assert all(event["event"] == "event_write_failed" for event in events)
    assert {event["original_event"] for event in events} == {
        "remote_cleanup_unknown",
        "uncleaned_resource",
    }
    assert public_artifact(Path("private") / "event-write-failures.jsonl") is False
    # 侧车目录里什么都没落盘（降级确实换了介质），run_dir 公开产物未被污染。
    assert not list(sidecar.iterdir())
    assert not (run_dir / "cleanup-summary.json").exists()


@pytest.mark.parametrize("legacy", [False, True])
def test_cleanup_entry_then_manual_recheck_never_renews_preference_deletes(
    tmp_path, config, monkeypatch, legacy
):
    run = tmp_path / "runs/own-run"
    run.mkdir(parents=True)
    control_path = tmp_path / "control/own-run.json"
    ledger_path = tmp_path / "control/own-run.ledger.json"
    ledger, control = ledger_control("own_user_recorded")
    control["run_dir"] = str(run.resolve())
    resources.private_write(ledger_path, ledger)
    write_json(control_path, control)
    check = tmp_path / "checks/cleanup-old"
    check.mkdir(parents=True)
    operation = {
        "mode": "cleanup",
        "source_run_id": run.name,
        "source_run_dir": str(run.resolve()),
        "source_control": str(control_path.resolve()),
        "ledger_path": str(ledger_path.resolve()),
    }
    write_json(check / "operation.json", operation)
    preference = {"sys_id": "1" * 32, "user": ID}
    absent, empty = (404, {}), (200, {"result": []})
    first = Transport(
        [
            absent,
            empty,
            (200, {"result": [preference]}),
            (200, {"result": preference}),
            empty,
            (204, {}),
            RuntimeError("offline"),
        ]
    )
    actual_cleanup = workarena.cleanup_resources
    monkeypatch.setattr(
        workarena,
        "cleanup_resources",
        lambda cfg, data, ctrl, transport=None, **kw: actual_cleanup(
            cfg, data, ctrl, first if transport is None else transport, **kw
        ),
    )
    assert workarena.cleanup_entry(check, config) == 1
    audit = run / "private/cleanup-actions.json"
    assert audit.exists() and sum(call[0] == "DELETE" for call in first.calls) == 1
    if legacy:
        old = check / "private/cleanup-actions.json"
        old.parent.mkdir(exist_ok=True)
        audit.rename(old)
        audit = old
    original = audit.read_bytes()
    workarena.record_cleanup_unknown(run, tmp_path, ledger_path, "offline")
    second = Transport([absent, empty, (200, {"result": [preference]})])
    result = workarena.cleanup_uncleaned_by_marker(run, config, second)
    assert result["unresolved"] == 1 and result["confirmed"] == 0
    assert (
        result["reasons"][0]["reason"]
        == "cleanup_audit_used_readback_unresolved_manual_disposition_required"
    )
    assert not any(call[0] == "DELETE" for call in second.calls)
    assert audit.read_bytes() == original
