"""Trace-reference and exclusive-output boundary checks for the offline diagnosis builder."""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from web_agent_governance import cli
from web_agent_governance import knowledge_diagnosis as diagnosis
from web_agent_governance.contracts import (
    ArtifactRef,
    EpisodeV2,
    EventRef,
    ExposureRecord,
    Integrity,
    KnowledgeSelection,
    KnowledgeVersion,
    RequestEvidence,
    WorkArenaConfig,
)
from web_agent_governance.diagnosis_contracts import (
    AnnotationDocument,
    AnnotationProvenance,
    BehaviorJudgment,
    KnowledgeSentenceRef,
    SentenceAnnotation,
    TraceLocation,
)
from web_agent_governance.evidence.pair import PairResult
from web_agent_governance.evidence.pair_index import (
    PairImportIntegrity,
    PairProvenance,
    PairRunEvidence,
    PairView,
)
from web_agent_governance.evidence.store import Store, StoreError


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _context(
    tmp_path: Path,
    *,
    event_step: int | None = 2,
    event_ordinal: int | None = 1,
    registered_step_ids: frozenset[int] = frozenset({2}),
):
    run_dir = tmp_path / "raw"
    run_dir.mkdir()
    (run_dir / "episode.json").write_bytes(b"{}\n")
    event_record = {"event": "http_response", "call_id": 1}
    if event_step is not None:
        event_record["step_id"] = event_step
    if event_ordinal is not None:
        event_record["step_call_ordinal"] = event_ordinal
    events = (json.dumps(event_record) + "\n").encode()
    body = b"request-body"
    (run_dir / "events.jsonl").write_bytes(events)
    (run_dir / "request-body.bin").write_bytes(body)
    file_ref = ArtifactRef(path="events.jsonl", sha256=_sha(events))
    body_ref = ArtifactRef(path="request-body.bin", sha256=_sha(body))
    event_ref = EventRef(file=file_ref, line=1, event="http_response", call_id=1)
    request = RequestEvidence(
        run_id="run-1",
        step_id=2,
        step_call_ordinal=1,
        call_id=1,
        prepared=event_ref,
        raw_body=body_ref,
        raw_body_sha256=body_ref.sha256,
        exposure=ExposureRecord(
            selection=KnowledgeSelection(available=True, selected=True, injected=True),
            prepared_presence="full",
            exposed=True,
            reason="verified test evidence",
        ),
    )
    context = diagnosis._RunContext(
        run_dir=run_dir,
        episode=cast(EpisodeV2, None),
        config=cast(WorkArenaConfig, None),
        manifest={"events.jsonl": file_ref.sha256, "request-body.bin": body_ref.sha256},
        requests={1: request},
        step_ids=registered_step_ids,
    )
    return context, event_ref, file_ref


def test_event_only_location_requires_a_real_request_and_registered_step(tmp_path):
    context, event_ref, _ = _context(tmp_path)
    diagnosis._validate_location(
        context,
        TraceLocation(side="treatment", event=event_ref),
    )

    # Keep the event payload and ref internally consistent while omitting that call from
    # RequestEvidence: an arbitrary event with a valid step must not become evidence.
    events_path = context.run_dir / "events.jsonl"
    events = {"event": "http_response", "call_id": 9, "step_id": 2}
    events_raw = (json.dumps(events) + "\n").encode()
    events_path.write_bytes(events_raw)
    context.manifest["events.jsonl"] = _sha(events_raw)
    unknown_call = EventRef(
        file=ArtifactRef(path="events.jsonl", sha256=_sha(events_raw)),
        line=1,
        event="http_response",
        call_id=9,
    )
    with pytest.raises(diagnosis.DiagnosisError) as error:
        diagnosis._validate_location(
            context,
            TraceLocation(side="treatment", event=unknown_call),
        )
    assert error.value.code == "trace_event_unbound"


