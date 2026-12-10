"""WorkArena 的 host、可靠 own 身份及实际 requests transport 边界全离线检查。"""

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from web_agent_governance.contracts import WorkArenaConfig
from web_agent_governance.runtime.workarena import (
    WorkArenaError,
    bounded_request,
    cleanup_resources,
    credentials,
    safe_ui_login,
)

SENTINEL = "UNIQUE_SECRET_SENTINEL_NEVER_PERSIST"
HOST = "https://workarenapublic25.service-now.com"
SYSID = "a" * 32


@pytest.fixture
def config(tmp_path, monkeypatch):
    from web_agent_governance.runtime import workarena

    monkeypatch.setattr(workarena, "DEFAULT_ROOT", tmp_path)
    data = json.loads(Path("configs/workarena-sort.json").read_bytes())
    data["instance_host"] = HOST
    return WorkArenaConfig.model_validate(data)


@pytest.fixture
def credential_env(monkeypatch):
    monkeypatch.setenv("SNOW_INSTANCE_URL", HOST)
    monkeypatch.setenv("SNOW_INSTANCE_UNAME", "sentinel-user")
    monkeypatch.setenv("SNOW_INSTANCE_PWD", SENTINEL)


def ledger_control():
    ledger = dict(
        schema_version=1,
        run_id="own-run",
        attempt_id="00000000-0000-4000-8000-000000000001",
        nonce="00000000-0000-4000-8000-000000000002",
        instance_host=HOST,
        state="own_user_recorded",
        user_sysid=SYSID,
    )
    control = dict(
        run_id="own-run",
        attempt_id="00000000-0000-4000-8000-000000000001",
        nonce="00000000-0000-4000-8000-000000000002",
        stopped=True,
    )
    return ledger, control


class Transport:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        status, body = response
        return SimpleNamespace(
            status_code=status,
            url=url,
            iter_content=lambda chunk_size: [json.dumps(body).encode()],
            close=lambda: None,
        )


@pytest.mark.parametrize(
    "missing", ["SNOW_INSTANCE_URL", "SNOW_INSTANCE_UNAME", "SNOW_INSTANCE_PWD"]
)
def test_partial_credentials_never_random_fallback(config, credential_env, monkeypatch, missing):
    monkeypatch.delenv(missing)
    with pytest.raises(WorkArenaError, match="incomplete") as raised:
        credentials(config)
    assert SENTINEL not in str(raised.value)


def test_credential_host_exact_and_safe_errors(config, credential_env, monkeypatch):
    monkeypatch.setenv("SNOW_INSTANCE_URL", HOST + "/?pwd=" + SENTINEL)
    with pytest.raises(WorkArenaError, match="mismatch") as raised:
        credentials(config)
    assert SENTINEL not in str(raised.value)


@pytest.mark.parametrize(
    "field,value",
    [
        ("nonce", "foreign"),
        ("attempt_id", "foreign"),
        ("run_id", "foreign"),
        ("instance_host", "https://other.service-now.com"),
        ("user_sysid", None),
        ("user_sysid", "../../foreign"),
        ("schema_version", 99),
        ("state", "setup_intent"),
        ("nonce", None),
        ("attempt_id", None),
        ("run_id", ""),
    ],
)
def test_foreign_missing_and_corrupt_ledger_does_not_request(config, field, value):
    ledger, control = ledger_control()
    ledger[field] = value
    transport = Transport([])
    result = cleanup_resources(config, ledger, control, transport)
    assert result["status"] == "remote_cleanup_unknown"
    assert transport.calls == []


def test_cleanup_requires_confirmed_local_stop(config):
    ledger, control = ledger_control()
    control["stopped"] = False
    transport = Transport([])
    assert (
        cleanup_resources(config, ledger, control, transport)["status"] == "remote_cleanup_unknown"
    )
    assert not transport.calls


