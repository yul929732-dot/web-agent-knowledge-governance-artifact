"""在worker启动前校验并独占冻结一次知识选择。"""

import hashlib
import json
import os
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from web_agent_governance.contracts import (
    KnowledgeVersion,
    MiniWoBConfig,
    RunConfig,
    WorkArenaConfig,
    parse_run_config,
)
from web_agent_governance.evidence.governance_contracts import (
    ActiveSelection,
    CandidateTrialReceipt,
    KnowledgeSelectionReceipt,
)
from web_agent_governance.evidence.store import Store, StoreError

CONFIG_NAME = "resolved_config.json"
SNAPSHOT_NAME = "knowledge-snapshot.json"
RECEIPT_NAME = "knowledge-selection.json"
SELECTION_MARKER = "knowledge_selection_schema"


class PreparedRunArtifacts:
    """跟踪本次新run目录及其文件身份，准备失败时仅删除仍匹配的inode。"""

    def __init__(
        self,
        run_dir: Path,
        directory_identity: tuple[int, int],
        created_files: Iterable[tuple[Path, tuple[int, int]]],
    ) -> None:
        self.run_dir = run_dir
        self.directory_identity = directory_identity
        self.created: dict[Path, tuple[int, int, bool]] = {
            path: (identity[0], identity[1], False) for path, identity in created_files
        }

    def observe(self) -> None:
        try:
            for path in self.run_dir.rglob("*"):
                try:
                    metadata = path.lstat()
                except OSError:
                    continue
                self.created.setdefault(
                    path,
                    (metadata.st_dev, metadata.st_ino, stat.S_ISDIR(metadata.st_mode)),
                )
        except OSError:
            return

    def track_external(self, path: Path) -> None:
        try:
            metadata = path.lstat()
        except OSError:
            return
        self.created.setdefault(
            path,
            (metadata.st_dev, metadata.st_ino, stat.S_ISDIR(metadata.st_mode)),
        )

    def remove(self) -> None:
        entries = sorted(self.created.items(), key=lambda item: len(item[0].parts), reverse=True)
        for path, (device, inode, is_directory) in entries:
            try:
                metadata = path.lstat()
            except OSError:
                continue
            if (metadata.st_dev, metadata.st_ino) != (device, inode):
                continue
            try:
                if is_directory and stat.S_ISDIR(metadata.st_mode):
                    path.rmdir()
                elif not is_directory and stat.S_ISREG(metadata.st_mode):
                    path.unlink()
                elif stat.S_ISLNK(metadata.st_mode):
                    path.unlink()
            except OSError:
                pass
        try:
            metadata = self.run_dir.lstat()
            if (metadata.st_dev, metadata.st_ino) == self.directory_identity:
                self.run_dir.rmdir()
        except OSError:
            pass


@dataclass(frozen=True)
class FrozenSelection:
    config: RunConfig
    artifacts: PreparedRunArtifacts


def _json_bytes(value: dict[str, Any]) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _read_regular(path: Path) -> bytes:
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError("knowledge_selection_artifact_not_regular")
    return path.read_bytes()


def _write_exclusive(path: Path, raw: bytes) -> tuple[int, int]:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    identity = os.fstat(fd)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        _remove_created(path, (identity.st_dev, identity.st_ino))
        raise
    return identity.st_dev, identity.st_ino


def _remove_created(path: Path, identity: tuple[int, int]) -> None:
    try:
        current = path.lstat()
        if (current.st_dev, current.st_ino) == identity and stat.S_ISREG(current.st_mode):
            path.unlink()
    except OSError:
        pass


def _validate_selection(
    config: RunConfig, selection: ActiveSelection, requested_oku_id: str
) -> ActiveSelection:
    # Revalidate public Python inputs; model_copy or a custom caller cannot bypass the boundary.
    checked = ActiveSelection.model_validate_json(selection.model_dump_json())
    knowledge = KnowledgeVersion.model_validate_json(checked.knowledge.model_dump_json())
    if (
        checked.pointer.oku_id != requested_oku_id
        or knowledge.oku_id != requested_oku_id
        or knowledge.purpose != config.purpose
        or knowledge.scope_task != config.task_name
    ):
        raise ValueError("active_selection_scope_mismatch")
    if isinstance(config, (WorkArenaConfig, MiniWoBConfig)) and config.purpose in {
        "workarena_oku_replay",
        "miniwob_oku_replay",
    }:
        if checked.knowledge.lifecycle == "retired" and not config.knowledge.enabled:
            raise ValueError("retired_knowledge_assignment_mismatch")
        if checked.decision.request.action in {"activate", "retire"} and (
            checked.decision.request.basis != "research_validation"
            or checked.decision.request.validation_id is None
        ):
            raise ValueError("research_validation_required")
        if (
            isinstance(config, WorkArenaConfig)
            and checked.knowledge.placement == "guard"
            and config.knowledge.enabled
            and max(config.guard_read_queries, config.rule_observation_queries) < 2
        ):
            raise ValueError("guard_selection_requires_bounded_read_query_budget")
    return checked


