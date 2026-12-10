"""受限研究比较、候选验证与可重算用量导出。"""

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal, TypedDict

from pydantic import Field, StringConstraints, model_validator

from web_agent_governance.contracts import (
    Contract,
    EpisodeV2,
    EpisodeV3,
    KnowledgeVersion,
    MiniWoBConfig,
    WorkArenaConfig,
    parse_run_config,
)
from web_agent_governance.evidence.export import read_back, sha256_bytes, utc_now
from web_agent_governance.evidence.governance import get_candidate, get_version
from web_agent_governance.evidence.governance_contracts import CandidateTrialReceipt
from web_agent_governance.evidence.isolation import IsolationEvidence, verify_isolation
from web_agent_governance.evidence.store import Store, StoreError

ComparisonType = Literal[
    "knowledge_on_off", "version", "placement", "lifecycle", "guard_vs_language"
]
RunId = Annotated[
    str, StringConstraints(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._-]+$")
]
ComparisonId = Annotated[str, Field(pattern=r"^comparison_[0-9a-f]{64}$")]
ValidationId = Annotated[str, Field(pattern=r"^validation_[0-9a-f]{64}$")]
CandidateId = Annotated[str, Field(pattern=r"^candidate_[0-9a-f]{64}$")]
FlowId = Annotated[
    str, StringConstraints(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9._-]+$")
]
Nonblank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]


class ResearchContract(Contract):
    """拒绝未声明字段，避免把实验配置中的研究假设静默忽略。"""


class RunPair(ResearchContract):
    pair_key: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    control_run_id: RunId
    treatment_run_id: RunId
    isolation_evidence: IsolationEvidence | None = None

    @model_validator(mode="after")
    def distinct_runs(self) -> "RunPair":
        if self.control_run_id == self.treatment_run_id:
            raise ValueError("A comparison pair requires two distinct runs")
        return self


class ResearchCriteria(ResearchContract):
    """正式判据必须由协议显式给出；空值只允许产生描述性结果。"""

    minimum_pairs: int | None = Field(default=None, ge=1, strict=True)
    max_success_drop: float | None = Field(default=None, ge=0, le=1)
    max_regression_rate: float | None = Field(default=None, ge=0, le=1)
    min_prompt_token_savings: int | None = Field(default=None, ge=0, strict=True)
    min_success_gain: float | None = Field(default=None, ge=0, le=1)
    min_relative_prompt_savings: float | None = Field(
        default=None, ge=0, le=1, exclude_if=lambda v: v is None
    )

    @model_validator(mode="after")
    def criteria_are_complete(self) -> "ResearchCriteria":
        values = self.model_dump()
        supplied = any(value is not None for value in values.values())
        if not supplied:
            return self
        if any(
            value is None
            for value in (
                self.minimum_pairs,
                self.max_success_drop,
                self.max_regression_rate,
            )
        ):
            raise ValueError("Research thresholds require sample, success, and regression bounds")
        if self.min_prompt_token_savings is None and self.min_success_gain is None:
            raise ValueError("A promotion threshold needs an explicit benefit criterion")
        return self


class ComparisonCreate(ResearchContract):
    protocol_id: Nonblank
    comparison_type: ComparisonType
    pairs: list[RunPair] = Field(min_length=1, max_length=200)
    candidate_id: CandidateId | None = None
    criteria: ResearchCriteria | None = None

    @model_validator(mode="after")
    def unique_pair_identity(self) -> "ComparisonCreate":
        keys = [pair.pair_key for pair in self.pairs]
        run_ids = [
            run_id for pair in self.pairs for run_id in (pair.control_run_id, pair.treatment_run_id)
        ]
        if len(keys) != len(set(keys)) or len(run_ids) != len(set(run_ids)):
            raise ValueError("Pair keys and run IDs must be unique within a comparison")
        if self.criteria is not None and self.criteria.minimum_pairs is not None:
            if self.criteria.minimum_pairs > len(self.pairs):
                # 仍可保存该协议，结果会显示样本不足，不把请求改成可通过的阈值。
                return self
        return self


class RunAssessment(ResearchContract):
    run_id: RunId
    episode_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    config_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    task_name: str | None = None
    seed: int | None = None
    model_name: str | None = None
    observed_model_ids: list[str] = Field(default_factory=list)
    status: Literal[
        "succeeded", "task_failed", "budget_exceeded", "infrastructure_error", "unavailable"
    ]
    evidence_integrity: Literal["valid", "invalid", "unavailable"]
    setup_completed: bool | None = None
    outcome_success: bool | None = None
    budget_qualified_success: bool | None = None
    knowledge_available: bool | None = None
    knowledge_enabled: bool | None = None
    selection_mode: Literal["active", "candidate_trial"] | None = None
    candidate_id: CandidateId | None = None
    candidate_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    source_version: int | None = Field(default=None, ge=1)
    knowledge_snapshot_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    exposure: Literal["full", "absent", "partial", "unknown"]
    request_count: int = Field(ge=0)
    response_count: int = Field(ge=0)
    prompt_tokens: int | None = Field(default=None, ge=0)
    completion_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)
    initial_state_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    environment_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    code_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    cost_usd: None = None
    reason: str | None = None


class PairAssessment(ResearchContract):
    pair_key: str
    control: RunAssessment
    treatment: RunAssessment
    outcome_eligible: bool
    isolation: Literal["unverified", "verified"]
    initial_state_matched: bool = False
    exposure_verified: bool
    success_delta: float | None = None
    regression: bool | None = None
    prompt_token_savings: int | None = None
    reasons: list[str] = Field(default_factory=list)


