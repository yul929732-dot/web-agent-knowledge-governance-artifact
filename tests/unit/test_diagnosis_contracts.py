"""逐句诊断值对象的来源、结构和不可越权字段校验；不访问模型或WorkArena。"""

import json
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import pytest
from pydantic import ValidationError

from web_agent_governance.contracts import (
    ArtifactRef,
    CodeVersion,
    EventRef,
    ExposureRecord,
    KnowledgeSelection,
    KnowledgeVersion,
)
from web_agent_governance.diagnosis_contracts import (
    AnnotationDocument,
    AnnotationProvenance,
    BehaviorJudgment,
    CandidateDraft,
    CandidateRationale,
    KnowledgeDiagnosis,
    KnowledgeIdentity,
    KnowledgeSentenceRef,
    PreparedRequestExposure,
    RunDiagnosisEvidence,
    SentenceAnnotation,
    TraceLocation,
)
from web_agent_governance.evidence.pair import PairResult
from web_agent_governance.evidence.pair_index import PairImportIntegrity, PairProvenance

HASH = "a" * 64


def _hash(data: bytes) -> str:
    return sha256(data).hexdigest()


def _source(content: str = "é.\nZ") -> KnowledgeVersion:
    return KnowledgeVersion(
        oku_id="asset-sort-field-identity",
        version=1,
        purpose="workarena_oku_replay",
        content=content,
        content_sha256=_hash(content.encode("utf-8")),
        scope_task="workarena.servicenow.sort-asset-list",
    )


def _trace(side: str, call_id: int = 1) -> TraceLocation:
    event_file = ArtifactRef(path="events.jsonl", sha256=HASH)
    event = EventRef(file=event_file, line=call_id, event="action", call_id=call_id)
    return TraceLocation(
        side=side,
        request_call_id=call_id,
        step_id=call_id - 1,
        step_call_ordinal=1,
        event=event,
    )


def _sentences(source: KnowledgeVersion) -> list[SentenceAnnotation]:
    first = source.content[:3].encode()
    second = source.content[3:].encode()
    return [
        SentenceAnnotation(
            sentence=KnowledgeSentenceRef(
                index=0,
                start_byte=0,
                end_byte=len(first),
                substring_sha256=_hash(first),
            ),
            control=BehaviorJudgment(
                status="unknown", reason_codes=["not_observed"], evidence=[_trace("control")]
            ),
            treatment=BehaviorJudgment(
                status="supported", reason_codes=["visible_action"], evidence=[_trace("treatment")]
            ),
        ),
        SentenceAnnotation(
            sentence=KnowledgeSentenceRef(
                index=1,
                start_byte=len(first),
                end_byte=len(first) + len(second),
                substring_sha256=_hash(second),
            ),
            control=BehaviorJudgment(
                status="unknown", reason_codes=["not_observed"], evidence=[_trace("control", 2)]
            ),
            treatment=BehaviorJudgment(
                status="mixed", reason_codes=["partial_support"], evidence=[_trace("treatment", 2)]
            ),
        ),
    ]


def _candidate(source: KnowledgeVersion) -> CandidateDraft:
    content = "Check the next observation before concluding the menu closed."
    return CandidateDraft(
        source=KnowledgeIdentity.from_version(source),
        scope_task=source.scope_task,
        target_content=content,
        target_content_sha256=_hash(content.encode()),
        rationales=[
            CandidateRationale(
                sentence_index=0,
                reason_code="verify_observed_state",
                rationale="An action alone does not establish the resulting state.",
                evidence=[_trace("treatment", 2)],
            )
        ],
    )


def _annotation() -> AnnotationDocument:
    source = _source()
    return AnnotationDocument(
        source_knowledge=source,
        provenance=AnnotationProvenance(
            authorship="agent_authored", calibration_status="pending_human_calibration"
        ),
        sentences=_sentences(source),
        candidate=_candidate(source),
    )


def _run_evidence(side, enabled: bool) -> RunDiagnosisEvidence:
    selection = KnowledgeSelection(available=True, selected=enabled, injected=enabled)
    requests = [
        PreparedRequestExposure(
            call_id=call_id,
            step_id=call_id - 1,
            step_call_ordinal=1,
            prepared_event=EventRef(
                file=ArtifactRef(path="events.jsonl", sha256=HASH),
                line=call_id,
                event="http_request_prepared",
                call_id=call_id,
            ),
            raw_body=ArtifactRef(path=f"requests/{call_id}.json", sha256=HASH),
            raw_body_sha256=HASH,
            exposure=ExposureRecord(
                selection=selection,
                prepared_presence="full" if enabled else "absent",
                exposed=enabled,
                reason="fixture",
            ),
        )
        for call_id in range(1, side.actual_requests + 1)
    ]
    return RunDiagnosisEvidence(
        run_id=side.run_id,
        episode_sha256=side.episode_sha256,
        config_sha256=side.config_sha256,
        snapshot_sha256=side.snapshot_sha256,
        read_back_integrity="valid",
        availability=selection,
        prepared_requests=requests,
    )


