"""真正锁定 wheel helper 通过离线 transport 验证；不触达实例。"""

import json
import os
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from web_agent_governance.contracts import WorkArenaConfig
from web_agent_governance.evidence.export import write_json
from web_agent_governance.runtime import workarena
from web_agent_governance.runtime.workarena_resources import load_ledger, new_ledger, save_ledger

pytestmark = pytest.mark.skipif(os.environ.get("WKG_TEST_RUNTIME") != "1", reason="Runtime opt in")
HOST = workarena.APPROVED_HOST
ID = "a" * 32
SECRET = "PASSWORD_SENTINEL_NEVER_LOG"


class WheelTransport:
    def __init__(self, ledger_path, fail=None):
        self.ledger_path, self.fail = ledger_path, fail
        self.calls, self.created, self.polls = [], {}, 0

    def request(self, method, url, **kwargs):
        table = url.split("/api/now/table/", 1)[1]
        self.calls.append((method, table, kwargs))
        params = kwargs.get("params") or {}
        data = kwargs.get("json") or {}
        result = []
        if method == "POST":
            if self.ledger_path is not None:
                assert load_ledger(self.ledger_path).create_attempted
                assert self.ledger_path.stat().st_mode & 0o777 == 0o600
            sysid = {
                "sys_user": ID,
                "sys_user_has_role": "c" * 32,
                "sys_user_preference": "d" * 32,
            }[table]
            record = data | {"sys_id": sysid}
            if table == "sys_user" and self.fail == "wrong_username":
                record["user_name"] = "foreign-user"
            if "system" in record:
                record["system"] = str(record["system"]).lower()
            self.created[table] = record
            result = record
            if self.fail == "post_response_lost" and table == "sys_user":
                raise ConnectionError(SECRET)
        elif method == "DELETE":
            if self.fail == "delete_response_lost":
                raise ConnectionError(SECRET)
            result = {}
        elif params.get("sysparm_query", "").startswith("sys_id="):
            self.polls += 1
            result = [self.created[table]]
            if self.fail == "sixth_poll" and self.polls < 6:
                result = []
        elif table == "sys_user" and params.get("sysparm_query", "").startswith("user_name="):
            result = (
                [{"sys_id": ID, "user_name": load_ledger(self.ledger_path).marker}]
                if self.fail == "marker_collision"
                else []
            )
        elif table == "sys_user_role":
            if self.fail == "role_after_create":
                raise ConnectionError(SECRET)
            result = [{"sys_id": "e" * 32}]
        elif table == "m2m_theme_style":
            result = [
                {"theme.name": "WorkArena", "style.sys_id": "f" * 32},
                {"theme.name": "WorkArena", "style.sys_id": "1" * 32},
            ]
        elif table == "sys_user_preference":
            result = []
        else:
            pytest.fail(f"Unexpected offline request {method} {table}")
        raw = json.dumps({"result": result}).encode()
        return SimpleNamespace(
            status_code=200,
            url=url,
            json=lambda: {"result": result},
            raise_for_status=lambda: None,
            iter_content=lambda chunk_size: [raw],
            close=lambda: None,
        )


class Page:
    def __init__(self):
        self.context = self
        self.trace = []
        self.scripts = []

    def set_default_timeout(self, value):
        self.trace.append(("timeout", value))

    def add_init_script(self, script=None, **kwargs):
        self.scripts.append((script, kwargs))
        self.trace.append(("script", len(self.scripts)))


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    import requests
    from browsergym.workarena import instance
    from browsergym.workarena.api import user, utils

    config = WorkArenaConfig.model_validate_json(Path("configs/workarena-sort.json").read_bytes())
    for key, value in {
        "SNOW_INSTANCE_URL": HOST,
        "SNOW_INSTANCE_UNAME": "approved-user",
        "SNOW_INSTANCE_PWD": SECRET,
    }.items():
        monkeypatch.setenv(key, value)
    nonce, attempt = str(uuid.uuid4()), str(uuid.uuid4())
    monkeypatch.setenv("WKG_RUN_ATTEMPT_ID", nonce)
    ledger_path = tmp_path / "own.ledger.json"
    save_ledger(ledger_path, new_ledger(tmp_path.name, attempt, nonce, "approved-user"))
    write_json(
        tmp_path / "operation.json", {"ledger_path": str(ledger_path), "attempt_id": attempt}
    )
    monkeypatch.setattr(
        instance,
        "SNowInstance",
        lambda **kw: SimpleNamespace(
            snow_url=kw["snow_url"], snow_credentials=kw["snow_credentials"]
        ),
    )
    monkeypatch.setattr(utils, "sleep", lambda _: None)
    monkeypatch.setattr(
        user, "fake", SimpleNamespace(first_name=lambda: "First", last_name=lambda: "Last")
    )
    transport = WheelTransport(ledger_path)
    monkeypatch.setattr(requests, "request", transport.request)
    return config, ledger_path, transport, requests


