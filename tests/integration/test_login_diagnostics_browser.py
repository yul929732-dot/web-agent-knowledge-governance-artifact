"""真正 Chromium 页面的离线登录失败诊断；全部请求由内存 fixture 提供。"""

import json
import os
from types import SimpleNamespace

import pytest

from web_agent_governance.runtime import login_diagnostics, workarena

pytestmark = pytest.mark.skipif(
    os.environ.get("WKG_BROWSER_TESTS") != "1", reason="Local browser opt in"
)
SECRET = "URL_INPUT_SYNTHETIC_SECRET"
HOST = "https://fixture.test"


@pytest.fixture
def page():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_default_timeout(250)
        page.set_default_navigation_timeout(250)
        # page route 优先于被测 context route，保证不产生外部请求。
        page.route(
            "**/*",
            lambda route: route.fulfill(
                body=(
                    '<title>Log in | ServiceNow</title><form action="/login.do?secret='
                    + SECRET
                    + '">'
                    '<label>User name<input name="username" value="' + SECRET + '"></label>'
                    '<label>Password<input type="password" value="' + SECRET + '"></label>'
                    '<button type="button">Log in</button></form>'
                ),
                content_type="text/html",
            ),
        )
        try:
            yield page
        finally:
            browser.close()


@pytest.mark.parametrize("disabled", [False, True])
def test_real_click_without_navigation_and_click_timeout(page, tmp_path, disabled):
    if disabled:
        page.context.add_init_script(
            "document.addEventListener('DOMContentLoaded', () => { document.querySelector('button').disabled = true; });"
        )
    path = tmp_path / "private/login-diagnostics.json"
    with pytest.raises(workarena.WorkArenaError, match="login_submit_failed_TimeoutError"):
        workarena.safe_ui_login(
            SimpleNamespace(snow_credentials=(SECRET, SECRET)), page, HOST, diagnostics_path=path
        )
    data = json.loads(path.read_bytes())
    assert data["click_returned"] is (not disabled)
    assert data["navigation_completed"] is False
    assert data["login_form_visible"] is True and data["login_button_count"] == 1
    assert data["observation_status"] == "complete" and SECRET not in path.read_text()
    assert data["call_stage"] == ("submit_click" if disabled else "navigation_wait")
    assert data["initial_goto_returned"] and data["initial_http_status"] == 200
    assert data["network"]["main_document_status"] == 200
    assert data["network"]["domcontentloaded_seen"] and data["network"]["load_seen"]
    assert data["network"]["diagnostic_errors"] == 0
    assert data["network"]["resource_counts"] == {"started": 1, "finished": 1, "failed": 0}


def test_real_form_submit_returns_when_dom_ready_with_unfinished_image(page):
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    pending = []
    page.unroute("**/*")

    def fixture(route):
        if route.request.url == HOST + "/never.png":
            pending.append(route)
        elif route.request.url == HOST + "/home":
            route.fulfill(
                body='<title>Home</title><h1>Ready</h1><img src="/never.png">',
                content_type="text/html",
            )
        else:
            route.fulfill(
                body=(
                    '<title>Log in | ServiceNow</title><form method="post" action="/home">'
                    '<label>User name<input name="username"></label>'
                    '<label>Password<input name="password" type="password"></label>'
                    '<button type="submit">Log in</button></form>'
                ),
                content_type="text/html",
            )

    page.route("**/*", fixture)
    try:
        workarena.safe_ui_login(SimpleNamespace(snow_credentials=(SECRET, SECRET)), page, HOST)
        assert page.url == HOST + "/home"
        assert page.get_by_label("User name").count() == 0
        assert pending and page.evaluate("document.readyState") == "interactive"
        with pytest.raises(PlaywrightTimeoutError):
            page.wait_for_load_state("load", timeout=100)
    finally:
        for route in pending:
            route.abort()


@pytest.mark.parametrize("resource_kind", ["font", "image"])
def test_initial_login_dom_ready_with_unfinished_asset(page, resource_kind):
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    pending = []
    page.unroute("**/*")
    asset = (
        "<style>@font-face {font-family:fixture;src:url(/never.woff2);font-display:swap}"
        "body {font-family:fixture, sans-serif}</style>"
        if resource_kind == "font"
        else '<img src="/never.png">'
    )

    def fixture(route):
        if route.request.url in {HOST + "/never.woff2", HOST + "/never.png"}:
            pending.append(route)
        else:
            route.fulfill(
                body=(
                    "<title>Log in | ServiceNow</title>"
                    + asset
                    + '<form action="/home"><label>User name<input name="username"></label>'
                    '<label>Password<input name="password" type="password"></label>'
                    '<button type="submit">Log in</button></form>'
                    '<script>document.querySelector("form").onsubmit = event => {'
                    'event.preventDefault(); history.pushState({}, "", "/home"); '
                    'document.querySelector("form").remove(); };</script>'
                ),
                content_type="text/html",
            )

    page.route("**/*", fixture)
    try:
        workarena.safe_ui_login(SimpleNamespace(snow_credentials=(SECRET, SECRET)), page, HOST)
        assert page.url == HOST + "/home"
        assert pending and pending[0].request.resource_type == resource_kind
        assert page.get_by_label("User name").count() == 0
        assert page.evaluate("document.readyState") == "interactive"
        with pytest.raises(PlaywrightTimeoutError):
            page.wait_for_load_state("load", timeout=100)
    finally:
        for route in pending:
            route.abort()


