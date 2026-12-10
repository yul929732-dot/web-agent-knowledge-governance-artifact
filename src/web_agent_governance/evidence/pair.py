"""首个WorkArena知识对照的描述性证据，不把观察匹配等同因果隔离。"""

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from web_agent_governance.contracts import (
    Contract,
    EpisodeV2,
    Evaluation,
    WorkArenaConfig,
    WorkArenaFixedConfig,
    parse_run_config,
)
from web_agent_governance.evidence.export import read_back, sha256_bytes


class PairSide(Contract):
    run_id: str
    episode_sha256: str
    config_sha256: str
    snapshot_sha256: str | None
    configuration_sha256: str
    code_sha256: str | None
    agent_configuration_sha256: str
    upstream_identity_sha256: str
    resources_confirmed: bool
    setup_confirmed: bool
    initially_unsolved: bool
    integrity_valid: bool
    status: str
    evaluation: Evaluation | None
    actual_requests: int = Field(ge=0, le=36)
    exposure_confirmed: bool
    normal_native_end: bool
    state_sha256: str | None
    state_truncated: bool
    initial_sort: list[str] | None
    observed_model_ids: list[str]


class PairResult(Contract):
    schema_version: Literal[1] = 1
    purpose: Literal["workarena_oku_replay"] = "workarena_oku_replay"
    control: PairSide
    treatment: PairSide | None = None
    configuration_matched: bool = False
    observed_state_match: Literal["matched", "mismatched", "unavailable", "truncated"] = (
        "unavailable"
    )
    eligible_for_description: bool = False
    reasons: list[str] = Field(default_factory=list)
    causal_isolation: Literal["unverified"] = "unverified"
    causal_effect: Literal["unknown"] = "unknown"
    governance_state: Literal["WATCH", "RESIDUAL"] = "WATCH"
    cost_usd: None = None
    limitations: list[str] = Field(
        default_factory=lambda: [
            "One fixed-order pilot is not a statistical or noninferiority experiment",
            "Visible-page observations do not freeze the shared instance",
            "Provider model aliases do not identify immutable model weights",
            "This pilot neither validates REVISE nor authorizes promotion",
        ]
    )


def _read(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_bytes())
    if not isinstance(value, dict):
        raise ValueError("Expected evidence object")
    return value


