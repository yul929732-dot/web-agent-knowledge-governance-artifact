"""基于已登记pair与raw run离线构建、核验并导出逐句诊断。"""

import json
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, NoReturn

from pydantic import ValidationError

from web_agent_governance.contracts import (
    ArtifactRef,
    EpisodeV2,
    KnowledgeVersion,
    RequestEvidence,
    StepView,
    WorkArenaConfig,
    parse_run_config,
)
from web_agent_governance.diagnosis_contracts import (
    AnnotationDocument,
    KnowledgeDiagnosis,
    PreparedRequestExposure,
    RunDiagnosisEvidence,
    TraceLocation,
)
from web_agent_governance.evidence.export import controlled_path, read_back, sha256_bytes
from web_agent_governance.evidence.pair import PairSide, evaluate_pair
from web_agent_governance.evidence.pair_index import PairView, get_pair
from web_agent_governance.evidence.store import Store, StoreError
from web_agent_governance.provenance import observe_package

MAX_ANNOTATION_BYTES = 1_048_576
MAX_EVENT_LINE_BYTES = 1_048_576


class DiagnosisError(Exception):
    """不会携带原始输入值或本机路径的可公开诊断错误。"""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class BuiltDiagnosis:
    diagnosis: KnowledgeDiagnosis
    raw_run_dirs: tuple[Path, Path]


@dataclass(frozen=True)
class _RunContext:
    run_dir: Path
    episode: EpisodeV2
    config: WorkArenaConfig
    manifest: dict[str, str]
    requests: dict[int, RequestEvidence]
    step_ids: frozenset[int] | None


def _fail(code: str) -> NoReturn:
    raise DiagnosisError(code)


def _registered_run_dir(store: Store, run_id: str) -> Path:
    try:
        row = store.row(run_id)
        if row["run_id"] != run_id:
            _fail("run_unavailable")
        run_dir = Path(row["run_dir"]).resolve(strict=True)
        if not run_dir.is_dir():
            _fail("run_unavailable")
        return run_dir
    except DiagnosisError:
        raise
    except (OSError, RuntimeError, StoreError, sqlite3.Error, TypeError, ValueError):
        _fail("run_unavailable")


def _manifest_artifact(
    run_dir: Path,
    manifest: dict[str, str],
    artifact_path: str,
    expected_sha256: str,
    *,
    episode_sha256: str,
) -> bytes:
    if artifact_path == "episode.json":
        manifest_sha256: str | None = episode_sha256
    else:
        manifest_sha256 = manifest.get(artifact_path)
    if manifest_sha256 is None or manifest_sha256 != expected_sha256:
        _fail("trace_artifact_unverified")
    try:
        path = controlled_path(run_dir, artifact_path)
        raw = path.read_bytes()
    except (OSError, RuntimeError, ValueError):
        _fail("trace_artifact_unavailable")
    if sha256_bytes(raw) != expected_sha256:
        _fail("trace_artifact_unverified")
    return raw


def _episode_sha256(context: _RunContext) -> str:
    try:
        return sha256_bytes((context.run_dir / "episode.json").read_bytes())
    except OSError:
        _fail("episode_unavailable")


def _load_steps(
    run_dir: Path,
    manifest: dict[str, str],
    episode_sha256: str,
) -> frozenset[int] | None:
    steps_sha256 = manifest.get("steps.jsonl")
    if steps_sha256 is None:
        return None
    raw = _manifest_artifact(
        run_dir, manifest, "steps.jsonl", steps_sha256, episode_sha256=episode_sha256
    )
    step_ids: set[int] = set()
    try:
        for line in raw.splitlines():
            step = StepView.model_validate_json(line)
            if step.step_id in step_ids:
                _fail("steps_invalid")
            step_ids.add(step.step_id)
    except DiagnosisError:
        raise
    except (ValidationError, ValueError, TypeError):
        _fail("steps_invalid")
    return frozenset(step_ids)


