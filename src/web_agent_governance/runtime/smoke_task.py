"""本地可复位的工程任务；不能代替 WorkArena 性能实验。"""

from typing import Any

from browsergym.core.registration import register_task
from browsergym.core.task import AbstractBrowserTask
from playwright.sync_api import Page


class ConfirmTask(AbstractBrowserTask):
    @classmethod
    def get_task_id(cls) -> str:
        return "wkg.click-confirm"

    def setup(self, page: Page) -> tuple[str, dict[str, Any]]:
        page.set_content("""<!doctype html><html lang="en"><title>Engineering smoke</title>
        <body><h1>Local engineering task</h1>
        <button onclick="document.querySelector('#result').textContent='CONFIRMED'">Confirm</button>
        <p id="result">Waiting</p></body></html>""")
        return "Click the Confirm button once.", {
            "purpose": "engineering_smoke",
            "browser_version": page.context.browser.version if page.context.browser else None,
        }

    def validate(self, page: Page, chat_messages: Any) -> tuple[float, bool, str, dict[str, Any]]:
        complete = page.locator("#result").inner_text() == "CONFIRMED"
        return (
            float(complete),
            complete,
            "",
            {"browser_version": page.context.browser.version if page.context.browser else None},
        )


def register_smoke() -> None:
    register_task(ConfirmTask.get_task_id(), ConfirmTask)