def _side(run_dir: Path, enabled: bool) -> PairSide:
    episode = read_back(run_dir)
    config = parse_run_config((run_dir / "resolved_config.json").read_bytes())
    if (
        not isinstance(config, WorkArenaConfig)
        or config.purpose != "workarena_oku_replay"
        or not isinstance(episode, EpisodeV2)
        or not isinstance(config.fixed_config, WorkArenaFixedConfig)
    ):
        raise ValueError("Legacy pair requires the historical sort research case")
    normalized = config.model_dump(mode="json")
    normalized["knowledge"]["enabled"] = False
    state_path = run_dir / "private/task-state.json"
    state = _read(state_path) if state_path.exists() else {}
    snapshot = run_dir / "knowledge-snapshot.json"
    requests = episode.request_evidence
    models = set()
    events = run_dir / "events.jsonl"
    if events.exists():
        for line in events.read_bytes().splitlines():
            event = json.loads(line)
            if event.get("event") == "http_response":
                model = event.get("response", {}).get("model")
                if isinstance(model, str):
                    models.add(model)
    agent = _read(run_dir / "agent_config.json")
    agent_selected = agent.pop("selected", None)
    model_args = agent.get("chat_model_args", {})
    model_args.pop("events_path", None)
    agent_valid = (
        snapshot.exists() and agent.get("snapshot") == _read(snapshot) and agent_selected is enabled
    )
    selection = episode.knowledge_selection
    exposure = (
        bool(requests)
        and agent_valid
        and config.knowledge.enabled is enabled
        and selection.available
        and selection.selected is enabled
        and selection.injected is enabled
        and all(
            r.exposure.prepared_presence == ("full" if enabled else "absent")
            and r.exposure.exposed is enabled
            for r in requests
        )
    )
    evaluation = episode.evaluation
    normal = (
        evaluation is not None
        and evaluation.terminated is not None
        and evaluation.truncated is not None
        and (evaluation.terminated or evaluation.truncated)
        and episode.status in {"succeeded", "task_failed", "budget_exceeded"}
    )
    return PairSide(
        run_id=episode.run_id,
        episode_sha256=sha256_bytes((run_dir / "episode.json").read_bytes()),
        config_sha256=episode.config_sha256,
        snapshot_sha256=sha256_bytes(snapshot.read_bytes()) if snapshot.exists() else None,
        configuration_sha256=sha256_bytes(json.dumps(normalized, sort_keys=True).encode()),
        code_sha256=episode.code.observed_package_sha256,
        agent_configuration_sha256=sha256_bytes(json.dumps(agent, sort_keys=True).encode()),
        upstream_identity_sha256=sha256_bytes(
            json.dumps(
                {
                    "sources": {k: v.sha256 for k, v in episode.environment.source_files.items()},
                    "runtime_versions": episode.runtime_versions,
                },
                sort_keys=True,
            ).encode()
        ),
        resources_confirmed=(
            episode.management_reason is None
            and episode.cleanup.status == "resource_cleanup_confirmed"
            and episode.process_stopped is True
            and episode.cleanup.process_stopped
        ),
        setup_confirmed=episode.environment.setup_status == "completed",
        initially_unsolved=(
            episode.environment.initially_solved is False
            and episode.environment.initial_sort is not None
            and episode.environment.initial_sort
            != [config.fixed_config.sort_fields[0], config.fixed_config.sort_dirs[0]]
        ),
        integrity_valid=episode.integrity.status == "valid",
        status=episode.status,
        evaluation=evaluation,
        actual_requests=len(requests),
        exposure_confirmed=exposure,
        normal_native_end=bool(normal),
        state_sha256=state.get("sha256") if state.get("status") == "observed" else None,
        state_truncated=state.get("truncated") is not False,
        initial_sort=episode.environment.initial_sort,
        observed_model_ids=sorted(models),
    )


def evaluate_pair(control: Path, treatment: Path | None) -> PairResult:
    """读回两份不可变run并产生诚实的比较，缺失/异常不能假作有效配对。"""
    first = _side(control, False)
    second = _side(treatment, True) if treatment is not None else None
    reasons = []
    configuration_matched = bool(
        second is not None
        and first.configuration_sha256 == second.configuration_sha256
        and first.snapshot_sha256 is not None
        and first.snapshot_sha256 == second.snapshot_sha256
        and first.code_sha256 is not None
        and first.code_sha256 == second.code_sha256
        and first.agent_configuration_sha256 == second.agent_configuration_sha256
        and first.upstream_identity_sha256 == second.upstream_identity_sha256
        and first.observed_model_ids == second.observed_model_ids == ["claude-haiku-5-5"]
    )
    state: Literal["matched", "mismatched", "unavailable", "truncated"] = "unavailable"
    if second is None:
        reasons.append("treatment_not_started")
    else:
        if first.state_sha256 is not None and second.state_sha256 is not None:
            state = "matched" if first.state_sha256 == second.state_sha256 else "mismatched"
        if first.state_truncated or second.state_truncated:
            state = "truncated"
        if first.initial_sort != second.initial_sort:
            state = "mismatched"
    if not configuration_matched:
        reasons.append("configuration_or_source_not_matched")
    sides = [first] + ([second] if second is not None else [])
    if not all(s.integrity_valid for s in sides):
        reasons.append("integrity_not_valid")
    if not all(s.resources_confirmed and s.setup_confirmed and s.initially_unsolved for s in sides):
        reasons.append("setup_initial_state_or_resources_not_confirmed")
    if not all(s.exposure_confirmed for s in sides):
        reasons.append("actual_exposure_not_confirmed")
    abnormal = not all(s.normal_native_end for s in sides)
    if abnormal:
        reasons.append("native_episode_not_normally_completed")
    if state != "matched":
        reasons.append("observed_state_not_fully_matched")
    return PairResult(
        control=first,
        treatment=second,
        configuration_matched=configuration_matched,
        observed_state_match=state,
        eligible_for_description=not reasons,
        reasons=reasons,
        governance_state="RESIDUAL" if any(s.status == "error" for s in sides) else "WATCH",
    )
