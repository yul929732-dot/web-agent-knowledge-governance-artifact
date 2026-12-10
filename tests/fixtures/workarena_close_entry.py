"""离线模拟：真实评估已经写盘，close 仍阻塞；不启动浏览器或发 HTTP。"""

import os
import select
import sys
import time
from pathlib import Path

from web_agent_governance.evidence.export import write_json

root = Path(sys.argv[1])
gate = int(sys.argv[2])
ready, _, _ = select.select([gate], [], [], 10)
granted = bool(ready) and os.read(gate, 1) == b"G"
os.close(gate)
if not granted:
    raise SystemExit(75)
write_json(
    root / "upstream" / "offline" / "summary_info.json",
    {
        "cum_reward": 1,
        "n_steps": 1,
        "terminated": True,
        "truncated": False,
    },
)
(root / "close-started").write_text("offline close is blocked")
while True:
    time.sleep(0.05)