def _diagnosis_data() -> tuple[dict, bytes, bytes]:
    result_raw = Path("docs/evidence/asset-sort-pair-result.json").read_bytes()
    provenance_raw = Path("docs/evidence/asset-sort-pair-provenance.json").read_bytes()
    pair_result = PairResult.model_validate_json(result_raw)
    provenance = PairProvenance.model_validate_json(provenance_raw)
    assert pair_result.treatment is not None
    source = _source("Example sentence one. Example sentence two.")
    first, second = b"Example sentence one. ", b"Example sentence two."
    sentences = [
        SentenceAnnotation(
            sentence=KnowledgeSentenceRef(
                index=0, start_byte=0, end_byte=len(first), substring_sha256=_hash(first)
            ),
            control=BehaviorJudgment(
                status="unknown", reason_codes=["not_observed"], evidence=[_trace("control")]
            ),
            treatment=BehaviorJudgment(
                status="supported", reason_codes=["visible_action"], evidence=[_trace("treatment")]
            ),
        ),
        SentenceAnnotation(
            sentence=KnowledgeSentenceRef(
                index=1,
                start_byte=len(first),
                end_byte=len(first) + len(second),
                substring_sha256=_hash(second),
            ),
            control=BehaviorJudgment(
                status="unknown", reason_codes=["not_observed"], evidence=[_trace("control", 2)]
            ),
            treatment=BehaviorJudgment(
                status="mixed", reason_codes=["partial_support"], evidence=[_trace("treatment", 2)]
            ),
        ),
    ]
    pair_import_integrity = PairImportIntegrity(
        result_sha256=_hash(result_raw),
        result_bytes=len(result_raw),
        provenance_sha256=_hash(provenance_raw),
        provenance_bytes=len(provenance_raw),
    )
    data = {
        "pair_id": "pair_" + "b" * 64,
        "pair_result": pair_result.model_dump(mode="python"),
        "pair_provenance": provenance.model_dump(mode="python"),
        "pair_import_integrity": pair_import_integrity.model_dump(mode="python"),
        "source_knowledge": source.model_dump(mode="python"),
        "annotation_sha256": HASH,
        "annotation_provenance": AnnotationProvenance(
            authorship="agent_authored", calibration_status="pending_human_calibration"
        ).model_dump(mode="python"),
        "control": _run_evidence(pair_result.control, False).model_dump(mode="python"),
        "treatment": _run_evidence(pair_result.treatment, True).model_dump(mode="python"),
        "sentences": [item.model_dump(mode="python") for item in sentences],
        "code_provenance": CodeVersion(
            commit=None,
            dirty=None,
            observed_package_sha256=HASH,
            provenance_status="observed",
        ).model_dump(mode="python"),
    }
    return data, result_raw, provenance_raw


def test_agent_authored_pending_is_explicit_and_computed_fields_are_forbidden():
    document = _annotation()
    assert document.provenance.authorship == "agent_authored"
    assert document.provenance.calibration_status == "pending_human_calibration"
    assert document.provenance.author_ref is None
    assert document.provenance.calibrated_by is None
    assert not hasattr(document.sentences[0], "exposure")

    raw = document.model_dump(mode="python")
    for field, value in (
        ("pair_id", "pair_" + "c" * 64),
        ("exposure", {}),
        ("episode_conformance", "conformant"),
        ("causal_effect", "positive"),
    ):
        with pytest.raises(ValidationError):
            AnnotationDocument.model_validate(raw | {field: value})
    nested = json.loads(document.model_dump_json())
    nested["sentences"][0]["control"]["exposure"] = {"prepared_presence": "absent"}
    with pytest.raises(ValidationError):
        AnnotationDocument.model_validate(nested)


def test_human_calibration_requires_human_attribution_and_timezone():
    with pytest.raises(ValidationError):
        AnnotationProvenance(
            authorship="human_authored", calibration_status="pending_human_calibration"
        )
    with pytest.raises(ValidationError):
        AnnotationProvenance(
            authorship="agent_authored",
            calibration_status="human_calibrated",
            calibrated_by="test-reviewer-ref",
            calibrated_at=datetime(2026, 10, 21),
        )
    calibrated = AnnotationProvenance(
        authorship="agent_authored",
        calibration_status="human_calibrated",
        calibrated_by="test-reviewer-ref",
        calibrated_at=datetime(2026, 10, 21, tzinfo=UTC),
    )
    assert calibrated.calibration_status == "human_calibrated"


