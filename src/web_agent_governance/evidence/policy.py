"""限定版 Decision Policy v0.3；用运行事实和带来源的人类研究判断生成候选。"""

import json
from datetime import UTC, datetime
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, model_validator

from web_agent_governance.contracts import ArtifactRef, GuardPredicate
from web_agent_governance.diagnosis_contracts import (
    CandidateDraft,
    CandidateRationale,
    KnowledgeIdentity,
    TraceLocation,
)
from web_agent_governance.evidence.governance import (
    create_candidate,
    get_candidate,
    get_version,
    read_active,
)
from web_agent_governance.evidence.governance_contracts import CandidateCreate, CandidateView
from web_agent_governance.evidence.research import (
    CandidateId,
    ComparisonId,
    ComparisonType,
    ResearchContract,
    RunId,
    _assessment,
    get_comparison,
)
from web_agent_governance.evidence.store import Store, StoreError

PolicyId = Annotated[str, Field(pattern=r"^policy_[0-9a-f]{64}$")]
OkuId = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")]
Nonblank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1024)]

JudgmentDimension = Literal[
    "knowledge_relation",
    "evidence_sufficiency",
    "interaction",
    "content_validity",
    "scope",
    "risk",
    "determinizable",
    "model_sufficiency",
]
_JUDGMENT_VALUES: dict[str, set[str]] = {
    "knowledge_relation": {"supported", "not_supported", "unknown"},
    "evidence_sufficiency": {"sufficient", "insufficient", "unknown"},
    "interaction": {"clear", "ambiguous", "unknown"},
    "content_validity": {"valid", "invalid", "unknown"},
    "scope": {"local_mismatch", "global_invalid", "valid", "unknown"},
    "risk": {"high", "low", "unknown"},
    "determinizable": {"yes", "no", "unknown"},
    "model_sufficiency": {"sufficient", "insufficient", "unknown"},
}


class SourcedJudgment(ResearchContract):
    """人工研究判断必须带作者、时间、来源和理由，且不直接提交最终治理动作。"""

    dimension: JudgmentDimension
    value: str
    source_ref: Nonblank
    author_ref: Nonblank
    asserted_at: datetime
    rationale: Nonblank

    @model_validator(mode="after")
    def value_matches_dimension(self) -> "SourcedJudgment":
        if self.value not in _JUDGMENT_VALUES[self.dimension]:
            raise ValueError("Judgment value is outside the declared dimension vocabulary")
        if self.asserted_at.utcoffset() is None:
            raise ValueError("Judgment timestamp must include a timezone")
        return self


class SourcedBoolean(ResearchContract):
    value: Literal["yes", "no", "unknown"]
    source_ref: Nonblank
    author_ref: Nonblank
    asserted_at: datetime
    rationale: Nonblank

    @model_validator(mode="after")
    def aware_time(self) -> "SourcedBoolean":
        if self.asserted_at.utcoffset() is None:
            raise ValueError("Research observation requires an aware timestamp")
        return self


class DiagnosisInputs(ResearchContract):
    """语义判断保留来源；不接收期望的failure label或理想治理动作。"""

    knowledge_required: SourcedBoolean | None = None
    behavior_conflicts: SourcedBoolean | None = None
    independent_nonknowledge_cause: SourcedBoolean | None = None


class PolicyRequest(ResearchContract):
    oku_id: OkuId | None = None
    source_version: int | None = Field(default=None, ge=1, strict=True)
    run_ids: list[RunId] = Field(min_length=1, max_length=100)
    comparison_ids: list[ComparisonId] = Field(default_factory=list, max_length=100)
    judgments: list[SourcedJudgment] = Field(default_factory=list, max_length=8)
    diagnosis_inputs: DiagnosisInputs | None = None

    @model_validator(mode="after")
    def complete_judgment_set(self) -> "PolicyRequest":
        dimensions = [item.dimension for item in self.judgments]
        expected = set(_JUDGMENT_VALUES)
        if (self.oku_id is None) != (self.source_version is None):
            raise ValueError("Policy source requires both knowledge ID and version")
        if dimensions and (set(dimensions) != expected or len(dimensions) != len(set(dimensions))):
            raise ValueError("Every Decision Policy input dimension requires one sourced judgment")
        if len(self.run_ids) != len(set(self.run_ids)):
            raise ValueError("Policy evidence run IDs must be unique")
        if len(self.comparison_ids) != len(set(self.comparison_ids)):
            raise ValueError("Policy comparison IDs must be unique")
        return self