def test_request_step_ordinal_and_event_context_must_match(tmp_path):
    context, event_ref, _ = _context(tmp_path, registered_step_ids=frozenset({2, 3}))
    with pytest.raises(diagnosis.DiagnosisError) as error:
        diagnosis._validate_location(
            context,
            TraceLocation(
                side="treatment",
                request_call_id=1,
                step_id=3,
                step_call_ordinal=1,
            ),
        )
    assert error.value.code == "trace_request_step_mismatch"

    events_raw = (
        json.dumps(
            {
                "event": "http_response",
                "call_id": 1,
                "step_id": 2,
                "step_call_ordinal": 2,
            }
        )
        + "\n"
    ).encode()
    (context.run_dir / "events.jsonl").write_bytes(events_raw)
    context.manifest["events.jsonl"] = _sha(events_raw)
    mismatched_ordinal = TraceLocation(
        side="treatment",
        event=EventRef(
            file=ArtifactRef(path="events.jsonl", sha256=_sha(events_raw)),
            line=1,
            event="http_response",
            call_id=1,
        ),
    )
    with pytest.raises(diagnosis.DiagnosisError) as error:
        diagnosis._validate_location(context, mismatched_ordinal)
    assert error.value.code == "trace_event_mismatch"


def test_artifact_must_be_in_verified_manifest(tmp_path):
    context, _, _ = _context(tmp_path)
    outside = b"not in the manifest"
    (context.run_dir / "unlisted.json").write_bytes(outside)
    with pytest.raises(diagnosis.DiagnosisError) as error:
        diagnosis._validate_location(
            context,
            TraceLocation(
                side="control",
                artifact=ArtifactRef(path="unlisted.json", sha256=_sha(outside)),
            ),
        )
    assert error.value.code == "trace_artifact_unverified"


def test_step_location_artifact_must_be_the_registered_steps_file(tmp_path):
    context, _, body_ref = _context(tmp_path)
    with pytest.raises(diagnosis.DiagnosisError) as error:
        diagnosis._validate_location(
            context,
            TraceLocation(side="control", step_id=2, artifact=body_ref),
        )
    assert error.value.code == "trace_step_artifact_mismatch"


def test_run_context_rejects_non_episode_read_back(tmp_path, monkeypatch):
    run_dir = tmp_path / "raw"
    run_dir.mkdir()
    monkeypatch.setattr(diagnosis, "_registered_run_dir", lambda store, run_id: run_dir)
    monkeypatch.setattr(diagnosis, "read_back", lambda registered_dir: object())
    with pytest.raises(diagnosis.DiagnosisError) as error:
        diagnosis._load_run_context(Store(tmp_path / "data"), "run-1", knowledge_enabled=False)
    assert error.value.code == "episode_read_back_invalid"


def test_output_rejects_resolved_raw_run_alias_and_does_not_create_it(tmp_path, monkeypatch):
    data_root = tmp_path / "data"
    derived = data_root / "derived" / "diagnoses"
    derived.parent.mkdir(parents=True)
    raw_dir = tmp_path / "raw-run"
    raw_dir.mkdir()
    derived.symlink_to(raw_dir, target_is_directory=True)

    class DummyDiagnosis:
        def model_dump_json(self, *, indent: int) -> str:
            del indent
            return "{}"

    dummy = DummyDiagnosis()
    monkeypatch.setattr(
        diagnosis.KnowledgeDiagnosis,
        "model_validate_json",
        classmethod(lambda cls, raw: dummy),
    )
    built = diagnosis.BuiltDiagnosis(
        diagnosis=cast(diagnosis.KnowledgeDiagnosis, dummy),
        raw_run_dirs=(raw_dir, tmp_path / "other-run"),
    )
    with pytest.raises(diagnosis.DiagnosisError) as error:
        diagnosis.write_diagnosis(built, derived / "result.json", data_root)
    assert error.value.code == "output_inside_raw_run"
    assert not (raw_dir / "result.json").exists()