def test_only_exact_own_user_delete_and_two_rounds(config, credential_env):
    ledger, control = ledger_control()
    transport = Transport(
        [
            (200, {"result": {"sys_id": SYSID}}),
            (204, {}),
            (404, {}),
            (200, {"result": []}),
            (200, {"result": []}),
        ]
    )
    result = cleanup_resources(config, ledger, control, transport)
    assert result["status"] == "resource_cleanup_confirmed"
    assert result["user_absent"] and result["roles_empty"] and result["preferences_empty"]
    deletes = [(method, url) for method, url, _ in transport.calls if method == "DELETE"]
    assert deletes == [("DELETE", HOST + "/api/now/table/sys_user/" + SYSID)]
    for _, url, kwargs in transport.calls:
        assert url.startswith(HOST + "/api/now/table/")
        assert kwargs["allow_redirects"] is False and kwargs["timeout"] == (5, 10)
    related = [kwargs["params"] for _, url, kwargs in transport.calls if not url.endswith(SYSID)]
    assert all(
        row["sysparm_query"] == "user=" + SYSID and row["sysparm_limit"] == "2" for row in related
    )
    assert SENTINEL not in json.dumps(result)


def test_related_residual_is_unknown_without_delete(config, credential_env):
    ledger, control = ledger_control()
    transport = Transport([(404, {}), (200, {"result": [{"sys_id": "b" * 32}]})])
    assert (
        cleanup_resources(config, ledger, control, transport)["status"] == "remote_cleanup_unknown"
    )
    assert not any(method == "DELETE" for method, _, _ in transport.calls)


def test_cleanup_wrong_user_and_slow_error_do_not_leak(config, credential_env):
    ledger, control = ledger_control()
    for response in [(200, {"result": {"sys_id": "b" * 32}}), RuntimeError(SENTINEL)]:
        transport = Transport([response])
        result = cleanup_resources(config, ledger, control, transport)
        assert result["status"] == "remote_cleanup_unknown"
        assert SENTINEL not in json.dumps(result)
        assert len(transport.calls) == 1


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_requests_redirect_never_followed_and_safe_error(status):
    transport = Transport([(status, {"password": SENTINEL})])
    with pytest.raises(WorkArenaError) as raised:
        bounded_request(HOST, ("user", SENTINEL), "GET", "sys_user/" + SYSID, transport=transport)
    assert SENTINEL not in str(raised.value)
    assert len(transport.calls) == 1 and transport.calls[0][2]["allow_redirects"] is False


class Page:
    def __init__(self, destination=HOST, action=HOST + "/login.do", submit_destination=HOST):
        self.url = destination
        self.action = action
        self.submit_destination = submit_destination
        self.context = self
        self.main_frame = object()
        self.filled = []
        self.guard = None

    def route(self, pattern, guard):
        self.guard = guard

    def goto(self, url, *, wait_until, timeout):
        assert wait_until == "domcontentloaded" and timeout == 60000

    def title(self):
        return "Log in | ServiceNow"

    def get_by_label(self, name, **kwargs):
        return self

    def evaluate(self, script):
        return self.action

    def fill(self, value):
        self.filled.append(value)

    def wait_for_function(self, script, *, arg, polling):
        assert arg == HOST and polling == 100
        assert "document.readyState" not in script
        assert "location.origin" in script and "getClientRects" in script

    def get_by_role(self, *args, **kwargs):
        return self

    def click(self):
        route = SimpleNamespace(
            request=SimpleNamespace(
                url=self.submit_destination,
                is_navigation_request=lambda: True,
                frame=self.main_frame,
            ),
            abort=lambda: None,
            continue_=lambda: None,
        )
        self.guard(route)
        self.url = self.submit_destination


@pytest.mark.parametrize(
    "page", [Page(destination="https://evil.test"), Page(action="https://evil.test/login")]
)
def test_login_host_checked_before_fill(page):
    with pytest.raises(WorkArenaError) as raised:
        safe_ui_login(SimpleNamespace(snow_credentials=("user", SENTINEL)), page, HOST)
    assert page.filled == [] and SENTINEL not in str(raised.value)


def test_login_route_blocks_cross_host_before_submission():
    page = Page(submit_destination="https://evil.test")
    with pytest.raises(WorkArenaError) as raised:
        safe_ui_login(SimpleNamespace(snow_credentials=("user", SENTINEL)), page, HOST)
    assert page.guard is not None and SENTINEL not in str(raised.value)


def test_login_success_uses_form_and_retains_host_guard():
    page = Page()
    safe_ui_login(SimpleNamespace(snow_credentials=("user", SENTINEL)), page, HOST)
    assert page.filled == ["user", SENTINEL] and page.guard is not None


