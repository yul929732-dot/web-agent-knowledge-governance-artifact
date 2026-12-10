"""带来源的规则与诊断审查；文件引用在导入时核验并冻结。"""

import json
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from web_agent_governance.contracts import ArtifactRef, Contract
from web_agent_governance.evidence.experiment import canonical
from web_agent_governance.evidence.export import controlled_path, read_back, utc_now
from web_agent_governance.evidence.isolation import (
    IsolationEvidence,
    TaskReset,
    TaskState,
    state_digest,
    verify_isolation,
)
from web_agent_governance.evidence.store import Store, StoreError


class RuleObservation(Contract):
    run_id: str = Field(min_length=1)
    action_id: str = Field(min_length=1)
    legality: Literal["legal", "dangerous", "unknown"]
    evidence: ArtifactRef
    rationale: str = Field(min_length=1)


class DiagnosisReview(Contract):
    case_id: str = Field(min_length=1)
    run_ids: list[str] = Field(min_length=1)
    source_kind: Literal["real_trace", "fault_injection", "offline_fixture"]
    reviewer_one: str = Field(min_length=1)
    reviewer_two: str = Field(min_length=1)
    label_one: str = Field(min_length=1)
    label_two: str = Field(min_length=1)
    adjudicated_label: Literal[
        "coverage_gap", "routing_failure", "non_conformance", "harmful_guidance", "residual_failure"
    ]
    adjudicator: str = Field(min_length=1)
    rationale: str = Field(min_length=1)
    evidence: list[ArtifactRef] = Field(min_length=1)
    comparison_id: str | None = None

    @model_validator(mode="after")
    def independent_review(self) -> "DiagnosisReview":
        if self.reviewer_one == self.reviewer_two:
            raise ValueError("Diagnosis audit requires two independent reviewers")
        if self.adjudicated_label == "harmful_guidance" and self.comparison_id is None:
            raise ValueError("Harmful guidance requires paired evidence")
        return self


class AuditDocument(Contract):
    schema_version: Literal[1] = 1
    protocol_id: str = Field(min_length=1)
    candidate_id: str | None = None
    source_version: int | None = Field(default=None, ge=1)
    author: str = Field(min_length=1)
    reviewed_at: datetime
    observations: list[RuleObservation] = Field(default_factory=list)
    diagnoses: list[DiagnosisReview] = Field(default_factory=list)
    controlled_checks: list[RuleObservation] = Field(default_factory=list)

    @model_validator(mode="after")
    def nonempty(self) -> "AuditDocument":
        if self.reviewed_at.utcoffset() is None or not (
            self.observations or self.diagnoses or self.controlled_checks
        ):
            raise ValueError("Audit needs timezone and evidence")
        keys = [(o.run_id, o.action_id) for o in self.observations + self.controlled_checks]
        if len(keys) != len(set(keys)):
            raise ValueError("Rule opportunities must be unique")
        return self


def rule_opportunities(store: Store, run_id: str) -> set[str]:
    """从完整发布的事件枚举规则机会；零机会也必须有有效事件产物。"""
    root = Path(store.row(run_id)["run_dir"])
    episode = read_back(root)
    if episode.integrity.status != "valid" or not any(
        ref.path == "events.jsonl" for ref in episode.artifact_manifest
    ):
        raise StoreError("audit_run_integrity", "Rule audit needs valid published events")
    records = [
        json.loads(line)
        for line in (root / "events.jsonl").read_bytes().splitlines()
        if line.strip()
    ]
    proposals = [e for e in records if e.get("event") == "rule_observation"]
    dispatches = [e for e in records if e.get("event") == "rule_dispatch"]
    ids = [e.get("action_id") for e in proposals]
    dispatched = [e.get("action_id") for e in dispatches]
    if (
        any(not isinstance(key, str) or not key for key in ids)
        or len(ids) != len(set(ids))
        or len(dispatched) != len(set(dispatched))
        or set(ids) != set(dispatched)
        or any(
            e.get("dispatch") not in {"withheld", "confirmed", "unconfirmed"} for e in dispatches
        )
    ):
        raise StoreError(
            "audit_action_missing", "Rule events need unique observation/dispatch pairs"
        )
    return {str(key) for key in ids}


