"""受父进程时间预算约束的单次 GenericAgent 工程运行。"""

import gzip
import json
import pickle
import sys
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path

from web_agent_governance.contracts import (
    MiniWoBConfig,
    WorkArenaConfig,
    knowledge_selection_for_run,
    parse_run_config,
)
from web_agent_governance.evidence.export import write_json


def run(run_dir: Path) -> int:
    config = parse_run_config((run_dir / "resolved_config.json").read_bytes())
    operation_path = run_dir / "operation.json"
    operation = json.loads(operation_path.read_bytes()) if operation_path.exists() else {}
    if (
        isinstance(config, (WorkArenaConfig, MiniWoBConfig))
        and config.purpose in {"workarena_oku_replay", "miniwob_oku_replay"}
        and (not isinstance(operation, dict) or "knowledge_selection_schema" not in operation)
    ):
        raise ValueError("knowledge_selection_marker_required")
    from web_agent_governance.runtime.knowledge_freeze import validate_frozen_selection

    validate_frozen_selection(run_dir, config, operation)

    # 仅运行入口载入重依赖；配置/模型探测不需要完整 runtime。
    from agentlab.agents.generic_agent.agent_configs import FLAGS_GPT_4o
    from agentlab.agents.generic_agent.generic_agent import GenericAgentArgs
    from agentlab.experiments.loop import EnvArgs, ExpArgs

    from web_agent_governance.runtime.agentlab_adapter import ChatCompletionsModelArgs
    from web_agent_governance.runtime.smoke_task import register_smoke
    from web_agent_governance.runtime.tracing_agent import TraceGenericAgentArgs

    policy = operation.get("initialization_policy")
    if policy is not None and (
        not isinstance(config, WorkArenaConfig)
        or policy not in {"p2p", "p2q", "p2r"}
        or operation.get("mode") != "run"
    ):
        raise ValueError("initialization_policy_invalid")
    profile = operation.get("agent_profile", "action_only")
    if profile not in {"action_only", "native_thinking"} or (
        profile != "action_only" and policy != "p2q"
    ):
        raise ValueError("agent_profile_invalid")
    task_name: str = config.task_name
    if isinstance(config, WorkArenaConfig):
        from web_agent_governance.runtime.workarena import register_workarena, task_adapter_id

        register_workarena(run_dir, config)
        task_name = task_adapter_id(config)
    elif isinstance(config, MiniWoBConfig):
        from web_agent_governance.runtime import miniwob as miniwob_runtime

        miniwob_runtime.register_miniwob(run_dir, config)
        task_name = miniwob_runtime.task_adapter_id(config)
    else:
        register_smoke()
    flags = deepcopy(FLAGS_GPT_4o)
    flags.obs.use_screenshot = False
    flags.obs.use_som = False
    flags.obs.use_html = False
    flags.obs.use_ax_tree = True
    flags.max_prompt_tokens = config.model.max_input_tokens
    flags.action.action_set.multiaction = False
    if isinstance(config, (WorkArenaConfig, MiniWoBConfig)):
        # 有限请求验收使用原生动作模板，避免公开长分析挤掉实际action。
        flags.use_thinking = policy == "p2q" and profile == "native_thinking"
    model_args = ChatCompletionsModelArgs(
        model_name=config.model.model_name,
        temperature=config.model.temperature,
        max_input_tokens=config.model.max_input_tokens,
        max_total_tokens=config.model.max_input_tokens + config.model.max_output_tokens,
        max_new_tokens=config.model.max_output_tokens,
        events_path=str(run_dir / "events.jsonl"),
        max_calls=config.model.max_calls,
        max_request_bytes=config.model.max_request_bytes,
        wall_seconds=config.model.wall_seconds,
        request_timeout_seconds=config.model.request_timeout_seconds,
        timing_start=(
            "first_call"
            if isinstance(config, MiniWoBConfig) or policy in {"p2q", "p2r"}
            else "construction"
        ),
    )
    snapshot_path = run_dir / "knowledge-snapshot.json"
    snapshot_version = None
    if isinstance(config, (WorkArenaConfig, MiniWoBConfig)) and config.purpose in {
        "workarena_oku_replay",
        "miniwob_oku_replay",
    }:
        from web_agent_governance.contracts import KnowledgeVersion

        snapshot_version = KnowledgeVersion.model_validate_json(snapshot_path.read_bytes())
        if (
            snapshot_version.purpose != config.purpose
            or snapshot_version.scope_task != config.task_name
            or config.knowledge.path != "knowledge-snapshot.json"
        ):
            raise ValueError("workarena_knowledge_snapshot_binding_invalid")
    agent_args: GenericAgentArgs
    snapshot_data: dict[str, object] | None = (
        json.loads(snapshot_path.read_bytes()) if snapshot_path.exists() else None
    )
    selection = knowledge_selection_for_run(config.knowledge.enabled, snapshot_data)
    if config.knowledge.path is None:
        # 基础配置使用原版Agent；知识配置使用知识追踪模式。
        agent_args = GenericAgentArgs(
            chat_model_args=model_args, flags=flags, max_retry=config.parse_attempts
        )
    else:
        agent_args = TraceGenericAgentArgs(
            snapshot=snapshot_data,
            selected=selection.selected,
            injected=selection.injected,
            chat_model_args=model_args,
            flags=flags,
            max_retry=config.parse_attempts,
        )
    write_json(run_dir / "agent_config.json", asdict(agent_args))
    env_args_type = EnvArgs
    initialization_options = {}
    if isinstance(config, WorkArenaConfig):
        if config.purpose == "workarena_oku_replay":
            from web_agent_governance.runtime.workarena_env import ResearchGovernanceEnvArgs

            env_args_type = ResearchGovernanceEnvArgs
            initialization_options = {
                "research_run_dir": str(run_dir),
                "research_host": config.instance_host,
            }
        elif policy is not None:
            from web_agent_governance.runtime.workarena_env import InitializationEnvArgs

            env_args_type = InitializationEnvArgs
            initialization_options = {
                "initialization_run_dir": str(run_dir),
                "initialization_host": config.instance_host,
            }
    experiment = ExpArgs(
        agent_args=agent_args,
        env_args=env_args_type(
            task_name=task_name,
            task_seed=config.seed,
            max_steps=config.max_steps,
            record_video=False,
            storage_state=None,
            **initialization_options,
        ),
        enable_debug=False,
        # 文本 Agent 不持久化 BrowserGym 内部采集的截图或 SOM 图像。
        save_screenshot=False,
        save_som=False,
    )
    experiment.prepare(run_dir / "upstream")
    experiment.run()
    return recover_result(run_dir, Path(experiment.exp_dir))