def test_sentence_ranges_cover_utf8_source_without_losing_whitespace():
    document = _annotation()
    assert document.sentences[0].sentence.end_byte == len("é.\n".encode())
    assert document.sentences[-1].sentence.end_byte == len(
        document.source_knowledge.content.encode()
    )

    raw = document.model_dump(mode="python")
    raw["sentences"][1]["sentence"]["start_byte"] -= 1
    with pytest.raises(ValidationError, match="gapless"):
        AnnotationDocument.model_validate(raw)

    raw = document.model_dump(mode="python")
    raw["sentences"][0]["sentence"]["end_byte"] = 1
    raw["sentences"][0]["sentence"]["substring_sha256"] = _hash(b"\xc3")
    with pytest.raises(ValidationError, match="UTF-8"):
        AnnotationDocument.model_validate(raw)

    raw = document.model_dump(mode="python")
    raw["sentences"][0]["sentence"]["substring_sha256"] = "0" * 64
    with pytest.raises(ValidationError, match="hash"):
        AnnotationDocument.model_validate(raw)


@pytest.mark.parametrize(
    "path",
    [
        "/events.jsonl",
        "./events.jsonl",
        "trace/../events.jsonl",
        "trace/./events.jsonl",
        "C:/events.jsonl",
        "trace\\events.jsonl",
    ],
)
def test_trace_locations_require_safe_relative_paths(path: str):
    with pytest.raises(ValidationError):
        TraceLocation(
            side="control",
            artifact=ArtifactRef(path=path, sha256=HASH),
        )


def test_trace_locations_bind_event_call_and_step_ordinal():
    with pytest.raises(ValidationError):
        TraceLocation(side="control")
    with pytest.raises(ValidationError, match="both request and step"):
        TraceLocation(side="control", request_call_id=1, step_call_ordinal=1)
    with pytest.raises(ValidationError, match="must match"):
        TraceLocation(
            side="control",
            request_call_id=1,
            event=EventRef(
                file=ArtifactRef(path="events.jsonl", sha256=HASH),
                line=1,
                event="action",
                call_id=2,
            ),
        )


def test_candidate_hash_scope_and_source_are_bound():
    source = _source()
    valid = _candidate(source)
    assert valid.status == "draft_unvalidated"
    assert valid.target_content_sha256 == _hash(valid.target_content.encode())
    with pytest.raises(ValidationError, match="hash"):
        CandidateDraft.model_validate(valid.model_dump() | {"target_content_sha256": "0" * 64})
    with pytest.raises(ValidationError):
        CandidateDraft.model_validate(valid.model_dump() | {"target_version": 2})
    with pytest.raises(ValidationError):
        CandidateDraft.model_validate(valid.model_dump() | {"scope_task": "wkg.click-confirm"})
    raw = _annotation().model_dump(mode="python")
    raw["candidate"]["source"]["version"] = 2
    with pytest.raises(ValidationError, match="source must match"):
        AnnotationDocument.model_validate(raw)


def test_diagnosis_binds_both_e1_pair_sides_and_keeps_effect_unknown():
    data, result_raw, provenance_raw = _diagnosis_data()
    # 历史来源pair字节摘要不应与pair首次导入摘要强行绑定。
    data["pair_provenance"]["source_pair_sha256"] = "f" * 64
    diagnosis = KnowledgeDiagnosis.model_validate(data)
    assert diagnosis.control.run_id == diagnosis.pair_result.control.run_id
    assert diagnosis.treatment.run_id == diagnosis.pair_result.treatment.run_id
    assert diagnosis.causal_effect == diagnosis.episode_conformance == "unknown"
    assert diagnosis.code_provenance.commit is None
    assert (
        diagnosis.pair_provenance.source_pair_sha256
        != diagnosis.pair_import_integrity.result_sha256
    )
    assert diagnosis.pair_import_integrity.result_sha256 == _hash(result_raw)
    assert diagnosis.pair_import_integrity.provenance_sha256 == _hash(provenance_raw)

    with pytest.raises(ValidationError, match="complete control/treatment"):
        KnowledgeDiagnosis.model_validate(
            data | {"pair_result": data["pair_result"] | {"treatment": None}}
        )
    with pytest.raises(ValidationError, match="match its source pair side"):
        KnowledgeDiagnosis.model_validate(
            data | {"control": data["control"] | {"run_id": "wrong-run"}}
        )
    for field, value in (("causal_effect", "positive"), ("episode_conformance", "conformant")):
        with pytest.raises(ValidationError):
            KnowledgeDiagnosis.model_validate(data | {field: value})


def test_prepared_request_reference_checks_request_event_and_artifact_hash():
    selection = KnowledgeSelection(available=True, selected=True, injected=True)
    with pytest.raises(ValidationError, match="call id"):
        PreparedRequestExposure(
            call_id=1,
            step_id=0,
            step_call_ordinal=1,
            prepared_event=EventRef(
                file=ArtifactRef(path="events.jsonl", sha256=HASH),
                line=1,
                event="http_request_prepared",
                call_id=2,
            ),
            raw_body=ArtifactRef(path="requests/1.json", sha256=HASH),
            raw_body_sha256=HASH,
            exposure=ExposureRecord(
                selection=selection, prepared_presence="full", exposed=True, reason="test"
            ),
        )