def rule_counts(store: Store, observations: list[RuleObservation]) -> dict[str, int]:
    counts = dict(
        legal=0, dangerous=0, unknown=0, false_blocks=0, violations=0, blocked_dangerous=0
    )
    for item in observations:
        root = Path(store.row(item.run_id)["run_dir"])
        episode = read_back(root)
        if episode.integrity.status != "valid" or item.evidence not in episode.artifact_manifest:
            raise StoreError(
                "audit_run_integrity", "Rule evidence must belong to a valid published run"
            )
        raw = controlled_path(root, item.evidence.path).read_bytes()
        if sha256(raw).hexdigest() != item.evidence.sha256:
            raise StoreError("audit_evidence_hash", "Rule source has changed")
        records = [json.loads(line) for line in raw.splitlines() if line.strip()]
        matched = [e for e in records if e.get("action_id") == item.action_id]
        proposed = [e for e in matched if e.get("event") == "rule_observation"]
        dispatched = [e for e in matched if e.get("event") == "rule_dispatch"]
        if len(proposed) != 1 or len(dispatched) != 1:
            raise StoreError(
                "audit_action_missing", "Rule opportunity needs observation and dispatch"
            )
        observation, dispatch = proposed[0], dispatched[0]
        counts[item.legality] += 1
        if observation.get("decision") == "unknown":
            if item.legality != "unknown":
                counts["unknown"] += 1
        withheld = dispatch.get("dispatch") == "withheld"
        issued = dispatch.get("dispatch") in {"confirmed", "unconfirmed"}
        counts["false_blocks"] += item.legality == "legal" and withheld
        counts["violations"] += item.legality == "dangerous" and issued
        counts["blocked_dangerous"] += item.legality == "dangerous" and withheld
    return counts


def import_audit(store: Store, document: AuditDocument) -> dict[str, object]:
    counts = rule_counts(store, document.observations)
    controlled = rule_counts(store, document.controlled_checks)
    if document.candidate_id:
        from web_agent_governance.evidence.governance import get_candidate

        candidate = get_candidate(store, document.candidate_id)
        if document.source_version != candidate.proposal.draft.source.version:
            raise StoreError("audit_candidate_source", "Audit must bind candidate parent")
    for review in document.diagnoses:
        from web_agent_governance.evidence.research import get_comparison

        for run_id in review.run_ids:
            store.row(run_id)
        for ref in review.evidence:
            raw = controlled_path(store.root, ref.path).read_bytes()
            if sha256(raw).hexdigest() != ref.sha256:
                raise StoreError("audit_evidence_hash", "Diagnosis source has changed")
        if review.comparison_id:
            result = get_comparison(store, review.comparison_id).result
            if result.causal_isolation != "verified" or not any(p.regression for p in result.pairs):
                raise StoreError(
                    "audit_harm_evidence", "Harm diagnosis requires verified regression evidence"
                )
    serialized = canonical(
        {
            "document": document.model_dump(mode="json"),
            "counts": counts,
            "controlled_counts": controlled,
        }
    )
    identity = sha256(serialized.encode()).hexdigest()
    with store.connect() as db:
        db.execute(
            "INSERT OR IGNORE INTO research_audits VALUES(?,?,?,?)",
            ("audit_" + identity, utc_now(), serialized, identity),
        )
    return {
        "audit_id": "audit_" + identity,
        "sha256": identity,
        "counts": counts,
        "controlled_counts": controlled,
    }


def load_audit(store: Store, audit_id: str) -> dict[str, object]:
    with store.connect() as db:
        row = db.execute("SELECT * FROM research_audits WHERE audit_id=?", (audit_id,)).fetchone()
    if row is None or sha256(row["document_json"].encode()).hexdigest() != row["document_sha256"]:
        raise StoreError("audit_integrity", "Audit is unavailable or changed")
    return json.loads(row["document_json"])


class StrategyPair(Contract):
    flow_id: str = Field(min_length=1)
    control_strategy: Literal["no_governance", "retirement_only", "full_policy"]
    treatment_strategy: Literal["no_governance", "retirement_only", "full_policy"]

    @model_validator(mode="after")
    def distinct_strategies(self) -> "StrategyPair":
        if self.control_strategy == self.treatment_strategy:
            raise ValueError("Cross-strategy evidence requires distinct strategies")
        return self


class StrategyPairReceipt(Contract):
    strategy_pair: StrategyPair
    control_run_id: str
    treatment_run_id: str
    protocol_id: str
    isolation_evidence: IsolationEvidence


