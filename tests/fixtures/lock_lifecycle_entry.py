"""真实 entry 执行期间启动独立后代，用于验证锁描述符生命周期。"""

import os
import sys
import time
import types
from pathlib import Path

import web_agent_governance.provenance as provenance
from web_agent_governance.runtime.entry import main

run_dir = Path(sys.argv[1])
provenance.runner_provenance = lambda *_: None
runner = types.ModuleType("web_agent_governance.runtime.runner")


def run(path):
    child = os.fork()
    if child == 0:
        if (path / "nested").exists():
            descriptor = int(os.environ["WKG_TEST_LOCK_FD"])
            opened = os.open("/dev/null", os.O_RDONLY)
            os.dup2(opened, descriptor)
            nested = os.fork()
            if nested == 0:
                try:
                    os.fstat(descriptor)
                    (path / "nested-ok").touch()
                finally:
                    os._exit(0)
            os.waitpid(nested, 0)
        if (path / "exec").exists():
            os.execl(sys.executable, sys.executable, "-c", "import time; time.sleep(30)")
        time.sleep(30)
        os._exit(0)
    (path / "child.pid").write_text(str(child))
    while True:
        time.sleep(0.1)


runner.run = run
sys.modules[runner.__name__] = runner
raise SystemExit(main())
