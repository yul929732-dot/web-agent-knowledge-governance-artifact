"""诊断总限额、既有 deadline 与隐私的离线故障分支。"""

import json
import signal
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from web_agent_governance.evidence.export import public_artifact
from web_agent_governance.runtime import login_diagnostics as diagnostics
from web_agent_governance.runtime import workarena

SECRET = "SYNTHETIC_SECRET_NEVER_PERSIST"
HOST = "https://fixture.test"


class Page:
    url = HOST + "/login.do?username=" + SECRET

    def __init__(self, *, failure="wait", observer_error=False, closed=False):
        self.context = self
        self.main_frame = object()
        self.failure, self.observer_error, self.closed = failure, observer_error, closed
        self.dom_calls = 0

    def is_closed(self):
        return self.closed

    def route(self, pattern, guard):
        self.guard = guard

    def goto(self, host, *, wait_until, timeout):
        assert wait_until == "domcontentloaded" and timeout == 60000

    def title(self):
        return "Log in | ServiceNow"

    def get_by_label(self, *args, **kwargs):
        return self

    def get_by_role(self, *args, **kwargs):
        return self

    @property
    def first(self):
        return self

    def fill(self, value):
        pass

    def evaluate(self, script, **kwargs):
        if "el.form.action" in script:
            return HOST + "/login.do"
        self.dom_calls += 1
        assert "value" not in script and "Promise" not in script
        if self.observer_error:
            raise RuntimeError(SECRET)
        return True

    def count(self):
        self.dom_calls += 1
        return 1

    def wait_for_function(self, script, *, arg, polling):
        assert arg == HOST and polling == 100
        assert "document.readyState" not in script
        assert "value" not in script and SECRET not in script
        raise TimeoutError(SECRET)

    def click(self):
        if self.failure == "click":
            raise TimeoutError(SECRET)
        self.guard(
            SimpleNamespace(
                request=SimpleNamespace(
                    url="https://foreign.test/" + SECRET,
                    resource_type="script",
                    is_navigation_request=lambda: False,
                ),
                abort=lambda: None,
            )
        )


@pytest.mark.parametrize(
    "failure,returned,stage",
    [
        ("click", False, "click_started"),
        ("wait", True, "navigation_wait"),
    ],
)
def test_original_failure_and_private_progress(tmp_path, failure, returned, stage):
    path = tmp_path / "private/login-diagnostics.json"
    stages = []
    with pytest.raises(workarena.WorkArenaError, match="login_submit_failed_TimeoutError"):
        workarena.safe_ui_login(
            SimpleNamespace(snow_credentials=(SECRET, SECRET)),
            Page(failure=failure),
            HOST,
            stages.append,
            diagnostics_path=path,
        )
    data = json.loads(path.read_bytes())
    assert data["click_returned"] is returned and data["submit_stage"] == stage
    assert data["navigation_completed"] is False and data["same_host"] is True
    assert data["path_class"] == "login" and data["login_form_visible"] is True
    assert data["login_button_count"] == 1
    assert data["blocked_resource_count"] == int(returned)
    assert data["blocked_resource_types"]["script"] == int(returned)
    assert stages[-1] == "login_submit" and SECRET not in path.read_text()
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert not public_artifact(path)


@pytest.mark.parametrize(
    "closed,observer_error,status",
    [
        (True, False, "complete"),
        (False, True, "observer_error"),
    ],
)
def test_closed_page_and_observer_exception_remain_null(closed, observer_error, status):
    result = diagnostics.observe_login(Page(closed=closed, observer_error=observer_error), HOST, {})
    assert result["observation_status"] == status
    assert result["page_inspectable"] is (not closed)
    assert result["login_form_visible"] is None
    assert result["login_button_count"] == (None if closed else 1)
    assert SECRET not in json.dumps(result)