def test_output_is_exclusive_and_hashes_complete_payload(tmp_path, monkeypatch):
    data_root = tmp_path / "data"
    derived = data_root / "derived" / "diagnoses"

    class DummyDiagnosis:
        def model_dump_json(self, *, indent: int) -> str:
            del indent
            return '{"complete":true}'

    dummy = DummyDiagnosis()
    monkeypatch.setattr(
        diagnosis.KnowledgeDiagnosis,
        "model_validate_json",
        classmethod(lambda cls, raw: dummy),
    )
    built = diagnosis.BuiltDiagnosis(
        diagnosis=cast(diagnosis.KnowledgeDiagnosis, dummy),
        raw_run_dirs=(tmp_path / "control", tmp_path / "treatment"),
    )
    output = derived / "diagnosis.json"
    path, digest = diagnosis.write_diagnosis(built, output, data_root)
    expected = b'{"complete":true}\n'
    assert path == output.resolve()
    assert path.read_bytes() == expected
    assert digest == _sha(expected)
    with pytest.raises(diagnosis.DiagnosisError) as error:
        diagnosis.write_diagnosis(built, output, data_root)
    assert error.value.code == "output_exists"


def test_failed_fsync_removes_only_the_new_partial_output(tmp_path, monkeypatch):
    data_root = tmp_path / "data"

    class DummyDiagnosis:
        def model_dump_json(self, *, indent: int) -> str:
            del indent
            return '{"complete":true}'

    dummy = DummyDiagnosis()
    monkeypatch.setattr(
        diagnosis.KnowledgeDiagnosis,
        "model_validate_json",
        classmethod(lambda cls, raw: dummy),
    )
    built = diagnosis.BuiltDiagnosis(
        diagnosis=cast(diagnosis.KnowledgeDiagnosis, dummy),
        raw_run_dirs=(tmp_path / "control", tmp_path / "treatment"),
    )
    output = data_root / "derived" / "diagnoses" / "diagnosis.json"

    def fail_fsync(file_descriptor: int) -> None:
        del file_descriptor
        raise OSError("simulated fsync failure")

    monkeypatch.setattr(diagnosis.os, "fsync", fail_fsync)
    with pytest.raises(diagnosis.DiagnosisError) as error:
        diagnosis.write_diagnosis(built, output, data_root)
    assert error.value.code == "diagnosis_write_failed"
    assert not output.exists()


def test_cli_store_failure_does_not_print_paths_or_traceback(tmp_path, monkeypatch, capsys):
    annotation = tmp_path / "annotation.json"
    annotation.write_text('{"private-marker":"annotation-content"}')
    data_root = tmp_path / "not-a-directory"
    data_root.write_text("file")
    monkeypatch.setattr(
        "sys.argv",
        [
            "wkg",
            "diagnose-pair",
            "--pair-id",
            "pair_" + "0" * 64,
            "--data-root",
            str(data_root),
            "--annotation",
            str(annotation),
            "--output",
            str(tmp_path / "output.json"),
        ],
    )
    assert cli.main() == 1
    output = capsys.readouterr().out
    assert '"code": "data_store_unavailable"' in output
    assert str(tmp_path) not in output
    assert "annotation-content" not in output
    assert "Traceback" not in output


def test_cli_invalid_annotation_is_sanitized_and_writes_no_output(tmp_path, monkeypatch, capsys):
    annotation = tmp_path / "annotation.json"
    annotation.write_text('{"private-marker":"annotation-content"}')
    output_path = tmp_path / "data" / "derived" / "diagnoses" / "result.json"
    Store(tmp_path / "data")
    monkeypatch.setattr(
        "sys.argv",
        [
            "wkg",
            "diagnose-pair",
            "--pair-id",
            "pair_" + "0" * 64,
            "--data-root",
            str(tmp_path / "data"),
            "--annotation",
            str(annotation),
            "--output",
            str(output_path),
        ],
    )
    assert cli.main() == 1
    output = capsys.readouterr().out
    assert '"code": "annotation_invalid"' in output
    assert str(tmp_path) not in output
    assert "annotation-content" not in output
    assert not output_path.exists()


