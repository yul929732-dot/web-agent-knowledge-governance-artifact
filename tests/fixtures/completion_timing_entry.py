"""离线入口：在指定时间完成，等待 supervisor 读取。"""

import json
import os
import sys
import time
from pathlib import Path

fd = int(sys.argv[2])
gate = os.read(fd, 128)
os.close(fd)
assert gate.startswith(b"G")
time.sleep(float((Path(sys.argv[1]) / "delay").read_text()))
Path(sys.argv[3]).write_text(
    json.dumps(
        {
            "returncode": 0,
            "nonce": os.environ["WKG_RUN_ATTEMPT_ID"],
            "completed_monotonic": time.monotonic(),
        }
    )
)
while True:
    time.sleep(1)