def test_diagnostic_write_failure_does_not_replace_original(tmp_path, monkeypatch):
    monkeypatch.setattr(
        workarena, "private_write", lambda *args: (_ for _ in ()).throw(OSError(SECRET))
    )
    with pytest.raises(workarena.WorkArenaError, match="login_submit_failed_TimeoutError"):
        workarena.safe_ui_login(
            SimpleNamespace(snow_credentials=(SECRET, SECRET)),
            Page(),
            HOST,
            diagnostics_path=tmp_path / "private/diag.json",
        )


def test_default_login_does_not_observe(tmp_path):
    page = Page(observer_error=True)
    with pytest.raises(workarena.WorkArenaError):
        workarena.safe_ui_login(SimpleNamespace(snow_credentials=(SECRET, SECRET)), page, HOST)
    assert page.dom_calls == 0 and not list(tmp_path.iterdir())


def test_total_guard_bounds_blocking_observer_and_restores_handler(monkeypatch):
    monkeypatch.setattr(diagnostics, "OBSERVATION_SECONDS", 0.05)
    before = signal.getsignal(signal.SIGALRM)
    started = time.monotonic()
    assert diagnostics.bounded_observation(lambda: time.sleep(2)) == "timed_out"
    assert time.monotonic() - started < 0.5
    assert signal.getsignal(signal.SIGALRM) == before
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)


def test_earlier_deadline_is_preserved_and_returned_to_original_handler():
    before = signal.getsignal(signal.SIGALRM)
    fired = []
    signal.signal(signal.SIGALRM, lambda *args: fired.append(True))
    try:
        signal.setitimer(signal.ITIMER_REAL, 0.05)
        started = time.monotonic()
        assert diagnostics.bounded_observation(lambda: time.sleep(2)) == "timed_out"
        assert time.monotonic() - started < 0.5
        time.sleep(0.02)
        assert fired
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)


def test_later_timer_restores_remaining_duration_and_interval():
    before = signal.getsignal(signal.SIGALRM)
    signal.signal(signal.SIGALRM, lambda *args: None)
    try:
        signal.setitimer(signal.ITIMER_REAL, 2, 3)
        assert diagnostics.bounded_observation(lambda: time.sleep(0.05)) == "complete"
        delay, interval = signal.getitimer(signal.ITIMER_REAL)
        assert 1.5 < delay < 1.98 and interval == 3
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)


def test_guard_unavailable_in_thread_skips_all_dom_rpc():
    page, results = Page(), []
    thread = threading.Thread(
        target=lambda: results.append(diagnostics.observe_login(page, HOST, {}))
    )
    thread.start()
    thread.join()
    assert results[0]["observation_status"] == "guard_unavailable"
    assert results[0]["same_host"] is True and page.dom_calls == 0


def test_guard_install_failure_skips_dom_and_restores_handler(monkeypatch):
    before = signal.getsignal(signal.SIGALRM)
    monkeypatch.setattr(
        diagnostics.signal, "setitimer", lambda *args: (_ for _ in ()).throw(OSError(SECRET))
    )
    page = Page()
    result = diagnostics.observe_login(page, HOST, {})
    assert result["observation_status"] == "guard_unavailable" and page.dom_calls == 0
    assert signal.getsignal(signal.SIGALRM) == before


@pytest.mark.parametrize(
    "flag,mode", [(None, "check"), (1, "check"), ("true", "check"), (True, "run"), (True, None)]
)
def test_operation_rejects_nonboolean_or_wrong_mode_before_credentials(tmp_path, flag, mode):
    (tmp_path / "operation.json").write_text(json.dumps({"login_diagnostics": flag, "mode": mode}))
    config = workarena.WorkArenaConfig.model_validate_json(
        Path("configs/workarena-sort.json").read_bytes()
    )
    with pytest.raises(workarena.WorkArenaError, match="login_diagnostics_operation_invalid"):
        workarena.task_adapter(tmp_path, config)


