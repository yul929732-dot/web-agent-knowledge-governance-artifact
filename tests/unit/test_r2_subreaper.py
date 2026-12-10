import json
import os
import signal
import sys
import uuid
from pathlib import Path

import psutil
import pytest

from web_agent_governance.provenance import provenance
from web_agent_governance.runtime.supervisor import execute

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux subreaper")


@pytest.mark.parametrize("mode", ["cancel", "complete", "budget", "spawn-on-term"])
def test_real_entry_adopts_detached_orphan_and_stops_it(tmp_path, mode):
    run = tmp_path / "runs" / "offline"
    run.mkdir(parents=True)
    control = tmp_path / "control" / "offline.json"
    if mode == "complete":
        (run / "complete").touch()
    if mode == "spawn-on-term":
        (run / "spawn-on-term").touch()
    provenance(run)
    fixture = Path(__file__).parents[1] / "fixtures" / "subreaper_entry.py"
    orphan = None
    try:
        outcome = execute(
            run,
            control,
            str(uuid.uuid4()),
            "offline",
            3 if mode == "budget" else 10,
            tick=lambda: mode not in {"complete", "budget"} and (run / "adopted").exists(),
            entry_command=(sys.executable, str(fixture)),
        )
        orphan = int((run / "orphan.pid").read_text())
        assert (run / "adopted").exists()
        marker = json.loads(control.with_name(control.name + ".subreaper.json").read_text())
        assert marker["enabled"] is True
        events = tmp_path / "research-state" / "offline" / "stop-confirmation-events.jsonl"
        assert outcome.stopped, events.read_text() if events.exists() else "no stop event"
        assert (
            outcome.management_reason
            == {
                "complete": None,
                "budget": "budget_exceeded",
                "cancel": "cancelled",
                "spawn-on-term": "cancelled",
            }[mode]
        )
        assert (
            not psutil.pid_exists(orphan) or psutil.Process(orphan).status() == psutil.STATUS_ZOMBIE
        )
        if mode == "spawn-on-term":
            second = int((run / "second.pid").read_text())
            assert (
                not psutil.pid_exists(second)
                or psutil.Process(second).status() == psutil.STATUS_ZOMBIE
            )
    finally:
        if orphan is None and (run / "orphan.pid").exists():
            orphan = int((run / "orphan.pid").read_text())
        if orphan is not None:
            try:
                os.kill(orphan, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if (run / "second.pid").exists():
            try:
                os.kill(int((run / "second.pid").read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass
