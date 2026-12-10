"""固定自有Confirm观察+MockTransport，不调用付费模型，不改生产tokenizer。"""

import gzip
import json
import os
import pickle
from copy import deepcopy
from pathlib import Path

import httpx
import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("WKG_TEST_RUNTIME") != "1", reason="Explicit runtime opt in"
)

ROOT = Path(__file__).resolve().parents[2]


def build(tmp_path, monkeypatch, trace, responses, selected=False, max_tokens=16384):
    import tiktoken
    from agentlab.agents.generic_agent.agent_configs import FLAGS_GPT_4o
    from agentlab.agents.generic_agent.generic_agent import GenericAgentArgs
    from agentlab.llm import llm_utils

    from web_agent_governance.knowledge import load_knowledge
    from web_agent_governance.runtime.agentlab_adapter import DeepSeekModelArgs
    from web_agent_governance.runtime.deepseek import DeepSeekChatModel
    from web_agent_governance.runtime.tracing_agent import TraceGenericAgentArgs

    # 测试进程预热已缓存fallback，避免未知供应商名称的网络查找。
    tiktoken.encoding_for_model("gpt-4")
    monkeypatch.setattr(
        llm_utils, "get_tokenizer", lambda name="gpt-4": tiktoken.encoding_for_model("gpt-4")
    )
    monkeypatch.setenv("DEEPSEEK_API_KEY", "offline-placeholder")
    captured = []
    replies = iter(responses)

    def respond(request):
        captured.append(json.loads(request.content))
        return httpx.Response(
            200,
            json=dict(
                id="fixed",
                object="chat.completion",
                created=1,
                model="deepseek-flash",
                usage=None,
                choices=[
                    dict(
                        index=0,
                        finish_reason="stop",
                        message=dict(role="assistant", content=next(replies)),
                    )
                ],
            ),
        )

    flags = deepcopy(FLAGS_GPT_4o)
    flags.obs.use_screenshot = False
    flags.obs.use_som = False
    flags.obs.use_html = False
    flags.obs.use_ax_tree = True
    flags.max_prompt_tokens = max_tokens
    flags.action.action_set.multiaction = False
    args = DeepSeekModelArgs(
        model_name="deepseek-flash",
        events_path=str(tmp_path / "events.jsonl"),
        max_input_tokens=16384,
        max_total_tokens=16896,
        max_new_tokens=512,
    )
    model = DeepSeekChatModel(
        __import__("web_agent_governance.contracts", fromlist=["ModelConfig"]).ModelConfig(),
        tmp_path / "events.jsonl",
        httpx.MockTransport(respond),
    )
    monkeypatch.setattr(DeepSeekModelArgs, "make_model", lambda self: model)
    if trace:
        agent_args = TraceGenericAgentArgs(
            chat_model_args=args,
            flags=flags,
            max_retry=2,
            snapshot=load_knowledge(ROOT / "configs/knowledge/confirm-v1.json").model_dump(),
            selected=selected,
        )
    else:
        agent_args = GenericAgentArgs(chat_model_args=args, flags=flags, max_retry=2)
    return agent_args.make_agent(), model, captured, agent_args


def observation():
    return json.loads((ROOT / "tests/fixtures/confirm-observation.json").read_text())


@pytest.mark.parametrize(
    "responses",
    [
        ["<action>click('5')</action>"] * 3,
        [
            "invalid",
            "<action>click('5')</action>",
            "<action>click('5')</action>",
            "<action>click('5')</action>",
        ],
    ],
)
def test_koff_transparency_history_reset(tmp_path, monkeypatch, responses):
    runs = []
    for trace in [False, True]:
        agent, model, captured, args = build(tmp_path / str(trace), monkeypatch, trace, responses)
        try:
            actions = []
            obs = observation()
            actions.append(agent.get_action(deepcopy(obs))[0])
            obs["last_action"] = actions[-1]
            actions.append(agent.get_action(deepcopy(obs))[0])
            state = {
                name: deepcopy(getattr(agent, name))
                for name in ["plan", "plan_step", "actions", "memories", "thoughts", "obs_history"]
            }
            calls = model.calls
            deadline = model.deadline
            agent.reset(seed=3)
            actions.append(agent.get_action(observation())[0])
            assert model.calls == calls + 1 and model.deadline == deadline
            if trace:
                assert model.context is None
                assert agent.trace_step == 1
                events = [json.loads(line) for line in model.events_path.read_text().splitlines()]
                prepared = [e for e in events if e["event"] == "http_request_prepared"]
                assert prepared[-1]["step_id"] == 0
                assert all(e["exposure"]["prepared_presence"] == "absent" for e in prepared)
                assert args.flags is not agent.flags
            runs.append((captured, actions, state))
        finally:
            model.close()
    assert runs[0] == runs[1]


def test_kon_real_fit_tokens_shrink_and_cleanup(tmp_path, monkeypatch):
    large = observation()
    large["axtree_txt"] += "\n" + "  button extra observation text\n" * 1000
    captures = []
    for budget in [16384, 1800]:
        agent, model, captured, _ = build(
            tmp_path / str(budget), monkeypatch, True, ["<action>click('5')</action>"], True, budget
        )
        try:
            assert agent.get_action(deepcopy(large))[0] == "click('5')"
            event = json.loads(model.events_path.read_text().splitlines()[0])
            assert event["exposure"]["prepared_presence"] == "full"
            captures.append("\n".join(p["text"] for p in captured[0]["messages"][1]["content"]))
            model.deadline = 0
            from web_agent_governance.runtime.deepseek import BudgetExceeded

            with pytest.raises(BudgetExceeded):
                agent.get_action(observation())
            assert model.context is None and agent.trace_step == 2
            budget = json.loads(model.events_path.read_text().splitlines()[-1])
            assert budget["event"] == "budget_exceeded" and "call_id" not in budget
            assert budget["step_id"] == 1 and budget["exposure_reason"] == "not_prepared"
        finally:
            model.close()
    assert captures[1].count("button extra observation text") < captures[0].count(
        "button extra observation text"
    )


def test_offline_actual_confirm_actions_and_flag_isolation(tmp_path, monkeypatch):
    import gymnasium as gym

    from web_agent_governance.runtime.smoke_task import register_smoke

    register_smoke()
    results = []
    for trace in [False, True]:
        agent, model, _, args = build(
            tmp_path / str(trace), monkeypatch, trace, ["<action>click('5')</action>"]
        )
        env = gym.make(
            "browsergym/wkg.click-confirm",
            action_mapping=agent.action_set.to_python_code,
            headless=True,
        )
        try:
            raw, _ = env.reset(seed=0)
            obs = agent.obs_preprocessor(raw)
            action, _ = agent.get_action(obs)
            _, reward, terminated, truncated, _ = env.step(action)
            results.append((action, reward, terminated, truncated))
            if trace:
                second = args.make_agent()
                assert second.flags is not agent.flags and second.flags is not args.flags
                agent.flags.extra_instructions = "local mutation"
                assert second.flags.extra_instructions is None
        finally:
            env.close()
            model.close()
    assert results[0] == results[1] == ("click('5')", 1, True, False)


@pytest.mark.parametrize(
    "config_name, expected_exposed",
    [("smoke.json", None), ("smoke-k-off.json", False), ("smoke-k-on.json", True)],
)
def test_offline_runner_episode_browser_and_snapshot(
    tmp_path, monkeypatch, config_name, expected_exposed
):
    from web_agent_governance.cli import provenance
    from web_agent_governance.contracts import SmokeConfig
    from web_agent_governance.evidence.export import publish_episode, read_back, write_json
    from web_agent_governance.knowledge import load_knowledge
    from web_agent_governance.runtime.runner import run

    # 复用MockTransport边界，使完整runner真正执行本地BrowserGym。
    _, model, _, _ = build(
        tmp_path,
        monkeypatch,
        config_name != "smoke.json",
        ["<action>click('5')</action>"],
        expected_exposed is True,
    )
    config = SmokeConfig.model_validate_json((ROOT / "configs" / config_name).read_bytes())
    write_json(tmp_path / "resolved_config.json", config.model_dump())
    if config.knowledge.path:
        write_json(
            tmp_path / "knowledge-snapshot.json",
            load_knowledge(ROOT / "configs/knowledge/confirm-v1.json").model_dump(),
        )
    provenance(tmp_path)
    try:
        assert run(tmp_path) == 0
        assert not (tmp_path / "episode.json").exists()
        episode = publish_episode(tmp_path)
        assert episode.status == "succeeded" and episode.integrity.status == "valid"
        assert episode.browser_version is not None
        assert episode.evaluation.reward == 1 and episode.evaluation.terminated
        assert episode.request_evidence[0].exposure.exposed is expected_exposed
        agent_config = json.loads((tmp_path / "agent_config.json").read_bytes())
        assert ("snapshot" in agent_config) == (config.knowledge.path is not None)
        assert read_back(tmp_path).integrity.status == "valid"
        upstream = tmp_path / "upstream"
        assert not list(upstream.rglob("*.png"))
        steps = list(upstream.rglob("step_*.pkl.gz"))
        assert steps
        # 只读取本测试自己生成的上游文件，验证原生保存边界移除了图像。
        for step_path in steps:
            with gzip.open(step_path, "rb") as handle:
                step = pickle.load(handle)
            assert "screenshot" not in step.obs and "screenshot_som" not in step.obs
    finally:
        model.close()


def test_native_action_only_prompt_and_parser(tmp_path, monkeypatch):
    from agentlab.agents.generic_agent.agent_configs import FLAGS_GPT_4o

    agent, model, captured, _ = build(tmp_path, monkeypatch, False, ["<action>click('5')</action>"])
    agent.flags.use_thinking = False
    try:
        assert agent.get_action(observation())[0] == "click('5')"
        assert len(captured) == 1
        prompt = "\n".join(
            part["text"]
            for message in captured[0]["messages"]
            if isinstance(message.get("content"), list)
            for part in message["content"]
        )
        assert "<think>" not in prompt and "<action>" in prompt
        assert FLAGS_GPT_4o.use_thinking is True
    finally:
        model.close()
