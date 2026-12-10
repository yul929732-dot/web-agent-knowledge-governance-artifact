"""绝对初始化限打断连续同步wait/API/retry；失败不放行模型。"""

import signal
import time

import pytest
from pydantic import ValidationError

from web_agent_governance.runtime import workarena_initialization as init
from web_agent_governance.runtime.login_diagnostics import bounded_observation
from web_agent_governance.runtime.workarena_resources import WorkArenaError

SECRET = "SYNTHETIC_SECRET_NEVER_SERIALIZE"
HOST = "https://fixture.test"


class Page:
    url = HOST + "/home?secret=" + SECRET

    def __init__(self, fail_restore=False, fail_diagnostic=False):
        self.timeouts = []
        self.fail_restore, self.fail_diagnostic = fail_restore, fail_diagnostic

    def set_default_timeout(self, value):
        self.timeouts.append(value)
        if self.fail_restore and value == 30000:
            raise RuntimeError(SECRET)

    def evaluate(self, script):
        assert "textContent" not in script and "innerHTML" not in script
        assert "table.data_list_table" in script and "window.gsft_main" in script
        if self.fail_diagnostic:
            raise RuntimeError(SECRET)
        return {
            "gsft_main_present": True,
            "workarena_load_complete": False,
            "glide_list2_present": True,
            "visible_list_count": 2,
        }


def budget(tmp_path, page, monkeypatch, seconds=0.2):
    monkeypatch.setattr(init, "INITIALIZATION_SECONDS", seconds)
    value = init.InitializationBudget(tmp_path / "own-run", HOST, "attempt", "nonce")
    value.page = page
    return value


def evidence(value):
    path = value.run_dir / "private/initialization.json"
    assert SECRET not in path.read_text()
    return init.InitializationEvidence.model_validate_json(path.read_bytes())


def test_complete_reset_and_restore_precede_model(tmp_path, monkeypatch):
    page = Page()
    value = budget(tmp_path, page, monkeypatch)
    calls = []

    def reset():
        init.initialization_stage(value.run_dir, "instance_probe")
        init.attach_initialization_page(page)
        init.initialization_stage(value.run_dir, "setup")
        init.initialization_stage(value.run_dir, "list_navigate")
        assert 0 < init.initialization_navigation_timeout(60000) <= 200
        init.initialization_stage(value.run_dir, "list_wait_ready")
        calls.append("native_ready")
        init.initialization_stage(value.run_dir, "list_extract")
        calls.append("native_extract")
        init.initialization_stage(value.run_dir, "initial_state")
        calls.append("initial_state")
        init.initialization_stage(value.run_dir, "reset_observation")
        calls.append("observation")
        return "obs"

    assert value.run(reset, lambda: page) == "obs"
    data = evidence(value)
    assert data.status == "ready" and data.ready_at and data.selector_restored
    assert all(phase.status == "completed" for phase in data.phases)
    assert page.timeouts[-1] == 30000
    calls.append("model")
    assert calls == ["native_ready", "native_extract", "initial_state", "observation", "model"]
    assert init.ACTIVE_INITIALIZATION.get() is None
    assert init.initialization_navigation_options() == {}


@pytest.mark.parametrize(
    "phase",
    ["instance_probe", "create_user", "list_wait_ready", "list_extract", "reset_observation"],
)
def test_absolute_limit_interrupts_nested_waits_and_retries(tmp_path, monkeypatch, phase):
    page = Page()
    value = budget(tmp_path, page, monkeypatch, 0.05)
    completed = []

    def reset():
        init.initialization_stage(value.run_dir, phase)
        # 模拟上游多wait和except Exception重试；BaseException总限不可被它吞掉。
        for _ in range(20):
            try:
                time.sleep(0.03)
                completed.append(True)
            except Exception:
                pass

    started = time.monotonic()
    with pytest.raises(WorkArenaError, match="initialization_deadline_exhausted"):
        value.run(reset, lambda: page)
    assert time.monotonic() - started < 0.2 and len(completed) < 3
    data = evidence(value)
    assert data.status == "failed" and not data.ready_at and data.selector_restored
    assert data.phase == phase and data.phases[-1].reason == "deadline"
    assert data.diagnostics.status == "unknown" and page.timeouts[-1] == 30000


@pytest.mark.parametrize(
    "phase",
    [
        "login",
        "stats",
        "list_navigate",
        "list_wait_ready",
        "list_extract",
        "initial_state",
        "reset_observation",
    ],
)
def test_each_stage_original_exception_preserved(tmp_path, monkeypatch, phase):
    page = Page()
    value = budget(tmp_path, page, monkeypatch)
    original = TimeoutError(SECRET)

    def reset():
        init.initialization_stage(value.run_dir, phase)
        raise original

    with pytest.raises(TimeoutError) as caught:
        value.run(reset, lambda: page)
    assert caught.value is original and page.timeouts[-1] == 30000
    data = evidence(value)
    assert data.status == "failed" and data.phase == phase
    assert data.phases[-1].reason == "timeout"
    assert data.diagnostics.status == "complete" and data.diagnostics.visible_list_count == 2