def _load_run_context(store: Store, run_id: str, *, knowledge_enabled: bool) -> _RunContext:
    run_dir = _registered_run_dir(store, run_id)
    try:
        episode = read_back(run_dir)
        if not isinstance(episode, EpisodeV2) or episode.integrity.status != "valid":
            _fail("episode_read_back_invalid")
        if episode.run_id != run_id:
            _fail("run_identity_mismatch")
        config_path = controlled_path(run_dir, episode.config.path)
        config = parse_run_config(config_path.read_bytes())
        if (
            not isinstance(config, WorkArenaConfig)
            or config.purpose != "workarena_oku_replay"
            or config.knowledge.enabled is not knowledge_enabled
        ):
            _fail("run_role_mismatch")
        manifest = {ref.path: ref.sha256 for ref in episode.artifact_manifest}
        requests = {request.call_id: request for request in episode.request_evidence}
        if len(requests) != len(episode.request_evidence):
            _fail("request_evidence_invalid")
        episode_sha256 = sha256_bytes((run_dir / "episode.json").read_bytes())
        steps = _load_steps(run_dir, manifest, episode_sha256)
        return _RunContext(run_dir, episode, config, manifest, requests, steps)
    except DiagnosisError:
        raise
    except (OSError, RuntimeError, StoreError, ValidationError, ValueError, TypeError, KeyError):
        _fail("episode_read_back_invalid")


def _validate_artifact_ref(context: _RunContext, artifact: ArtifactRef) -> None:
    _manifest_artifact(
        context.run_dir,
        context.manifest,
        artifact.path,
        artifact.sha256,
        episode_sha256=_episode_sha256(context),
    )


def _event_record(context: _RunContext, location: TraceLocation) -> dict[str, Any] | None:
    event_ref = location.event
    if event_ref is None:
        return None
    raw = _manifest_artifact(
        context.run_dir,
        context.manifest,
        event_ref.file.path,
        event_ref.file.sha256,
        episode_sha256=_episode_sha256(context),
    )
    lines = raw.splitlines()
    if event_ref.line > len(lines) or len(lines[event_ref.line - 1]) > MAX_EVENT_LINE_BYTES:
        _fail("trace_event_unavailable")
    try:
        record = json.loads(lines[event_ref.line - 1])
    except (ValueError, TypeError):
        _fail("trace_event_invalid")
    if (
        not isinstance(record, dict)
        or record.get("event") != event_ref.event
        or type(record.get("call_id")) is not int
        or record.get("call_id") != event_ref.call_id
    ):
        _fail("trace_event_mismatch")
    return record


def _validate_location(context: _RunContext, location: TraceLocation) -> None:
    if location.artifact is not None:
        _validate_artifact_ref(context, location.artifact)

    request = None
    if location.request_call_id is not None:
        request = context.requests.get(location.request_call_id)
        if request is None:
            _fail("trace_request_unavailable")

    if location.step_id is not None:
        if context.step_ids is None or location.step_id not in context.step_ids:
            _fail("trace_step_unavailable")
        if location.artifact is not None and location.artifact.path != "steps.jsonl":
            _fail("trace_step_artifact_mismatch")

    if request is not None:
        if location.step_id is not None and request.step_id != location.step_id:
            _fail("trace_request_step_mismatch")
        if (
            location.step_call_ordinal is not None
            and request.step_call_ordinal != location.step_call_ordinal
        ):
            _fail("trace_request_step_mismatch")

    record = _event_record(context, location)
    if record is None:
        return
    event_ref = location.event
    assert event_ref is not None
    event_request = context.requests.get(event_ref.call_id)
    event_step = record.get("step_id")
    event_ordinal = record.get("step_call_ordinal")
    if event_request is None:
        _fail("trace_event_unbound")
    if location.request_call_id is not None and location.request_call_id != event_ref.call_id:
        _fail("trace_event_mismatch")
    if request is not None and event_request != request:
        _fail("trace_event_mismatch")
    if event_step is not None:
        if type(event_step) is not int:
            _fail("trace_event_mismatch")
        if context.step_ids is None or event_step not in context.step_ids:
            _fail("trace_event_unbound")
        if event_request is not None and event_request.step_id != event_step:
            _fail("trace_event_mismatch")
        if location.step_id is not None and location.step_id != event_step:
            _fail("trace_event_mismatch")
    elif location.step_id is not None and (
        event_request is None or event_request.step_id != location.step_id
    ):
        _fail("trace_event_mismatch")
    if event_ordinal is not None:
        if type(event_ordinal) is not int:
            _fail("trace_event_mismatch")
        if event_request is None or event_request.step_call_ordinal != event_ordinal:
            _fail("trace_event_mismatch")
        if location.step_call_ordinal is not None and location.step_call_ordinal != event_ordinal:
            _fail("trace_event_mismatch")