def test_setup_intent_atomic_binding_and_no_credentials(
    tmp_path, config, credential_env, monkeypatch
):
    from web_agent_governance.evidence.export import write_json
    from web_agent_governance.runtime import workarena
    from web_agent_governance.runtime.workarena_resources import new_ledger, save_ledger

    ledger_path = tmp_path / "control" / "own.ledger.json"
    attempt = "00000000-0000-4000-8000-000000000001"
    nonce = "00000000-0000-4000-8000-000000000002"
    initial = new_ledger(tmp_path.name, attempt, None, os.environ["SNOW_INSTANCE_UNAME"])
    save_ledger(ledger_path, initial)
    write_json(tmp_path / "resolved_config.json", config.model_dump(mode="json"))
    write_json(
        tmp_path / "operation.json", {"attempt_id": attempt, "ledger_path": str(ledger_path)}
    )
    monkeypatch.setenv("WKG_RUN_ATTEMPT_ID", nonce)
    monkeypatch.setattr(workarena, "environment_update", lambda *args, **kwargs: None)
    workarena.setup_intent(tmp_path)
    ledger = json.loads(ledger_path.read_bytes())
    assert ledger["nonce"] == nonce and ledger["marker"] == initial.marker
    assert ledger["state"] == "setup_intent" and not ledger["create_attempted"]
    assert ledger_path.stat().st_mode & 0o777 == 0o600
    assert ledger_path.parent.stat().st_mode & 0o777 == 0o700
    assert SENTINEL.encode() not in ledger_path.read_bytes()
    assert not list(tmp_path.rglob("*.tmp"))


def test_adapter_records_reliable_id_before_login_and_never_base_start(
    tmp_path, config, credential_env, monkeypatch
):
    import sys

    from web_agent_governance.evidence.export import write_json
    from web_agent_governance.runtime import workarena

    ledger_path = tmp_path / "own.ledger.json"
    from web_agent_governance.runtime.workarena_resources import new_ledger, save_ledger

    attempt = "00000000-0000-4000-8000-000000000001"
    nonce = "00000000-0000-4000-8000-000000000002"
    ledger = new_ledger(tmp_path.name, attempt, nonce, os.environ["SNOW_INSTANCE_UNAME"])
    ledger.state, ledger.create_attempted, ledger.user_sysid = "own_user_recorded", True, SYSID
    save_ledger(ledger_path, ledger)
    write_json(
        tmp_path / "operation.json", {"ledger_path": str(ledger_path), "attempt_id": attempt}
    )
    monkeypatch.setenv("WKG_RUN_ATTEMPT_ID", nonce)
    monkeypatch.setattr(workarena, "verify_locked_helpers", lambda *args: None)
    calls = []

    class Base:
        def __init__(self, seed, instance, fixed_config):
            self.instance, self.config = instance, fixed_config
            self.start_url = HOST + "/asset-list"
            self._base_user_sysid = SYSID
            self._base_user_name = ledger.marker

        def start(self, page):
            pytest.fail("Adapter must not call credential-bearing upstream start")

        def _wait_for_ready(self, page):
            calls.append("ready")

        def _extract_list_info(self, page):
            calls.append("list")
            return {"js_selector": "list"}

    monkeypatch.setitem(
        sys.modules,
        "browsergym.workarena.instance",
        SimpleNamespace(
            SNowInstance=lambda **kwargs: SimpleNamespace(
                snow_credentials=kwargs["snow_credentials"]
            )
        ),
    )
    monkeypatch.setitem(
        sys.modules, "browsergym.workarena.tasks.list", SimpleNamespace(SortAssetListTask=Base)
    )

    def login(instance, page, host, stage):
        assert json.loads(ledger_path.read_bytes())["user_sysid"] == SYSID
        calls.append("login")

    monkeypatch.setattr(workarena, "safe_ui_login", login)
    monkeypatch.setattr(workarena, "safe_release", lambda page, host: {})
    changes = {}
    monkeypatch.setattr(
        workarena, "environment_update", lambda root, **kwargs: changes.update(kwargs)
    )
    page = SimpleNamespace(
        goto=lambda url, **kwargs: calls.append(("goto", kwargs)),
        evaluate=lambda script: "asset_function" if "getOrderBy" in script else "asc",
        context=SimpleNamespace(browser=SimpleNamespace(version="test-build")),
    )
    adapter = workarena.task_adapter(tmp_path, config)
    adapter(seed=0).start(page)
    assert calls == ["login", ("goto", {"wait_until": "domcontentloaded"}), "ready", "list"]
    assert changes["initial_sort"] == ["asset_function", "asc"]
    assert changes["setup_status"] == "completed" and changes["initially_solved"] is False
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert SENTINEL.encode() not in path.read_bytes()

    from web_agent_governance.runtime.workarena_initialization import InitializationBudget

    def timeout_start(self, page):
        workarena.task_stage(tmp_path, "list_navigate")
        raise TimeoutError(SENTINEL)

    monkeypatch.setattr(adapter, "_safe_start", timeout_start)
    page.set_default_timeout = lambda _: None
    budget = InitializationBudget(tmp_path, HOST, attempt, nonce, "p2q")
    budget.page = page
    with pytest.raises(workarena.WorkArenaError, match="list_navigate_failed_TimeoutError"):
        budget.run(lambda: adapter(seed=0).start(page), lambda: page)
    assert budget.evidence.phases[-1].reason == "timeout"
    assert budget.evidence.selector_restored
    assert SENTINEL not in (tmp_path / "private/initialization.json").read_text()


