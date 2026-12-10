"""明确选择的初始化EnvArgs/Wrapper窄适配；上游reset与动作方法均保持原生。"""

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import gymnasium as gym
from agentlab.experiments.loop import EnvArgs

from web_agent_governance.contracts import KnowledgeVersion
from web_agent_governance.runtime.workarena_initialization import InitializationBudget


class InitializationEnv(gym.Wrapper):
    def __init__(
        self,
        env: Any,
        run_dir: Path,
        host: str,
        attempt_id: str,
        nonce: str,
        policy: Literal["p2p", "p2q", "p2r"] = "p2p",
    ) -> None:
        super().__init__(env)
        self.run_dir, self.host, self.attempt_id, self.nonce = run_dir, host, attempt_id, nonce
        self.policy = policy

    def reset(self, **kwargs: Any) -> Any:
        budget = InitializationBudget(
            self.run_dir, self.host, self.attempt_id, self.nonce, self.policy
        )
        try:
            return budget.run(
                lambda: self.env.reset(**kwargs),
                lambda: getattr(self.env.unwrapped, "page", None),
            )
        except Exception as error:
            from web_agent_governance.runtime.workarena import current_phase, sanitized_error

            raise sanitized_error(error, current_phase(self.run_dir)) from None


@dataclass
class InitializationEnvArgs(EnvArgs):
    initialization_run_dir: str = ""
    initialization_host: str = ""

    def make_env(self, *args: Any, **kwargs: Any) -> Any:
        run_dir = Path(self.initialization_run_dir)
        operation = json.loads((run_dir / "operation.json").read_bytes())
        policy = operation.get("initialization_policy")
        if policy not in {"p2p", "p2q", "p2r"} or operation.get("mode") != "run":
            raise ValueError("initialization_policy_invalid")
        env = super().make_env(*args, **kwargs)
        return InitializationEnv(
            env,
            run_dir,
            self.initialization_host,
            operation["attempt_id"],
            os.environ["WKG_RUN_ATTEMPT_ID"],
            policy,
        )


