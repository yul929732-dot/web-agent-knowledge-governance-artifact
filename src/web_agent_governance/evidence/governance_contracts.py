"""知识治理持久化边界；候选草稿、人工选择和研究验证分别表达。"""

from typing import Annotated, Literal

from pydantic import Field, StringConstraints, model_validator

from web_agent_governance.contracts import Contract, GuardPredicate, KnowledgeVersion
from web_agent_governance.diagnosis_contracts import CandidateDraft, PairId, Sha256

OkuId = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")]
CandidateId = Annotated[str, Field(pattern=r"^candidate_[0-9a-f]{64}$")]
OperationId = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")]
Nonblank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1024)]


class VersionView(Contract):
    knowledge: KnowledgeVersion
    registered_at: str


class VersionPage(Contract):
    items: list[VersionView]
    next_cursor: int | None = None


class CandidateCreate(Contract):
    draft: CandidateDraft
    pair_id: PairId | None = None
    research_evidence_ids: list[str] = Field(default_factory=list, max_length=100)
    policy_id: str | None = Field(default=None, pattern=r"^policy_[0-9a-f]{64}$")
    target_placement: Literal["language", "guard", "unscaffolded"] | None = None
    target_lifecycle: Literal["active", "retired"] | None = None
    target_guard_predicate: GuardPredicate | None = None
    migrated_guidance: str | None = Field(default=None, min_length=1, max_length=512)
    generation_method: Literal["diagnosis_draft", "bounded_template", "human_authored"] = (
        "diagnosis_draft"
    )
    generation_author: str | None = Field(default=None, min_length=1, max_length=256)

    @model_validator(mode="after")
    def evidence_context(self) -> "CandidateCreate":
        if self.draft.source.purpose in {"workarena_oku_replay", "miniwob_oku_replay"} and (
            self.pair_id is None and not self.research_evidence_ids and self.policy_id is None
        ):
            raise ValueError("Research candidates require a persisted evidence source")
        if self.generation_method == "human_authored" and self.generation_author is None:
            raise ValueError("Human-authored candidates require an author reference")
        if self.generation_method != "human_authored" and self.generation_author is not None:
            raise ValueError("Generation author is only valid for human-authored candidates")
        if (self.target_placement == "guard") != (self.target_guard_predicate is not None):
            raise ValueError("A Guard target requires exactly one supported predicate")
        if self.target_guard_predicate is not None and self.draft.scope_task != (
            "workarena.servicenow.offboard-user"
        ):
            raise ValueError("The supported Guard predicate is scoped to offboard-user")
        if (self.target_placement == "guard") != (self.migrated_guidance is not None):
            raise ValueError(
                "Guard candidates must identify the exact language guidance being moved"
            )
        return self


class CandidateView(Contract):
    candidate_id: CandidateId
    created_at: str
    proposal: CandidateCreate
    status: Literal["pending", "rejected", "activated", "retired"]
    target_version: int | None = None
    decision_id: OperationId | None = None
    # 引用已导入pair仅提供上下文，不能冒充诊断构建器的raw校验或候选版本验证。
    evidence_status: Literal["engineering_only", "pair_reference_only", "research_evidence"]
    validation_status: Literal["unvalidated", "passed", "failed", "insufficient_evidence"] = (
        "unvalidated"
    )
    validation_id: str | None = None


class CandidatePage(Contract):
    items: list[CandidateView]
    next_cursor: str | None = None


class DecisionCreate(Contract):
    operation_id: OperationId
    action: Literal["initialize", "reject", "activate", "retire", "rollback"]
    actor: Nonblank
    reason: Nonblank
    expected_revision: int = Field(ge=0, strict=True)
    candidate_id: CandidateId | None = None
    target_version: int | None = Field(default=None, ge=1, strict=True)
    basis: Literal[
        "baseline_selection", "engineering_only", "research_validation", "withhold", "restore"
    ]
    validation_id: str | None = Field(default=None, pattern=r"^validation_[0-9a-f]{64}$")

    @model_validator(mode="after")
    def action_fields(self) -> "DecisionCreate":
        if self.action in {"activate", "retire", "reject"}:
            if self.candidate_id is None or self.target_version is not None:
                raise ValueError("Candidate decisions require only a candidate reference")
        elif self.target_version is None or self.candidate_id is not None:
            raise ValueError("Initialize/rollback require only a version reference")
        expected = {
            "initialize": "baseline_selection",
            "reject": "withhold",
            "rollback": "restore",
        }
        if self.action in {"activate", "retire"}:
            if self.basis not in {"engineering_only", "research_validation"}:
                raise ValueError("Candidate decision basis does not match the action")
            if (self.basis == "research_validation") != (self.validation_id is not None):
                raise ValueError("Research candidate decisions require a validation receipt")
        elif self.basis != expected[self.action] or self.validation_id is not None:
            raise ValueError("Decision basis does not match the action")
        return self


