"""实际Chromium同页导航承接，仅拦截本地fixture，无外部请求/模型。"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("WKG_BROWSER_TESTS") != "1", reason="Local Chromium opt in"
)


def chromium_check(directory):
    import time

    from browsergym.workarena.tasks.list import ServiceNowListTask
    from playwright.sync_api import sync_playwright

    from web_agent_governance.runtime import workarena as w
    from web_agent_governance.runtime import workarena_initialization as init

    host = "https://fixture.invalid"
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True)
        page = browser.new_page()
        requests = []

        def route(r):
            requests.append(r.request.url)
            if r.request.url.endswith("slow.js"):
                time.sleep(0.15)
                r.fulfill(body="window.gsft_main={WORKARENA_LOAD_COMPLETE:true,GlideList2:{}}")
            elif r.request.url.endswith("error"):
                r.fulfill(status=503, body="Unavailable")
            else:
                r.fulfill(body='<title>Fixture</title><script src="/slow.js"></script>')

        page.route("**/*", route)
        value = init.InitializationBudget(Path(directory) / "own", host, "attempt", "nonce", "p2r")
        value.page = page
        original_options = w.initialization_navigation_options
        w.initialization_navigation_options = lambda: {"timeout": 20}
        nav = w.SamePageNavigation(page, host, value.run_dir)
        try:

            def reset():
                init.initialization_stage(value.run_dir, "list_navigate")
                assert nav.navigate(host + "/list", "list_navigate") is True
                nav.wait_confirmed(w.same_page_deadline())
                nav.record()
                init.initialization_stage(value.run_dir, "list_wait_ready")
                ServiceNowListTask._wait_for_ready(None, init.observe_ready_page(page))
                assert nav.confirmed()

            value.run(reset, lambda: page)
            assert requests == [host + "/list", host + "/slow.js"]
            assert value.evidence.phases[0].phase == "env_reset"
            assert any(p.reason == "timeout" for p in value.evidence.phases)
            assert all(p.status == "completed" for p in value.evidence.ready_waits)
            w.initialization_navigation_options = original_options
            nav.navigate(host + "/error", "list_navigate")
            with pytest.raises(w.WorkArenaError, match="navigation_http_rejected"):
                nav.wait_confirmed(time.monotonic() + 0.2)
            assert not nav.confirmed()
            nav.rejected = True
            nav.navigate(host + "/list", "list_navigate")
        except w.WorkArenaError as error:
            assert str(error) == "navigation_host_rejected"
        finally:
            nav.detach()
            w.initialization_navigation_options = original_options
            browser.close()


def login_check(directory):
    import time
    from types import SimpleNamespace

    from playwright.sync_api import sync_playwright

    from web_agent_governance.runtime import workarena as w
    from web_agent_governance.runtime import workarena_initialization as init

    host = "https://fixture.invalid"
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True)
        for cross_form in (False, True):
            page = browser.new_page()
            submissions = []

            def route(r):
                if r.request.url.endswith("slow.js"):
                    time.sleep(0.15)
                    r.fulfill(body="")
                elif "/home" in r.request.url:
                    submissions.append(True)
                    r.fulfill(body="<title>Authenticated fixture</title>")
                else:
                    body = '<title>Unmatched fixture title</title><form action="/home">'
                    body += '<label>User name<input name="username"></label>'
                    if cross_form:
                        body += '</form><form action="/home">'
                    body += '<label>Password<input type="password" name="password"></label>'
                    body += '<button type="submit">Log in</button></form><script src="/slow.js"></script>'
                    r.fulfill(body=body)

            page.route("**/*", route)
            value = init.InitializationBudget(
                Path(directory) / ("cross" if cross_form else "login"),
                host,
                "attempt",
                "nonce",
                "p2r",
            )
            value.page = page
            nav = w.SamePageNavigation(page, host, value.run_dir)
            original = w.initialization_navigation_options
            w.initialization_navigation_options = lambda: {"timeout": 20}

            def reset():
                w.safe_ui_login(
                    SimpleNamespace(snow_credentials=("fixture-user", "fixture-password")),
                    page,
                    host,
                    lambda phase: init.initialization_stage(value.run_dir, phase),
                    navigation=nav,
                )

            try:
                if cross_form:
                    with pytest.raises(w.WorkArenaError, match="login_form_structure_invalid"):
                        value.run(reset, lambda: page)
                    assert not submissions
                else:
                    value.run(reset, lambda: page)
                    assert submissions == [True]
                    assert nav.rows[0]["wait_timed_out"] is True
                    assert value.evidence.status == "ready"
            finally:
                nav.detach()
                w.initialization_navigation_options = original
                page.close()
        browser.close()


def test_same_page_timeout_keeps_native_ready_and_rejects_http_failure(tmp_path):
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import runpy,sys; d=runpy.run_path(sys.argv[1]); d['chromium_check'](sys.argv[2]); d['login_check'](sys.argv[2])",
            str(Path(__file__).resolve()),
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