def test_zero_model_path_reset_validate_close_without_agent(tmp_path, config, monkeypatch):
    import sys

    from web_agent_governance.runtime import workarena

    calls = []

    class Env:
        def __init__(self, **kwargs):
            assert kwargs["record_video_dir"] is None and kwargs["pw_context_kwargs"] == {}
            self.task = SimpleNamespace(validate=lambda page, chat: (0, False, "", {}))
            self.page = None

        def reset(self, seed):
            calls.append("reset")
            return {"chat_messages": ()}, {}

        def close(self):
            calls.append("close")

    monkeypatch.setitem(sys.modules, "browsergym.core.env", SimpleNamespace(BrowserEnv=Env))
    monkeypatch.setattr(workarena, "task_adapter", lambda root, config: object())
    assert workarena.zero_model_check(tmp_path, config) == 0
    assert calls == ["reset", "close"]
    result = json.loads((tmp_path / "check-result.json").read_bytes())
    assert result["model_calls"] == 0 and result["status"] == "initialized"


def test_unknown_ledger_blocks_next_workarena_without_start(
    tmp_path, config, credential_env, monkeypatch
):
    """新语义：历史未确认账本不再是准入硬门禁，改由只读审计单列 unresolved；
    run 必须能越过准入段真正启动 worker（不再抛 unresolved_setup_ledger）。"""
    from web_agent_governance.contracts import ArtifactRef, EnvironmentEvidence
    from web_agent_governance.evidence.export import write_json
    from web_agent_governance.runtime import supervisor, workarena
    from web_agent_governance.runtime.workarena_resources import audit_historical_ledgers

    write_json(
        tmp_path / "control" / "old.ledger.json", {"state": "setup_intent", "user_sysid": None}
    )

    # 未确认/损坏的历史账本只被单列，不再抛阻断、不写盘改账本。
    audit = audit_historical_ledgers(tmp_path)
    assert audit["scanned"] == 1
    assert "old.ledger.json" in audit["unresolved"]

    def freeze(root, frozen_config):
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

    started = []

    def execute(*args, **_kwargs):
        started.append(args[0])
        # 只有「明确的停止未确认」信号才归入 runtime_stop_unconfirmed；
        # 泛化的 worker 崩溃已按基础设施失败单独分流并触发 fail_batch。
        raise WorkArenaError("runtime_stop_unconfirmed")

    monkeypatch.setattr(workarena, "freeze_environment", freeze)
    monkeypatch.setattr(supervisor, "execute", execute)

    # 越过准入段：异常来自 worker 执行段（明确的停止未确认信号），
    # 不再是历史上的 unresolved_setup_ledger 准入门禁。
    with pytest.raises(WorkArenaError) as raised:
        workarena.workarena_cli(config, "check", tmp_path, rounds=1)
    assert str(raised.value) == "runtime_stop_unconfirmed"
    assert "unresolved_setup_ledger" not in str(raised.value)
    assert len(started) == 1
    assert (tmp_path / "checks").exists()