def test_cli_does_not_create_store_files_under_a_raw_like_data_root(tmp_path, monkeypatch, capsys):
    _, _, _, annotation_raw, _, _ = _builder_fixture(tmp_path, monkeypatch)
    annotation = tmp_path / "valid-annotation.json"
    annotation.write_bytes(annotation_raw)
    raw_like_root = tmp_path / "raw-like-root"
    raw_like_root.mkdir()
    original_episode = raw_like_root / "episode.json"
    original_episode.write_bytes(b"raw artifact marker")
    output_path = raw_like_root / "derived" / "diagnoses" / "result.json"
    monkeypatch.setattr(
        diagnosis,
        "build_diagnosis",
        lambda store, pair_id, raw: pytest.fail("must reject before pair lookup"),
    )
    monkeypatch.setattr(
        "sys.argv",
        [
            "wkg",
            "diagnose-pair",
            "--pair-id",
            "pair_" + "0" * 64,
            "--data-root",
            str(raw_like_root),
            "--annotation",
            str(annotation),
            "--output",
            str(output_path),
        ],
    )
    assert cli.main() == 1
    result = capsys.readouterr().out
    assert '"code": "data_store_unavailable"' in result
    assert str(tmp_path) not in result
    assert sorted(path.name for path in raw_like_root.iterdir()) == ["episode.json"]
    assert original_episode.read_bytes() == b"raw artifact marker"


def test_cli_rejects_annotation_path_inside_a_raw_run(tmp_path, monkeypatch, capsys):
    raw_dir = tmp_path / "raw-run"
    raw_dir.mkdir()
    annotation = raw_dir / "annotation.json"
    annotation.write_text("{}")
    output_path = tmp_path / "data" / "derived" / "diagnoses" / "result.json"
    built = diagnosis.BuiltDiagnosis(
        diagnosis=cast(diagnosis.KnowledgeDiagnosis, object()),
        raw_run_dirs=(raw_dir, tmp_path / "other-run"),
    )
    monkeypatch.setattr(diagnosis, "build_diagnosis", lambda store, pair_id, raw: built)
    monkeypatch.setattr(
        diagnosis,
        "write_diagnosis",
        lambda built, output, data_root: pytest.fail("must reject before writing"),
    )
    Store(tmp_path / "data")
    monkeypatch.setattr(
        "sys.argv",
        [
            "wkg",
            "diagnose-pair",
            "--pair-id",
            "pair_" + "0" * 64,
            "--data-root",
            str(tmp_path / "data"),
            "--annotation",
            str(annotation),
            "--output",
            str(output_path),
        ],
    )
    assert cli.main() == 1
    result = capsys.readouterr().out
    assert '"code": "annotation_inside_raw_run"' in result
    assert str(tmp_path) not in result
    assert not output_path.exists()


