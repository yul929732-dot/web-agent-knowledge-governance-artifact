"""逐句诊断与候选草稿契约；不提供候选持久化或启用操作。"""

from datetime import datetime
from hashlib import sha256
from pathlib import PurePosixPath, PureWindowsPath
from typing import Annotated, Literal

from pydantic import Field, model_validator

from web_agent_governance.contracts import (
    MINIWOB_TASK_NAMES,
    ArtifactRef,
    CodeVersion,
    Contract,
    EventRef,
    ExposureRecord,
    KnowledgeSelection,
    KnowledgeVersion,
    MiniWoBTaskName,
)
from web_agent_governance.evidence.pair import PairResult
from web_agent_governance.evidence.pair_index import PairImportIntegrity, PairProvenance

Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
PairId = Annotated[str, Field(pattern=r"^pair_[0-9a-f]{64}$")]
ReasonCode = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
BehaviorStatus = Literal["supported", "contradicted", "mixed", "not_observable", "unknown"]


def _validate_relative_artifact(artifact: ArtifactRef) -> None:
    """Trace引用必须是规范的相对POSIX路径；文件存在性留给离线构建器。"""
    value = artifact.path
    path = PurePosixPath(value)
    windows_path = PureWindowsPath(value)
    if (
        not value
        or "\x00" in value
        or "\\" in value
        or path.is_absolute()
        or windows_path.is_absolute()
        or bool(windows_path.drive)
        or path.as_posix() != value
        or any(part in {"", ".", ".."} for part in value.split("/"))
    ):
        raise ValueError("Trace artifact paths must be safe relative paths")


class AnnotationProvenance(Contract):
    """逐句判断的作者与人工校准状态；agent复核不能冒充human calibration。"""

    authorship: Literal["agent_authored", "human_authored"]
    calibration_status: Literal["pending_human_calibration", "human_calibrated"]
    author_ref: str | None = Field(default=None, min_length=1, max_length=256)
    calibrated_by: str | None = Field(default=None, min_length=1, max_length=256)
    calibrated_at: datetime | None = None

    @model_validator(mode="after")
    def calibration_attribution(self) -> "AnnotationProvenance":
        if self.authorship == "human_authored" and self.author_ref is None:
            raise ValueError("Human-authored annotations require an author reference")
        if self.calibration_status == "pending_human_calibration":
            if self.calibrated_by is not None or self.calibrated_at is not None:
                raise ValueError("Pending calibration cannot include calibration attribution")
        elif self.calibrated_by is None or self.calibrated_at is None:
            raise ValueError("Human calibration requires an attribution and timestamp")
        if self.calibrated_at is not None and self.calibrated_at.utcoffset() is None:
            raise ValueError("Calibration timestamp must include a timezone")
        return self


class KnowledgeIdentity(Contract):
    oku_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    version: int = Field(ge=1)
    purpose: Literal["engineering_smoke", "workarena_oku_replay", "miniwob_oku_replay"]
    scope_task: (
        Literal[
            "wkg.click-confirm",
            "workarena.servicenow.sort-asset-list",
            "workarena.servicenow.filter-incident-list",
            "workarena.servicenow.create-user",
            "workarena.servicenow.offboard-user",
        ]
        | MiniWoBTaskName
    )
    content_sha256: Sha256

    @model_validator(mode="after")
    def matching_scope(self) -> "KnowledgeIdentity":
        if (self.purpose == "engineering_smoke") != (self.scope_task == "wkg.click-confirm"):
            raise ValueError("Knowledge purpose and task scope must match")
        if (self.purpose == "miniwob_oku_replay") != (self.scope_task in MINIWOB_TASK_NAMES):
            raise ValueError("Knowledge purpose and task scope must match")
        return self

    @classmethod
    def from_version(cls, version: KnowledgeVersion) -> "KnowledgeIdentity":
        return cls(
            oku_id=version.oku_id,
            version=version.version,
            purpose=version.purpose,
            scope_task=version.scope_task,
            content_sha256=version.content_sha256,
        )


class TraceLocation(Contract):
    """只引用Trace元数据，不复制observation、prompt或供应商response。"""

    side: Literal["control", "treatment"]
    request_call_id: int | None = Field(default=None, ge=1)
    step_id: int | None = Field(default=None, ge=0)
    step_call_ordinal: int | None = Field(default=None, ge=1)
    artifact: ArtifactRef | None = None
    event: EventRef | None = None

    @model_validator(mode="after")
    def valid_location(self) -> "TraceLocation":
        if all(
            value is None
            for value in (self.request_call_id, self.step_id, self.artifact, self.event)
        ):
            raise ValueError("Trace location requires a request, step, event, or artifact")
        if self.step_call_ordinal is not None and (
            self.request_call_id is None or self.step_id is None
        ):
            raise ValueError("Step call ordinal requires both request and step ids")
        if self.event is not None:
            if self.event.call_id < 1:
                raise ValueError("Event call id must be positive")
            if self.request_call_id is not None and self.event.call_id != self.request_call_id:
                raise ValueError("Event and request call ids must match")
        for artifact in (self.artifact, self.event.file if self.event is not None else None):
            if artifact is None:
                continue
            _validate_relative_artifact(artifact)
        return self


