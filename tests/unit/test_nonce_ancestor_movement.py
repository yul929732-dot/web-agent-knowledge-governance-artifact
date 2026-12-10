"""nonce 祖先在进程生命周期中上移时归属仍成立；祖先全部消失时仍拒绝。

Chromium/Playwright 退出时 Node 中间进程会先走，子进程最近的带 nonce 活祖先随之上移。
登记时的祖先 PID 与停止时的祖先 PID 不同是正常现象，不能据此判定身份被篡改；
真正的边界是 identity() 是否仍能证明「自身或真实父链上存在带 nonce 的活祖先」。

前两条用例只把「祖先查找」这一外部观测替换成固定值，identity() / matching() 本体
仍真实执行；第三条用例在 Linux 上构造真实的 subreaper 收养链路，不做任何 patch。
"""

import os
import subprocess
import sys
import time

import pytest

from web_agent_governance.worker import processes
from web_agent_governance.worker.processes import NONCE_ENV, RecoveryBlocked, identity, matching

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="nonce 祖先链只在 Linux 上有内核出生身份"
)


def _saved_identity(process: "processes.psutil.Process", ancestor_pid: int) -> dict:
    """按登记时的真实内核出生身份构造记录，只把祖先 PID 设成与当前不同的值。"""
    created = process.create_time()
    birth = processes._linux_birth(process.pid)
    assert birth is not None, "Linux 上必须能读到内核启动标识"
    saved = {
        "pid": process.pid,
        "pgid": os.getpgid(process.pid),
        "create_time": created,
        "cmdline": process.cmdline(),
        "linux_boot_id": birth[0],
        "linux_start_ticks": birth[1],
        "linux_boot_time": created - birth[1] / os.sysconf("SC_CLK_TCK"),
        "nonce_ancestor": {
            "pid": ancestor_pid,
            "linux_boot_id": birth[0],
            "linux_start_ticks": max(birth[1] - 10, 1),
        },
    }
    return saved


def _start_child_without_nonce() -> subprocess.Popen:
    """起一个自身环境不带 nonce 的子进程：归属只能靠祖先链证明。"""
    env = {key: value for key, value in os.environ.items() if key != NONCE_ENV}
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        env=env,
        start_new_session=True,
    )


def test_matching_accepts_moved_nonce_ancestor(monkeypatch):
    """祖先从登记值上移为另一个 PID：旧代码抛 nonce_ancestor_changed，新代码通过。"""
    nonce = "ancestor-moved"
    child = _start_child_without_nonce()
    try:
        process = processes.psutil.Process(child.pid)
        saved = _saved_identity(process, ancestor_pid=111111)
        # 只替换「祖先查找」这一外部观测，identity() 本体仍真实执行验证与重试。
        monkeypatch.setattr(
            processes,
            "_nonce_ancestor",
            lambda _process, _nonce: {
                "pid": 222222,
                "linux_boot_id": saved["linux_boot_id"],
                "linux_start_ticks": max(saved["linux_start_ticks"] - 1, 1),
            },
        )
        assert processes._same_birth(process, saved) is True
        assert matching(saved, nonce) is not None
        # 停止确认侧不能把正常上移记成 ancestor_unknown。
        unknown: list[str] = []
        assert processes._probe_identity(process.pid, saved, nonce, unknown) is True
        assert not any(item.startswith("ancestor_unknown") for item in unknown)
    finally:
        child.kill()
        child.wait()


def test_matching_still_rejects_when_nonce_ancestor_is_gone(monkeypatch):
    """父链上没有任何带 nonce 的活祖先：真实 identity() 仍抛 nonce_not_verified。"""
    nonce = "ancestor-gone"
    child = _start_child_without_nonce()
    try:
        process = processes.psutil.Process(child.pid)
        saved = _saved_identity(process, ancestor_pid=111111)
        # 不 patch identity：让它真实走完重试与 verified 判定，只把祖先查找置空。
        monkeypatch.setattr(processes, "_nonce_ancestor", lambda _process, _nonce: None)
        with pytest.raises(RecoveryBlocked, match="nonce_not_verified"):
            matching(saved, nonce)
        # 祖先全部消失时停止确认也不得认为已绑定。
        assert processes._ancestor_bound(process, saved, nonce) is False
    finally:
        child.kill()
        child.wait()


def test_matching_accepts_real_reparent_to_subreaper(tmp_path):
    """真实链路：S（带 nonce，subreaper）→ M（带 nonce）→ C（无 nonce）。

    M 退出后 C 被 S 收养，最近带 nonce 的活祖先从 M 上移为 S；全程不做任何 patch。
    中间进程等到 go 文件才退出，保证 identity() 取样时最近的带 nonce 祖先确实是 M，
    不会因为时序问题退化成「登记时祖先就已经是 S」而空测。
    """
    nonce = "ancestor-reparent"
    ready = tmp_path / "grandchild.pid"
    middle_pid_file = tmp_path / "middle.pid"
    go = tmp_path / "go"
    # 中间进程：带 nonce，起一个不带 nonce 的孙进程，登记两个 pid 后等待放行。
    middle_code = f"""
import os, subprocess, sys, time
from pathlib import Path
env = {{k: v for k, v in os.environ.items() if k != {NONCE_ENV!r}}}
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], env=env)
Path({str(ready)!r}).write_text(str(child.pid))
Path({str(middle_pid_file)!r}).write_text(str(os.getpid()))
deadline = time.monotonic() + 30
while not Path({str(go)!r}).exists() and time.monotonic() < deadline:
    time.sleep(0.02)
"""
    # 入口进程：把自己设成 subreaper，再起中间进程。
    entry_code = f"""
import ctypes, ctypes.util, subprocess, sys, time
libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
assert libc.prctl(36, 1) == 0
subprocess.Popen([sys.executable, "-c", {middle_code!r}])
time.sleep(120)
"""
    entry = subprocess.Popen(
        [sys.executable, "-c", entry_code],
        env={**os.environ, NONCE_ENV: nonce},
        start_new_session=True,
    )
    child = None
    try:
        deadline = time.monotonic() + 20
        while not (ready.exists() and middle_pid_file.exists()):
            assert time.monotonic() < deadline, "middle process did not start its child"
            time.sleep(0.02)
        middle_pid = int(middle_pid_file.read_text())
        child = processes.psutil.Process(int(ready.read_text()))
        saved = identity(child, nonce)
        # 关键前提：登记时最近的带 nonce 活祖先必须是中间进程，否则这条用例测不到上移。
        assert saved["nonce_ancestor"]["pid"] == middle_pid
        go.write_text("go")
        # 等中间进程退出、子进程被 subreaper 入口收养。
        deadline = time.monotonic() + 20
        while child.ppid() != entry.pid:
            assert time.monotonic() < deadline, "child was not reparented to the subreaper"
            time.sleep(0.05)
        assert matching(saved, nonce) is not None
    finally:
        if child is not None:
            child.kill()
        entry.kill()
        entry.wait()