def test_cleanup_supervisor_60_wall_and_separate_directory(tmp_path, config, monkeypatch):
    from web_agent_governance.evidence.export import write_json
    from web_agent_governance.runtime import supervisor, workarena

    original = tmp_path / "runs" / "original"
    original.mkdir(parents=True)
    write_json(original / "runner-provenance.json", {"sentinel": "original"})
    before = (original / "runner-provenance.json").read_bytes()
    captured = []

    def execute(directory, control, attempt, owner, wall, **_kwargs):
        captured.append((directory, control, owner, wall))
        assert directory != original and "checks" in directory.parts
        return supervisor.ExecutionOutcome(1, True, "budget_exceeded")

    monkeypatch.setattr(supervisor, "execute", execute)
    monkeypatch.setattr(workarena, "environment_update", lambda *args, **kwargs: None)
    result = workarena.supervised_cleanup(
        original, config, tmp_path / "control.json", tmp_path, tmp_path / "ledger.json"
    )
    assert captured[0][3] == 60
    assert result.status == "remote_cleanup_unknown" and result.reason == "budget_exceeded"
    assert (original / "runner-provenance.json").read_bytes() == before


def test_null_nonce_on_both_ledger_and_control_cannot_authorize_cleanup(config):
    ledger, control = ledger_control()
    ledger["nonce"] = control["nonce"] = None
    transport = Transport([])
    assert (
        cleanup_resources(config, ledger, control, transport)["status"] == "remote_cleanup_unknown"
    )
    assert not transport.calls


def test_safe_release_only_extracts_public_name_tag():
    from web_agent_governance.runtime.workarena import safe_release

    navigations = []
    page = SimpleNamespace(
        url=HOST + "/stats.do",
        goto=lambda url, **kwargs: navigations.append((url, kwargs)),
        content=lambda: (
            "build name: xanadu<br>build tag: glide-xanadu-01<br>connected to cluster node: internal-node<br>build date: 2026-01-01"
        ),
    )
    assert safe_release(page, HOST) == {"release_name": "xanadu", "release_tag": "glide-xanadu-01"}
    assert navigations == [(HOST + "/stats.do", {"wait_until": "domcontentloaded"})]
    page.url = "https://evil.test/stats.do"
    assert safe_release(page, HOST) == {"release_name": None, "release_tag": None}


def test_recovery_failure_still_runs_independent_cleanup(
    tmp_path, config, credential_env, monkeypatch
):
    from web_agent_governance.contracts import ArtifactRef, CleanupEvidence, EnvironmentEvidence
    from web_agent_governance.evidence import export
    from web_agent_governance.runtime import runner, supervisor, workarena

    frozen = {
        "instance_host": config.instance_host,
        "seed": 0,
        "fixed_config_sha256": config.fixed_config_sha256,
        "source_config_sha256": config.source_config_sha256,
    }
    export.write_json(
        tmp_path / "control" / "preflight.json", {"status": "consistent", "case": frozen}
    )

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
            setup_status="unknown",
            cleanup_status="remote_cleanup_unknown",
        )
        export.write_json(root / "environment-evidence.json", evidence.model_dump(mode="json"))
        return evidence

    monkeypatch.setattr(workarena, "freeze_environment", freeze)
    monkeypatch.setattr(
        supervisor, "execute", lambda *args, **_kwargs: supervisor.ExecutionOutcome(1, True, None)
    )
    monkeypatch.setattr(
        runner, "recover_result", lambda *args: (_ for _ in ()).throw(RuntimeError(SENTINEL))
    )
    cleaned = []

    def cleanup(root, config, control, data_root, ledger, *_args):
        cleaned.append(root)
        from web_agent_governance.runtime.workarena_resources import load_ledger, save_ledger

        item = load_ledger(ledger)
        item.state, item.create_attempted, item.user_sysid = "own_user_recorded", True, SYSID
        save_ledger(ledger, item)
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
        export.write_json(root / "cleanup-summary.json", result.model_dump(mode="json"))
        workarena.environment_update(root, cleanup_status=result.status)
        return result

    monkeypatch.setattr(workarena, "supervised_cleanup", cleanup)
    monkeypatch.setattr(
        export,
        "publish_episode",
        lambda *args: SimpleNamespace(status="error", integrity=SimpleNamespace(status="valid")),
    )
    assert workarena.workarena_cli(config, "run", tmp_path) == 1
    assert len(cleaned) == 1 and (cleaned[0] / "result-recovery-error.json").exists()
    assert SENTINEL.encode() not in (cleaned[0] / "result-recovery-error.json").read_bytes()


