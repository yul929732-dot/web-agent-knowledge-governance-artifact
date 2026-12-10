"""测试专属启动入口：只使用本机Chromium，不访问供应商。"""

import os
import select
import sys
import time
from pathlib import Path

root = Path(sys.argv[1])
gate = int(sys.argv[2])
ready, _, _ = select.select([gate], [], [], 10)
granted = bool(ready) and os.read(gate, 1) == b"G"
os.close(gate)
if not granted:
    raise SystemExit(75)
(root / "agent-started").write_text("explicit offline test")
if (root / "use-browser").exists():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content("<button>Offline confirmation</button>")
        (root / "browser-started").write_text(browser.version)
        while True:
            time.sleep(0.05)
else:
    while True:
        time.sleep(0.05)
