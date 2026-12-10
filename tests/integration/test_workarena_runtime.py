"""有界进程停止与已写盘任务评估保持分离；全程无实例或模型调用。"""

import json
import sys
from pathlib import Path

from web_agent_governance.contracts import WorkArenaConfig
from web_agent_governance.evidence.export import sha256_bytes, write_json
from web_agent_governance.runtime.runner import recover_result
from web_agent_governance.runtime.supervisor import execute


def test_summary_success_survives_supervised_close_timeout(tmp_path):
    config = WorkArenaConfig.model_validate_json(Path("configs/workarena-sort.json").read_bytes())
    run_dir = tmp_path / "offline-run"
    run_dir.mkdir()
    write_json(run_dir / "resolved_config.json", config.model_dump(mode="json"))
    write_json(run_dir / "environment-evidence.json", {"browser_version": "offline-build"})
    control = tmp_path / "control.json"
    fixture = Path(__file__).parents[1] / "fixtures/workarena_close_entry.py"
    outcome = execute(
        run_dir, control, "attempt", "offline", 1, entry_command=(sys.executable, str(fixture))
    )
    assert outcome.management_reason == "budget_exceeded" and outcome.stopped
    assert json.loads(control.read_bytes())["stopped"] is True
    assert (run_dir / "close-started").exists()
    assert recover_result(run_dir) == 0
    result = json.loads((run_dir / "worker-result.json").read_bytes())
    assert result["status"] == "succeeded" and result["evaluation"]["reward"] == 1
    snapshot = json.loads((run_dir / "task-summary.json").read_bytes())
    summary = run_dir / snapshot["source"]["path"]
    assert sha256_bytes(summary.read_bytes()) == snapshot["source"]["sha256"]
    assert snapshot["reward"] == 1 and snapshot["terminated"] is True


def test_official_exp_args_pickle_never_contains_instance_credentials(tmp_path, monkeypatch):
    import os
    import pickle
    from copy import deepcopy
    from dataclasses import asdict

    import pytest

    if os.environ.get("WKG_TEST_RUNTIME") != "1":
        pytest.skip("Opt in with WKG_TEST_RUNTIME=1")
    from agentlab.agents.generic_agent.agent_configs import FLAGS_GPT_4o
    from agentlab.agents.generic_agent.generic_agent import GenericAgentArgs
    from agentlab.experiments.loop import EnvArgs, ExpArgs

    from web_agent_governance.runtime.agentlab_adapter import DeepSeekModelArgs
    from web_agent_governance.runtime.workarena import ADAPTER_ID

    secrets = [
        "UNIQUE_SNOW_USER_SENTINEL",
        "UNIQUE_SNOW_PASSWORD_SENTINEL",
        "UNIQUE_API_KEY_SENTINEL",
    ]
    monkeypatch.setenv("SNOW_INSTANCE_UNAME", secrets[0])
    monkeypatch.setenv("SNOW_INSTANCE_PWD", secrets[1])
    monkeypatch.setenv("DEEPSEEK_API_KEY", secrets[2])
    model_args = DeepSeekModelArgs(
        model_name="deepseek-flash", events_path=str(tmp_path / "events.jsonl")
    )
    experiment = ExpArgs(
        agent_args=GenericAgentArgs(chat_model_args=model_args, flags=deepcopy(FLAGS_GPT_4o)),
        env_args=EnvArgs(
            task_name=ADAPTER_ID, task_seed=0, max_steps=8, record_video=False, storage_state=None
        ),
        enable_debug=False,
    )
    experiment.prepare(tmp_path / "upstream")
    serialized = (experiment.exp_dir / "exp_args.pkl").read_bytes()
    exported = json.dumps(asdict(experiment), default=str)
    assert all(secret.encode() not in serialized and secret not in exported for secret in secrets)
    rebuilt = pickle.loads(serialized)
    assert rebuilt.env_args.task_kwargs is None
    assert rebuilt.env_args.record_video is False and rebuilt.env_args.storage_state is None
