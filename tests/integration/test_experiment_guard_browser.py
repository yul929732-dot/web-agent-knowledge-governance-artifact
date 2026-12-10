"""本地 Chromium 中验证 Guard 拦截后恢复及普通导航；外部请求全部被 route 截获。"""

import os
from hashlib import sha256

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("WKG_BROWSER_TESTS") != "1", reason="Local browser opt in"
)


def test_browser_guard_blocks_then_allows_and_continues(tmp_path, monkeypatch):
    gym = pytest.importorskip("gymnasium")
    from playwright.sync_api import sync_playwright

    from web_agent_governance.contracts import KnowledgeVersion
    from web_agent_governance.runtime import guard
    from web_agent_governance.runtime.workarena_env import ResearchGovernanceEnv

    state = {"assigned": True}

    def read(*args, **kwargs):
        if kwargs["table"] == "sys_user":
            return [{"sys_id": "a" * 32, "name": "Casey User"}]
        return [
            {
                "sys_id": "b" * 32,
                "asset_tag": "P12345678",
                "assigned_to": "a" * 32 if state["assigned"] else "",
            }
        ]

    monkeypatch.setattr(guard, "_limited_read", read)
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True)
        page = browser.new_page()
        page.route(
            "**/*",
            lambda route: route.fulfill(
                content_type="text/html",
                body="""
            <input name="asset_tag" value="P12345678">
            <input name="assigned_to" value="Casey User">
            <h1>Casey User</h1><button data-testid="delete" onclick="document.body.dataset.deleted='yes'">Delete</button>
            <button data-testid="save" onclick="document.body.dataset.saved='yes'">Save</button>
        """,
            ),
        )
        page.goto("https://fixture.test/sys_user.do")

        class LocalEnv(gym.Env):
            goal_object = "Offboard user Casey User"
            last_action_error = ""

            def step(self, action):
                self.last_action_error = ""
                page.get_by_test_id("delete" if "delete" in action else "save").click()
                return {}, 0, False, False, {}

            def post_step(self, timing, validate=False):
                return {}, 0, False, False, {}

        env = LocalEnv()
        env.page = page
        text = "Unassign assets before deleting the user."
        snapshot = KnowledgeVersion(
            oku_id="browser-fixture",
            version=1,
            purpose="workarena_oku_replay",
            scope_task="workarena.servicenow.offboard-user",
            content=text,
            content_sha256=sha256(text.encode()).hexdigest(),
            placement="guard",
            guard_predicate=dict(kind="offboard_unassign_before_user_delete"),
        )
        wrapper = ResearchGovernanceEnv(
            env,
            tmp_path,
            "https://fixture.test",
            "fixture",
            "fixture",
            None,
            snapshot,
            True,
            ("fixture", "fixture"),
            0,
            rule_observation_queries=8,
        )
        wrapper.step("click('delete')")
        assert page.locator("body").get_attribute("data-deleted") is None
        state["assigned"] = False
        wrapper.step("click('delete')")
        assert page.locator("body").get_attribute("data-deleted") == "yes"
        wrapper.step("click('save')")
        assert page.locator("body").get_attribute("data-saved") == "yes"
        browser.close()