class ComparisonResult(ResearchContract):
    schema_version: Literal[1] = 1
    comparison_id: ComparisonId
    request_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    created_at: str
    request: ComparisonCreate
    pairs: list[PairAssessment]
    status: Literal[
        "descriptive_only",
        "isolation_verified",
        "effect_unknown",
        "passed",
        "failed",
        "insufficient_evidence",
    ]
    causal_isolation: Literal["unverified", "verified"] = "unverified"
    causal_effect: Literal["unknown", "supported", "not_supported"]
    eligible_pair_count: int = Field(ge=0)
    mean_success_delta: float | None = None
    regression_rate: float | None = Field(default=None, ge=0, le=1)
    mean_prompt_token_savings: float | None = None
    criteria_status: Literal[
        "not_provided", "incomplete", "not_evaluated_unverified", "met", "not_met"
    ]
    reasons: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def verified_results_require_eligible_evidence(self) -> "ComparisonResult":
        eligible = [
            pair
            for pair in self.pairs
            if pair.outcome_eligible and pair.exposure_verified and pair.isolation == "verified"
        ]
        if self.causal_isolation == "unverified":
            if (
                self.causal_effect != "unknown"
                or self.status not in {"descriptive_only", "insufficient_evidence"}
                or self.eligible_pair_count != 0
                or self.mean_success_delta is not None
                or self.regression_rate is not None
                or self.mean_prompt_token_savings is not None
            ):
                raise ValueError("Unverified evidence cannot establish causal results")
        elif not eligible or self.eligible_pair_count != len(eligible):
            raise ValueError("Verified results require eligible task-scoped evidence")
        if self.status in {"passed", "failed"} and (
            self.causal_isolation != "verified"
            or self.criteria_status not in {"met", "not_met"}
            or self.request.criteria is None
        ):
            raise ValueError("Validation requires verified evidence and evaluated criteria")
        return self


class ResultIdentity(TypedDict):
    comparison_id: str
    request_sha256: str
    created_at: str
    request: ComparisonCreate
    pairs: list[PairAssessment]


class ResultMetrics(TypedDict):
    causal_isolation: Literal["verified"]
    eligible_pair_count: int
    mean_success_delta: float
    regression_rate: float
    mean_prompt_token_savings: float | None


class ComparisonView(ResearchContract):
    result: ComparisonResult


class ComparisonPage(ResearchContract):
    items: list[ComparisonView]
    next_cursor: int | None = None


class CandidateValidationCreate(ResearchContract):
    candidate_id: CandidateId
    sufficiency_ids: list[ComparisonId] = Field(default_factory=list, exclude_if=lambda v: not v)
    audit_ids: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)
    comparison_ids: list[ComparisonId] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def unique_comparisons(self) -> "CandidateValidationCreate":
        if len(self.comparison_ids) != len(set(self.comparison_ids)):
            raise ValueError("Candidate validation comparison IDs must be unique")
        return self


class CandidateValidationReceipt(ResearchContract):
    schema_version: Literal[1] = 1
    experiment_evidence: dict[str, object] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    validation_id: ValidationId
    candidate_id: CandidateId
    candidate_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    comparison_ids: list[ComparisonId]
    comparison_hashes: list[str]
    created_at: str
    status: Literal["passed", "failed", "insufficient_evidence"]
    reason_codes: list[str] = Field(min_length=1)


class CandidateValidationView(ResearchContract):
    receipt: CandidateValidationReceipt


class UsageRow(ResearchContract):
    run_id: RunId
    source: Literal["new", "imported"]
    management_status: str
    episode_status: str | None = None
    evidence_integrity: Literal["valid", "unverified", "integrity_error", "unavailable"]
    task_outcome: Literal["succeeded", "task_failed", "not_observed"]
    initialization_or_infrastructure_error: bool
    budget_exceeded: bool
    prepared_requests: int = Field(ge=0)
    public_responses: int = Field(ge=0)
    prompt_tokens: int | None = Field(default=None, ge=0)
    completion_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)
    cost_usd: None = None
    usage_source: str
    guard_read_queries: int = 0
    state_read_queries: int = 0
    elapsed_seconds: float | None = None


class UsageExport(ResearchContract):
    schema_version: Literal[1] = 1
    generated_at: str
    data_root_label: str
    row_count: int = Field(ge=0)
    totals: dict[str, int | None]
    unknown_cost_rows: int = Field(ge=0)
    rows: list[UsageRow]