def observe_task(task, page):
    original = task.setup_goal

    def goal(**kwargs):
        page.trace.append(("goal", task.unique_id))
        return original(**kwargs)

    task.setup_goal = goal
    task.start = lambda page: page.trace.append(("start", task.task_is_setup))


def test_real_helper_and_native_lifecycle_rng_goal_scripts_order(fixture, tmp_path, monkeypatch):
    from browsergym.workarena.tasks.list import SortAssetListTask

    config, ledger_path, transport, requests = fixture
    adapter = workarena.task_adapter(tmp_path, config)(seed=0)
    before_uuid = adapter.unique_id
    page = Page()
    observe_task(adapter, page)
    result = adapter.setup(page)
    assert result == (config.fixed_config.goal, {})
    assert adapter.unique_id != before_uuid and adapter.task_is_setup
    assert [r[0] for r in page.trace] == [
        "timeout",
        "goal",
        "script",
        "script",
        "script",
        "script",
        "start",
    ]
    assert page.trace[-1] == ("start", False)
    ledger = load_ledger(ledger_path)
    assert ledger.state == "own_user_recorded" and adapter._base_user_name == ledger.marker
    assert adapter.instance.snow_credentials[0] == ledger.marker
    assert adapter._base_initial_instance.snow_credentials == ("approved-user", SECRET)
    assert adapter.instance is not adapter._base_initial_instance
    posts = [(method, table) for method, table, _ in transport.calls if method == "POST"]
    assert posts == [
        ("POST", "sys_user"),
        ("POST", "sys_user_has_role"),
        ("POST", "sys_user_preference"),
    ]
    assert transport.calls[0][0:2] == ("GET", "sys_user")
    assert transport.calls[0][2]["params"]["sysparm_query"] == "user_name=" + ledger.marker
    assert transport.calls[1][2]["json"]["user_name"] == ledger.marker
    assert len([m for m, t, _ in transport.calls if m == "POST" and t == "sys_user"]) == 1
    # 真正原生 base.setup/create_user 做独立对照；只允许 username/账本差异。
    native_transport = WheelTransport(None)
    monkeypatch.setattr(requests, "request", native_transport.request)
    native = SortAssetListTask(
        seed=0,
        instance=SimpleNamespace(snow_url=HOST, snow_credentials=("approved-user", SECRET)),
        fixed_config=config.fixed_config.model_dump(mode="json"),
    )
    native_page = Page()
    observe_task(native, native_page)
    native_result = native.setup(native_page)
    assert result == native_result
    assert page.scripts == native_page.scripts
    assert [r[0] for r in page.trace] == [r[0] for r in native_page.trace]
    a, b = adapter.random.get_state(), native.random.get_state()
    assert a[0] == b[0] and (a[1] == b[1]).all() and a[2:] == b[2:]
    assert adapter.config == native.config and adapter.sort_fields == native.sort_fields
    assert adapter.sort_dirs == native.sort_dirs
    assert [(m, t) for m, t, _ in transport.calls[1:]] == [
        (m, t) for m, t, _ in native_transport.calls
    ]
    assert adapter.validate.__func__ is native.validate.__func__
    monkeypatch.setattr(requests, "request", transport.request)
    adapter.teardown()
    adapter.teardown()
    assert [(m, t) for m, t, _ in transport.calls if m == "DELETE"] == [
        ("DELETE", "sys_user/" + ID)
    ]
    with pytest.raises(workarena.WorkArenaError, match="reentry"):
        adapter.setup(page)
    assert load_ledger(ledger_path).native_teardown_attempted


def test_real_native_and_adapter_do_start_false_no_create_same_rng(fixture, tmp_path):
    from browsergym.workarena.tasks.list import SortAssetListTask

    config, ledger_path, transport, _ = fixture
    task = workarena.task_adapter(tmp_path, config)(seed=0)
    native = SortAssetListTask(
        seed=0,
        instance=SimpleNamespace(snow_url=HOST, snow_credentials=("approved-user", SECRET)),
        fixed_config=config.fixed_config.model_dump(mode="json"),
    )
    page, native_page = Page(), Page()
    observe_task(task, page)
    observe_task(native, native_page)
    assert task.setup(page, do_start=False) == native.setup(native_page, do_start=False)
    assert page.scripts == native_page.scripts
    assert not transport.calls and not task.delete_user_on_teardown
    assert task.instance.snow_credentials == ("approved-user", SECRET)
    assert not load_ledger(ledger_path).create_attempted
    assert (task.random.get_state()[1] == native.random.get_state()[1]).all()
    task.teardown()
    assert not transport.calls