def _builder_fixture(tmp_path, monkeypatch, *, control_enabled: bool = False, request_count=4):
    actual_load_context = diagnosis._load_run_context
    source_content = "Use the requested field. Re-read current IDs."
    source = KnowledgeVersion(
        oku_id="asset-sort-field-identity",
        version=1,
        purpose="workarena_oku_replay",
        scope_task="workarena.servicenow.sort-asset-list",
        content=source_content,
        content_sha256=_sha(source_content.encode()),
    )
    snapshot_raw = (source.model_dump_json(indent=2) + "\n").encode()
    snapshot_sha = _sha(snapshot_raw)
    base_result = PairResult.model_validate_json(
        Path("docs/evidence/asset-sort-pair-result.json").read_bytes()
    )
    result_data = base_result.model_dump(mode="json")
    result_data["control"]["actual_requests"] = request_count
    result_data["treatment"]["actual_requests"] = request_count
    result_data["control"]["run_id"] = "control-run"
    result_data["control"]["snapshot_sha256"] = snapshot_sha
    result_data["treatment"]["run_id"] = "treatment-run"
    result_data["treatment"]["snapshot_sha256"] = snapshot_sha
    pair_result = PairResult.model_validate(result_data)
    provenance = PairProvenance.model_validate_json(
        Path("docs/evidence/asset-sort-pair-provenance.json").read_bytes()
    )
    pair_result_raw = (pair_result.model_dump_json(indent=2) + "\n").encode()
    provenance_raw = (provenance.model_dump_json(indent=2) + "\n").encode()
    pair_import_integrity = PairImportIntegrity(
        result_sha256=_sha(pair_result_raw),
        result_bytes=len(pair_result_raw),
        provenance_sha256=_sha(provenance_raw),
        provenance_bytes=len(provenance_raw),
    )
    pair_id = "pair_" + "a" * 64

    contexts = {}
    for side, run_id, enabled in (
        ("control", "control-run", control_enabled),
        ("treatment", "treatment-run", True),
    ):
        run_dir = tmp_path / run_id
        run_dir.mkdir()
        (run_dir / "episode.json").write_bytes(b"{}\n")
        (run_dir / "knowledge-snapshot.json").write_bytes(snapshot_raw)
        step_count = (request_count + 1) // 2
        step_bytes = b"".join(
            (json.dumps({"step_id": step_id}) + "\n").encode() for step_id in range(step_count)
        )
        (run_dir / "steps.jsonl").write_bytes(step_bytes)
        step_ref = ArtifactRef(path="steps.jsonl", sha256=_sha(step_bytes))
        request_data = []
        event_lines = []
        for call_id in range(1, request_count + 1):
            step_id = (call_id - 1) // 2
            ordinal = (call_id - 1) % 2 + 1
            event_lines.append(
                json.dumps(
                    {
                        "event": "http_request_prepared",
                        "call_id": call_id,
                        "step_id": step_id,
                        "step_call_ordinal": ordinal,
                    }
                )
            )
        events_raw = ("\n".join(event_lines) + "\n").encode()
        (run_dir / "events.jsonl").write_bytes(events_raw)
        event_file = ArtifactRef(path="events.jsonl", sha256=_sha(events_raw))
        selection = KnowledgeSelection(available=True, selected=enabled, injected=enabled)
        for call_id in range(1, request_count + 1):
            step_id = (call_id - 1) // 2
            ordinal = (call_id - 1) % 2 + 1
            body = f"safe-fixture-body-{call_id}".encode()
            body_path = run_dir / "requests" / f"{call_id}.json"
            body_path.parent.mkdir(parents=True, exist_ok=True)
            body_path.write_bytes(body)
            body_ref = ArtifactRef(path=f"requests/{call_id}.json", sha256=_sha(body))
            request_data.append(
                RequestEvidence(
                    run_id=run_id,
                    step_id=step_id,
                    step_call_ordinal=ordinal,
                    call_id=call_id,
                    prepared=EventRef(
                        file=event_file,
                        line=call_id,
                        event="http_request_prepared",
                        call_id=call_id,
                    ),
                    raw_body=body_ref,
                    raw_body_sha256=body_ref.sha256,
                    exposure=ExposureRecord(
                        selection=selection,
                        prepared_presence="full" if enabled else "absent",
                        exposed=enabled,
                        reason="synthetic builder fixture",
                    ),
                )
            )
        manifest = {
            "knowledge-snapshot.json": snapshot_sha,
            "steps.jsonl": step_ref.sha256,
            "events.jsonl": event_file.sha256,
            **{request.raw_body.path: request.raw_body.sha256 for request in request_data},
        }
        episode = SimpleNamespace(
            run_id=run_id,
            knowledge_snapshot=ArtifactRef(path="knowledge-snapshot.json", sha256=snapshot_sha),
            request_evidence=request_data,
            knowledge_selection=selection,
        )
        config = SimpleNamespace(knowledge=SimpleNamespace(enabled=enabled))
        context = diagnosis._RunContext(
            run_dir=run_dir,
            episode=cast(EpisodeV2, episode),
            config=cast(WorkArenaConfig, config),
            manifest=manifest,
            requests={request.call_id: request for request in request_data},
            step_ids=frozenset(range(step_count)),
        )
        contexts[run_id] = context

    assert pair_result.treatment is not None
    pair_view = PairView(
        pair_id=pair_id,
        imported_at="2026-10-21T00:00:00+00:00",
        result=pair_result,
        provenance=provenance,
        import_integrity=pair_import_integrity,
        control=PairRunEvidence(
            run_id="control-run",
            knowledge_enabled=False,
            state="verified",
            integrity=Integrity(status="valid"),
        ),
        treatment=PairRunEvidence(
            run_id="treatment-run",
            knowledge_enabled=True,
            state="verified",
            integrity=Integrity(status="valid"),
        ),
    )

    def load_context(store, run_id, *, knowledge_enabled):
        del store
        context = contexts[run_id]
        if context.config.knowledge.enabled is not knowledge_enabled:
            raise diagnosis.DiagnosisError("run_role_mismatch")
        return context

    monkeypatch.setattr(diagnosis, "get_pair", lambda store, requested_id: pair_view)
    monkeypatch.setattr(diagnosis, "_load_run_context", load_context)
    monkeypatch.setattr(diagnosis, "evaluate_pair", lambda control_dir, treatment_dir: pair_result)
    annotation = _builder_annotation(source, contexts)
    store = Store(tmp_path / "data")
    return store, pair_view, contexts, annotation, pair_id, actual_load_context