class LoginPage(Page):
    def __init__(self, failure_stage=None):
        super().__init__()
        self.failure_stage = failure_stage
        self.handlers = {}
        self.removed = []

    def fail(self, call_stage):
        if self.failure_stage == call_stage:
            raise TimeoutError(SECRET)

    def on(self, event, handler):
        self.handlers[event] = handler

    def remove_listener(self, event, handler):
        self.removed.append(event)
        assert self.handlers.pop(event) is handler

    def goto(self, host, *, wait_until, timeout):
        assert wait_until == "domcontentloaded" and timeout == 60000
        self.fail("initial_goto")
        request = request_metadata(self)
        if self.handlers:
            self.handlers["request"](request)
            self.handlers["response"](SimpleNamespace(request=request, status=200))
            self.handlers["requestfinished"](request)
            self.handlers["domcontentloaded"](self)
            self.handlers["load"](self)
        return SimpleNamespace(status=200)

    def title(self):
        self.fail("read_title")
        return super().title()

    def get_by_label(self, name, **kwargs):
        if name == "Password":
            return SimpleNamespace(fill=lambda value: self.fail("fill_password"))
        return self

    def evaluate(self, script, **kwargs):
        if "el.form.action" in script:
            self.fail("read_form_action")
        return super().evaluate(script, **kwargs)

    def fill(self, value):
        self.fail("fill_username")

    def click(self):
        self.fail("submit_click")
        if self.failure_stage != "final_url_check":
            self.url = HOST + "/task"

    def wait_for_function(self, script, *, arg, polling):
        assert arg == HOST and polling == 100
        assert "document.readyState" not in script
        assert "value" not in script and SECRET not in script
        self.fail("navigation_wait")


def request_metadata(page, *, resource_type="document", failure=None):
    class Request:
        url = HOST + "/?secret=" + SECRET
        frame = page.main_frame

        def is_navigation_request(self):
            return True

        def __getattr__(self, name):
            raise AssertionError("request body/header/response RPC must not be read")

    request = Request()
    request.resource_type = resource_type
    request.failure = failure
    return request


@pytest.mark.parametrize(
    "call_stage,reason",
    [
        ("initial_goto", "login_failed_TimeoutError"),
        ("read_title", "login_failed_TimeoutError"),
        ("read_form_action", "form_failed_TimeoutError"),
        ("fill_username", "form_failed_TimeoutError"),
        ("fill_password", "form_failed_TimeoutError"),
        ("submit_click", "login_submit_failed_TimeoutError"),
        ("navigation_wait", "login_submit_failed_TimeoutError"),
        ("final_url_check", "login_failed"),
    ],
)
def test_exact_failed_call_and_real_payload_shape(tmp_path, call_stage, reason):
    path = tmp_path / "private/login-diagnostics.json"
    page = LoginPage(call_stage)
    with pytest.raises(workarena.WorkArenaError) as raised:
        workarena.safe_ui_login(
            SimpleNamespace(snow_credentials=(SECRET, SECRET)), page, HOST, diagnostics_path=path
        )
    assert str(raised.value) == reason
    data = json.loads(path.read_bytes())
    assert data["call_stage"] == call_stage and data["failure_reason"] == reason
    assert data["initial_goto_returned"] is (call_stage != "initial_goto")
    assert data["initial_http_status"] == (None if call_stage == "initial_goto" else 200)
    assert data["network"]["load_seen"] is (call_stage != "initial_goto")
    assert data["network"]["diagnostic_errors"] == 0
    assert data["network"]["pending_count"] == 0
    assert data["call_elapsed_seconds"] <= data["elapsed_seconds"]
    assert not page.handlers and len(page.removed) == 6
    assert SECRET not in path.read_text()


