"""保存可检查的原始证据；索引与跨文件发布事务由发布层处理。"""

import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

from web_agent_governance.contracts import (
    ArtifactRef,
    CleanupEvidence,
    EnvironmentEvidence,
    Episode,
    EpisodeV1,
    EpisodeV2,
    EpisodeV3,
    Evaluation,
    EventRef,
    ExposureRecord,
    Integrity,
    KnowledgeVersion,
    MiniWoBConfig,
    MiniWoBEnvironmentEvidence,
    RepeatabilityEvidence,
    RequestEvidence,
    RunConfig,
    WorkArenaConfig,
    knowledge_selection_for_run,
    parse_episode,
    parse_run_config,
    workarena_config_matches_source,
)
from web_agent_governance.knowledge import detect_exposure
from web_agent_governance.provenance import execution_source


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def append_event(path: Path, event: str, **fields: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps({"time": utc_now(), "event": event, **fields}, ensure_ascii=False) + "\n"
        )


def sha256_bytes(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def public_artifact(path: Path) -> bool:
    # 运行控制与资源归属记录不进入公开manifest。
    return not (
        path.name
        in {
            "acceptance.json",
            "budget.json",
            "private-compatibility.json",
            "config-probe-intent.json",
        }
        or path.name.endswith(".ledger.json")
        or path.name.startswith("reservation-")
        or "private" in path.parts
    )


def artifact_ref(run_dir: Path, path: Path) -> ArtifactRef:
    return ArtifactRef(path=str(path.relative_to(run_dir)), sha256=sha256_bytes(path.read_bytes()))


def controlled_path(run_dir: Path, relative: str) -> Path:
    path = (run_dir / relative).resolve()
    if not path.is_relative_to(run_dir.resolve()) or Path(relative).is_absolute():
        raise ValueError("Artifact path escapes run directory")
    return path


def path_entry_exists(path: Path) -> bool:
    """lstat检测损坏或dangling symlink，不能把它误当作缺席的旧侧车。"""
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True


def read_back(run_dir: Path) -> Episode:
    """只验证自有JSON/bytes，不提供任意pickle加载入口。"""
    from web_agent_governance.runtime.knowledge_freeze import (
        RECEIPT_NAME,
        SELECTION_MARKER,
        validate_frozen_selection,
    )

    episode = parse_episode((run_dir / "episode.json").read_bytes())
    errors: list[str] = []
    missing: list[str] = []
    refs = list(episode.artifact_manifest) + [episode.config]
    if isinstance(episode, EpisodeV2):
        refs.extend([episode.environment_ref, episode.cleanup_ref])
        refs.extend(episode.environment.source_files.values())
        refs.extend(episode.environment.evidence_refs + episode.cleanup.evidence_refs)
        if episode.environment.initial_observation:
            refs.append(episode.environment.initial_observation)
        if episode.repeatability_ref:
            refs.append(episode.repeatability_ref)
        if episode.repeatability:
            refs.extend(episode.repeatability.evidence_refs)
    if isinstance(episode, EpisodeV3):
        refs.append(episode.environment_ref)
        refs.extend(episode.environment.source_files.values())
        refs.extend(episode.environment.evidence_refs)
        if episode.environment.initial_observation:
            refs.append(episode.environment.initial_observation)
        if episode.telemetry_ref:
            refs.append(episode.telemetry_ref)
    if episode.knowledge_snapshot:
        refs.append(episode.knowledge_snapshot)
    for ref in refs:
        try:
            path = controlled_path(run_dir, ref.path)
            if not path.is_file():
                missing.append(f"missing:{ref.path}")
            elif sha256_bytes(path.read_bytes()) != ref.sha256:
                errors.append(f"hash:{ref.path}")
        except ValueError:
            errors.append(f"unsafe_path:{ref.path}")
    if episode.config.sha256 != episode.config_sha256:
        errors.append("config_hash_reference")
    snapshot = None
    config: RunConfig | None = None
    try:
        config_path = controlled_path(run_dir, episode.config.path)
        config = parse_run_config(config_path.read_bytes())
        if episode.knowledge_snapshot:
            snapshot = KnowledgeVersion.model_validate_json(
                controlled_path(run_dir, episode.knowledge_snapshot.path).read_bytes()
            )
    except (OSError, ValueError):
        errors.append("config_or_knowledge_invalid")
    if config is not None and config.purpose != episode.purpose:
        errors.append("purpose_config_mismatch")
    operation_path = run_dir / "operation.json"
    sidecar_path = run_dir / RECEIPT_NAME
    operation: object = None
    try:
        if not stat.S_ISREG(operation_path.lstat().st_mode):
            raise OSError("operation artifact must be a regular file")
        operation = json.loads(operation_path.read_bytes())
    except (OSError, ValueError):
        # markerless旧run不因没有/不能解释可选operation而改变原有读取路径。
        if path_entry_exists(sidecar_path) or any(
            ref.path == RECEIPT_NAME for ref in episode.artifact_manifest
        ):
            errors.append("knowledge_selection_operation_invalid")
    marked = isinstance(operation, dict) and SELECTION_MARKER in operation
    sidecar_present = path_entry_exists(sidecar_path) or any(
        ref.path == RECEIPT_NAME for ref in episode.artifact_manifest
    )
    if marked:
        if config is None:
            errors.append("knowledge_selection_config_missing")
        else:
            try:
                validate_frozen_selection(run_dir, config, operation)
            except (OSError, ValueError, TypeError):
                errors.append("knowledge_selection_invalid")
        operation_refs = [ref for ref in episode.artifact_manifest if ref.path == "operation.json"]
        receipt_refs = [ref for ref in episode.artifact_manifest if ref.path == RECEIPT_NAME]
        try:
            if not stat.S_ISREG(operation_path.lstat().st_mode):
                raise OSError("operation artifact must be a regular file")
            if not stat.S_ISREG(sidecar_path.lstat().st_mode):
                raise OSError("selection receipt must be a regular file")
            operation_sha = sha256_bytes(operation_path.read_bytes())
            receipt_sha = sha256_bytes(sidecar_path.read_bytes())
            if len(operation_refs) != 1 or operation_refs[0].sha256 != operation_sha:
                errors.append("knowledge_selection_operation_manifest")
            if len(receipt_refs) != 1 or receipt_refs[0].sha256 != receipt_sha:
                errors.append("knowledge_selection_manifest")
        except OSError:
            errors.append("knowledge_selection_sidecar_missing")
    elif sidecar_present:
        # 选择收据缺少对应的operation标记时，不能按历史记录放行。
        errors.append("knowledge_selection_marker_missing")
    if isinstance(episode, EpisodeV2):
        if not isinstance(config, WorkArenaConfig):
            errors.append("workarena_config_required")
        else:
            environment = episode.environment
            if (
                environment.run_id != episode.run_id
                or environment.canonical_task_id != config.task_name
                or environment.seed != config.seed
                or environment.fixed_config != config.fixed_config
                or environment.fixed_config_sha256 != config.fixed_config_sha256
                or environment.source_config_sha256 != config.source_config_sha256
                or environment.instance_host != config.instance_host
                or environment.instance_label != config.instance_label
                or episode.cleanup.run_id != episode.run_id
                or episode.cleanup.instance_host != config.instance_host
                or environment.cleanup_status != episode.cleanup.status
                or environment.browser_version != episode.browser_version
                or (
                    config.purpose == "workarena_connectivity"
                    and episode.knowledge_snapshot is not None
                )
                or (
                    config.purpose == "workarena_oku_replay"
                    and (
                        snapshot is None
                        or snapshot.purpose != config.purpose
                        or snapshot.scope_task != config.task_name
                        or episode.knowledge_snapshot is None
                        or episode.knowledge_snapshot.path != "knowledge-snapshot.json"
                    )
                )
            ):
                errors.append("workarena_environment_binding")
            for filename, expected_summary, model in (
                (episode.environment_ref.path, environment, EnvironmentEvidence),
                (episode.cleanup_ref.path, episode.cleanup, CleanupEvidence),
            ):
                try:
                    if (
                        model.model_validate_json(controlled_path(run_dir, filename).read_bytes())
                        != expected_summary
                    ):
                        errors.append("workarena_summary_binding")
                except (OSError, ValueError):
                    errors.append("workarena_summary_invalid")
            if bool(episode.repeatability) != bool(episode.repeatability_ref):
                errors.append("repeatability_reference_required")
            elif episode.repeatability and episode.repeatability_ref:
                try:
                    repeatability = RepeatabilityEvidence.model_validate_json(
                        controlled_path(run_dir, episode.repeatability_ref.path).read_bytes()
                    )
                    if (
                        repeatability != episode.repeatability
                        or repeatability.status != environment.repeatability_status
                    ):
                        errors.append("repeatability_binding")
                except (OSError, ValueError):
                    errors.append("repeatability_invalid")
            elif environment.repeatability_status != "not_checked":
                errors.append("repeatability_missing")
            # 来源绑定锁定task配置；offboard以官方任务模块hash和有限level case绑定。
            try:
                source_refs = [environment.source_files["task_config"]]
                frozen_source = controlled_path(run_dir, source_refs[0].path).read_bytes()
                if not workarena_config_matches_source(config, frozen_source):
                    errors.append("frozen_source_case_missing")
            except (OSError, ValueError, IndexError):
                errors.append("frozen_source_invalid")
    if isinstance(episode, EpisodeV3):
        if not isinstance(config, MiniWoBConfig):
            errors.append("miniwob_config_required")
        else:
            env = episode.environment
            if (
                env.run_id != episode.run_id
                or env.canonical_task_id != config.task_name
                or env.seed != config.seed
                or env.fixed_config != config.fixed_config
                or env.fixed_config_sha256 != config.fixed_config_sha256
                or env.source_config_sha256 != config.source_config_sha256
                or env.base_url_label != config.base_url_label
                or env.browser_version != episode.browser_version
                or snapshot is None
                or snapshot.purpose != config.purpose
                or snapshot.scope_task != config.task_name
                or episode.knowledge_snapshot is None
                or episode.knowledge_snapshot.path != "knowledge-snapshot.json"
            ):
                errors.append("miniwob_environment_binding")
            try:
                if (
                    MiniWoBEnvironmentEvidence.model_validate_json(
                        controlled_path(run_dir, episode.environment_ref.path).read_bytes()
                    )
                    != env
                ):
                    errors.append("miniwob_summary_binding")
            except (OSError, ValueError):
                errors.append("miniwob_summary_invalid")
    if isinstance(episode, (EpisodeV2, EpisodeV3)):
        management_path = run_dir / "management-result.json"
        if management_path.exists():
            try:
                management = json.loads(management_path.read_bytes())
                if (
                    not isinstance(management, dict)
                    or set(management) != {"reason", "process_stopped"}
                    or type(management["process_stopped"]) is not bool
                    or management["reason"] != episode.management_reason
                    or management["process_stopped"] != episode.process_stopped
                ):
                    errors.append("management_result_binding")
            except (OSError, ValueError):
                errors.append("management_result_invalid")
        elif episode.management_reason is not None or episode.process_stopped is not None:
            errors.append("management_result_missing")
    if isinstance(episode, (EpisodeV2, EpisodeV3)) and episode.evaluation is not None:
        try:
            task_summary = json.loads((run_dir / "task-summary.json").read_bytes())
            source_ref = ArtifactRef.model_validate(task_summary["source"])
            source_bytes = controlled_path(run_dir, source_ref.path).read_bytes()
            source = json.loads(source_bytes)
            expected_evaluation = Evaluation(
                reward=source.get("cum_reward"),
                steps=source.get("n_steps"),
                terminated=source.get("terminated"),
                truncated=source.get("truncated"),
            )
            summary_evaluation = Evaluation.model_validate(
                {
                    key: task_summary.get(key)
                    for key in ("reward", "steps", "terminated", "truncated")
                }
            )
            expected_status = (
                "error"
                if source.get("err_msg")
                else "succeeded"
                if (source.get("cum_reward") or 0) > 0 and source.get("terminated")
                else "budget_exceeded"
                if source.get("truncated")
                else "task_failed"
            )
            events_file = run_dir / "events.jsonl"
            if events_file.exists() and any(
                json.loads(line).get("event") == "budget_exceeded"
                for line in events_file.read_bytes().splitlines()
            ):
                expected_status = "budget_exceeded"
            if episode.status != expected_status:
                errors.append("task_summary_status_binding")
            if (
                source_ref not in episode.artifact_manifest
                or sha256_bytes(source_bytes) != source_ref.sha256
                or expected_evaluation != episode.evaluation
                or summary_evaluation != expected_evaluation
            ):
                errors.append("task_summary_binding")
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            errors.append("task_summary_invalid")
    seen: set[int] = set()
    for request in episode.request_evidence:
        if request.call_id in seen or request.run_id != episode.run_id:
            errors.append("duplicate_call_or_run_reference")
        seen.add(request.call_id)
        raw: bytes | None = None
        prepared: dict[str, Any] | None = None
        for event_ref in [request.prepared, request.terminal]:
            if event_ref is None:
                missing.append(f"terminal:{request.call_id}")
                continue
            try:
                data = controlled_path(run_dir, event_ref.file.path).read_bytes()
                if sha256_bytes(data) != event_ref.file.sha256:
                    errors.append("events_hash")
                event = json.loads(data.splitlines()[event_ref.line - 1])
                if event["event"] != event_ref.event or event["call_id"] != event_ref.call_id:
                    errors.append("event_event_reference")
                if event_ref.call_id != request.call_id:
                    errors.append("event_call_event_reference")
                if (
                    event.get("step_id") != request.step_id
                    or event.get("step_call_ordinal") != request.step_call_ordinal
                ):
                    errors.append("terminal_context")
                if event_ref is request.prepared:
                    prepared = event
                    if event_ref.event != "http_request_prepared":
                        errors.append("prepared_event_type")
                elif event_ref.event not in {"http_response", "http_error"}:
                    errors.append("terminal_event_type")
                elif (
                    event.get("latency_seconds") != request.latency_seconds
                    or event.get("response", {}).get("usage") != request.usage
                    or event.get("cost_usd") != request.cost_usd
                ):
                    errors.append("terminal_public_fields")
            except OSError:
                missing.append("events_missing")
            except (IndexError, KeyError, ValueError, TypeError):
                errors.append("event_invalid")
        try:
            raw = controlled_path(run_dir, request.raw_body.path).read_bytes()
            if (
                sha256_bytes(raw) != request.raw_body.sha256
                or request.raw_body.sha256 != request.raw_body_sha256
            ):
                errors.append("raw_hash")
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError("Request body must be an object")
            if prepared is not None:
                if (
                    prepared.get("body") != body
                    or prepared.get("raw_body_sha256") != request.raw_body_sha256
                    or prepared.get("raw_body_ref") != request.raw_body.path
                    or prepared.get("exposure") != request.exposure.model_dump()
                    or prepared.get("step_id") != request.step_id
                    or prepared.get("step_call_ordinal") != request.step_call_ordinal
                ):
                    errors.append("prepared_consistency")
                exposure = detect_exposure(
                    body, snapshot, episode.knowledge_selection, prepared.get("source")
                )
                if exposure != request.exposure:
                    errors.append("exposure_recomputation")
                if exposure.reason == "unexpected_injection":
                    errors.append("unexpected_injection")
        except OSError:
            missing.append(f"raw:{request.call_id}")
        except (ValueError, TypeError):
            errors.append("raw_invalid")
    # 全部prepared必须恰有一个内嵌引用与一个终结事件，不能遗漏实际请求。
    events_path = run_dir / "events.jsonl"
    if events_path.exists():
        try:
            events = [json.loads(line) for line in events_path.read_bytes().splitlines()]
            calls = [
                event["call_id"] for event in events if event["event"] == "http_request_prepared"
            ]
            if set(calls) != seen or len(calls) != len(seen):
                errors.append("prepared_coverage")
            for call in calls:
                terminals = [
                    e
                    for e in events
                    if e.get("call_id") == call and e["event"] in {"http_response", "http_error"}
                ]
                if not terminals:
                    missing.append(f"terminal:{call}")
                elif len(terminals) != 1:
                    errors.append("duplicate_terminal")
        except (ValueError, KeyError, TypeError):
            missing.append("events_truncated")
    for name in ["compatibility.json", "worker-result.json", "finalization.json"]:
        path = run_dir / name
        if not path.exists():
            missing.append(f"{name}_missing")
            continue
        try:
            data = json.loads(path.read_bytes())
            if name == "compatibility.json":
                code, packages = execution_source(run_dir, data, expected_run_id=episode.run_id)
                if (
                    episode.started_at != data["time"]
                    or episode.code != code
                    or episode.runtime_versions != packages
                    or (
                        isinstance(episode, (EpisodeV2, EpisodeV3))
                        and data.get("purpose") != episode.purpose
                    )
                ):
                    errors.append("provenance_consistency")
            elif name == "worker-result.json":
                final = json.loads((run_dir / "finalization.json").read_bytes())
                expected_status = final.get("status_override") or data.get("status", "error")
                if (
                    episode.status != expected_status
                    or episode.evaluation
                    != (
                        Evaluation.model_validate(data["evaluation"])
                        if data.get("evaluation")
                        else None
                    )
                    or episode.browser_version != data.get("browser_version")
                ):
                    errors.append("worker_summary_consistency")
            elif (
                data.get("status_override") is not None
                and episode.status != data["status_override"]
            ):
                errors.append("supervisor_status_consistency")
        except OSError:
            missing.append(f"{name}_missing")
        except (ValueError, KeyError, TypeError):
            if name == "compatibility.json":
                errors.append("provenance_invalid")
            else:
                missing.append(f"{name}_incomplete")
    if config is not None:
        if config.knowledge.enabled and snapshot is None:
            errors.append("selected_snapshot_unavailable")
        else:
            expected = knowledge_selection_for_run(config.knowledge.enabled, snapshot)
            if expected != episode.knowledge_selection:
                errors.append("selection_consistency")
    raw_files = {
        str(p.relative_to(run_dir)) for p in (run_dir / "requests").glob("*") if p.is_file()
    }
    if raw_files != {r.raw_body.path for r in episode.request_evidence}:
        missing.append("orphan_or_missing_raw")
    manifest_paths = [ref.path for ref in episode.artifact_manifest]
    actual_paths = {
        str(p.relative_to(run_dir))
        for p in run_dir.rglob("*")
        if p.is_file()
        and public_artifact(p.relative_to(run_dir))
        and p.name not in {"episode.json", "episode.json.tmp"}
    }
    if len(set(manifest_paths)) != len(manifest_paths):
        errors.append("duplicate_manifest_path")
    if set(manifest_paths) != actual_paths:
        missing.append("manifest_coverage")
    # 原来未知的中断不因事后文件齐全自动升级。
    reasons = errors + missing + episode.integrity.reasons
    status: Literal["valid", "unverified", "integrity_error"] = (
        "integrity_error"
        if errors
        else ("unverified" if missing or episode.integrity.status != "valid" else "valid")
    )
    return episode.model_copy(
        update={"integrity": Integrity(status=status, reasons=list(dict.fromkeys(reasons)))}
    )


def publish_episode(run_dir: Path, status_override: str | None = None) -> Episode:
    """worker和日志关闭后由父进程唯一发布，manifest排除自身。"""
    config = parse_run_config((run_dir / "resolved_config.json").read_bytes())
    provenance = json.loads((run_dir / "compatibility.json").read_bytes())
    code, packages = execution_source(run_dir, provenance)
    result_path = run_dir / "worker-result.json"
    result = {}
    incomplete = []
    if result_path.exists():
        try:
            result = json.loads(result_path.read_bytes())
        except ValueError:
            incomplete.append("worker_result_incomplete")
    if isinstance(config, (WorkArenaConfig, MiniWoBConfig)):
        status_override = None
    write_json(run_dir / "finalization.json", {"status_override": status_override})
    snapshot_path = run_dir / "knowledge-snapshot.json"
    snapshot = (
        KnowledgeVersion.model_validate_json(snapshot_path.read_bytes())
        if snapshot_path.exists()
        else None
    )
    selection = knowledge_selection_for_run(config.knowledge.enabled, snapshot)
    manifest = [
        artifact_ref(run_dir, p)
        for p in sorted(run_dir.rglob("*"))
        if p.is_file()
        and public_artifact(p.relative_to(run_dir))
        and p.name not in {"episode.json", "episode.json.tmp"}
    ]
    requests = []
    events_path = run_dir / "events.jsonl"
    events: list[tuple[int, dict[str, Any]]] = []
    if events_path.exists():
        for number, line in enumerate(events_path.read_bytes().splitlines(), 1):
            try:
                parsed = json.loads(line)
                if not isinstance(parsed, dict) or not isinstance(parsed.get("event"), str):
                    raise ValueError("Invalid event")
                events.append((number, parsed))
            except ValueError:
                incomplete.append("events_truncated")
        file_ref = artifact_ref(run_dir, events_path)
        for number, event in events:
            if event["event"] != "http_request_prepared":
                continue
            call = event["call_id"]
            terminals = [
                (n, e)
                for n, e in events
                if e.get("call_id") == call and e["event"] in {"http_response", "http_error"}
            ]
            terminal = terminals[0] if terminals else None
            requests.append(
                RequestEvidence(
                    run_id=run_dir.name,
                    step_id=event.get("step_id"),
                    step_call_ordinal=event["step_call_ordinal"],
                    call_id=call,
                    prepared=EventRef(
                        file=file_ref, line=number, event=event["event"], call_id=call
                    ),
                    raw_body=ArtifactRef(
                        path=event["raw_body_ref"], sha256=event["raw_body_sha256"]
                    ),
                    raw_body_sha256=event["raw_body_sha256"],
                    terminal=EventRef(
                        file=file_ref, line=terminal[0], event=terminal[1]["event"], call_id=call
                    )
                    if terminal
                    else None,
                    exposure=ExposureRecord.model_validate(event["exposure"]),
                    latency_seconds=terminal[1].get("latency_seconds") if terminal else None,
                    usage=terminal[1].get("response", {}).get("usage") if terminal else None,
                )
            )
    episode_type: type[EpisodeV1] | type[EpisodeV2] | type[EpisodeV3] = EpisodeV1
    extra: dict[str, Any] = {}
    if isinstance(config, WorkArenaConfig):
        episode_type = EpisodeV2
        environment_path = run_dir / "environment-evidence.json"
        cleanup_path = run_dir / "cleanup-summary.json"
        repeatability_path = run_dir / "repeatability.json"
        management_path = run_dir / "management-result.json"
        management = json.loads(management_path.read_bytes()) if management_path.exists() else {}
        extra = {
            "purpose": config.purpose,
            "management_reason": management.get("reason"),
            "process_stopped": management.get("process_stopped"),
            "environment": EnvironmentEvidence.model_validate_json(environment_path.read_bytes()),
            "environment_ref": artifact_ref(run_dir, environment_path),
            "cleanup": CleanupEvidence.model_validate_json(cleanup_path.read_bytes()),
            "cleanup_ref": artifact_ref(run_dir, cleanup_path),
            "repeatability": RepeatabilityEvidence.model_validate_json(
                repeatability_path.read_bytes()
            )
            if repeatability_path.exists()
            else None,
            "repeatability_ref": artifact_ref(run_dir, repeatability_path)
            if repeatability_path.exists()
            else None,
        }
    elif isinstance(config, MiniWoBConfig):
        episode_type = EpisodeV3
        environment_path = run_dir / "environment-evidence.json"
        telemetry_path = run_dir / "miniwob-telemetry.json"
        management_path = run_dir / "management-result.json"
        management = json.loads(management_path.read_bytes()) if management_path.exists() else {}
        extra = {
            "purpose": config.purpose,
            "management_reason": management.get("reason"),
            "process_stopped": management.get("process_stopped"),
            "environment": MiniWoBEnvironmentEvidence.model_validate_json(
                environment_path.read_bytes()
            ),
            "environment_ref": artifact_ref(run_dir, environment_path),
            "telemetry_ref": artifact_ref(run_dir, telemetry_path)
            if telemetry_path.exists()
            else None,
        }
    episode = episode_type(
        **extra,
        run_id=run_dir.name,
        started_at=provenance["time"],
        finished_at=utc_now(),
        status=cast(
            Literal["succeeded", "task_failed", "error", "budget_exceeded", "cancelled"],
            status_override or result.get("status", "error"),
        ),
        evaluation=Evaluation.model_validate(result["evaluation"])
        if result.get("evaluation")
        else None,
        config=artifact_ref(run_dir, run_dir / "resolved_config.json"),
        config_sha256=sha256_bytes((run_dir / "resolved_config.json").read_bytes()),
        code=code,
        runtime_versions=packages,
        browser_version=result.get("browser_version"),
        knowledge_snapshot=artifact_ref(run_dir, snapshot_path) if snapshot_path.exists() else None,
        knowledge_selection=selection,
        request_evidence=requests,
        artifact_manifest=manifest,
        integrity=Integrity(
            status="unverified" if incomplete or not result else "valid", reasons=incomplete
        ),
        limitations=[
            "Engineering smoke only; independent runs are not a causal pair",
            "Fixed knowledge instructions are not independently token-shrinkable",
            "Raw hashes use exact file bytes; offsets use decoded text UTF-8 bytes",
            "Provider receipt is unknown; token estimates use upstream fallback",
        ],
    )
    if isinstance(episode, EpisodeV2):
        episode = episode.model_copy(
            update={
                "limitations": [
                    "WorkArena runs on a shared instance, not a frozen database"
                    if config.purpose == "workarena_oku_replay"
                    else "WorkArena connectivity only; shared instance is not a frozen database",
                    "Resource cleanup does not establish global reset or a causal pair",
                    "Model alias weights and provider receipt remain unknown",
                ]
            }
        )
    if isinstance(episode, EpisodeV3):
        episode = episode.model_copy(
            update={
                "limitations": [
                    "Controlled local MiniWoB++ interface-drift benchmark; findings are scoped to this task family and widget change",
                    "Model alias weights and provider billing receipts remain unknown",
                ]
            }
        )
    write_json(run_dir / "episode.json", episode.model_dump(mode="json"))
    # 收尾保留的唯一一次真实 read_back；重算 integrity 后回写冻结产物。
    # 返回的 Episode 由 publish()/index_marker() 的 episode 形参透传复用，
    # 避免同一收尾链重复读回三次；取数路径的强制 read_back + manifest 匹配不放宽。
    checked = read_back(run_dir)
    write_json(run_dir / "episode.json", checked.model_dump(mode="json"))
    return checked