def freeze_selection(
    run_dir: Path,
    config: RunConfig,
    selection: ActiveSelection,
    requested_oku_id: str,
) -> FrozenSelection:
    """创建新run目录并以O_EXCL写入配置、完整快照和治理来源收据。"""
    checked = _validate_selection(config, selection, requested_oku_id)
    config_data = config.model_dump(mode="json")
    config_data["knowledge"] = {
        "enabled": config.knowledge.enabled,
        "path": SNAPSHOT_NAME,
    }
    frozen_config = parse_run_config(config_data)
    config_raw = _json_bytes(frozen_config.model_dump(mode="json"))
    snapshot_raw = _json_bytes(checked.knowledge.model_dump(mode="json"))
    receipt = KnowledgeSelectionReceipt(
        config_sha256=_digest(config_raw),
        snapshot_sha256=_digest(snapshot_raw),
        pointer=checked.pointer,
        decision=checked.decision,
    )
    receipt_raw = _json_bytes(receipt.model_dump(mode="json"))

    run_dir.parent.mkdir(parents=True, exist_ok=True)
    run_dir.mkdir(exist_ok=False)
    directory_stat = run_dir.stat(follow_symlinks=False)
    directory_identity = (directory_stat.st_dev, directory_stat.st_ino)
    created_files: list[tuple[Path, tuple[int, int]]] = []
    try:
        for name, raw in (
            (CONFIG_NAME, config_raw),
            (SNAPSHOT_NAME, snapshot_raw),
            (RECEIPT_NAME, receipt_raw),
        ):
            path = run_dir / name
            identity = _write_exclusive(path, raw)
            created_files.append((path, identity))
        directory_fd = os.open(run_dir, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except BaseException:
        for path, identity in reversed(created_files):
            _remove_created(path, identity)
        try:
            current = run_dir.lstat()
            if (current.st_dev, current.st_ino) == directory_identity and stat.S_ISDIR(
                current.st_mode
            ):
                run_dir.rmdir()
        except OSError:
            pass
        raise
    return FrozenSelection(
        config=frozen_config,
        artifacts=PreparedRunArtifacts(run_dir, directory_identity, created_files),
    )


def freeze_candidate_selection(
    run_dir: Path,
    config: WorkArenaConfig | MiniWoBConfig,
    store: Store,
    candidate_id: str,
    requested_oku_id: str,
) -> FrozenSelection:
    """独立冻结候选试验，不写active指针，也不伪造正式版本决定。"""
    from web_agent_governance.evidence.governance import get_candidate, read_active

    if not isinstance(store, Store) or config.purpose not in {
        "workarena_oku_replay",
        "miniwob_oku_replay",
    }:
        raise ValueError("candidate_trial_store_or_purpose_invalid")
    candidate = get_candidate(store, candidate_id)
    if candidate.status != "pending":
        raise StoreError(
            "candidate_trial_requires_pending_candidate", "Candidate is already decided"
        )
    try:
        source_selection = read_active(store, requested_oku_id)
    except StoreError:
        raise ValueError("candidate_trial_source_unavailable") from None
    proposal = candidate.proposal
    source = source_selection.knowledge
    if (
        candidate.proposal.draft.source.oku_id != requested_oku_id
        or candidate.proposal.draft.source.version != source.version
        or candidate.proposal.draft.source.content_sha256 != source.content_sha256
        or source.lifecycle != "active"
        or source.purpose != config.purpose
        or source.scope_task != config.task_name
    ):
        raise ValueError("candidate_trial_source_stale_or_out_of_scope")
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
    if (
        isinstance(config, WorkArenaConfig)
        and target.placement == "guard"
        and config.knowledge.enabled
        and max(config.guard_read_queries, config.rule_observation_queries) < 2
    ):
        raise ValueError("guard_candidate_trial_requires_bounded_read_query_budget")
    config_data = config.model_dump(mode="json")
    config_data["knowledge"] = {"enabled": config.knowledge.enabled, "path": SNAPSHOT_NAME}
    frozen_config = parse_run_config(config_data)
    if not isinstance(frozen_config, (WorkArenaConfig, MiniWoBConfig)):
        raise ValueError("candidate_trial_config_kind_mismatch")
    config_raw = _json_bytes(frozen_config.model_dump(mode="json"))
    snapshot_raw = _json_bytes(target.model_dump(mode="json"))
    proposal_raw = json.dumps(
        proposal.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    candidate_sha256 = hashlib.sha256(proposal_raw.encode("utf-8")).hexdigest()
    receipt = CandidateTrialReceipt(
        config_sha256=_digest(config_raw),
        snapshot_sha256=_digest(snapshot_raw),
        candidate_id=candidate_id,
        candidate_sha256=candidate_sha256,
        source_pointer=source_selection.pointer,
        source_decision=source_selection.decision,
        source=source,
        target=target,
    )
    receipt_raw = _json_bytes(receipt.model_dump(mode="json"))
    run_dir.parent.mkdir(parents=True, exist_ok=True)
    run_dir.mkdir(exist_ok=False)
    directory_stat = run_dir.stat(follow_symlinks=False)
    directory_identity = (directory_stat.st_dev, directory_stat.st_ino)
    created_files: list[tuple[Path, tuple[int, int]]] = []
    try:
        for name, raw in (
            (CONFIG_NAME, config_raw),
            (SNAPSHOT_NAME, snapshot_raw),
            (RECEIPT_NAME, receipt_raw),
        ):
            path = run_dir / name
            created_files.append((path, _write_exclusive(path, raw)))
        directory_fd = os.open(run_dir, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except BaseException:
        for path, identity in reversed(created_files):
            _remove_created(path, identity)
        try:
            current = run_dir.lstat()
            if (current.st_dev, current.st_ino) == directory_identity and stat.S_ISDIR(
                current.st_mode
            ):
                run_dir.rmdir()
        except OSError:
            pass
        raise
    return FrozenSelection(
        config=frozen_config,
        artifacts=PreparedRunArtifacts(run_dir, directory_identity, created_files),
    )


def validate_frozen_selection(
    run_dir: Path, config: RunConfig, operation: object
) -> ActiveSelection | CandidateTrialReceipt | None:
    """只核验run本地文件；markerless历史run维持旧读取路径。"""
    if not isinstance(operation, dict) or SELECTION_MARKER not in operation:
        return None
    marker = operation[SELECTION_MARKER]
    if type(marker) is not int or marker != 1 or operation.get("mode") != "run":
        raise ValueError("knowledge_selection_marker_invalid")
    if not isinstance(config, (WorkArenaConfig, MiniWoBConfig)) or config.purpose not in {
        "workarena_oku_replay",
        "miniwob_oku_replay",
    }:
        raise ValueError("knowledge_selection_purpose_invalid")
    try:
        config_raw = _read_regular(run_dir / CONFIG_NAME)
        frozen_config = parse_run_config(config_raw)
        snapshot_raw = _read_regular(run_dir / SNAPSHOT_NAME)
        snapshot = KnowledgeVersion.model_validate_json(snapshot_raw)
        receipt_raw = _read_regular(run_dir / RECEIPT_NAME)
    except (OSError, ValueError, TypeError):
        raise ValueError("knowledge_selection_artifact_invalid") from None
    if frozen_config != config or config.knowledge.path != SNAPSHOT_NAME:
        raise ValueError("knowledge_selection_hash_mismatch")
    selection_mode = operation.get("knowledge_selection_mode", "active")
    if selection_mode == "candidate_trial":
        try:
            candidate_receipt = CandidateTrialReceipt.model_validate_json(receipt_raw)
        except (ValueError, TypeError):
            raise ValueError("candidate_trial_receipt_invalid") from None
        if (
            candidate_receipt.config_sha256 != _digest(config_raw)
            or candidate_receipt.snapshot_sha256 != _digest(snapshot_raw)
            or candidate_receipt.target != snapshot
            or candidate_receipt.source.purpose != config.purpose
            or candidate_receipt.source.scope_task != config.task_name
            or candidate_receipt.target.purpose != config.purpose
            or candidate_receipt.target.scope_task != config.task_name
            or (
                isinstance(config, WorkArenaConfig)
                and candidate_receipt.target.placement == "guard"
                and config.knowledge.enabled
                and max(config.guard_read_queries, config.rule_observation_queries) < 2
            )
        ):
            raise ValueError("candidate_trial_binding_invalid")
        return candidate_receipt
    if selection_mode != "active":
        raise ValueError("knowledge_selection_mode_invalid")
    try:
        active_receipt = KnowledgeSelectionReceipt.model_validate_json(receipt_raw)
    except (ValueError, TypeError):
        raise ValueError("knowledge_selection_receipt_invalid") from None
    if active_receipt.config_sha256 != _digest(
        config_raw
    ) or active_receipt.snapshot_sha256 != _digest(snapshot_raw):
        raise ValueError("knowledge_selection_hash_mismatch")
    selection = ActiveSelection(
        pointer=active_receipt.pointer,
        knowledge=snapshot,
        decision=active_receipt.decision,
    )
    if (
        selection.pointer.oku_id != snapshot.oku_id
        or snapshot.purpose != config.purpose
        or snapshot.scope_task != config.task_name
        or (
            selection.decision.request.action in {"activate", "retire"}
            and (
                selection.decision.request.basis != "research_validation"
                or selection.decision.request.validation_id is None
            )
        )
    ):
        raise ValueError("knowledge_selection_binding_invalid")
    return selection