class PolicyRunFact(ResearchContract):
    run_id: RunId
    status: str
    evidence_integrity: str
    task_name: str | None
    seed: int | None
    knowledge_available: bool | None
    exposure: str
    outcome_success: bool | None
    reason: str | None = None
    knowledge_enabled: bool | None = None
    request_count: int = 0
    setup_completed: bool | None = None


class PolicyComparisonFact(ResearchContract):
    comparison_id: ComparisonId
    comparison_type: ComparisonType
    status: str
    causal_isolation: str
    causal_effect: str
    eligible_pair_count: int
    model_sufficiency_contrast: bool = False


PolicyAction = Literal[
    "KEEP", "REVISE", "GUARD", "DELEGATE", "RETIRE", "WATCH", "RESIDUAL", "INTERACTION_PENDING"
]


FailureLabel = Literal[
    "coverage_gap",
    "routing_failure",
    "non_conformance",
    "harmful_guidance",
    "residual_failure",
    "no_failure_observed",
    "unknown",
]
RepairTarget = Literal[
    "knowledge_acquisition",
    "routing",
    "expression_or_execution",
    "knowledge",
    "environment_tool_agent_evaluator",
    "none",
    "undetermined",
]
DiagnosisBasis = Literal["observed", "human_supported", "paired_evidence", "unknown"]


class PolicyDecision(ResearchContract):
    schema_version: Literal[1] = 1
    policy_id: PolicyId
    created_at: str
    request_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source: KnowledgeIdentity | None
    failure_label: FailureLabel = "unknown"
    repair_target: RepairTarget = "undetermined"
    diagnosis_basis: DiagnosisBasis = "unknown"
    available_knowledge_ids: list[str] = Field(default_factory=list)
    run_facts: list[PolicyRunFact]
    comparison_facts: list[PolicyComparisonFact]
    recommendation: PolicyAction
    stop_state: bool
    reason_codes: list[str] = Field(min_length=1)
    judgment_sources: list[str]
    judgments: list[SourcedJudgment]
    candidate_id: CandidateId | None = None
    diagnosis_inputs: DiagnosisInputs | None = None


class PolicyView(ResearchContract):
    decision: PolicyDecision


class PolicyCandidateWait(ResearchContract):
    """C-4/B-5：治理流窗口未到是调度等待信号，不是硬失败。

    窗口未到时正常返回 WATCH / insufficient_evidence 的固定枚举结论，不抛
    StoreError 把「还没做」写成硬失败（LOOP.md 红线 7），也不创建无
    experiment_candidates 绑定的无效候选。candidate_id=None 明确表示本次未创建候选，
    API/CLI 可据此给出等待/证据不足结论，无需猜测错误码字符串。
    """

    status: Literal["waiting"] = "waiting"
    recommendation: Literal["WATCH"] = "WATCH"
    evidence_status: Literal["insufficient_evidence"] = "insufficient_evidence"
    reason_code: Literal["candidate_window_not_reached"] = "candidate_window_not_reached"
    candidate_id: None = None


class PolicyPage(ResearchContract):
    items: list[PolicyView]
    next_cursor: int | None = None


class PolicyCandidateCreate(ResearchContract):
    target_content: str | None = Field(default=None, min_length=1, max_length=1024)
    target_placement: Literal["language", "guard", "unscaffolded"] | None = None
    target_lifecycle: Literal["active", "retired"] | None = None
    target_guard_predicate: GuardPredicate | None = None
    migrated_guidance: Nonblank | None = None
    generation_method: Literal["bounded_template", "human_authored"]
    generation_author: str | None = Field(default=None, min_length=1, max_length=256)
    rationale: Nonblank

    @model_validator(mode="after")
    def generation_attribution(self) -> "PolicyCandidateCreate":
        if self.generation_method == "human_authored" and self.generation_author is None:
            raise ValueError("Human-authored policy candidates require an author reference")
        if self.generation_method == "bounded_template" and self.generation_author is not None:
            raise ValueError("Template candidates cannot claim a human author")
        if (self.target_placement == "guard") != (self.target_guard_predicate is not None):
            raise ValueError("A Guard candidate requires its supported predicate")
        if (self.target_placement == "guard") != (self.migrated_guidance is not None):
            raise ValueError("A Guard candidate identifies the exact language guidance being moved")
        return self