def _builder_annotation(source, contexts) -> bytes:
    pieces = ["Use the requested field.", " Re-read current IDs."]
    sentences = []
    offset = 0
    for index, piece in enumerate(pieces):
        chunk = piece.encode()
        sentence_ref = KnowledgeSentenceRef(
            index=index,
            start_byte=offset,
            end_byte=offset + len(chunk),
            substring_sha256=_sha(chunk),
        )
        offset += len(chunk)
        judgments = []
        for side, run_id in (("control", "control-run"), ("treatment", "treatment-run")):
            context = contexts[run_id]
            request = context.requests[index + 1]
            step_ref = ArtifactRef(path="steps.jsonl", sha256=context.manifest["steps.jsonl"])
            location = TraceLocation(
                side=side,
                request_call_id=request.call_id,
                step_id=request.step_id,
                step_call_ordinal=request.step_call_ordinal,
                artifact=step_ref,
                event=request.prepared,
            )
            judgments.append(
                BehaviorJudgment(
                    status="unknown",
                    reason_codes=["fixture_behavior_not_calibrated"],
                    evidence=[location],
                )
            )
        sentences.append(
            SentenceAnnotation(
                sentence=sentence_ref,
                control=judgments[0],
                treatment=judgments[1],
            )
        )
    document = AnnotationDocument(
        source_knowledge=source,
        provenance=AnnotationProvenance(
            authorship="agent_authored", calibration_status="pending_human_calibration"
        ),
        sentences=sentences,
    )
    return (document.model_dump_json() + "\n").encode()


def test_build_diagnosis_binds_e1_and_both_readbacks_and_keeps_history_distinct(
    tmp_path, monkeypatch
):
    store, pair_view, _, annotation_raw, pair_id, _ = _builder_fixture(tmp_path, monkeypatch)
    built = diagnosis.build_diagnosis(store, pair_id, annotation_raw)
    result = built.diagnosis
    assert result.pair_id == pair_view.pair_id
    assert result.causal_effect == result.episode_conformance == "unknown"
    assert result.control.prepared_requests[0].exposure.prepared_presence == "absent"
    assert result.treatment.prepared_requests[0].exposure.prepared_presence == "full"
    assert result.annotation_provenance.calibration_status == "pending_human_calibration"
    assert result.pair_provenance.source_pair_sha256 != result.pair_import_integrity.result_sha256