@pytest.mark.parametrize("failure", ["role_after_create", "post_response_lost", "sixth_poll"])
def test_partial_real_helper_single_create_no_unreliable_native_delete(fixture, tmp_path, failure):
    config, ledger_path, transport, _ = fixture
    transport.fail = failure
    task = workarena.task_adapter(tmp_path, config)(seed=0)
    with pytest.raises(workarena.WorkArenaError) as raised:
        task.setup(Page())
    assert SECRET not in str(raised.value)
    assert not task.task_is_setup and not task.delete_user_on_teardown
    assert not hasattr(task, "_base_user_sysid")
    assert load_ledger(ledger_path).state == "create_attempted"
    task.teardown()
    task.teardown()
    assert len([1 for m, t, _ in transport.calls if m == "POST" and t == "sys_user"]) == 1
    assert not [1 for m, _, _ in transport.calls if m == "DELETE"]
    if failure == "sixth_poll":
        assert transport.polls == 6 and "sys_user" in transport.created
    for path in tmp_path.rglob("*.json"):
        assert SECRET not in path.read_text()


def test_attempt_fsync_failure_prevents_post_and_teardown(fixture, tmp_path, monkeypatch):
    config, _, transport, _ = fixture
    task = workarena.task_adapter(tmp_path, config)(seed=0)
    monkeypatch.setattr(
        workarena, "save_ledger", lambda *args: (_ for _ in ()).throw(OSError(SECRET))
    )
    with pytest.raises(workarena.WorkArenaError):
        task.setup(Page())
    task.teardown()
    assert [m for m, _, _ in transport.calls] == ["GET"]


def test_valid_return_not_assigned_when_record_fsync_fails(fixture, tmp_path, monkeypatch):
    config, _, transport, _ = fixture
    task = workarena.task_adapter(tmp_path, config)(seed=0)
    original = workarena.save_ledger

    def fail_after_create(path, ledger):
        if ledger.state == "own_user_recorded":
            raise OSError(SECRET)
        original(path, ledger)

    monkeypatch.setattr(workarena, "save_ledger", fail_after_create)
    with pytest.raises(workarena.WorkArenaError):
        task.setup(Page())
    assert not hasattr(task, "_base_user_sysid")
    task.teardown()
    assert not [m for m, _, _ in transport.calls if m == "DELETE"]


def test_native_delete_response_lost_is_not_retried(fixture, tmp_path):
    config, _, transport, _ = fixture
    task = workarena.task_adapter(tmp_path, config)(seed=0)
    page = Page()
    observe_task(task, page)
    task.setup(page)
    transport.fail = "delete_response_lost"
    with pytest.raises(workarena.WorkArenaError, match="teardown_failed"):
        task.teardown()
    task.teardown()
    assert [(m, t) for m, t, _ in transport.calls if m == "DELETE"] == [
        ("DELETE", "sys_user/" + ID)
    ]


def test_locked_helper_drift_rejected_before_instance(fixture, tmp_path, monkeypatch):
    config, _, transport, _ = fixture
    monkeypatch.setattr(
        workarena, "LOCKED_HELPERS", workarena.LOCKED_HELPERS | {"api/user.py": "0" * 64}
    )
    with pytest.raises(workarena.WorkArenaError, match="drift"):
        workarena.task_adapter(tmp_path, config)
    assert not transport.calls


@pytest.mark.parametrize("failure", ["marker_collision", "wrong_username"])
def test_marker_conflict_and_wrong_return_never_native_delete(fixture, tmp_path, failure):
    config, ledger_path, transport, _ = fixture
    transport.fail = failure
    task = workarena.task_adapter(tmp_path, config)(seed=0)
    with pytest.raises(workarena.WorkArenaError):
        task.setup(Page())
    task.teardown()
    assert not hasattr(task, "_base_user_sysid")
    assert not [m for m, _, _ in transport.calls if m == "DELETE"]
    if failure == "marker_collision":
        assert [m for m, _, _ in transport.calls] == ["GET"]
        assert not load_ledger(ledger_path).create_attempted
    else:
        assert load_ledger(ledger_path).create_attempted
        assert len([m for m, t, _ in transport.calls if m == "POST" and t == "sys_user"]) == 1


def test_native_teardown_ledger_mismatch_never_deletes(fixture, tmp_path):
    config, _, transport, _ = fixture
    task = workarena.task_adapter(tmp_path, config)(seed=0)
    page = Page()
    observe_task(task, page)
    task.setup(page)
    task._base_user_sysid = "2" * 32
    with pytest.raises(workarena.WorkArenaError, match="teardown_failed"):
        task.teardown()
    task.teardown()
    assert not [m for m, _, _ in transport.calls if m == "DELETE"]