def test_failure_frozen_and_written_before_observer(tmp_path, monkeypatch):
    path = tmp_path / "private/login-diagnostics.json"
    page = LoginPage("read_title")

    def observe(*args):
        data = json.loads(path.read_bytes())
        assert data["call_stage"] == "read_title" and "observation_status" not in data
        page.handlers["requestfailed"](request_metadata(page, failure="net::ERR_ABORTED"))
        page.guard(
            SimpleNamespace(
                request=SimpleNamespace(
                    url="https://foreign.test/" + SECRET,
                    resource_type="script",
                    is_navigation_request=lambda: False,
                ),
                abort=lambda: None,
            )
        )
        return {**args[2], "observation_status": "complete"}

    monkeypatch.setattr(workarena, "observe_login", observe)
    with pytest.raises(workarena.WorkArenaError, match="login_failed_TimeoutError"):
        workarena.safe_ui_login(
            SimpleNamespace(snow_credentials=(SECRET, SECRET)), page, HOST, diagnostics_path=path
        )
    data = json.loads(path.read_bytes())
    assert data["network"]["resource_counts"]["failed"] == 0
    assert data["blocked_resource_count"] == 0
    assert data["blocked_resource_types"]["script"] == 0
    assert not page.handlers and SECRET not in path.read_text()


def test_network_aggregate_has_fixed_keys_caps_and_frozen_snapshot(monkeypatch):
    monkeypatch.setattr(diagnostics, "MAX_NETWORK_COUNT", 2)
    page = LoginPage()
    summary = diagnostics.LoginNetworkSummary(page, HOST)
    summary.attach()
    for _ in range(3):
        request = request_metadata(page, resource_type=SECRET, failure=SECRET)
        page.handlers["request"](request)
        page.handlers["requestfailed"](request)
    data = summary.freeze()
    assert data["truncated"] and data["pending_count"] is None
    assert data["resource_counts"] == {"started": 2, "finished": 0, "failed": 2}
    assert data["resource_types"]["other"]["started"] == 2
    assert data["net_errors"]["unknown"] == 2
    assert SECRET not in json.dumps(data)
    summary.counts["started"] = 0
    page.handlers["load"](page)
    assert data["resource_counts"]["started"] == 2 and not data["load_seen"]
    summary.detach()


def test_partial_registration_and_remove_failure_are_isolated(tmp_path):
    class BrokenPage(LoginPage):
        def on(self, event, handler):
            super().on(event, handler)
            if event == "request":
                raise RuntimeError(SECRET)

        def remove_listener(self, event, handler):
            super().remove_listener(event, handler)
            if event == "request":
                raise RuntimeError(SECRET)

    page = BrokenPage("read_title")
    path = tmp_path / "private/login-diagnostics.json"
    with pytest.raises(workarena.WorkArenaError, match="login_failed_TimeoutError"):
        workarena.safe_ui_login(
            SimpleNamespace(snow_credentials=(SECRET, SECRET)), page, HOST, diagnostics_path=path
        )
    assert not page.handlers and len(page.removed) == 6
    data = json.loads(path.read_bytes())
    assert data["network"]["count_status"] == "unknown"
    assert data["network"]["diagnostic_errors"] == 1


@pytest.mark.parametrize("method", ["freeze", "attach"])
def test_diagnostic_failure_preserves_login_failure_and_detaches(tmp_path, monkeypatch, method):
    monkeypatch.setattr(
        diagnostics.LoginNetworkSummary,
        method,
        lambda self: (_ for _ in ()).throw(RuntimeError(SECRET)),
    )
    page = LoginPage("initial_goto")
    with pytest.raises(workarena.WorkArenaError, match="login_failed_TimeoutError"):
        workarena.safe_ui_login(
            SimpleNamespace(snow_credentials=(SECRET, SECRET)),
            page,
            HOST,
            diagnostics_path=tmp_path / "private/login-diagnostics.json",
        )
    assert not page.handlers


def test_success_detaches_without_private_file_or_observer(tmp_path, monkeypatch):
    monkeypatch.setattr(workarena, "observe_login", lambda *args: pytest.fail("no failure"))
    page = LoginPage()
    workarena.safe_ui_login(
        SimpleNamespace(snow_credentials=(SECRET, SECRET)),
        page,
        HOST,
        diagnostics_path=tmp_path / "private/login-diagnostics.json",
    )
    assert not page.handlers and len(page.removed) == 6
    assert not list(tmp_path.iterdir())