def test_post_login_head_script_loading_does_not_block_authentication_wait(page):
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    pending = []
    page.unroute("**/*")

    def fixture(route):
        if route.request.url == HOST + "/never.js":
            pending.append(route)
        elif route.request.url == HOST + "/home":
            route.fulfill(
                body=(
                    '<html><head><title>Home</title><script src="/never.js"></script>'
                    "</head><body><h1>Ready after script</h1></body></html>"
                ),
                content_type="text/html",
            )
        else:
            route.fulfill(
                body=(
                    '<title>Log in | ServiceNow</title><form method="post" action="/home">'
                    '<label>User name<input name="username"></label>'
                    '<label>Password<input name="password" type="password"></label>'
                    '<button type="submit">Log in</button></form>'
                ),
                content_type="text/html",
            )

    page.route("**/*", fixture)
    try:
        workarena.safe_ui_login(SimpleNamespace(snow_credentials=(SECRET, SECRET)), page, HOST)
        assert page.url == HOST + "/home"
        assert page.get_by_label("User name").count() == 0
        assert pending and page.evaluate("document.readyState") == "loading"
        # 只证明认证状态等待退出；任务正文仍被head脚本阻塞，必须留给后置检查。
        assert page.locator("h1").count() == 0
        with pytest.raises(PlaywrightTimeoutError):
            page.wait_for_load_state("domcontentloaded", timeout=100)
    finally:
        for route in pending:
            route.abort()


def test_spa_form_disappears_without_navigation_event(page):
    page.unroute("**/*")
    dom_ready = []
    documents = []
    page.on("domcontentloaded", lambda _: dom_ready.append(True))
    page.on(
        "request",
        lambda request: (
            documents.append(request.url) if request.resource_type == "document" else None
        ),
    )
    page.route(
        "**/*",
        lambda route: route.fulfill(
            body=(
                '<title>Log in | ServiceNow</title><form action="/home">'
                '<label>User name<input name="username"></label>'
                '<label>Password<input name="password" type="password"></label>'
                '<button type="submit">Log in</button></form>'
                '<script>document.querySelector("form").onsubmit = event => {'
                'event.preventDefault(); history.pushState({}, "", "/home"); '
                'document.querySelector("form").remove(); };</script>'
            ),
            content_type="text/html",
        ),
    )
    workarena.safe_ui_login(SimpleNamespace(snow_credentials=(SECRET, SECRET)), page, HOST)
    assert page.url == HOST + "/home"
    assert page.get_by_label("User name").count() == 0
    # pushState没有新document/DOMContentLoaded；状态等待不依赖新的生命周期事件。
    assert len(documents) == len(dom_ready) == 1


def test_real_page_closed_and_url_secrets_are_not_persisted(page):
    page.goto(HOST + "/welcome.do?password=" + SECRET + "#" + SECRET)
    page.close()
    data = login_diagnostics.observe_login(page, HOST, {})
    assert data["page_inspectable"] is False and data["path_class"] == "welcome"
    assert data["login_form_visible"] is None and data["login_button_count"] is None
    assert SECRET not in json.dumps(data)


def test_real_form_disappeared_is_false_and_button_count_zero(page):
    page.goto(HOST)
    page.evaluate("document.querySelector('form').remove()")
    data = login_diagnostics.observe_login(page, HOST, {})
    assert data["observation_status"] == "complete"
    assert data["login_form_visible"] is False and data["login_button_count"] == 0


def test_signal_guard_interrupts_real_playwright_rpc(page, monkeypatch):
    import time

    page.goto(HOST)
    monkeypatch.setattr(login_diagnostics, "OBSERVATION_SECONDS", 0.05)
    started = time.monotonic()
    status = login_diagnostics.bounded_observation(
        lambda: page.evaluate(
            "() => { const end = Date.now() + 2000; while (Date.now() < end) {} }"
        )
    )
    assert status == "timed_out" and time.monotonic() - started < 1
    assert page.title() == "Log in | ServiceNow"
