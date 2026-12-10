"""正式runtime原生AgentLab reset顺序与真实Chromium总限中断，零远端调用。"""

import json
import os
import pickle
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("WKG_TEST_RUNTIME") != "1", reason="Runtime opt in")


def test_env_args_top_level_pickle_and_policy_gate(tmp_path, monkeypatch):
    from web_agent_governance.runtime.workarena_env import InitializationEnvArgs

    arguments = InitializationEnvArgs(
        task_name="fixture",
        initialization_run_dir=str(tmp_path),
        initialization_host="https://fixture.test",
    )
    restored = pickle.loads(pickle.dumps(arguments))
    assert restored.initialization_run_dir == str(tmp_path)
    (tmp_path / "operation.json").write_text(
        json.dumps({"mode": "check", "initialization_policy": "p2p"})
    )
    with pytest.raises(ValueError, match="initialization_policy_invalid"):
        restored.make_env(None, None)


@pytest.mark.parametrize(
    "failure", [None, "constructor", "native_ready", "extract", "observation", "restore"]
)
def test_actual_agentlab_reset_order_blocks_first_action_on_any_failure(
    tmp_path, monkeypatch, failure
):
    import gymnasium as gym
    from agentlab.experiments.loop import StepInfo

    from web_agent_governance.runtime import workarena_initialization as init
    from web_agent_governance.runtime.workarena_env import InitializationEnv

    monkeypatch.setattr(init, "INITIALIZATION_SECONDS", 0.5)
    calls = []

    class Page:
        url = "https://fixture.test/home"

        def set_default_timeout(self, value):
            if failure == "restore" and value == 30000:
                raise RuntimeError("restore_fixture")

        def evaluate(self, script):
            raise RuntimeError("no_diagnostic_fixture")

    class Env(gym.Env):
        page = Page()

        def reset(self, *, seed=None, options=None):
            init.attach_initialization_page(self.page)
            for phase in (
                "instance_probe",
                "list_wait_ready",
                "list_extract",
                "initial_state",
                "reset_observation",
            ):
                init.initialization_stage(tmp_path / "own", phase)
                if failure is not None and failure == {
                    "instance_probe": "constructor",
                    "list_wait_ready": "native_ready",
                    "list_extract": "extract",
                    "reset_observation": "observation",
                }.get(phase):
                    raise RuntimeError("fixture_failure")
                calls.append(phase)
            return {"ready": True}, {}

    wrapper = InitializationEnv(Env(), tmp_path / "own", "https://fixture.test", "attempt", "nonce")
    step = StepInfo(step=0)

    def model(obs):
        data = json.loads((tmp_path / "own/private/initialization.json").read_bytes())
        assert data["status"] == "ready" and data["selector_restored"]
        calls.append("model_http")
        return "noop()", {}

    if failure is not None:
        with pytest.raises(RuntimeError):
            step.from_reset(wrapper, seed=0, obs_preprocessor=None)
        assert "model_http" not in calls
    else:
        step.from_reset(wrapper, seed=0, obs_preprocessor=None)
        step.from_action(SimpleNamespace(get_action=model))
        assert calls[-2:] == ["reset_observation", "model_http"]


def _chromium_deadline_check(directory):
    from pathlib import Path

    tmp_path = Path(directory)
    from playwright.sync_api import sync_playwright

    from web_agent_governance.runtime import workarena_initialization as init
    from web_agent_governance.runtime.workarena_resources import WorkArenaError

    init.INITIALIZATION_SECONDS = 0.05
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True)
        page = browser.new_page()
        page.route("**/*", lambda route: route.fulfill(body="<title>Fixture</title>"))
        page.goto("https://fixture.test")
        value = init.InitializationBudget(
            tmp_path / "own", "https://fixture.test", "attempt", "nonce"
        )
        value.page = page

        def reset():
            init.initialization_stage(value.run_dir, "list_wait_ready")
            page.wait_for_function("() => false", timeout=60000, polling=100)

        try:
            with pytest.raises(WorkArenaError, match="initialization_deadline_exhausted"):
                value.run(reset, lambda: page)
            data = json.loads((value.run_dir / "private/initialization.json").read_bytes())
            assert data["status"] == "failed" and data["selector_restored"]
            assert page.title() == "Fixture"
            assert page._impl_obj._timeout_settings.timeout() == 30000
        finally:
            browser.close()


