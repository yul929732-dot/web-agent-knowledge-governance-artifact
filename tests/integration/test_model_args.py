"""完整 runtime 的序列化边界检查；默认 CI 不安装重依赖。"""

import json
import os
import pickle
import subprocess
import sys
from dataclasses import asdict

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("WKG_TEST_RUNTIME") != "1", reason="Opt in with WKG_TEST_RUNTIME=1"
)


def test_model_args_can_be_rebuilt_by_another_process(tmp_path):
    from web_agent_governance.runtime.agentlab_adapter import DeepSeekModelArgs

    args = DeepSeekModelArgs(
        model_name="deepseek-flash", max_new_tokens=512, events_path=str(tmp_path / "events.jsonl")
    )
    fields = asdict(args)
    assert not ({"api_key", "client", "token"} & fields.keys())
    assert pickle.loads(pickle.dumps(args)) == args
    path = tmp_path / "args.json"
    path.write_text(json.dumps(fields))
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import json,sys; from web_agent_governance.runtime.agentlab_adapter import DeepSeekModelArgs; "
            "args=DeepSeekModelArgs(**json.load(open(sys.argv[1]))); assert args.max_calls==8",
            str(path),
        ],
        check=True,
    )


def test_trace_args_snapshot_pickle_boundary():
    from copy import deepcopy
    from pathlib import Path

    from agentlab.agents.generic_agent.agent_configs import FLAGS_GPT_4o

    from web_agent_governance.knowledge import load_knowledge
    from web_agent_governance.runtime.agentlab_adapter import DeepSeekModelArgs
    from web_agent_governance.runtime.tracing_agent import TraceGenericAgentArgs

    snapshot = load_knowledge(
        Path(__file__).resolve().parents[2] / "configs/knowledge/confirm-v1.json"
    )
    args = TraceGenericAgentArgs(
        chat_model_args=DeepSeekModelArgs(model_name="deepseek-flash"),
        flags=deepcopy(FLAGS_GPT_4o),
        snapshot=snapshot.model_dump(),
        selected=True,
    )
    rebuilt = pickle.loads(pickle.dumps(args))
    assert asdict(rebuilt) == asdict(args)
    assert rebuilt.snapshot is not args.snapshot
    assert not ({"api_key", "client", "token"} & asdict(rebuilt.chat_model_args).keys())


def test_haiku_and_historical_global_name_rebuild_in_another_process(tmp_path):
    from web_agent_governance.runtime.agentlab_adapter import ChatCompletionsModelArgs

    args = ChatCompletionsModelArgs(
        model_name="claude-haiku-5-5",
        max_new_tokens=512,
        events_path=str(tmp_path / "events.jsonl"),
    )
    assert not ({"api_key", "client", "token"} & asdict(args).keys())
    current = pickle.dumps(args, protocol=0)
    new_global = b"cweb_agent_governance.runtime.agentlab_adapter\nChatCompletionsModelArgs\n"
    old_global = b"cweb_agent_governance.runtime.agentlab_adapter\nDeepSeekModelArgs\n"
    assert new_global in current
    # 协议GLOBAL按历史module/name解析；不仅是新类自身roundtrip。
    legacy = current.replace(new_global, old_global)
    path = tmp_path / "legacy-args.pkl"
    path.write_bytes(legacy)
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import pickle,sys; from web_agent_governance.runtime.agentlab_adapter import ChatCompletionsModelArgs; "
            'a=pickle.load(open(sys.argv[1],"rb")); assert type(a) is ChatCompletionsModelArgs; '
            'assert a.model_name=="claude-haiku-5-5" and a.max_new_tokens==512',
            str(path),
        ],
        check=True,
    )