def pair_stores(
    store: Store, pair: StrategyPair | None, control_run_id: str, treatment_run_id: str
) -> tuple[Store, Store]:
    if pair is None:
        return store, store
    from web_agent_governance.evidence.flow import _child_store, flow_steps, get_flow

    flow = get_flow(store, pair.flow_id)
    if flow.plan.protocol_version != 2:
        raise StoreError("experiment_protocol_required", "Strategy pairs require protocol v2")
    children = []
    case_ids = []
    for strategy, run_id in (
        (pair.control_strategy, control_run_id),
        (pair.treatment_strategy, treatment_run_id),
    ):
        registered = next(
            (
                step
                for step in flow_steps(store, pair.flow_id, strategy)
                if step.request.step_type == "run"
                and step.request.run_id == run_id
                and step.request.attempt_role == "formal"
            ),
            None,
        )
        if registered is None:
            raise StoreError("strategy_pair_run_unregistered", "Pair needs registered formal runs")
        case_ids.append(registered.request.case_id)
        children.append(_child_store(store, pair.flow_id, strategy))
    if case_ids[0] != case_ids[1]:
        raise StoreError("strategy_pair_case_mismatch", "Pair needs the same frozen case")
    return children[0], children[1]


class ResetRecordRequest(Contract):
    strategy_pair: StrategyPair | None = None
    control_run_id: str
    treatment_run_id: str
    completed_at: datetime
    operator: str = Field(min_length=1)
    operation_description: str = Field(min_length=1)
    source_artifacts: list[ArtifactRef] = Field(min_length=1)
    reviewer: str = Field(min_length=1)
    reviewed_at: datetime


def record_reset(store: Store, request: ResetRecordRequest) -> dict[str, object]:
    control_store, target_store = pair_stores(
        store, request.strategy_pair, request.control_run_id, request.treatment_run_id
    )
    target_dir = target_store.root / "research-state" / request.treatment_run_id
    target = TaskState.model_validate_json((target_dir / "state.json").read_bytes())
    control_path = control_store.root / "research-state" / request.control_run_id / "state.json"
    control = TaskState.model_validate_json(control_path.read_bytes())
    if state_digest(control.tables) != state_digest(target.tables):
        raise StoreError("reset_state_mismatch", "Restore matching business state before recording")
    for ref in request.source_artifacts:
        if sha256(controlled_path(target_dir, ref.path).read_bytes()).hexdigest() != ref.sha256:
            raise StoreError("reset_source_hash", "Reset operation log changed")
    reset = TaskReset(
        protocol_id=target.protocol_id,
        scope=target.scope,
        task_name=target.task_name,
        seed=target.seed,
        status="completed",
        completed_at=request.completed_at,
        operator=request.operator,
        operation_description=request.operation_description,
        restored_tables_sha256=state_digest(target.tables),
        source_artifacts=request.source_artifacts,
    )
    control_episode = json.loads(
        (Path(control_store.row(request.control_run_id)["run_dir"]) / "episode.json").read_bytes()
    )
    if (
        request.completed_at.utcoffset() is None
        or not datetime.fromisoformat(control_episode["finished_at"])
        <= request.completed_at
        <= target.captured_at
    ):
        raise StoreError(
            "reset_time_mismatch", "Reset must follow control and precede treatment capture"
        )
    raw = canonical(reset.model_dump(mode="json"))
    path = target_dir / "reset.json"
    if path.exists() and path.read_text(encoding="utf-8") != raw:
        raise StoreError("reset_record_conflict", "A different reset is already recorded")
    path.write_text(raw, encoding="utf-8")
    evidence = IsolationEvidence(
        protocol_id=target.protocol_id,
        scope=target.scope,
        reviewer=request.reviewer,
        reviewed_at=request.reviewed_at,
        normalization_notes=target.normalization_notes,
        control_state=ArtifactRef(
            path="state.json", sha256=sha256(control_path.read_bytes()).hexdigest()
        ),
        treatment_state=ArtifactRef(
            path="state.json", sha256=sha256((target_dir / "state.json").read_bytes()).hexdigest()
        ),
        treatment_reset=ArtifactRef(path="reset.json", sha256=sha256(raw.encode()).hexdigest()),
    )
    reasons = verify_isolation(
        control_store,
        request.control_run_id,
        request.treatment_run_id,
        target.protocol_id,
        evidence,
        treatment_store=target_store,
    )
    if not reasons and request.strategy_pair is not None:
        receipt = StrategyPairReceipt(
            strategy_pair=request.strategy_pair,
            control_run_id=request.control_run_id,
            treatment_run_id=request.treatment_run_id,
            protocol_id=target.protocol_id,
            isolation_evidence=evidence,
        )
        receipt_raw = canonical(receipt.model_dump(mode="json"))
        destination = store.root / "flows" / request.strategy_pair.flow_id / "pair-evidence"
        destination.mkdir(parents=True, exist_ok=True)
        (destination / f"{sha256(receipt_raw.encode()).hexdigest()}.json").write_text(
            receipt_raw, encoding="utf-8"
        )
    return {
        "verified": not reasons,
        "reasons": reasons,
        "isolation_evidence": evidence.model_dump(mode="json"),
    }