def _canonical(value: ResearchContract) -> str:
    return json.dumps(
        value.model_dump(mode="json"), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def _hash(value: str) -> str:
    return sha256_bytes(value.encode("utf-8"))


def candidate_trial_versions(
    store: Store, candidate_id: str
) -> tuple[KnowledgeVersion, KnowledgeVersion, str]:
    """Return the exact parent, provisional candidate snapshot and candidate hash."""
    candidate = get_candidate(store, candidate_id)
    source = get_version(
        store,
        candidate.proposal.draft.source.oku_id,
        candidate.proposal.draft.source.version,
    ).knowledge
    proposal = candidate.proposal
    target = KnowledgeVersion(
        oku_id=source.oku_id,
        version=source.version + 1,
        purpose=source.purpose,
        scope_task=source.scope_task,
        content=proposal.draft.target_content,
        content_sha256=proposal.draft.target_content_sha256,
        placement=proposal.target_placement or source.placement,
        lifecycle=proposal.target_lifecycle or source.lifecycle,
        guard_predicate=(
            proposal.target_guard_predicate
            if proposal.target_placement is not None
            else source.guard_predicate
        ),
    )
    proposal_raw = json.dumps(
        proposal.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return source, target, _hash(proposal_raw)


def _event_usage(path: Path) -> tuple[int, int, int | None, int | None, int | None]:
    prepared = responses = 0
    prompt_values: list[int] = []
    completion_values: list[int] = []
    total_values: list[int] = []
    if not path.is_file():
        return prepared, responses, None, None, None
    for line in path.read_bytes().splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("event") == "http_request_prepared":
            prepared += 1
        if event.get("event") != "http_response":
            continue
        responses += 1
        response = event.get("response")
        usage = response.get("usage") if isinstance(response, dict) else None
        if not isinstance(usage, dict):
            continue
        prompt = usage.get("prompt_tokens", usage.get("input_tokens"))
        completion = usage.get("completion_tokens", usage.get("output_tokens"))
        total = usage.get("total_tokens")
        if type(prompt) is int and prompt >= 0:
            prompt_values.append(prompt)
        if type(completion) is int and completion >= 0:
            completion_values.append(completion)
        if type(total) is int and total >= 0:
            total_values.append(total)
    prompt_tokens = (
        sum(prompt_values) if prompt_values and len(prompt_values) == responses else None
    )
    completion_tokens = (
        sum(completion_values)
        if completion_values and len(completion_values) == responses
        else None
    )
    total_tokens = sum(total_values) if total_values and len(total_values) == responses else None
    if total_tokens is None and prompt_tokens is not None and completion_tokens is not None:
        total_tokens = prompt_tokens + completion_tokens
    # 有prepared但无公开响应的请求费用未知，不能用已返回子集冒充全部用量。
    if prepared != responses:
        prompt_tokens = completion_tokens = total_tokens = None
    return prepared, responses, prompt_tokens, completion_tokens, total_tokens


def _observed_model_ids(path: Path) -> list[str]:
    if not path.is_file():
        return []
    model_ids: list[str] = []
    for line in path.read_bytes().splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("event") != "http_response":
            continue
        response = event.get("response")
        model_id = response.get("model") if isinstance(response, dict) else None
        if isinstance(model_id, str) and model_id.strip():
            model_ids.append(model_id)
    return model_ids


RunMeta = tuple[dict[str, object], dict[str, object] | None]


def _assessment(
    store: Store, run_id: str
) -> tuple[RunAssessment, dict[str, object] | None, RunMeta | None]:
    try:
        row = store.row(run_id)
        run_dir = Path(row["run_dir"]).resolve(strict=True)
        episode = read_back(run_dir)
        if not isinstance(episode, (EpisodeV2, EpisodeV3)):
            return (
                RunAssessment(
                    run_id=run_id,
                    status="unavailable",
                    evidence_integrity="invalid",
                    exposure="unknown",
                    request_count=0,
                    response_count=0,
                    reason="episode_schema_unsupported",
                ),
                None,
                None,
            )
        config = parse_run_config((run_dir / "resolved_config.json").read_bytes())
        if not isinstance(config, (WorkArenaConfig, MiniWoBConfig)):
            raise ValueError("workarena_or_miniwob_config_required")
        prepared, responses, prompt, completion, total = _event_usage(run_dir / "events.jsonl")
        observed_model_ids = _observed_model_ids(run_dir / "events.jsonl")
        selection_mode: Literal["active", "candidate_trial"] | None = None
        candidate_id = None
        candidate_sha256 = None
        source_version = None
        snapshot_sha = (
            sha256_bytes((run_dir / "knowledge-snapshot.json").read_bytes())
            if (run_dir / "knowledge-snapshot.json").exists()
            else None
        )
        operation_path = run_dir / "operation.json"
        operation = json.loads(operation_path.read_bytes()) if operation_path.exists() else {}
        if isinstance(operation, dict) and operation.get("knowledge_selection_schema") == 1:
            selection_mode = operation.get("knowledge_selection_mode", "active")
            if selection_mode == "candidate_trial":
                trial = CandidateTrialReceipt.model_validate_json(
                    (run_dir / "knowledge-selection.json").read_bytes()
                )
                candidate_id = trial.candidate_id
                candidate_sha256 = trial.candidate_sha256
                source_version = trial.source.version
            elif selection_mode == "active":
                from web_agent_governance.evidence.governance_contracts import (
                    KnowledgeSelectionReceipt,
                )

                receipt = KnowledgeSelectionReceipt.model_validate_json(
                    (run_dir / "knowledge-selection.json").read_bytes()
                )
                source_version = receipt.pointer.version
            else:
                raise ValueError("knowledge_selection_mode_invalid")
        request_count = len(episode.request_evidence)
        if request_count == 0:
            exposure: Literal["full", "absent", "partial", "unknown"] = "unknown"
        elif all(
            item.exposure.prepared_presence == "full" and item.exposure.exposed is True
            for item in episode.request_evidence
        ):
            exposure = "full"
        elif all(
            item.exposure.prepared_presence == "absent" and item.exposure.exposed is False
            for item in episode.request_evidence
        ):
            exposure = "absent"
        elif any(item.exposure.prepared_presence == "partial" for item in episode.request_evidence):
            exposure = "partial"
        else:
            exposure = "unknown"
        status: Literal[
            "succeeded", "task_failed", "budget_exceeded", "infrastructure_error", "unavailable"
        ]
        if episode.management_reason == "budget_exceeded" or episode.status == "budget_exceeded":
            status = "budget_exceeded"
        elif episode.status in {"succeeded", "task_failed"} and episode.evaluation is not None:
            status = episode.status
        elif episode.environment.setup_status != "completed" or episode.status == "error":
            status = "infrastructure_error"
        else:
            status = "unavailable"
        initial_sha = (
            episode.environment.initial_observation.sha256
            if episode.environment.initial_observation is not None
            else None
        )
        environment_digest = _hash(
            json.dumps(
                {
                    "task": episode.environment.canonical_task_id,
                    "seed": episode.environment.seed,
                    "fixed_config_sha256": episode.environment.fixed_config_sha256,
                    "source_config_sha256": episode.environment.source_config_sha256,
                    "source_files": {
                        key: ref.sha256 for key, ref in episode.environment.source_files.items()
                    },
                    "runtime_versions": episode.runtime_versions,
                    "browser_version": episode.browser_version,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        assessment = RunAssessment(
            run_id=run_id,
            episode_sha256=sha256_bytes((run_dir / "episode.json").read_bytes()),
            config_sha256=episode.config_sha256,
            task_name=config.task_name,
            seed=config.seed,
            model_name=config.model.model_name,
            observed_model_ids=observed_model_ids,
            status=status,
            evidence_integrity="valid" if episode.integrity.status == "valid" else "invalid",
            setup_completed=episode.environment.setup_status == "completed",
            outcome_success=(
                episode.status == "succeeded"
                and episode.evaluation is not None
                and episode.evaluation.terminated is True
                and episode.evaluation.truncated is False
            ),
            budget_qualified_success=(
                None
                if episode.integrity.status != "valid"
                or not (run_dir / "management-result.json").is_file()
                else False
                if episode.management_reason == "budget_exceeded"
                else None
                if episode.process_stopped is not True
                else episode.management_reason is None
                and episode.status == "succeeded"
                and episode.evaluation is not None
                and episode.evaluation.terminated is True
                and episode.evaluation.truncated is False
            ),
            knowledge_available=episode.knowledge_selection.available,
            knowledge_enabled=config.knowledge.enabled,
            selection_mode=selection_mode,
            candidate_id=candidate_id,
            candidate_sha256=candidate_sha256,
            source_version=source_version,
            knowledge_snapshot_sha256=snapshot_sha,
            exposure=exposure,
            request_count=request_count,
            response_count=responses,
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=total,
            initial_state_sha256=initial_sha,
            environment_sha256=environment_digest,
            code_sha256=episode.code.observed_package_sha256,
        )
        return (
            assessment,
            config.model_dump(mode="json"),
            (
                episode.environment.model_dump(mode="json"),
                json.loads((run_dir / "knowledge-snapshot.json").read_bytes())
                if (run_dir / "knowledge-snapshot.json").exists()
                else None,
            ),
        )
    except (OSError, RuntimeError, StoreError, ValueError, TypeError, KeyError, sqlite3.Error):
        return (
            RunAssessment(
                run_id=run_id,
                status="unavailable",
                evidence_integrity="unavailable",
                exposure="unknown",
                request_count=0,
                response_count=0,
                reason="run_evidence_unavailable",
            ),
            None,
            None,
        )


def _compatible(
    comparison_type: ComparisonType,
    control_config: dict[str, object],
    treatment_config: dict[str, object],
    control_meta: RunMeta,
    treatment_meta: RunMeta,
) -> tuple[bool, bool, list[str]]:
    reasons: list[str] = []
    control_env, control_snapshot = control_meta
    treatment_env, treatment_snapshot = treatment_meta
    intervention_keys = {"knowledge"}
    if comparison_type == "guard_vs_language":
        intervention_keys.add("guard_read_queries")
    if {key: value for key, value in control_config.items() if key not in intervention_keys} != {
        key: value for key, value in treatment_config.items() if key not in intervention_keys
    }:
        reasons.append("non_intervention_config_mismatch")
    control_knowledge = control_config.get("knowledge")
    treatment_knowledge = treatment_config.get("knowledge")
    if not isinstance(control_knowledge, dict) or not isinstance(treatment_knowledge, dict):
        reasons.append("knowledge_config_unavailable")
    else:
        control_k = dict(control_knowledge)
        treatment_k = dict(treatment_knowledge)
        control_enabled = control_k.pop("enabled", None)
        treatment_enabled = treatment_k.pop("enabled", None)
        if control_k != treatment_k:
            reasons.append("knowledge_path_mismatch")
        if comparison_type == "knowledge_on_off":
            if control_enabled == treatment_enabled:
                reasons.append("knowledge_on_off_order_mismatch")
        elif control_enabled is not True or treatment_enabled is not True:
            reasons.append("knowledge_selection_mismatch")
    control_knowledge_version = control_snapshot if isinstance(control_snapshot, dict) else None
    treatment_knowledge_version = (
        treatment_snapshot if isinstance(treatment_snapshot, dict) else None
    )
    if control_knowledge_version is None or treatment_knowledge_version is None:
        reasons.append("knowledge_snapshot_unavailable")
    else:
        allowed = {
            "knowledge_on_off": set(),
            "version": {"version", "content", "content_sha256"},
            "placement": {"version", "placement"},
            "lifecycle": {"version", "lifecycle"},
            "guard_vs_language": {
                "version",
                "placement",
                "guard_predicate",
                "content",
                "content_sha256",
            },
        }[comparison_type]
        for key in set(control_knowledge_version) | set(treatment_knowledge_version):
            if key in allowed:
                continue
            if control_knowledge_version.get(key) != treatment_knowledge_version.get(key):
                reasons.append(f"knowledge_{key}_mismatch")
        if comparison_type == "version" and control_knowledge_version.get(
            "content_sha256"
        ) == treatment_knowledge_version.get("content_sha256"):
            reasons.append("version_content_unchanged")
        if comparison_type == "knowledge_on_off" and (
            control_knowledge_version.get("placement", "language") != "language"
            or treatment_knowledge_version.get("placement", "language") != "language"
            or control_knowledge_version.get("lifecycle", "active") != "active"
            or treatment_knowledge_version.get("lifecycle", "active") != "active"
        ):
            reasons.append("knowledge_on_off_requires_active_language_knowledge")
        if comparison_type == "placement" and control_knowledge_version.get(
            "placement"
        ) == treatment_knowledge_version.get("placement"):
            reasons.append("placement_unchanged")
        if comparison_type == "lifecycle" and control_knowledge_version.get(
            "lifecycle"
        ) == treatment_knowledge_version.get("lifecycle"):
            reasons.append("lifecycle_unchanged")
        if comparison_type == "guard_vs_language" and (
            control_knowledge_version.get("placement") != "language"
            or treatment_knowledge_version.get("placement") != "guard"
            or control_knowledge_version.get("lifecycle", "active") != "active"
            or treatment_knowledge_version.get("lifecycle", "active") != "active"
            or control_knowledge_version.get("guard_predicate") is not None
            or not isinstance(treatment_knowledge_version.get("guard_predicate"), dict)
        ):
            reasons.append("guard_placement_mismatch")
        if comparison_type == "placement" and (
            control_knowledge_version.get("placement") != "language"
            or treatment_knowledge_version.get("placement") != "unscaffolded"
            or control_knowledge_version.get("lifecycle", "active") != "active"
            or treatment_knowledge_version.get("lifecycle", "active") != "active"
        ):
            reasons.append("placement_order_or_lifecycle_mismatch")
        if comparison_type == "lifecycle" and (
            control_knowledge_version.get("lifecycle", "active") != "active"
            or treatment_knowledge_version.get("lifecycle") != "retired"
        ):
            reasons.append("retirement_lifecycle_mismatch")
        if comparison_type == "lifecycle" and (
            control_knowledge_version.get("placement", "language") != "language"
            or treatment_knowledge_version.get("placement", "language") != "language"
        ):
            reasons.append("lifecycle_requires_language_placement")
    if comparison_type == "knowledge_on_off" and control_snapshot != treatment_snapshot:
        reasons.append("snapshot_mismatch")
    env_keys = (
        "canonical_task_id",
        "seed",
        "fixed_config_sha256",
        "source_config_sha256",
        "source_files",
    )
    if any(control_env.get(key) != treatment_env.get(key) for key in env_keys):
        reasons.append("environment_identity_mismatch")
    state_match = control_env.get("initial_observation") is not None and control_env.get(
        "initial_observation"
    ) == treatment_env.get("initial_observation")
    # 页面散列仅作描述；任务级状态证明由独立证据核验，不把会话DOM差异当业务状态差异。
    return not reasons, state_match, reasons


def _pair_assessment(store: Store, request: ComparisonCreate, pair: RunPair) -> PairAssessment:
    control, control_config, control_meta = _assessment(store, pair.control_run_id)
    treatment, treatment_config, treatment_meta = _assessment(store, pair.treatment_run_id)
    reasons: list[str] = []
    if control.code_sha256 is None or treatment.code_sha256 is None:
        reasons.append("code_identity_unavailable")
    elif control.code_sha256 != treatment.code_sha256:
        reasons.append("code_version_mismatch")
    if control.model_name != treatment.model_name:
        reasons.append("model_configuration_mismatch")
    if not control.observed_model_ids or not treatment.observed_model_ids:
        reasons.append("public_model_identity_unavailable")
    elif set(control.observed_model_ids) != set(treatment.observed_model_ids):
        reasons.append("public_model_identity_mismatch")
    if request.candidate_id is not None:
        source, target, candidate_sha256 = candidate_trial_versions(store, request.candidate_id)
        source_snapshot = source.model_dump(mode="json")
        target_snapshot = target.model_dump(mode="json")
        if (
            control.candidate_id is not None
            or treatment.candidate_id != request.candidate_id
            or treatment.candidate_sha256 != candidate_sha256
            or treatment.source_version != source.version
            or control_meta is None
            or treatment_meta is None
            or control_meta[1] != source_snapshot
            or treatment_meta[1] != target_snapshot
        ):
            reasons.append("candidate_trial_binding_mismatch")
    elif control.candidate_id is not None or treatment.candidate_id is not None:
        reasons.append("candidate_trial_requires_candidate_bound_comparison")
    isolation: Literal["unverified", "verified"] = "unverified"
    initial_state_matched = False
    if (
        control_config is not None
        and treatment_config is not None
        and control_meta
        and treatment_meta
    ):
        compatible, initial_state_matched, compatibility_reasons = _compatible(
            request.comparison_type,
            control_config,
            treatment_config,
            control_meta,
            treatment_meta,
        )
        reasons.extend(compatibility_reasons)
        if compatible and not reasons:
            isolation_reasons = verify_isolation(
                store,
                pair.control_run_id,
                pair.treatment_run_id,
                request.protocol_id,
                pair.isolation_evidence,
            )
            if isolation_reasons:
                reasons.extend(isolation_reasons)
            else:
                isolation = "verified"
                initial_state_matched = True
    else:
        reasons.append("run_read_back_unavailable")
    expected_exposure: tuple[str, str] | None = None
    if (
        control_meta
        and treatment_meta
        and control_meta[1] is not None
        and treatment_meta[1] is not None
        and control.knowledge_enabled is not None
        and treatment.knowledge_enabled is not None
    ):

        def presence(enabled: bool, snapshot: dict[str, object]) -> str:
            return (
                "full"
                if enabled
                and snapshot.get("placement", "language") == "language"
                and snapshot.get("lifecycle", "active") == "active"
                else "absent"
            )

        expected_exposure = (
            presence(control.knowledge_enabled, control_meta[1]),
            presence(treatment.knowledge_enabled, treatment_meta[1]),
        )
    exposure_verified = (
        expected_exposure is not None
        and (
            control.exposure,
            treatment.exposure,
        )
        == expected_exposure
    )
    if not exposure_verified:
        reasons.append("actual_request_exposure_unverified")
    outcome_eligible = (
        control.status in {"succeeded", "task_failed"}
        and treatment.status in {"succeeded", "task_failed"}
        and control.evidence_integrity == "valid"
        and treatment.evidence_integrity == "valid"
        and control.setup_completed is True
        and treatment.setup_completed is True
    )
    if not outcome_eligible:
        reasons.append("run_outcome_not_eligible")
    success_delta = None
    regression = None
    if (
        outcome_eligible
        and control.outcome_success is not None
        and treatment.outcome_success is not None
    ):
        success_delta = float(treatment.outcome_success) - float(control.outcome_success)
        regression = control.outcome_success and not treatment.outcome_success
    token_savings = None
    if control.prompt_tokens is not None and treatment.prompt_tokens is not None:
        if request.comparison_type == "knowledge_on_off":
            assert control.knowledge_enabled is not None and treatment.knowledge_enabled is not None
            token_savings = (
                control.prompt_tokens if control.knowledge_enabled else treatment.prompt_tokens
            ) - (
                control.prompt_tokens if not control.knowledge_enabled else treatment.prompt_tokens
            )
        elif request.comparison_type == "version":
            token_savings = control.prompt_tokens - treatment.prompt_tokens
        else:
            token_savings = control.prompt_tokens - treatment.prompt_tokens
    if control.status == "infrastructure_error" or treatment.status == "infrastructure_error":
        reasons.append("infrastructure_failure_excluded")
    elif control.status == "budget_exceeded" or treatment.status == "budget_exceeded":
        reasons.append("budget_exhaustion_excluded")
    elif control.status == "task_failed" or treatment.status == "task_failed":
        reasons.append("task_failure_retained")
    return PairAssessment(
        pair_key=pair.pair_key,
        control=control,
        treatment=treatment,
        outcome_eligible=outcome_eligible,
        isolation=isolation,
        initial_state_matched=initial_state_matched,
        exposure_verified=exposure_verified,
        success_delta=success_delta,
        regression=regression,
        prompt_token_savings=token_savings,
        reasons=reasons,
    )


def _result(
    store: Store, request: ComparisonCreate, comparison_id: str, request_sha256: str
) -> ComparisonResult:
    """只对已核验的任务局部复位证据执行预先提供的研究判据。"""
    pairs = [_pair_assessment(store, request, pair) for pair in request.pairs]
    descriptive = [pair for pair in pairs if pair.outcome_eligible]
    eligible = [
        pair for pair in descriptive if pair.isolation == "verified" and pair.exposure_verified
    ]
    common = ResultIdentity(
        comparison_id=comparison_id,
        request_sha256=request_sha256,
        created_at=utc_now(),
        request=request,
        pairs=pairs,
    )
    if not eligible:
        return ComparisonResult(
            **common,
            status="descriptive_only" if descriptive else "insufficient_evidence",
            causal_isolation="unverified",
            causal_effect="unknown",
            eligible_pair_count=0,
            criteria_status=(
                "not_provided"
                if request.criteria is None
                else "not_evaluated_unverified"
                if descriptive
                else "incomplete"
            ),
            reasons=[
                "paired_isolation_not_verified" if descriptive else "no_complete_task_outcomes"
            ],
        )
    gains = [pair.success_delta for pair in eligible if pair.success_delta is not None]
    regressions = [pair.regression for pair in eligible if pair.regression is not None]
    tokens = [
        pair.prompt_token_savings for pair in eligible if pair.prompt_token_savings is not None
    ]
    gain = sum(gains) / len(gains)
    regression = sum(regressions) / len(regressions)
    savings = sum(tokens) / len(tokens) if len(tokens) == len(eligible) else None
    metrics = ResultMetrics(
        causal_isolation="verified",
        eligible_pair_count=len(eligible),
        mean_success_delta=gain,
        regression_rate=regression,
        mean_prompt_token_savings=savings,
    )
    criteria = request.criteria
    if criteria is None or criteria.minimum_pairs is None:
        return ComparisonResult(
            **common,
            **metrics,
            status="isolation_verified",
            causal_effect="unknown",
            criteria_status="not_provided",
            reasons=["research_criteria_not_provided"],
        )
    if len(eligible) < criteria.minimum_pairs or (
        criteria.min_prompt_token_savings is not None and savings is None
    ):
        return ComparisonResult(
            **common,
            **metrics,
            status="insufficient_evidence",
            causal_effect="unknown",
            criteria_status="incomplete",
            reasons=["eligible_sample_or_usage_insufficient"],
        )
    assert criteria.max_success_drop is not None and criteria.max_regression_rate is not None
    failures: list[str] = []
    if criteria.min_relative_prompt_savings is not None:
        controls = [p.control.prompt_tokens for p in eligible]
        if (
            savings is None
            or any(v is None for v in controls)
            or sum(v or 0 for v in controls) <= 0
        ):
            return ComparisonResult(
                **common,
                **metrics,
                status="insufficient_evidence",
                causal_effect="unknown",
                criteria_status="incomplete",
                reasons=["relative_token_usage_missing"],
            )
        if (
            sum(p.prompt_token_savings or 0 for p in eligible) / sum(v or 0 for v in controls)
            < criteria.min_relative_prompt_savings
        ):
            failures.append("relative_prompt_savings_below_bound")
    if gain < -criteria.max_success_drop:
        failures.append("success_drop_exceeds_bound")
    if regression > criteria.max_regression_rate:
        failures.append("regression_rate_exceeds_bound")
    if criteria.min_success_gain is not None and gain < criteria.min_success_gain:
        failures.append("success_gain_below_bound")
    if criteria.min_prompt_token_savings is not None:
        assert savings is not None
        if savings < criteria.min_prompt_token_savings:
            failures.append("prompt_token_savings_below_bound")
    return ComparisonResult(
        **common,
        **metrics,
        status="failed" if failures else "passed",
        causal_effect="not_supported" if failures else "supported",
        criteria_status="not_met" if failures else "met",
        reasons=failures or ["predeclared_criteria_met_within_reviewed_task_scope"],
    )


def create_comparison(store: Store, request: ComparisonCreate) -> ComparisonView:
    request = ComparisonCreate.model_validate_json(request.model_dump_json())
    request_raw = _canonical(request)
    request_sha = _hash(request_raw)
    comparison_id = "comparison_" + request_sha
    with store.connect() as db:
        row = db.execute(
            "SELECT result_json,result_sha256 FROM research_comparisons WHERE comparison_id=?",
            (comparison_id,),
        ).fetchone()
        if row is not None:
            if _hash(row["result_json"]) != row["result_sha256"]:
                raise StoreError(
                    "research_integrity_error", "Comparison result failed verification"
                )
            return ComparisonView(result=ComparisonResult.model_validate_json(row["result_json"]))
    result = _result(store, request, comparison_id, request_sha)
    result_raw = _canonical(result)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        old = db.execute(
            "SELECT result_json,result_sha256 FROM research_comparisons WHERE comparison_id=?",
            (comparison_id,),
        ).fetchone()
        if old is None:
            db.execute(
                "INSERT INTO research_comparisons(comparison_id,created_at,request_json,request_sha256,result_json,result_sha256) VALUES(?,?,?,?,?,?)",
                (
                    comparison_id,
                    result.created_at,
                    request_raw,
                    request_sha,
                    result_raw,
                    _hash(result_raw),
                ),
            )
            db.commit()
        elif _hash(old["result_json"]) != old["result_sha256"]:
            raise StoreError("research_integrity_error", "Comparison result failed verification")
    return ComparisonView(result=result)


def get_comparison(store: Store, comparison_id: str) -> ComparisonView:
    with store.connect() as db:
        row = db.execute(
            "SELECT result_json,result_sha256 FROM research_comparisons WHERE comparison_id=?",
            (comparison_id,),
        ).fetchone()
    if row is None:
        raise StoreError("comparison_not_found", "Unknown research comparison", 404)
    if _hash(row["result_json"]) != row["result_sha256"]:
        raise StoreError("research_integrity_error", "Comparison result failed verification")
    return ComparisonView(result=ComparisonResult.model_validate_json(row["result_json"]))


def comparison_page(store: Store, limit: int = 20, cursor: int = 0) -> ComparisonPage:
    with store.connect() as db:
        rows = db.execute(
            "SELECT sequence,result_json,result_sha256 FROM research_comparisons WHERE sequence>? ORDER BY sequence LIMIT ?",
            (cursor, limit + 1),
        ).fetchall()
    views = []
    for row in rows[:limit]:
        if _hash(row["result_json"]) != row["result_sha256"]:
            raise StoreError("research_integrity_error", "Comparison result failed verification")
        views.append(
            ComparisonView(result=ComparisonResult.model_validate_json(row["result_json"]))
        )
    next_cursor = rows[limit - 1]["sequence"] if len(rows) > limit else None
    return ComparisonPage(items=views, next_cursor=next_cursor)


def validate_candidate(store: Store, request: CandidateValidationCreate) -> CandidateValidationView:
    candidate = get_candidate(store, request.candidate_id)
    if candidate.status != "pending":
        raise StoreError("candidate_already_decided", "A decided candidate cannot be revalidated")
    source_version, target_version, candidate_sha256 = candidate_trial_versions(
        store, request.candidate_id
    )
    comparisons = [
        get_comparison(store, comparison_id).result for comparison_id in request.comparison_ids
    ]
    reasons: list[str] = []
    expected_comparison_type: ComparisonType
    if target_version.lifecycle == "retired":
        expected_comparison_type = "lifecycle"
    elif target_version.placement == "guard" and source_version.placement != "guard":
        expected_comparison_type = "guard_vs_language"
    elif target_version.placement != source_version.placement:
        expected_comparison_type = "placement"
    else:
        expected_comparison_type = "version"
    candidate_comparisons = [
        item for item in comparisons if item.request.candidate_id == request.candidate_id
    ]
    if len(candidate_comparisons) != len(comparisons):
        reasons.append("comparison_candidate_binding_mismatch")
    if not candidate_comparisons or any(
        item.request.comparison_type != expected_comparison_type for item in candidate_comparisons
    ):
        reasons.append("candidate_comparison_type_mismatch")
    if any(
        pair.control.candidate_id is not None
        or pair.treatment.candidate_id != request.candidate_id
        or pair.treatment.candidate_sha256 != candidate_sha256
        or pair.control.source_version not in {None, source_version.version}
        or pair.treatment.source_version != source_version.version
        or pair.control.knowledge_snapshot_sha256 is None
        or pair.treatment.knowledge_snapshot_sha256 is None
        or pair.treatment.knowledge_available is not True
        for item in candidate_comparisons
        for pair in item.pairs
    ):
        reasons.append("candidate_trial_run_binding_mismatch")
    from web_agent_governance.evidence.experiment import validation_evidence

    extra_evidence, extra_reasons = validation_evidence(
        store, request.candidate_id, list(comparisons), request.sufficiency_ids, request.audit_ids
    )
    reasons.extend(extra_reasons)
    if (
        all(item.status == "passed" and item.causal_isolation == "verified" for item in comparisons)
        and not reasons
    ):
        status: Literal["passed", "failed", "insufficient_evidence"] = "passed"
        reasons.append("all_bound_comparisons_passed")
    elif "guard_safety_failed" in reasons or any(item.status == "failed" for item in comparisons):
        status = "failed"
        reasons.append("one_or_more_comparisons_failed")
    else:
        status = "insufficient_evidence"
        reasons.append("comparison_evidence_insufficient")
    # 验收绑定原始存储bytes的hash；schema新增默认字段不能改写旧比较身份。
    with store.connect() as db:
        comparison_hashes = [
            db.execute(
                "SELECT result_sha256 FROM research_comparisons WHERE comparison_id=?", (cid,)
            ).fetchone()["result_sha256"]
            for cid in request.comparison_ids
        ]
    source = candidate.proposal.draft.source
    receipt_without_id: dict[str, object] = {
        "candidate_id": request.candidate_id,
        "candidate_sha256": _hash(
            json.dumps(
                candidate.proposal.model_dump(mode="json"),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        ),
        "source_sha256": source.content_sha256,
        "comparison_ids": request.comparison_ids,
        "comparison_hashes": comparison_hashes,
        "created_at": utc_now(),
        "status": status,
        "reason_codes": reasons,
    }
    if extra_evidence is not None:
        receipt_without_id["experiment_evidence"] = extra_evidence
    identity = _hash(json.dumps(receipt_without_id, sort_keys=True, separators=(",", ":")))
    receipt = CandidateValidationReceipt.model_validate(
        {"validation_id": "validation_" + identity, **receipt_without_id}
    )
    raw = _canonical(receipt)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        old = db.execute(
            "SELECT receipt_json,receipt_sha256 FROM candidate_validations WHERE validation_id=?",
            (receipt.validation_id,),
        ).fetchone()
        if old is None:
            db.execute(
                "INSERT INTO candidate_validations(validation_id,candidate_id,created_at,comparison_ids_json,status,receipt_json,receipt_sha256) VALUES(?,?,?,?,?,?,?)",
                (
                    receipt.validation_id,
                    receipt.candidate_id,
                    receipt.created_at,
                    json.dumps(receipt.comparison_ids),
                    receipt.status,
                    raw,
                    _hash(raw),
                ),
            )
        elif _hash(old["receipt_json"]) != old["receipt_sha256"]:
            raise StoreError("research_integrity_error", "Validation receipt failed verification")
        db.commit()
    return CandidateValidationView(receipt=receipt)


def get_validation(store: Store, validation_id: str) -> CandidateValidationView:
    with store.connect() as db:
        row = db.execute(
            "SELECT receipt_json,receipt_sha256 FROM candidate_validations WHERE validation_id=?",
            (validation_id,),
        ).fetchone()
    if row is None:
        raise StoreError("validation_not_found", "Unknown candidate validation", 404)
    if _hash(row["receipt_json"]) != row["receipt_sha256"]:
        raise StoreError("research_integrity_error", "Validation receipt failed verification")
    return CandidateValidationView(
        receipt=CandidateValidationReceipt.model_validate_json(row["receipt_json"])
    )


def validation_for_candidate(store: Store, candidate_id: str) -> CandidateValidationView | None:
    with store.connect() as db:
        row = db.execute(
            "SELECT receipt_json,receipt_sha256 FROM candidate_validations WHERE candidate_id=? ORDER BY sequence DESC LIMIT 1",
            (candidate_id,),
        ).fetchone()
    if row is None:
        return None
    if _hash(row["receipt_json"]) != row["receipt_sha256"]:
        raise StoreError("research_integrity_error", "Validation receipt failed verification")
    return CandidateValidationView(
        receipt=CandidateValidationReceipt.model_validate_json(row["receipt_json"])
    )


def _business_query_usage(run_dir: Path) -> tuple[int, int]:
    path = run_dir / "events.jsonl"
    guard = state = 0
    if path.is_file():
        for line in path.read_bytes().splitlines():
            event = json.loads(line)
            guard += event.get("event") == "guard_read_query"
            state += event.get("event") == "research_state_read_query"
    return guard, state


def usage_export(store: Store) -> UsageExport:
    with store.connect() as db:
        rows = db.execute("SELECT * FROM jobs ORDER BY created_at,run_id").fetchall()
    result: list[UsageRow] = []
    for row in rows:
        run_dir = Path(row["run_dir"])
        integrity: Literal["valid", "unverified", "integrity_error", "unavailable"]
        elapsed = None
        try:
            episode = read_back(run_dir)
            elapsed = (
                datetime.fromisoformat(episode.finished_at)
                - datetime.fromisoformat(episode.started_at)
            ).total_seconds()
            episode_status = episode.status
            integrity = episode.integrity.status
            outcome: Literal["succeeded", "task_failed", "not_observed"] = (
                episode.status if episode.status in {"succeeded", "task_failed"} else "not_observed"
            )
            infra = episode.status == "error" or (
                isinstance(episode, (EpisodeV2, EpisodeV3))
                and episode.environment.setup_status != "completed"
            )
            budget = episode.status == "budget_exceeded"
        except (OSError, RuntimeError, StoreError, ValueError, TypeError):
            episode_status, integrity, outcome, infra, budget = (
                None,
                "unavailable",
                "not_observed",
                False,
                row["status"] == "budget_exceeded",
            )
        prepared, responses, prompt, completion, total = _event_usage(run_dir / "events.jsonl")
        guard_queries, state_queries = _business_query_usage(run_dir)
        result.append(
            UsageRow(
                run_id=row["run_id"],
                source=row["source"],
                management_status=row["status"],
                episode_status=episode_status,
                evidence_integrity=integrity,
                task_outcome=outcome,
                initialization_or_infrastructure_error=infra,
                budget_exceeded=budget,
                prepared_requests=prepared,
                public_responses=responses,
                prompt_tokens=prompt,
                completion_tokens=completion,
                total_tokens=total,
                usage_source="events.jsonl.http_response.response.usage",
                guard_read_queries=guard_queries,
                state_read_queries=state_queries,
                elapsed_seconds=elapsed,
            )
        )
    totals: dict[str, int | None] = {}
    for key in (
        "guard_read_queries",
        "state_read_queries",
        "prepared_requests",
        "public_responses",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
    ):
        values = [getattr(row, key) for row in result]
        totals[key] = (
            sum(value for value in values if value is not None)
            if all(value is not None for value in values)
            else None
        )
    return UsageExport(
        generated_at=utc_now(),
        data_root_label=store.root.name,
        row_count=len(result),
        totals=totals,
        unknown_cost_rows=len(result),
        rows=result,
    )


def write_usage_export(store: Store, output: Path) -> tuple[Path, str]:
    export = usage_export(store)
    raw = export.model_dump_json(indent=2).encode("utf-8") + b"\n"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(raw)
    return output, sha256_bytes(raw)