@pytest.mark.parametrize("output_tokens", [512, 2048])
def test_runner_preserves_input_budget_and_serializes_actual_output(
    tmp_path, monkeypatch, output_tokens
):
    from agentlab.experiments.loop import ExpArgs

    from web_agent_governance.contracts import ModelConfig, SmokeConfig
    from web_agent_governance.runtime import runner, smoke_task

    config = SmokeConfig(model=ModelConfig(max_output_tokens=output_tokens))
    (tmp_path / "resolved_config.json").write_text(config.model_dump_json())
    captured = []

    class BeforeBrowser(RuntimeError):
        pass

    def capture_before_browser(experiment, path):
        captured.append(experiment.agent_args.chat_model_args)
        raise BeforeBrowser("captured actual runner arguments without browser or model")

    monkeypatch.setattr(ExpArgs, "prepare", capture_before_browser)
    monkeypatch.setattr(smoke_task, "register_smoke", lambda: None)
    with pytest.raises(BeforeBrowser):
        runner.run(tmp_path)
    args = captured[0]
    assert args.max_input_tokens == 16384
    assert args.max_new_tokens == output_tokens
    assert args.max_total_tokens == 16384 + output_tokens
    path = tmp_path / "actual-runner-args.pkl"
    path.write_bytes(pickle.dumps(args))
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import pickle,sys; from dataclasses import asdict; "
            'a=pickle.load(open(sys.argv[1],"rb")); '
            "assert a.max_input_tokens==16384; "
            "assert a.max_new_tokens==int(sys.argv[2]); "
            "assert a.max_total_tokens==16384+int(sys.argv[2]); "
            "assert not ({'api_key','client','token'} & asdict(a).keys())",
            str(path),
            str(output_tokens),
        ],
        check=True,
    )


def test_workarena_runner_and_actual_make_model_preserve_expanded_budget(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from agentlab.experiments.loop import ExpArgs

    from web_agent_governance.contracts import (
        ModelConfig,
        WorkArenaConfig,
        WorkArenaFixedConfig,
        fixed_config_sha256,
    )
    from web_agent_governance.runtime import chat_completions, runner, workarena
    from web_agent_governance.runtime.agentlab_adapter import ChatCompletionsModelArgs

    config = WorkArenaConfig(
        model=ModelConfig(
            model_name="claude-haiku-5-5",
            max_calls=24,
            wall_seconds=360,
            max_output_tokens=2048,
        ),
        max_steps=20,
        source_config_sha256="0" * 64,
        fixed_config_sha256=fixed_config_sha256(WorkArenaFixedConfig()),
        instance_host="https://workarenapublic25.service-now.com",
        instance_label="offline",
    )
    (tmp_path / "resolved_config.json").write_text(config.model_dump_json())
    captured = []

    class BeforeBrowser(RuntimeError):
        pass

    def capture_before_browser(experiment, path):
        captured.append(experiment)
        raise BeforeBrowser("offline capture without browser or model request")

    monkeypatch.setattr(ExpArgs, "prepare", capture_before_browser)
    monkeypatch.setattr(workarena, "register_workarena", lambda *args: None)
    with pytest.raises(BeforeBrowser):
        runner.run(tmp_path)
    experiment = captured[0]
    assert experiment.env_args.max_steps == 20
    assert experiment.agent_args.flags.use_thinking is False
    args = experiment.agent_args.chat_model_args
    assert (args.max_calls, args.wall_seconds, args.max_new_tokens) == (24, 360, 2048)
    fields = asdict(args)
    assert not ({"api_key", "client", "token"} & fields.keys())
    rebuilt = ChatCompletionsModelArgs(**json.loads(json.dumps(fields)))
    assert pickle.loads(pickle.dumps(args)) == rebuilt

    # 替换整个环境映射和SDK构造器，真实make_model不会读取本机密钥或请求网络。
    monkeypatch.setattr(chat_completions.os, "environ", {"TOAPIS_API_KEY": "offline-sentinel"})
    monkeypatch.setattr(chat_completions.time, "monotonic", lambda: 1000)
    clients = []

    def fake_client(**kwargs):
        clients.append(kwargs)
        return SimpleNamespace(close=kwargs["http_client"].close)

    monkeypatch.setattr(chat_completions, "OpenAI", fake_client)
    model = rebuilt.make_model()
    try:
        assert model.config == config.model
        assert model.deadline == 1360
        assert clients[0]["api_key"] == "offline-sentinel"
        assert clients[0]["max_retries"] == 0
        assert "offline-sentinel" not in model.config.model_dump_json()
    finally:
        model.close()