class BehaviorJudgment(Contract):
    """单run、单句的可观察行为标注；证据位置不等于语义蕴含已被证明。"""

    status: BehaviorStatus
    reason_codes: list[ReasonCode] = Field(min_length=1, max_length=16)
    evidence: list[TraceLocation] = Field(min_length=1, max_length=32)


class KnowledgeSentenceRef(Contract):
    """源知识UTF-8半开字节区间；空白属于区间并计入精确子串摘要。"""

    index: int = Field(ge=0)
    start_byte: int = Field(ge=0)
    end_byte: int = Field(gt=0)
    substring_sha256: Sha256

    @model_validator(mode="after")
    def nonempty_range(self) -> "KnowledgeSentenceRef":
        if self.end_byte <= self.start_byte:
            raise ValueError("Sentence byte range must be nonempty")
        return self


class SentenceAnnotation(Contract):
    sentence: KnowledgeSentenceRef
    control: BehaviorJudgment
    treatment: BehaviorJudgment

    @model_validator(mode="after")
    def evidence_matches_side(self) -> "SentenceAnnotation":
        if any(ref.side != "control" for ref in self.control.evidence):
            raise ValueError("Control judgment must reference control trace evidence")
        if any(ref.side != "treatment" for ref in self.treatment.evidence):
            raise ValueError("Treatment judgment must reference treatment trace evidence")
        return self


class CandidateRationale(Contract):
    sentence_index: int = Field(ge=0)
    reason_code: ReasonCode
    rationale: str = Field(min_length=1, max_length=1024)
    evidence: list[TraceLocation] = Field(min_length=1, max_length=32)


class CandidateDraft(Contract):
    """可讨论的整块文本草稿；不分配目标版本号，也不能启用或持久化。"""

    source: KnowledgeIdentity
    scope_task: (
        Literal[
            "wkg.click-confirm",
            "workarena.servicenow.sort-asset-list",
            "workarena.servicenow.filter-incident-list",
            "workarena.servicenow.create-user",
            "workarena.servicenow.offboard-user",
        ]
        | MiniWoBTaskName
    )
    target_content: str = Field(min_length=1)
    target_content_sha256: Sha256
    rationales: list[CandidateRationale] = Field(min_length=1, max_length=64)
    status: Literal["draft_unvalidated"] = "draft_unvalidated"

    @model_validator(mode="after")
    def target_integrity(self) -> "CandidateDraft":
        target_bytes = self.target_content.encode("utf-8")
        if len(target_bytes) > 1024:
            raise ValueError("Candidate content exceeds the knowledge byte budget")
        if sha256(target_bytes).hexdigest() != self.target_content_sha256:
            raise ValueError("Candidate content hash does not match")
        if self.scope_task != self.source.scope_task:
            raise ValueError("Candidate scope must match its source version")
        return self


def _validate_sentence_coverage(
    source: KnowledgeVersion, sentences: list[SentenceAnnotation]
) -> None:
    raw = source.content.encode("utf-8")
    next_start = 0
    for expected_index, item in enumerate(sentences):
        sentence = item.sentence
        if sentence.index != expected_index or sentence.start_byte != next_start:
            raise ValueError("Sentence ranges must be ordered, gapless, and non-overlapping")
        if sentence.end_byte > len(raw):
            raise ValueError("Sentence range exceeds source knowledge content")
        substring = raw[sentence.start_byte : sentence.end_byte]
        try:
            substring.decode("utf-8")
        except UnicodeDecodeError as error:
            raise ValueError("Sentence range must align to UTF-8 boundaries") from error
        if sha256(substring).hexdigest() != sentence.substring_sha256:
            raise ValueError("Sentence substring hash does not match")
        next_start = sentence.end_byte
    if not sentences or next_start != len(raw):
        raise ValueError("Sentence ranges must cover source knowledge content")


class AnnotationDocument(Contract):
    """可审查注释输入；pair身份、exposure、conformance和causal均由构建器计算。"""

    schema_version: Literal[1] = 1
    source_knowledge: KnowledgeVersion
    provenance: AnnotationProvenance
    sentences: list[SentenceAnnotation] = Field(min_length=1, max_length=128)
    candidate: CandidateDraft | None = None

    @model_validator(mode="after")
    def source_binding(self) -> "AnnotationDocument":
        _validate_sentence_coverage(self.source_knowledge, self.sentences)
        if self.candidate is not None and self.candidate.source != KnowledgeIdentity.from_version(
            self.source_knowledge
        ):
            raise ValueError("Candidate source must match the annotated knowledge version")
        if self.candidate is not None and any(
            rationale.sentence_index >= len(self.sentences)
            for rationale in self.candidate.rationales
        ):
            raise ValueError("Candidate rationale references an unknown sentence")
        return self