def recover_result(run_dir: Path, upstream_dir: Path | None = None) -> int:
    """确认停止后可从已落盘 summary 恢复真实评估，独立于 close/管理状态。"""
    config = parse_run_config((run_dir / "resolved_config.json").read_bytes())
    if upstream_dir is None:
        summaries = list((run_dir / "upstream").glob("*/summary_info.json"))
        if len(summaries) != 1:
            return 1
        upstream_dir = summaries[0].parent
    summary_path = upstream_dir / "summary_info.json"
    summary = json.loads(summary_path.read_bytes())
    from web_agent_governance.evidence.export import artifact_ref

    write_json(
        run_dir / "task-summary.json",
        {
            "source": artifact_ref(run_dir, summary_path).model_dump(),
            "reward": summary.get("cum_reward"),
            "steps": summary.get("n_steps"),
            "terminated": summary.get("terminated"),
            "truncated": summary.get("truncated"),
        },
    )
    status = (
        "error"
        if summary.get("err_msg")
        else (
            "succeeded"
            if summary.get("cum_reward", 0) > 0 and summary.get("terminated")
            else "task_failed"
        )
    )
    if (
        isinstance(config, (WorkArenaConfig, MiniWoBConfig))
        and status == "task_failed"
        and summary.get("truncated")
    ):
        status = "budget_exceeded"
    events_path = run_dir / "events.jsonl"
    if events_path.exists() and any(
        json.loads(line)["event"] == "budget_exceeded"
        for line in events_path.read_text().splitlines()
    ):
        status = "budget_exceeded"
    browser_version = None
    for step_path in (
        sorted(upstream_dir.glob("step_*.pkl.gz"))
        if not isinstance(config, (WorkArenaConfig, MiniWoBConfig))
        else []
    ):
        # 只读刚由本进程上游生成的本地文件，不接受外部上传pickle。
        with gzip.open(step_path, "rb") as handle:
            step = pickle.load(handle)
        if step.task_info and step.task_info.get("browser_version"):
            browser_version = step.task_info["browser_version"]
    if isinstance(config, (WorkArenaConfig, MiniWoBConfig)):
        environment = json.loads((run_dir / "environment-evidence.json").read_bytes())
        browser_version = environment.get("browser_version")
    from web_agent_governance.runtime.steps import export_steps

    write_json(
        run_dir / "worker-result.json",
        {
            "purpose": config.purpose,
            "status": status,
            "evaluation": {
                "reward": summary.get("cum_reward"),
                "steps": summary.get("n_steps"),
                "terminated": summary.get("terminated"),
                "truncated": summary.get("truncated"),
            },
            "browser_version": browser_version,
            "upstream_directory": str(upstream_dir),
            "cost_usd": None,
            "usage_source": "events.jsonl.http_response.response.usage",
            "invalid_upstream_metrics": ["input_tokens", "output_tokens", "cost"],
            "data_integrity": "unverified",
            "paired_replay_validity": "not_applicable",
        },
    )
    try:
        export_steps(run_dir, run_dir / "steps.jsonl")
    except Exception:
        # 步骤转换失败不覆盖已经 hash 绑定的任务评估。
        write_json(run_dir / "step-export-error.json", {"reason": "step_export_failed"})
    return 0 if status == "succeeded" else 1


if __name__ == "__main__":
    raise SystemExit(run(Path(sys.argv[1])))