def test_external_asset_abort_is_not_fatal_main_navigation_is():
    aborted = []

    class AssetsPage(Page):
        def goto(self, url, *, wait_until, timeout):
            assert wait_until == "domcontentloaded" and timeout == 60000
            route = SimpleNamespace(
                request=SimpleNamespace(
                    url="https://cdn.evil.test/font.woff", is_navigation_request=lambda: False
                ),
                abort=lambda: aborted.append(True),
                continue_=lambda: pytest.fail("must abort cross-host asset"),
            )
            self.guard(route)

    page = AssetsPage()
    safe_ui_login(SimpleNamespace(snow_credentials=("user", SENTINEL)), page, HOST)
    assert aborted == [True]
    assert page.filled == ["user", SENTINEL]
    fatal = Page(submit_destination="https://evil.test")
    with pytest.raises(WorkArenaError, match="login_host_rejected"):
        safe_ui_login(SimpleNamespace(snow_credentials=("user", SENTINEL)), fatal, HOST)


@pytest.mark.parametrize(
    "error,reason",
    [
        (WorkArenaError("login_form_host_rejected"), "login_form_host_rejected"),
        (TimeoutError(SENTINEL), "form_failed_TimeoutError"),
    ],
)
def test_check_preserves_safe_reason_phase_without_upstream_message(
    tmp_path, config, monkeypatch, error, reason
):
    import sys

    from web_agent_governance.runtime import workarena

    class Env:
        def __init__(self, **kwargs):
            pass

        def reset(self, seed):
            workarena.task_stage(tmp_path, "form")
            raise error

        def close(self):
            pass

    monkeypatch.setitem(sys.modules, "browsergym.core.env", SimpleNamespace(BrowserEnv=Env))
    monkeypatch.setattr(workarena, "task_adapter", lambda *args: object())
    assert workarena.zero_model_check(tmp_path, config) == 1
    result = json.loads((tmp_path / "check-result.json").read_bytes())
    assert result["reason"] == reason and result["phase"] == "form"
    assert SENTINEL not in json.dumps(result)


def test_single_check_invalidates_prior_proof_and_never_authorizes_run(
    tmp_path, config, credential_env, monkeypatch
):
    from web_agent_governance.contracts import ArtifactRef, CleanupEvidence, EnvironmentEvidence
    from web_agent_governance.evidence.export import write_json
    from web_agent_governance.runtime import supervisor, workarena

    write_json(tmp_path / "control" / "preflight.json", {"status": "consistent", "case": "old"})
    checks = []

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
            initially_solved=False,
            goal=config.fixed_config.goal,
            initial_sort=["asset_function", "asc"],
        )
        write_json(root / "environment-evidence.json", evidence.model_dump(mode="json"))
        return evidence

    def execute(root, *args, **_kwargs):
        checks.append(root)
        from web_agent_governance.runtime.workarena_resources import load_ledger, save_ledger

        data = json.loads((root / "operation.json").read_bytes())
        path = Path(data["ledger_path"])
        ledger = load_ledger(path)
        ledger.state, ledger.create_attempted, ledger.user_sysid = "own_user_recorded", True, SYSID
        ledger.nonce = "00000000-0000-4000-8000-000000000002"
        write_json(
            args[0],
            {
                "run_id": root.name,
                "attempt_id": ledger.attempt_id,
                "nonce": ledger.nonce,
                "stopped": True,
            },
        )
        save_ledger(path, ledger)
        write_json(root / "check-result.json", {"status": "initialized", "model_calls": 0})
        return supervisor.ExecutionOutcome(0, True, None)

    def cleanup(root, *args):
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

    monkeypatch.setattr(workarena, "freeze_environment", freeze)
    monkeypatch.setattr(supervisor, "execute", execute)
    monkeypatch.setattr(workarena, "supervised_cleanup", cleanup)
    assert workarena.workarena_cli(config, "check", tmp_path, rounds=1) == 0
    assert len(checks) == 1
    assert (
        json.loads((tmp_path / "control" / "preflight.json").read_bytes())["status"]
        == "not_checked"
    )
    assert json.loads((checks[0] / "repeatability.json").read_bytes())["status"] == "not_checked"
    with pytest.raises(WorkArenaError, match="matching_two_checks_required"):
        workarena.workarena_cli(config, "run", tmp_path)
    assert len(checks) == 1