def _validate_annotation_locations(
    annotation: AnnotationDocument,
    control: _RunContext,
    treatment: _RunContext,
) -> None:
    for sentence in annotation.sentences:
        for side, judgment, context in (
            ("control", sentence.control, control),
            ("treatment", sentence.treatment, treatment),
        ):
            if any(location.side != side for location in judgment.evidence):
                _fail("annotation_side_mismatch")
            for location in judgment.evidence:
                _validate_location(context, location)
    if annotation.candidate is not None:
        for rationale in annotation.candidate.rationales:
            for location in rationale.evidence:
                context = control if location.side == "control" else treatment
                _validate_location(context, location)


def _snapshot(context: _RunContext) -> KnowledgeVersion:
    ref = context.episode.knowledge_snapshot
    if ref is None:
        _fail("knowledge_snapshot_unavailable")
    try:
        raw = _manifest_artifact(
            context.run_dir,
            context.manifest,
            ref.path,
            ref.sha256,
            episode_sha256=_episode_sha256(context),
        )
        return KnowledgeVersion.model_validate_json(raw)
    except DiagnosisError:
        raise
    except (OSError, ValueError, ValidationError, TypeError):
        _fail("knowledge_snapshot_invalid")


def _run_evidence(context: _RunContext, pair_side: PairSide) -> RunDiagnosisEvidence:
    episode = context.episode
    snapshot_ref = episode.knowledge_snapshot
    if snapshot_ref is None or pair_side.snapshot_sha256 is None:
        _fail("knowledge_snapshot_unavailable")
    if snapshot_ref.sha256 != pair_side.snapshot_sha256:
        _fail("knowledge_snapshot_mismatch")
    if context.step_ids is None:
        _fail("steps_unavailable")
    side: Literal["control", "treatment"] = (
        "control" if context.config.knowledge.enabled is False else "treatment"
    )
    episode_sha256 = _episode_sha256(context)
    for request in episode.request_evidence:
        if request.step_id is None or request.step_id not in context.step_ids:
            _fail("request_step_unavailable")
        _validate_location(
            context,
            TraceLocation(
                side=side,
                request_call_id=request.call_id,
                step_id=request.step_id,
                step_call_ordinal=request.step_call_ordinal,
                event=request.prepared,
            ),
        )
        _manifest_artifact(
            context.run_dir,
            context.manifest,
            request.raw_body.path,
            request.raw_body_sha256,
            episode_sha256=episode_sha256,
        )
    prepared = [
        PreparedRequestExposure(
            call_id=request.call_id,
            step_id=request.step_id,
            step_call_ordinal=request.step_call_ordinal,
            prepared_event=request.prepared,
            raw_body=request.raw_body,
            raw_body_sha256=request.raw_body_sha256,
            exposure=request.exposure,
        )
        for request in episode.request_evidence
    ]
    try:
        return RunDiagnosisEvidence(
            run_id=episode.run_id,
            episode_sha256=pair_side.episode_sha256,
            config_sha256=pair_side.config_sha256,
            snapshot_sha256=pair_side.snapshot_sha256,
            read_back_integrity="valid",
            availability=episode.knowledge_selection,
            prepared_requests=prepared,
        )
    except ValidationError:
        _fail("request_evidence_invalid")