@pytest.mark.parametrize("diagnostic", ["error", "hang", "cross_origin"])
def test_diagnostic_failure_never_replaces_original(tmp_path, monkeypatch, diagnostic):
    page = Page(fail_diagnostic=diagnostic == "error")
    value = budget(tmp_path, page, monkeypatch, 0.15)
    monkeypatch.setattr(init, "DIAGNOSTIC_SECONDS", 0.02)
    if diagnostic == "hang":
        page.evaluate = lambda _: time.sleep(1)
    if diagnostic == "cross_origin":
        page.url = "https://foreign.test/" + SECRET
    original = ValueError(SECRET)

    def reset():
        raise original

    with pytest.raises(ValueError) as caught:
        value.run(reset, lambda: page)
    assert caught.value is original and page.timeouts[-1] == 30000
    data = evidence(value)
    assert data.status == "failed" and data.diagnostics.status in {"unknown", "timed_out"}


def test_nested_diagnostic_keeps_earlier_initialization_deadline(tmp_path, monkeypatch):
    page = Page()
    value = budget(tmp_path, page, monkeypatch, 0.04)

    def reset():
        # 附加诊断的5秒不能延后外层40ms总限，也不能把它变成诊断timed_out。
        bounded_observation(lambda: time.sleep(1))
        pytest.fail("must not return from swallowed initialization expiration")

    with pytest.raises(WorkArenaError, match="deadline"):
        value.run(reset, lambda: page)
    assert evidence(value).status == "failed" and page.timeouts[-1] == 30000


@pytest.mark.parametrize("original_failure", [False, True])
def test_restore_failure_blocks_model_and_keeps_original(tmp_path, monkeypatch, original_failure):
    page = Page(fail_restore=True)
    value = budget(tmp_path, page, monkeypatch)
    original = TimeoutError(SECRET)

    def reset():
        if original_failure:
            raise original
        return "obs"

    with pytest.raises(TimeoutError if original_failure else RuntimeError) as caught:
        value.run(reset, lambda: page)
    if original_failure:
        assert caught.value is original
    data = evidence(value)
    assert data.status == "failed" and not data.selector_restored and not data.ready_at


def test_guard_unavailable_refuses_reset(tmp_path, monkeypatch):
    page = Page()
    value = budget(tmp_path, page, monkeypatch)
    monkeypatch.setattr(signal, "getitimer", lambda _: (_ for _ in ()).throw(OSError(SECRET)))
    with pytest.raises(WorkArenaError, match="guard_unavailable"):
        value.run(lambda: pytest.fail("no unguarded reset"), lambda: page)
    assert evidence(value).status == "failed"


def test_boundary_no_remaining_starts_no_next_stage(tmp_path, monkeypatch):
    page = Page()
    value = budget(tmp_path, page, monkeypatch)
    value.deadline = time.monotonic() - 1
    with pytest.raises(WorkArenaError):
        value.run(lambda: pytest.fail("no reset past deadline"), lambda: page)
    assert evidence(value).status == "failed"


def test_strict_private_schema_rejects_extra_and_counts(tmp_path):
    base = init.InitializationEvidence(run_id="own", attempt_id="a", nonce="n").model_dump()
    for changed in (
        {**base, "secret": SECRET},
        {**base, "diagnostics": {"visible_list_count": 10001}},
        {**base, "policy": {"total_seconds": 181}},
    ):
        with pytest.raises(ValidationError):
            init.InitializationEvidence.model_validate(changed)


def test_page_getter_failure_does_not_replace_original(tmp_path, monkeypatch):
    value = budget(tmp_path, None, monkeypatch)
    original = TimeoutError(SECRET)

    def reset():
        raise original

    with pytest.raises(TimeoutError) as caught:
        value.run(reset, lambda: (_ for _ in ()).throw(RuntimeError(SECRET)))
    assert caught.value is original and evidence(value).status == "failed"


def test_evidence_write_failure_blocks_success_preserves_original(tmp_path, monkeypatch):
    page = Page()
    value = budget(tmp_path, page, monkeypatch)
    original = TimeoutError(SECRET)
    real_write = init.private_write
    writes = 0

    def fail_final(path, data):
        nonlocal writes
        writes += 1
        if writes > 1:
            raise OSError(SECRET)
        real_write(path, data)

    monkeypatch.setattr(init, "private_write", fail_final)
    with pytest.raises(WorkArenaError, match="evidence_write_failed"):
        value.run(lambda: "obs", lambda: page)
    value = budget(tmp_path, page, monkeypatch)
    writes = 0
    with pytest.raises(TimeoutError) as caught:
        value.run(lambda: (_ for _ in ()).throw(original), lambda: page)
    assert caught.value is original