@pytest.mark.skipif(os.environ.get("WKG_BROWSER_TESTS") != "1", reason="Local Chromium opt in")
def test_real_sync_playwright_expiration_preserves_dispatcher_and_restores_selector(tmp_path):
    import subprocess
    import sys
    from pathlib import Path

    # 上游BrowserGym可能持有全局同步runtime；子进程隔离实际greenlet/loop恢复测试。
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import runpy,sys; runpy.run_path(sys.argv[1])['_chromium_deadline_check'](sys.argv[2])",
            str(Path(__file__).resolve()),
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def _chromium_completion_check(directory):
    import time
    from pathlib import Path

    from browsergym.workarena.tasks.list import ServiceNowListTask
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
    from playwright.sync_api import sync_playwright

    from web_agent_governance.runtime import workarena_initialization as init
    from web_agent_governance.runtime.workarena_resources import WorkArenaError

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True)
        page = browser.new_page()
        page.route("**/*", lambda route: route.fulfill(body="<title>Fixture</title>"))
        page.goto("https://fixture.test")
        # 完全本地fixture，先让官方原函数通过，再用观察代理运行同一个原函数。
        page.evaluate(
            "window.gsft_main = {WORKARENA_LOAD_COMPLETE: true, GlideList2: {}, document: document}"
        )
        ServiceNowListTask._wait_for_ready(None, page)
        value = init.InitializationBudget(
            Path(directory) / "ready", "https://fixture.test", "attempt", "nonce", "p2q"
        )
        value.page = page

        def ready():
            init.initialization_stage(value.run_dir, "list_wait_ready")
            ServiceNowListTask._wait_for_ready(None, init.observe_ready_page(page))
            return "obs"

        assert value.run(ready, lambda: page) == "obs"
        assert [row.gate for row in value.evidence.ready_waits] == ["load_complete", "glide_list2"]
        assert all(row.status == "completed" for row in value.evidence.ready_waits)
        # 在第二官方谓词中耗尽工作窗，外层仍能给出真实失败诊断并恢复dispatcher。
        page.evaluate("window.gsft_main = {WORKARENA_LOAD_COMPLETE: true, document: document}")
        value = init.InitializationBudget(
            Path(directory) / "expired", "https://fixture.test", "attempt", "nonce", "p2q"
        )
        value.page = page
        value.deadline = time.monotonic() + 3.08
        try:
            # 单次RPC的收缩timeout可能略早于工作guard触发，二者均是合法失败。
            with pytest.raises((WorkArenaError, PlaywrightTimeoutError)):
                value.run(ready, lambda: page)
            assert value.evidence.ready_waits[-1].gate == "glide_list2"
            assert value.evidence.ready_waits[-1].status == "failed"
            assert value.evidence.diagnostics.status == "complete"
            assert value.evidence.diagnostics.glide_list2_present is False
            assert value.evidence.selector_restored and page.title() == "Fixture"
            assert page._impl_obj._timeout_settings.timeout() == 30000
            value = init.InitializationBudget(
                Path(directory) / "work_guard", "https://fixture.test", "a", "n", "p2q"
            )
            value.page = page
            value.deadline = time.monotonic() + 3.08

            def nested_wait():
                init.initialization_stage(value.run_dir, "reset_observation")
                page.wait_for_function("false", timeout=60000)

            with pytest.raises(WorkArenaError, match="deadline"):
                value.run(nested_wait, lambda: page)
            assert value.evidence.diagnostics.status == "complete"
            assert value.evidence.selector_restored and page.title() == "Fixture"
        finally:
            browser.close()


@pytest.mark.skipif(os.environ.get("WKG_BROWSER_TESTS") != "1", reason="Local Chromium opt in")
def test_completion_native_ready_proxy_and_work_guard_in_real_chromium(tmp_path):
    import subprocess
    import sys
    from pathlib import Path

    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import runpy,sys; runpy.run_path(sys.argv[1])['_chromium_completion_check'](sys.argv[2])",
            str(Path(__file__).resolve()),
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