def build_diagnosis(store: Store, pair_id: str, annotation_raw: bytes) -> BuiltDiagnosis:
    """以PairView为身份来源，校验两侧真实run后构建不可启用的诊断草稿。"""
    if len(annotation_raw) > MAX_ANNOTATION_BYTES:
        _fail("annotation_too_large")
    try:
        annotation = AnnotationDocument.model_validate_json(annotation_raw)
    except ValidationError:
        _fail("annotation_invalid")

    try:
        pair_view: PairView = get_pair(store, pair_id)
    except (StoreError, OSError, sqlite3.Error, ValueError, TypeError):
        _fail("pair_unavailable")
    pair_treatment = pair_view.result.treatment
    local_control = pair_view.control
    local_treatment = pair_view.treatment
    if (
        pair_view.comparison_type != "knowledge_on_off"
        or pair_view.import_integrity.status != "valid"
        or pair_treatment is None
        or local_treatment is None
        or local_control.state != "verified"
        or local_treatment.state != "verified"
        or local_control.integrity.status != "valid"
        or local_treatment.integrity.status != "valid"
    ):
        _fail("pair_not_fully_verified")

    control = _load_run_context(store, pair_view.result.control.run_id, knowledge_enabled=False)
    treatment = _load_run_context(store, pair_treatment.run_id, knowledge_enabled=True)
    try:
        recomputed = evaluate_pair(control.run_dir, treatment.run_dir)
    except (OSError, ValueError, TypeError, KeyError):
        _fail("pair_recomputation_failed")
    if recomputed != pair_view.result:
        _fail("pair_recomputation_mismatch")
    if (
        _snapshot(control) != annotation.source_knowledge
        or _snapshot(treatment) != annotation.source_knowledge
    ):
        _fail("annotation_knowledge_mismatch")
    _validate_annotation_locations(annotation, control, treatment)

    try:
        code_version, _ = observe_package()
    except (OSError, ValueError, TypeError):
        _fail("code_provenance_unavailable")
    try:
        diagnosis = KnowledgeDiagnosis(
            pair_id=pair_view.pair_id,
            comparison_type=pair_view.comparison_type,
            pair_result=pair_view.result,
            pair_provenance=pair_view.provenance,
            pair_import_integrity=pair_view.import_integrity,
            source_knowledge=annotation.source_knowledge,
            annotation_sha256=sha256_bytes(annotation_raw),
            annotation_provenance=annotation.provenance,
            control=_run_evidence(control, pair_view.result.control),
            treatment=_run_evidence(treatment, pair_treatment),
            sentences=annotation.sentences,
            candidate=annotation.candidate,
            code_provenance=code_version,
        )
    except ValidationError:
        _fail("diagnosis_invalid")
    return BuiltDiagnosis(
        diagnosis=diagnosis,
        raw_run_dirs=(control.run_dir, treatment.run_dir),
    )


def write_diagnosis(built: BuiltDiagnosis, output: Path, data_root: Path) -> tuple[Path, str]:
    """先完成序列化回读，再在外置derived目录独占创建文件。"""
    destination: Path | None = None
    created = False
    created_identity: tuple[int, int] | None = None
    try:
        payload = (built.diagnosis.model_dump_json(indent=2) + "\n").encode("utf-8")
        checked = KnowledgeDiagnosis.model_validate_json(payload)
        if checked != built.diagnosis:
            _fail("diagnosis_serialization_invalid")
        destination = output.resolve()
        derived_root = (data_root.resolve() / "derived" / "diagnoses").resolve()
        if not destination.is_relative_to(derived_root):
            _fail("output_outside_derived_directory")
        for run_dir in built.raw_run_dirs:
            if destination.is_relative_to(run_dir.resolve()):
                _fail("output_inside_raw_run")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("xb") as handle:
            created = True
            file_stat = os.fstat(handle.fileno())
            created_identity = (file_stat.st_dev, file_stat.st_ino)
            if handle.write(payload) != len(payload):
                raise OSError("Short diagnosis write")
            handle.flush()
            os.fsync(handle.fileno())
        directory_fd = os.open(destination.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except DiagnosisError:
        raise
    except FileExistsError:
        _fail("output_exists")
    except (OSError, RuntimeError, ValueError, TypeError, ValidationError):
        if created and destination is not None and created_identity is not None:
            try:
                current = destination.stat(follow_symlinks=False)
                if (current.st_dev, current.st_ino) == created_identity:
                    destination.unlink()
            except OSError:
                pass
        _fail("diagnosis_write_failed")
    if destination is None:
        _fail("diagnosis_write_failed")
    return destination, sha256_bytes(payload)
