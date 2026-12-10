"""通过真实 runtime.entry 构造短命中间父与脱离 session 的离线后代。"""

import os
import subprocess
import sys
import time
import types
from pathlib import Path

from web_agent_governance.runtime.entry import main

run_dir = Path(sys.argv[1])
runner = types.ModuleType("web_agent_governance.runtime.runner")


def run(path):
    if (path / "spawn-on-term").exists():
        child_code = (
            "import signal,subprocess,sys,time;from pathlib import Path;"
            'defn="def on_term(*_):\\n'
            " p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'],start_new_session=True)\\n"
            " Path(sys.argv[1]).write_text(str(p.pid))\\n"
            ' signal.signal(signal.SIGTERM,signal.SIG_IGN)\\n";'
            "exec(defn);signal.signal(signal.SIGTERM,on_term);"
            "Path(sys.argv[2]).touch();time.sleep(30)"
        )
        child_args = [str(path / "second.pid"), str(path / "child-ready")]
    else:
        child_code = "import time;time.sleep(30)"
        child_args = []
    middle_code = (
        "import os,subprocess,sys;from pathlib import Path;"
        "env=os.environ.copy();env.pop('WKG_RUN_ATTEMPT_ID',None);"
        f"p=subprocess.Popen([sys.executable,'-c',{child_code!r},*{child_args!r}],env=env,start_new_session=True);"
        "Path(sys.argv[1]).write_text(str(p.pid))"
    )
    subprocess.run([sys.executable, "-c", middle_code, str(path / "orphan.pid")], check=True)
    pid = int((path / "orphan.pid").read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if Path(f"/proc/{pid}/stat").exists():
            import psutil

            if psutil.Process(pid).ppid() == os.getpid() and (
                not child_args or (path / "child-ready").exists()
            ):
                (path / "adopted").touch()
                break
        time.sleep(0.01)
    else:
        raise RuntimeError("orphan was not adopted")
    if (path / "complete").exists():
        return 0
    while True:
        time.sleep(0.05)


runner.run = run
sys.modules[runner.__name__] = runner
raise SystemExit(main())