class PreparedRequestExposure(Contract):
    """沿用整块知识的逐请求检测结果，不向句子推断partial/unknown暴露。"""

    call_id: int = Field(ge=1)
    step_id: int | None = Field(default=None, ge=0)
    step_call_ordinal: int = Field(ge=1)
    prepared_event: EventRef
    raw_body: ArtifactRef
    raw_body_sha256: Sha256
    exposure: ExposureRecord

    @model_validator(mode="after")
    def request_binding(self) -> "PreparedRequestExposure":
        if self.step_call_ordinal is not None and self.step_id is None:
            raise ValueError("Prepared request step ordinal requires a step id")
        if self.prepared_event.event != "http_request_prepared":
            raise ValueError("Exposure reference must point to a prepared request event")
        if self.prepared_event.call_id != self.call_id:
            raise ValueError("Prepared request event call id does not match")
        if self.raw_body.sha256 != self.raw_body_sha256:
            raise ValueError("Prepared request body hash does not match its artifact reference")
        _validate_relative_artifact(self.prepared_event.file)
        _validate_relative_artifact(self.raw_body)
        return self


class RunDiagnosisEvidence(Contract):
    """单run可回查摘要；availability选择与prepared请求exposure分开保存。"""

    run_id: str = Field(pattern=r"^[A-Za-z0-9._-]{1,128}$")
    episode_sha256: Sha256
    config_sha256: Sha256
    snapshot_sha256: Sha256
    read_back_integrity: Literal["valid"]
    availability: KnowledgeSelection
    prepared_requests: list[PreparedRequestExposure] = Field(min_length=1, max_length=36)

    @model_validator(mode="after")
    def unique_request_calls(self) -> "RunDiagnosisEvidence":
        call_ids = [request.call_id for request in self.prepared_requests]
        if len(call_ids) != len(set(call_ids)):
            raise ValueError("Prepared request call ids must be unique within a run")
        return self


class KnowledgeDiagnosis(Contract):
    """绑定来源pair与双侧read_back后的诊断产物；因果和全局conformance固定为unknown。"""

    schema_version: Literal[1] = 1
    pair_id: PairId
    comparison_type: Literal["knowledge_on_off"] = "knowledge_on_off"
    pair_result: PairResult
    pair_provenance: PairProvenance
    pair_import_integrity: PairImportIntegrity
    source_knowledge: KnowledgeVersion
    annotation_sha256: Sha256
    annotation_provenance: AnnotationProvenance
    control: RunDiagnosisEvidence
    treatment: RunDiagnosisEvidence
    sentences: list[SentenceAnnotation] = Field(min_length=1, max_length=128)
    episode_conformance: Literal["unknown"] = "unknown"
    causal_effect: Literal["unknown"] = "unknown"
    candidate: CandidateDraft | None = None
    code_provenance: CodeVersion = Field(
        description="This diagnosis builder's observe_package result, not either source Episode code."
    )

    @model_validator(mode="after")
    def verified_pair_binding(self) -> "KnowledgeDiagnosis":
        pair_treatment = self.pair_result.treatment
        if pair_treatment is None:
            raise ValueError("A complete control/treatment pair is required")
        if self.source_knowledge.purpose != self.pair_result.purpose:
            raise ValueError("Source knowledge purpose must match its source pair")
        for run, side in (
            (self.control, self.pair_result.control),
            (self.treatment, pair_treatment),
        ):
            if (
                run.run_id != side.run_id
                or run.episode_sha256 != side.episode_sha256
                or run.config_sha256 != side.config_sha256
                or run.snapshot_sha256 != side.snapshot_sha256
                or len(run.prepared_requests) != side.actual_requests
            ):
                raise ValueError("Run evidence must match its source pair side")
        _validate_sentence_coverage(self.source_knowledge, self.sentences)
        if self.candidate is not None and self.candidate.source != KnowledgeIdentity.from_version(
            self.source_knowledge
        ):
            raise ValueError("Candidate source must match the diagnosed knowledge version")
        if self.candidate is not None and any(
            rationale.sentence_index >= len(self.sentences)
            for rationale in self.candidate.rationales
        ):
            raise ValueError("Candidate rationale references an unknown sentence")
        for item in self.sentences:
            if any(ref.side != "control" for ref in item.control.evidence):
                raise ValueError("Control judgment must reference control trace evidence")
            if any(ref.side != "treatment" for ref in item.treatment.evidence):
                raise ValueError("Treatment judgment must reference treatment trace evidence")
        return self