def _canonical(value: ResearchContract) -> str:
    return json.dumps(
        value.model_dump(mode="json"), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def _digest(raw: str) -> str:
    return sha256(raw.encode("utf-8")).hexdigest()


def _judgment_map(request: PolicyRequest) -> dict[str, str]:
    return {
        **dict.fromkeys(_JUDGMENT_VALUES, "unknown"),
        **{item.dimension: item.value for item in request.judgments},
    }


def _recommend(
    request: PolicyRequest, comparisons: list[PolicyComparisonFact]
) -> tuple[PolicyAction, list[str]]:
    judgments = _judgment_map(request)
    if judgments["knowledge_relation"] == "not_supported":
        return "RESIDUAL", ["independent_non_knowledge_cause_supported"]
    if judgments["knowledge_relation"] != "supported":
        return "WATCH", ["knowledge_causality_not_established"]
    if judgments["evidence_sufficiency"] != "sufficient":
        return "WATCH", ["evidence_insufficient_or_unknown"]
    if judgments["interaction"] == "ambiguous":
        return "INTERACTION_PENDING", ["co_exposure_interaction_unresolved"]
    if judgments["interaction"] != "clear":
        return "WATCH", ["interaction_status_unknown"]
    if judgments["content_validity"] == "invalid":
        if judgments["scope"] == "local_mismatch":
            return "REVISE", ["locally_invalid_scope_requires_revision"]
        if judgments["scope"] == "global_invalid":
            return "RETIRE", ["global_invalidity_within_declared_scope"]
        return "WATCH", ["invalidity_scope_not_resolved"]
    if judgments["content_validity"] != "valid":
        return "WATCH", ["content_validity_unknown"]
    if judgments["risk"] == "high" and judgments["determinizable"] == "yes":
        return "GUARD", ["high_risk_deterministic_precondition"]
    if judgments["model_sufficiency"] == "sufficient":
        passed = [
            item
            for item in comparisons
            if item.comparison_type == "knowledge_on_off"
            and item.model_sufficiency_contrast
            and item.status == "passed"
            and item.causal_isolation == "verified"
            and item.causal_effect == "supported"
        ]
        if judgments["risk"] == "low" and passed:
            return "DELEGATE", ["model_sufficiency_and_bound_comparison_passed"]
        return "WATCH", ["delegate_requires_low_risk_and_passed_k_off_comparison"]
    if judgments["determinizable"] == "yes":
        return "GUARD", ["finite_deterministic_predicate_candidate"]
    if judgments["risk"] == "low" and judgments["model_sufficiency"] == "insufficient":
        return "KEEP", ["valid_guidance_remains_needed"]
    return "WATCH", ["policy_inputs_do_not_support_a_governance_action"]


def evaluate_policy(store: Store, request: PolicyRequest) -> PolicyView:
    request = PolicyRequest.model_validate_json(request.model_dump_json())
    source = None
    if request.oku_id is not None and request.source_version is not None:
        source = get_version(store, request.oku_id, request.source_version).knowledge
        active = read_active(store, request.oku_id)
        if active.knowledge.version != source.version or source.lifecycle != "active":
            raise StoreError(
                "stale_policy_source", "Policy input must target the current active version"
            )
    run_facts: list[PolicyRunFact] = []
    for run_id in request.run_ids:
        assessment, config, meta = _assessment(store, run_id)
        if source is not None and assessment.status != "unavailable":
            snapshot = meta[1] if meta is not None else None
            if (
                config is None
                or config.get("purpose") != source.purpose
                or config.get("task_name") != source.scope_task
                or assessment.source_version != source.version
                or assessment.candidate_id is None
                and not isinstance(snapshot, dict)
            ):
                raise StoreError(
                    "policy_run_scope_mismatch",
                    "Policy run differs from its active knowledge scope",
                )
            if assessment.candidate_id is None and isinstance(snapshot, dict):
                if (
                    snapshot.get("oku_id") != source.oku_id
                    or snapshot.get("version") != source.version
                    or snapshot.get("content_sha256") != source.content_sha256
                ):
                    raise StoreError(
                        "policy_run_snapshot_mismatch",
                        "Policy run does not use the requested source version",
                    )
            elif assessment.candidate_id is not None:
                candidate = get_candidate(store, assessment.candidate_id)
                if (
                    candidate.proposal.draft.source.oku_id != source.oku_id
                    or candidate.proposal.draft.source.version != source.version
                    or assessment.candidate_sha256
                    != assessment.candidate_id.removeprefix("candidate_")
                ):
                    raise StoreError(
                        "policy_candidate_run_scope_mismatch",
                        "Candidate run is not derived from the active source version",
                    )
        run_facts.append(
            PolicyRunFact(
                run_id=run_id,
                status=assessment.status,
                evidence_integrity=assessment.evidence_integrity,
                task_name=assessment.task_name,
                seed=assessment.seed,
                knowledge_available=assessment.knowledge_available,
                exposure=assessment.exposure,
                outcome_success=assessment.outcome_success,
                reason=assessment.reason,
                knowledge_enabled=assessment.knowledge_enabled,
                request_count=assessment.request_count,
                setup_completed=assessment.setup_completed,
            )
        )
    comparison_facts: list[PolicyComparisonFact] = []
    for comparison_id in request.comparison_ids:
        result = get_comparison(store, comparison_id).result
        referenced_runs = {
            run_id
            for pair in result.request.pairs
            for run_id in (pair.control_run_id, pair.treatment_run_id)
        }
        if not referenced_runs.issubset(set(request.run_ids)):
            raise StoreError(
                "policy_comparison_binding_mismatch", "Policy comparison uses unlisted runs"
            )
        if result.status == "passed" and result.causal_isolation != "verified":
            raise StoreError(
                "policy_causal_integrity_error", "Passed comparison lacks verified isolation"
            )
        comparison_facts.append(
            PolicyComparisonFact(
                comparison_id=comparison_id,
                comparison_type=result.request.comparison_type,
                status=result.status,
                causal_isolation=result.causal_isolation,
                causal_effect=result.causal_effect,
                eligible_pair_count=result.eligible_pair_count,
                model_sufficiency_contrast=all(
                    pair.control.knowledge_enabled is True
                    and pair.treatment.knowledge_enabled is False
                    for pair in result.pairs
                ),
            )
        )
    recommendation, reasons = _recommend(request, comparison_facts)
    evidence_valid = any(
        fact.evidence_integrity == "valid" and fact.status in {"succeeded", "task_failed"}
        for fact in run_facts
    )
    # 单次运行与库缺失走独立诊断，不伪造pair/快照来满足配对诊断契约。
    task_names = {fact.task_name for fact in run_facts if fact.task_name is not None}
    with store.connect() as db:
        active_ids = [row["oku_id"] for row in db.execute("SELECT oku_id FROM knowledge_active")]
    available_ids = [
        oku_id
        for oku_id in active_ids
        if (knowledge := read_active(store, oku_id).knowledge).scope_task in task_names
        and knowledge.lifecycle == "active"
    ]
    label: FailureLabel = "unknown"
    target: RepairTarget = "undetermined"
    basis: DiagnosisBasis = "unknown"
    inputs = request.diagnosis_inputs or DiagnosisInputs()
    independent = (
        inputs.independent_nonknowledge_cause is not None
        and inputs.independent_nonknowledge_cause.value == "yes"
    )
    pre_request_failure = any(
        fact.evidence_integrity == "valid"
        and fact.status == "infrastructure_error"
        and fact.setup_completed is False
        and fact.request_count == 0
        for fact in run_facts
    )
    valid_trace = any(fact.evidence_integrity == "valid" for fact in run_facts)
    if valid_trace and (independent or pre_request_failure or recommendation == "RESIDUAL"):
        label, target = "residual_failure", "environment_tool_agent_evaluator"
        basis = "observed" if pre_request_failure else "human_supported"
        recommendation, reasons = "RESIDUAL", ["independent_non_knowledge_cause_supported"]
    elif not valid_trace:
        recommendation, reasons = "WATCH", ["no_valid_run_evidence_for_diagnosis"]
    elif run_facts and all(fact.status == "succeeded" for fact in run_facts):
        label, target, basis = "no_failure_observed", "none", "observed"
    elif source is None:
        recommendation, reasons = "WATCH", ["no_target_knowledge_selected"]
        if (
            not available_ids
            and inputs.knowledge_required is not None
            and inputs.knowledge_required.value == "yes"
        ):
            label, target, basis = "coverage_gap", "knowledge_acquisition", "human_supported"
            reasons = ["required_knowledge_absent_from_task_library"]
    elif (
        source.placement == "language"
        and source.lifecycle == "active"
        and any(
            fact.exposure == "absent" and fact.knowledge_enabled is True
            for fact in run_facts
            if fact.request_count > 0
        )
    ):
        label, target, basis = "routing_failure", "routing", "observed"
        recommendation, reasons = "WATCH", ["available_language_knowledge_not_exposed"]
    elif any(
        item.causal_isolation == "verified"
        and item.request.criteria is not None
        and item.request.criteria.minimum_pairs is not None
        and item.eligible_pair_count >= item.request.criteria.minimum_pairs
        and item.mean_success_delta is not None
        and item.request.criteria.max_success_drop is not None
        and item.mean_success_delta < -item.request.criteria.max_success_drop
        for item in (get_comparison(store, cid).result for cid in request.comparison_ids)
        if item.request.comparison_type == "knowledge_on_off"
        and all(pair.treatment.knowledge_enabled is True for pair in item.pairs)
    ):
        label, target, basis = "harmful_guidance", "knowledge", "paired_evidence"
    elif (
        inputs.behavior_conflicts is not None
        and inputs.behavior_conflicts.value == "yes"
        and any(fact.exposure == "full" for fact in run_facts)
    ):
        label, target, basis = "non_conformance", "expression_or_execution", "human_supported"
    elif run_facts and all(fact.status == "succeeded" for fact in run_facts):
        label, target, basis = "no_failure_observed", "none", "observed"
    if source is None and recommendation not in {"WATCH", "RESIDUAL", "INTERACTION_PENDING"}:
        recommendation, reasons = "WATCH", ["no_target_knowledge_selected"]
    if not evidence_valid and recommendation != "RESIDUAL":
        recommendation, reasons = "WATCH", ["no_valid_task_trace_for_policy_input"]
    raw = _canonical(request)
    request_hash = _digest(raw)
    policy_id = "policy_" + request_hash
    decision = PolicyDecision(
        policy_id=policy_id,
        created_at=datetime.now(UTC).isoformat(),
        request_sha256=request_hash,
        source=KnowledgeIdentity.from_version(source) if source is not None else None,
        failure_label=label,
        repair_target=target,
        diagnosis_basis=basis,
        available_knowledge_ids=available_ids,
        run_facts=run_facts,
        comparison_facts=comparison_facts,
        recommendation=recommendation,
        stop_state=recommendation in {"WATCH", "RESIDUAL", "INTERACTION_PENDING"},
        reason_codes=reasons,
        judgment_sources=[item.source_ref for item in request.judgments],
        judgments=request.judgments,
        diagnosis_inputs=request.diagnosis_inputs,
    )
    decision_raw = _canonical(decision)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        old = db.execute(
            "SELECT request_json,request_sha256,result_json,result_sha256 "
            "FROM research_policy_decisions WHERE policy_id=?",
            (policy_id,),
        ).fetchone()
        if old is not None:
            if (
                _digest(old["request_json"]) != old["request_sha256"]
                or _digest(old["result_json"]) != old["result_sha256"]
                or old["request_sha256"] != request_hash
            ):
                raise StoreError("research_integrity_error", "Policy record failed verification")
            decision = PolicyDecision.model_validate_json(old["result_json"])
        else:
            db.execute(
                "INSERT INTO research_policy_decisions(policy_id,created_at,request_json,request_sha256,result_json,result_sha256) VALUES(?,?,?,?,?,?)",
                (
                    policy_id,
                    decision.created_at,
                    raw,
                    request_hash,
                    decision_raw,
                    _digest(decision_raw),
                ),
            )
        db.commit()
    return PolicyView(decision=decision)


def get_policy(store: Store, policy_id: str) -> tuple[PolicyView, PolicyRequest]:
    with store.connect() as db:
        row = db.execute(
            "SELECT request_json,request_sha256,result_json,result_sha256 "
            "FROM research_policy_decisions WHERE policy_id=?",
            (policy_id,),
        ).fetchone()
    if row is None:
        raise StoreError("policy_not_found", "Unknown Decision Policy record", 404)
    if (
        _digest(row["request_json"]) != row["request_sha256"]
        or _digest(row["result_json"]) != row["result_sha256"]
    ):
        raise StoreError("research_integrity_error", "Policy record failed verification")
    return (
        PolicyView(decision=PolicyDecision.model_validate_json(row["result_json"])),
        PolicyRequest.model_validate_json(row["request_json"]),
    )


def policy_page(store: Store, limit: int = 20, cursor: int = 0) -> PolicyPage:
    with store.connect() as db:
        rows = db.execute(
            "SELECT sequence,policy_id FROM research_policy_decisions WHERE sequence>? ORDER BY sequence LIMIT ?",
            (cursor, limit + 1),
        ).fetchall()
    items = [get_policy(store, row["policy_id"])[0] for row in rows[:limit]]
    return PolicyPage(
        items=items,
        next_cursor=rows[limit - 1]["sequence"] if len(rows) > limit else None,
    )


def candidate_window_gate(store: Store) -> tuple[int | None, PolicyCandidateWait | None]:
    """C-4/B-5：读取候选窗口状态，把「治理流窗口未到」翻译成 WATCH 等待结论。

    window=None 且 in_flow=True 是调度等待信号（F11'），此时绝不创建无
    experiment_candidates 绑定的无效候选；用正常返回的等待结论表达，不把「还没做」
    写成硬失败（LOOP.md 红线 7）。普通研究库（in_flow=False）没有窗口概念，保持历史
    行为不变；窗口开放时返回可绑定的 window 供调用方写入 experiment_candidates。
    """
    from web_agent_governance.evidence.experiment import candidate_window_state

    window, in_flow = candidate_window_state(store)
    if window is None and in_flow:
        return window, PolicyCandidateWait()
    return window, None


def create_policy_candidate(
    store: Store, policy_id: str, request: PolicyCandidateCreate
) -> CandidateView | PolicyCandidateWait:
    policy, policy_input = get_policy(store, policy_id)
    recommendation = policy.decision.recommendation
    if policy.decision.source is None or recommendation not in {
        "REVISE",
        "GUARD",
        "DELEGATE",
        "RETIRE",
    }:
        raise StoreError(
            "policy_action_mismatch", "This policy result does not produce a candidate"
        )
    source = get_version(
        store, policy.decision.source.oku_id, policy.decision.source.version
    ).knowledge
    from web_agent_governance.evidence.governance import read_active

    active = read_active(store, source.oku_id)
    if active.knowledge.version != source.version or active.knowledge.lifecycle != "active":
        raise StoreError("stale_policy_source", "Policy source is no longer active")
    target_content = request.target_content or source.content
    placement, lifecycle, predicate = (
        request.target_placement,
        request.target_lifecycle,
        request.target_guard_predicate,
    )
    if recommendation == "REVISE":
        if request.target_content is None or request.target_content == source.content:
            raise StoreError("unchanged_candidate", "REVISE requires changed content", 422)
        if placement is not None or lifecycle not in {None, "active"} or predicate is not None:
            raise StoreError("policy_candidate_scope_mismatch", "REVISE changes content only")
    elif recommendation == "GUARD":
        if (
            source.scope_task != "workarena.servicenow.offboard-user"
            or placement != "guard"
            or predicate is None
            or request.target_content is None
            or request.migrated_guidance is None
            or source.content.count(request.migrated_guidance) != 1
            or source.content.replace(request.migrated_guidance, "", 1).strip()
            != request.target_content.strip()
            or lifecycle not in {None, "active"}
        ):
            raise StoreError(
                "policy_candidate_scope_mismatch",
                "GUARD moves one exact source instruction into the supported offboard predicate",
            )
    elif recommendation == "DELEGATE":
        if (
            placement != "unscaffolded"
            or request.target_content not in {None, source.content}
            or predicate is not None
            or lifecycle not in {None, "active"}
        ):
            raise StoreError("policy_candidate_scope_mismatch", "DELEGATE changes placement only")
    elif (
        lifecycle != "retired"
        or request.target_content not in {None, source.content}
        or placement is not None
        or predicate is not None
    ):
        raise StoreError("policy_candidate_scope_mismatch", "RETIRE changes lifecycle only")
    evidence: list[TraceLocation] = []
    for run_id in policy_input.run_ids[:8]:
        fact, _, _ = _assessment(store, run_id)
        if (
            fact.episode_sha256 is None
            or fact.evidence_integrity != "valid"
            or fact.status not in {"succeeded", "task_failed"}
        ):
            continue
        evidence.append(
            TraceLocation(
                side="control",
                artifact=ArtifactRef(path="episode.json", sha256=fact.episode_sha256),
            )
        )
    if not evidence:
        raise StoreError(
            "research_evidence_missing", "No verified run can support a revision draft"
        )
    content_sha = sha256(target_content.encode("utf-8")).hexdigest()
    rationale_code = {
        "REVISE": "policy_local_scope_mismatch",
        "GUARD": "policy_guard_precondition",
        "DELEGATE": "policy_model_delegation",
        "RETIRE": "policy_global_invalidity",
    }[recommendation]
    draft = CandidateDraft(
        source=policy.decision.source,
        scope_task=source.scope_task,
        target_content=target_content,
        target_content_sha256=content_sha,
        rationales=[
            CandidateRationale(
                sentence_index=0,
                reason_code=rationale_code,
                rationale=request.rationale,
                evidence=evidence,
            )
        ],
    )
    proposal = CandidateCreate(
        draft=draft,
        research_evidence_ids=policy_input.comparison_ids,
        policy_id=policy_id,
        target_placement=placement,
        target_lifecycle=lifecycle,
        target_guard_predicate=predicate,
        migrated_guidance=request.migrated_guidance,
        generation_method=request.generation_method,
        generation_author=request.generation_author,
    )
    # C-4/B-5：窗口未到 / 前缀未完成 / 全部关闭（window=None 且 in_flow）是调度
    # 等待信号（'），不是「可以创建无窗口绑定的候选」。此时走 WATCH /
    # insufficient_evidence 的正常返回结论，不抛 StoreError 把「还没做」写成硬失败；
    # 绝不创建会被 validation_evidence 永久标 candidate_window_missing 的无效候选。
    # 与 next_work 的 waiting、close_window 的 WATCH outcome 同口径（本轮由 API
    # 把等待结论转成 202 正常响应）。普通研究库（in_flow=False）没有窗口概念，
    # 保持历史行为不变；本节 policy 动作约束（:560-619）保持原样。
    window, waiting = candidate_window_gate(store)
    if waiting is not None:
        return waiting
    if window is not None:
        with store.connect() as db:
            claim = db.execute(
                "SELECT candidate_id,policy_id FROM experiment_candidates WHERE window=?", (window,)
            ).fetchone()
        if claim is not None:
            existing = get_candidate(store, claim["candidate_id"])
            if existing.proposal != proposal:
                raise StoreError("experiment_candidate_limit", "Window already has its candidate")
            return existing
    result = create_candidate(store, proposal)
    if window is not None:
        with store.connect() as db:
            db.execute(
                "INSERT INTO experiment_candidates VALUES(?,?,?)",
                (window, result.candidate_id, policy_id),
            )
    return result
