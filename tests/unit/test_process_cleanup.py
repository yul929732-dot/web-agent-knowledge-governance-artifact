"""Probe独立wall alarm不依赖浏览器或真实API。"""

import os
import signal
import sys
import time

import pytest


@pytest.mark.skipif(os.name != "posix", reason="Process cleanup requires POSIX")
def test_probe_alarm_reports_budget_without_reading_env(tmp_path, monkeypatch):
    import json

    from web_agent_governance import cli
    from web_agent_governance.contracts import ModelConfig

    monkeypatch.setenv("DEEPSEEK_API_KEY", "local-test-secret")
    monkeypatch.setattr(cli, "load_dotenv", lambda *args, **kwargs: True)
    monkeypatch.setattr(cli, "new_run", lambda kind: tmp_path)
    monkeypatch.setattr(cli, "provenance", lambda path: None)
    monkeypatch.setattr(cli, "ModelConfig", lambda **kwargs: ModelConfig(wall_seconds=0.05))
    monkeypatch.setattr(sys, "argv", ["wkg", "model-probe", "--allow-api"])

    class SlowModel:
        def __init__(self, *args):
            pass

        def __call__(self, messages):
            time.sleep(2)
            pytest.fail("Probe should have timed out")

        def close(self):
            pass

    monkeypatch.setattr(cli, "ChatCompletionsModel", SlowModel)
    assert cli.main() == 1
    assert json.loads((tmp_path / "episode.json").read_text())["status"] == "budget_exceeded"
    assert signal.getitimer(signal.ITIMER_REAL)[0] == 0