class ResearchGovernanceEnv(gym.Wrapper):
    """在锁定的BrowserGym step前执行可见 Guard，并可选应用初始化预算。"""

    def __init__(
        self,
        env: Any,
        run_dir: Path,
        host: str,
        attempt_id: str,
        nonce: str,
        initialization_policy: Literal["p2p", "p2q", "p2r"] | None,
        snapshot: KnowledgeVersion,
        selected: bool,
        auth: tuple[str, str],
        guard_read_queries: int,
        max_steps: int = 20,
        rule_observation_queries: int = 0,
    ) -> None:
        super().__init__(env)
        self.run_dir = run_dir
        self.host = host
        self.attempt_id = attempt_id
        self.nonce = nonce
        self.initialization_policy = initialization_policy
        self.snapshot = snapshot
        self.selected = selected
        self.auth = auth
        self.guard_read_queries = guard_read_queries
        self.max_steps = max_steps
        self.rule_observation_queries = rule_observation_queries
        self.steps_used = 0
        self.guard_context: dict[str, Any] = {"queries_used": 0}

    def reset(self, **kwargs: Any) -> Any:
        self.steps_used = 0
        if self.initialization_policy is None:
            return self.env.reset(**kwargs)
        budget = InitializationBudget(
            self.run_dir,
            self.host,
            self.attempt_id,
            self.nonce,
            self.initialization_policy,
        )
        try:
            return budget.run(
                lambda: self.env.reset(**kwargs),
                lambda: getattr(self.env.unwrapped, "page", None),
            )
        except Exception as error:
            from web_agent_governance.runtime.workarena import current_phase, sanitized_error

            raise sanitized_error(error, current_phase(self.run_dir)) from None

    def step(self, action: str) -> Any:
        self.steps_used += 1
        if (
            self.rule_observation_queries
            and self.snapshot.scope_task == "workarena.servicenow.offboard-user"
        ):
            return self._observed_step(action)
        predicate = self.snapshot.guard_predicate
        if (
            not self.selected
            or self.snapshot.lifecycle != "active"
            or self.snapshot.placement != "guard"
            or predicate is None
        ):
            return self.env.step(action)
        from web_agent_governance.runtime.guard import (
            capture_visible_context,
            guard_action,
            record_guard_dispatch,
        )

        capture_visible_context(self.env, self.guard_context)
        decision = guard_action(
            self.env,
            action,
            self.run_dir,
            self.host,
            self.auth,
            self.guard_read_queries,
            self.guard_context,
        )
        if decision.decision in {"block", "unknown"}:
            # BrowserGym 的具体 Env 子类才有 last_action_error / post_step；unwrapped 的
            # 静态类型是通用 gym.Env，标注 Any 只是让 mypy 放过该动态属性，运行时不变。
            raw_env: Any = self.env.unwrapped
            # 让Agent从正常观测获知拦截，并沿用BrowserGym的观测/计时契约。
            raw_env.last_action_error = f"Guard withheld action: {decision.reason}"
            observation, reward, terminated, truncated, info = raw_env.post_step(
                {
                    "action_exec_start": time.time(),
                    "action_exec_timeout": 0.0,
                    "wkg_guard": decision.decision,
                    "wkg_guard_reason": decision.reason,
                },
                validate=False,
            )
            return (
                observation,
                reward,
                terminated,
                truncated or self.steps_used >= self.max_steps,
                info,
            )
        result = self.env.step(action)
        raw_env = self.env.unwrapped
        action_error = getattr(raw_env, "last_action_error", None)
        if decision.decision != "not_applicable":
            record_guard_dispatch(self.run_dir, action, not bool(action_error))
        observation, reward, terminated, truncated, info = result
        return (
            observation,
            reward,
            terminated,
            truncated or self.steps_used >= self.max_steps,
            info,
        )

    def _observed_step(self, action: str) -> Any:
        from web_agent_governance.runtime.guard import observe_rule, rule_dispatch

        enforcing = (
            self.selected
            and self.snapshot.lifecycle == "active"
            and self.snapshot.placement == "guard"
        )
        query_budget = self.rule_observation_queries
        if enforcing and self.guard_read_queries:
            query_budget = min(query_budget, self.guard_read_queries)
        decision, action_id = observe_rule(
            self.env,
            action,
            self.run_dir,
            self.host,
            self.auth,
            query_budget,
            self.guard_context,
            enforcing,
        )
        if action_id is None:
            return self.env.step(action)
        if enforcing and decision.decision in {"block", "unknown"}:
            # 同上：具体 Env 子类的动态属性，标注 Any 不改变运行时行为。
            raw: Any = self.env.unwrapped
            raw.last_action_error = f"Guard withheld action: {decision.reason}"
            observation, reward, terminated, truncated, info = raw.post_step(
                {
                    "action_exec_start": time.time(),
                    "action_exec_timeout": 0.0,
                    "wkg_guard": decision.decision,
                },
                validate=False,
            )
            rule_dispatch(self.run_dir, action_id, "withheld")
            return (
                observation,
                reward,
                terminated,
                truncated or self.steps_used >= self.max_steps,
                info,
            )
        try:
            result = self.env.step(action)
        except Exception:
            rule_dispatch(self.run_dir, action_id, "unconfirmed")
            raise
        rule_dispatch(
            self.run_dir,
            action_id,
            "unconfirmed"
            if getattr(self.env.unwrapped, "last_action_error", None)
            else "confirmed",
        )
        return result


@dataclass
class ResearchGovernanceEnvArgs(EnvArgs):
    research_run_dir: str = ""
    research_host: str = ""

    def make_env(self, *args: Any, **kwargs: Any) -> Any:
        run_dir = Path(self.research_run_dir)
        operation = json.loads((run_dir / "operation.json").read_bytes())
        policy = operation.get("initialization_policy")
        if policy not in {None, "p2p", "p2q", "p2r"} or operation.get("mode") != "run":
            raise ValueError("initialization_policy_invalid")
        config = json.loads((run_dir / "resolved_config.json").read_bytes())
        if config.get("purpose") != "workarena_oku_replay":
            raise ValueError("research_governance_environment_required")
        snapshot = KnowledgeVersion.model_validate_json(
            (run_dir / "knowledge-snapshot.json").read_bytes()
        )
        from web_agent_governance.contracts import WorkArenaConfig, parse_run_config
        from web_agent_governance.runtime.workarena import credentials

        parsed_config = parse_run_config((run_dir / "resolved_config.json").read_bytes())
        if not isinstance(parsed_config, WorkArenaConfig):
            raise ValueError("research_workarena_config_required")
        host, auth = credentials(parsed_config)
        env = super().make_env(*args, **kwargs)
        return ResearchGovernanceEnv(
            env,
            run_dir,
            host,
            operation["attempt_id"],
            os.environ["WKG_RUN_ATTEMPT_ID"],
            policy,
            snapshot,
            bool(config.get("knowledge", {}).get("enabled")),
            auth,
            parsed_config.guard_read_queries,
            parsed_config.max_steps,
            parsed_config.rule_observation_queries,
        )