def test_optional_stats_failure_is_recorded_without_new_hard_gate(tmp_path, monkeypatch):
    from web_agent_governance.runtime.workarena import safe_release

    page = Page()
    page.goto = lambda *args, **kwargs: (_ for _ in ()).throw(TimeoutError(SECRET))
    value = budget(tmp_path, page, monkeypatch)

    def reset():
        init.initialization_stage(value.run_dir, "stats")
        assert safe_release(page, HOST) == {"release_name": None, "release_tag": None}
        init.initialization_stage(value.run_dir, "initial_state")
        return "obs"

    assert value.run(reset, lambda: page) == "obs"
    data = evidence(value)
    assert data.status == "ready"
    stats = next(phase for phase in data.phases if phase.phase == "stats")
    assert stats.status == "failed" and stats.reason == "timeout"


def test_completion_work_expiration_really_leaves_diagnostic_window(tmp_path):
    page = Page()
    value = init.InitializationBudget(tmp_path / "own", HOST, "a", "n", "p2q")
    value.page = page
    # 保留真实3秒诊断窗，将工作窗缩为40ms；无需等297秒。
    value.deadline = time.monotonic() + 3.04

    def reset():
        time.sleep(2)

    started = time.monotonic()
    with pytest.raises(WorkArenaError, match="deadline"):
        value.run(reset, lambda: page)
    data = evidence(value)
    assert time.monotonic() - started < 0.4
    assert data.diagnostics.status == "complete"
    assert data.policy.total_seconds == 300 and data.policy.work_seconds == 297
    assert data.selector_restored and page.timeouts[-1] == 30000
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)


@pytest.mark.parametrize("failing_gate", [None, "load_complete", "glide_list2"])
def test_completion_observer_delegates_exact_predicates_and_keeps_original(tmp_path, failing_gate):
    original = TimeoutError(SECRET)
    calls = []
    result = object()
    predicates = list(init.READY_PREDICATES)

    class ReadyPage(Page):
        def wait_for_function(self, expression, **kwargs):
            calls.append(expression)
            assert 0 < kwargs["timeout"] <= 60000
            if init.READY_PREDICATES[expression] == failing_gate:
                raise original
            return result

    page = ReadyPage()
    value = init.InitializationBudget(tmp_path / "own", HOST, "a", "n", "p2q")
    value.page = page

    def reset():
        init.initialization_stage(value.run_dir, "list_wait_ready")
        observed = init.observe_ready_page(page)
        assert observed.url == page.url
        for expression in predicates:
            assert observed.wait_for_function(expression) is result
        return "obs"

    if failing_gate:
        with pytest.raises(TimeoutError) as caught:
            value.run(reset, lambda: page)
        assert caught.value is original
    else:
        assert value.run(reset, lambda: page) == "obs"
    data = evidence(value)
    assert calls == predicates[: len(calls)]
    assert data.ready_waits[-1].gate == (failing_gate or "glide_list2")
    assert data.ready_waits[-1].status == ("failed" if failing_gate else "completed")
    assert data.selector_restored and data.diagnostics.status in {"complete", "unknown"}


def test_completion_unknown_upstream_predicate_fails_closed(tmp_path):
    page = Page()
    value = init.InitializationBudget(tmp_path / "own", HOST, "a", "n", "p2q")

    def reset():
        init.observe_ready_page(page).wait_for_function("true")

    with pytest.raises(WorkArenaError, match="ready_contract_changed"):
        value.run(reset, lambda: page)
    assert evidence(value).status == "failed"
    assert init.observe_ready_page(page) is page


def test_login_nested_sanitization_preserves_original_timeout(tmp_path):
    from types import SimpleNamespace

    from web_agent_governance.runtime.workarena import safe_ui_login, sanitized_error

    page = Page()
    page.context = SimpleNamespace(route=lambda *args: None)
    page.goto = lambda *args, **kwargs: (_ for _ in ()).throw(TimeoutError(SECRET))
    value = init.InitializationBudget(tmp_path / "own", HOST, "a", "n", "p2q")
    value.page = page

    def reset():
        try:
            safe_ui_login(
                SimpleNamespace(snow_credentials=("synthetic", "synthetic")),
                page,
                HOST,
                lambda phase: init.initialization_stage(value.run_dir, phase),
            )
        except Exception as error:
            raise sanitized_error(error, "login") from None

    with pytest.raises(WorkArenaError, match="login_failed_TimeoutError"):
        value.run(reset, lambda: page)
    data = evidence(value)
    assert data.phases[-1].phase == "login" and data.phases[-1].reason == "timeout"
    assert data.selector_restored and data.diagnostics.status == "complete"


def test_sanitization_recording_failure_never_leaks_or_replaces_original(tmp_path, monkeypatch):
    from web_agent_governance.runtime.workarena import sanitized_error

    page = Page()
    value = init.InitializationBudget(tmp_path / "own", HOST, "a", "n", "p2q")
    value.page = page

    def reset():
        monkeypatch.setattr(
            init, "private_write", lambda *args: (_ for _ in ()).throw(OSError(SECRET))
        )
        raise sanitized_error(TimeoutError(SECRET), "login")

    with pytest.raises(WorkArenaError, match="login_failed_TimeoutError") as caught:
        value.run(reset, lambda: page)
    assert SECRET not in str(caught.value)