@pytest.mark.parametrize("request_count", [24, 25, 36])
def test_build_diagnosis_supports_budget_request_boundaries(tmp_path, monkeypatch, request_count):
    store, _, _, annotation, pair_id, _ = _builder_fixture(
        tmp_path, monkeypatch, request_count=request_count
    )
    result = diagnosis.build_diagnosis(store, pair_id, annotation).diagnosis
    assert len(result.control.prepared_requests) == request_count
    assert len(result.treatment.prepared_requests) == request_count
    data = result.control.model_dump(mode="json")
    data["prepared_requests"].append(data["prepared_requests"][-1])
    if request_count == 36:
        from pydantic import ValidationError

        from web_agent_governance.diagnosis_contracts import RunDiagnosisEvidence

        with pytest.raises(ValidationError, match="at most 36"):
            RunDiagnosisEvidence.model_validate(data)


def test_build_diagnosis_rejects_treatment_null_and_corrupt_e1(tmp_path, monkeypatch):
    store, pair_view, _, annotation_raw, pair_id, _ = _builder_fixture(tmp_path, monkeypatch)
    raw = pair_view.result.model_dump(mode="python")
    raw["treatment"] = None
    control_only = PairResult.model_validate(raw)
    monkeypatch.setattr(
        diagnosis,
        "get_pair",
        lambda store, requested_id: pair_view.model_copy(
            update={"result": control_only, "treatment": None}
        ),
    )
    with pytest.raises(diagnosis.DiagnosisError) as error:
        diagnosis.build_diagnosis(store, pair_id, annotation_raw)
    assert error.value.code == "pair_not_fully_verified"

    monkeypatch.setattr(
        diagnosis,
        "get_pair",
        lambda store, requested_id: (_ for _ in ()).throw(
            StoreError("integrity_error", "synthetic corrupt pair index")
        ),
    )
    with pytest.raises(diagnosis.DiagnosisError) as error:
        diagnosis.build_diagnosis(store, pair_id, annotation_raw)
    assert error.value.code == "pair_unavailable"


@pytest.mark.parametrize(
    ("failure", "expected_code"),
    [
        ("readback", "episode_read_back_invalid"),
        ("role", "run_role_mismatch"),
        ("pair_mismatch", "pair_recomputation_mismatch"),
        ("snapshot", "annotation_knowledge_mismatch"),
    ],
)
def test_build_diagnosis_rejects_invalid_source_bindings(
    tmp_path, monkeypatch, failure, expected_code
):
    store, pair_view, contexts, annotation_raw, pair_id, actual_load_context = _builder_fixture(
        tmp_path, monkeypatch, control_enabled=failure == "role"
    )
    if failure == "readback":
        monkeypatch.setattr(diagnosis, "_load_run_context", actual_load_context)
        monkeypatch.setattr(
            diagnosis,
            "_registered_run_dir",
            lambda store, run_id: contexts[run_id].run_dir,
        )
        monkeypatch.setattr(diagnosis, "read_back", lambda run_dir: object())
    elif failure == "pair_mismatch":
        monkeypatch.setattr(
            diagnosis,
            "evaluate_pair",
            lambda control_dir, treatment_dir: pair_view.result.model_copy(
                update={"eligible_for_description": not pair_view.result.eligible_for_description}
            ),
        )
    elif failure == "snapshot":
        control = contexts["control-run"]
        other = KnowledgeVersion(
            oku_id="asset-sort-field-identity",
            version=1,
            purpose="workarena_oku_replay",
            scope_task="workarena.servicenow.sort-asset-list",
            content="Different snapshot content.",
            content_sha256=_sha(b"Different snapshot content."),
        )
        raw = (other.model_dump_json(indent=2) + "\n").encode()
        (control.run_dir / "knowledge-snapshot.json").write_bytes(raw)
        control.episode.knowledge_snapshot = ArtifactRef(
            path="knowledge-snapshot.json", sha256=_sha(raw)
        )
        control.manifest["knowledge-snapshot.json"] = _sha(raw)

    with pytest.raises(diagnosis.DiagnosisError) as error:
        diagnosis.build_diagnosis(store, pair_id, annotation_raw)
    assert error.value.code == expected_code