def test_fake_requests_transport_does_not_require_runtime_dependency(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "requests", None)
    transport = Transport([(200, {"result": []})])
    assert (
        bounded_request(HOST, ("user", SENTINEL), "GET", "sys_user_has_role", transport=transport)
        == []
    )


def test_failure_origin_only_keeps_enumerated_function_name():
    from web_agent_governance.runtime.workarena import safe_origin, safe_reason

    def table_api_call():
        raise ConnectionError(SENTINEL)

    try:
        table_api_call()
    except ConnectionError as error:
        assert safe_origin(error) == "table_api_call"
        assert safe_reason(error, "setup") == "setup_failed_ConnectionError"
        assert SENTINEL not in safe_reason(error, "setup")


@pytest.mark.parametrize("primary_stopped", [True, False])
def test_lock_holder_tracks_cleanup_only_after_primary_stopped(
    tmp_path, config, credential_env, monkeypatch, primary_stopped
):
    from web_agent_governance.contracts import ArtifactRef, CleanupEvidence, EnvironmentEvidence
    from web_agent_governance.evidence import export
    from web_agent_governance.runtime import runner, supervisor, workarena

    export.write_json(
        tmp_path / "control/preflight.json",
        {
            "status": "consistent",
            "case": {
                "instance_host": config.instance_host,
                "seed": 0,
                "fixed_config_sha256": config.fixed_config_sha256,
                "source_config_sha256": config.source_config_sha256,
            },
        },
    )

    def freeze(root, cfg):
        evidence = EnvironmentEvidence(
            run_id=root.name,
            canonical_task_id=cfg.task_name,
            adapter_id=workarena.ADAPTER_ID,
            seed=0,
            fixed_config=cfg.fixed_config,
            fixed_config_sha256=cfg.fixed_config_sha256,
            source_config_sha256=cfg.source_config_sha256,
            instance_host=HOST,
            instance_label=cfg.instance_label,
            workarena_version="0.5.3",
            source_files={
                name: ArtifactRef(path=f"{name}.json", sha256=cfg.source_config_sha256)
                for name in ("task_config", "task_evaluator", "task_base", "instance")
            },
            setup_status="unknown",
            cleanup_status="remote_cleanup_unknown",
        )
        export.write_json(root / "environment-evidence.json", evidence.model_dump(mode="json"))
        return evidence

    captured = []
    monkeypatch.setattr(workarena, "freeze_environment", freeze)
    monkeypatch.setattr(
        supervisor,
        "execute",
        lambda *_a, **_k: supervisor.ExecutionOutcome(1, primary_stopped, None),
    )
    monkeypatch.setattr(runner, "recover_result", lambda *_: None)
    monkeypatch.setattr(
        export,
        "publish_episode",
        lambda *_: SimpleNamespace(status="error", integrity=SimpleNamespace(status="valid")),
    )

    def cleanup(root, cfg, control, data_root, ledger, lock_fd, record_holder):
        captured.append(root.name)
        record_holder("cleanup-offline")
        return CleanupEvidence(
            run_id=root.name,
            instance_host=cfg.instance_host,
            status="remote_cleanup_unknown",
            reason="cleanup_stop_unconfirmed",
            process_stopped=True,
        )

    monkeypatch.setattr(workarena, "supervised_cleanup", cleanup)
    assert workarena.workarena_cli(config, "run", tmp_path) == 1
    holder = json.loads((tmp_path / "control/instance.lock").read_text())
    if primary_stopped:
        assert len(captured) == 1 and holder["run_id"] == "cleanup-offline"
    else:
        assert not captured and holder["run_id"] != "cleanup-offline"
        assert holder["control"].endswith(holder["run_id"] + ".json")