class DecisionView(Contract):
    decision_id: OperationId
    oku_id: OkuId
    created_at: str
    request: DecisionCreate
    previous_version: int | None
    selected_version: int | None
    resulting_revision: int = Field(ge=0)

    @model_validator(mode="after")
    def consistent_receipt(self) -> "DecisionView":
        action = self.request.action
        if self.decision_id != self.request.operation_id:
            raise ValueError("Decision receipt must use its operation identity")
        if action == "reject":
            if (
                self.previous_version != self.selected_version
                or self.resulting_revision != self.request.expected_revision
            ):
                raise ValueError("Rejection must preserve the active selection")
        elif self.resulting_revision != self.request.expected_revision + 1:
            raise ValueError("Selection changes must increment the pointer revision")
        if action == "initialize" and (
            self.previous_version is not None or self.request.expected_revision != 0
        ):
            raise ValueError("Initialization requires an unselected baseline")
        if (
            action in {"initialize", "rollback"}
            and self.selected_version != self.request.target_version
        ):
            raise ValueError("Decision target must match its selected version")
        if action in {"activate", "retire", "rollback"} and (
            self.previous_version is None
            or self.selected_version is None
            or self.previous_version == self.selected_version
        ):
            raise ValueError("Activation/rollback must change an existing selection")
        return self


class DecisionPage(Contract):
    items: list[DecisionView]
    next_cursor: int | None = None


class ActivePointer(Contract):
    oku_id: OkuId
    version: int = Field(ge=1)
    content_sha256: Sha256
    revision: int = Field(ge=1)
    decision_id: OperationId


class ActiveSelection(Contract):
    """运行前一次读取的权威快照；run冻结后不再跟随active指针。"""

    pointer: ActivePointer
    knowledge: KnowledgeVersion
    decision: DecisionView

    @model_validator(mode="after")
    def consistent_selection(self) -> "ActiveSelection":
        if (
            self.pointer.oku_id != self.knowledge.oku_id
            or self.pointer.version != self.knowledge.version
            or self.pointer.content_sha256 != self.knowledge.content_sha256
            or self.pointer.decision_id != self.decision.decision_id
            or self.decision.oku_id != self.pointer.oku_id
            or self.decision.selected_version != self.pointer.version
            or self.decision.resulting_revision != self.pointer.revision
            or self.decision.request.action == "reject"
        ):
            raise ValueError("Active pointer, immutable version and decision must agree")
        return self


class KnowledgeSelectionReceipt(Contract):
    """冻结run对配置、知识快照和治理权威决定的精确绑定。"""

    schema_version: Literal[1] = 1
    config_sha256: Sha256
    snapshot_sha256: Sha256
    pointer: ActivePointer
    decision: DecisionView

    @model_validator(mode="after")
    def consistent_source(self) -> "KnowledgeSelectionReceipt":
        if (
            self.pointer.decision_id != self.decision.decision_id
            or self.pointer.oku_id != self.decision.oku_id
            or self.pointer.version != self.decision.selected_version
            or self.pointer.revision != self.decision.resulting_revision
            or self.decision.request.action == "reject"
        ):
            raise ValueError("Selection receipt pointer and decision must agree")
        return self


class CandidateTrialReceipt(Contract):
    """试验run绑定尚未激活的候选及其当时仍有效的父版本。"""

    schema_version: Literal[1] = 1
    config_sha256: Sha256
    snapshot_sha256: Sha256
    candidate_id: str = Field(pattern=r"^candidate_[0-9a-f]{64}$")
    candidate_sha256: Sha256
    source_pointer: ActivePointer
    source_decision: DecisionView
    source: KnowledgeVersion
    target: KnowledgeVersion

    @model_validator(mode="after")
    def consistent_trial(self) -> "CandidateTrialReceipt":
        if (
            self.candidate_id != "candidate_" + self.candidate_sha256
            or self.source.lifecycle != "active"
            or self.target.lifecycle not in {"active", "retired"}
            or self.source_pointer.oku_id != self.source.oku_id
            or self.source_pointer.version != self.source.version
            or self.source_pointer.content_sha256 != self.source.content_sha256
            or self.source_pointer.decision_id != self.source_decision.decision_id
            or self.source_decision.oku_id != self.source.oku_id
            or self.source_decision.selected_version != self.source.version
            or self.source_decision.resulting_revision != self.source_pointer.revision
            or self.source_decision.request.action == "reject"
            or self.target.oku_id != self.source.oku_id
            or self.target.purpose != self.source.purpose
            or self.target.scope_task != self.source.scope_task
            or self.target.version != self.source.version + 1
        ):
            raise ValueError("Candidate trial must bind a pending target to its active parent")
        return self
