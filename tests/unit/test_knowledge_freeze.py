"""运行文件冻结与一次权威知识选择的离线验收。"""

import json
import sqlite3
import sys
from pathlib import Path

import pytest

from web_agent_governance.contracts import (
    KnowledgeConfig,
    KnowledgeVersion,
    SmokeConfig,
    WorkArenaConfig,
    WorkArenaFixedConfig,
    fixed_config_sha256,
)
from web_agent_governance.diagnosis_contracts import KnowledgeIdentity
from web_agent_governance.evidence.export import sha256_bytes, write_json
from web_agent_governance.evidence.governance import (
    create_candidate,
    decide,
    read_active,
    register_version,
)
from web_agent_governance.evidence.governance_contracts import (
    CandidateCreate,
    CandidateTrialReceipt,
    DecisionCreate,
)
from web_agent_governance.evidence.pair_index import import_pair
from web_agent_governance.evidence.research import (
    CandidateValidationCreate,
    ComparisonCreate,
    RunPair,
    create_comparison,
    validate_candidate,
)
from web_agent_governance.evidence.store import Store, StoreError, open_existing_store
from web_agent_governance.runtime.knowledge_freeze import (
    RECEIPT_NAME,
    SNAPSHOT_NAME,
    freeze_candidate_selection,
    freeze_selection,
    validate_frozen_selection,
)


def knowledge(content: str, *, version: int = 1, research: bool = False) -> KnowledgeVersion:
    return KnowledgeVersion(
        oku_id="offline-c2-freeze",
        version=version,
        content=content,
        content_sha256=sha256_bytes(content.encode()),
        purpose="workarena_oku_replay" if research else "engineering_smoke",
        scope_task=("workarena.servicenow.sort-asset-list" if research else "wkg.click-confirm"),
    )


def decision(
    action: str,
    operation_id: str,
    revision: int,
    *,
    candidate_id: str | None = None,
    target_version: int | None = None,
) -> DecisionCreate:
    return DecisionCreate(
        operation_id=operation_id,
        action=action,
        actor="offline-c2-fixture",
        reason="Mechanical lifecycle fixture only.",
        expected_revision=revision,
        candidate_id=candidate_id,
        target_version=target_version,
        basis={
            "initialize": "baseline_selection",
            "activate": "engineering_only",
            "reject": "withhold",
            "rollback": "restore",
        }[action],
    )


def candidate(
    source: KnowledgeVersion, content: str, pair_id: str | None = None
) -> CandidateCreate:
    return CandidateCreate.model_validate(
        {
            "draft": {
                "source": KnowledgeIdentity.from_version(source).model_dump(),
                "scope_task": source.scope_task,
                "target_content": content,
                "target_content_sha256": sha256_bytes(content.encode()),
                "rationales": [
                    {
                        "sentence_index": 0,
                        "reason_code": "offline_engineering_fixture",
                        "rationale": "Synthetic change to verify immutable selection mechanics.",
                        "evidence": [{"side": "treatment", "request_call_id": 1}],
                    }
                ],
            },
            "pair_id": pair_id,
        }
    )


def research_config() -> WorkArenaConfig:
    case = WorkArenaFixedConfig(
        goal='Sort the "assets" list by the following fields:\n - Asset tag (descending)',
        sort_fields=("asset_tag",),
    )
    return WorkArenaConfig(
        purpose="workarena_oku_replay",
        knowledge=KnowledgeConfig(enabled=False, path="pending-snapshot.json"),
        fixed_config=case,
        source_config_sha256="a" * 64,
        fixed_config_sha256=fixed_config_sha256(case),
        instance_host="https://workarenapublic25.service-now.com",
        instance_label="offline-c2",
    )


def connectivity_asset_tag_config() -> WorkArenaConfig:
    research = research_config()
    return WorkArenaConfig.model_validate(
        research.model_dump(mode="json")
        | {"purpose": "workarena_connectivity", "knowledge": KnowledgeConfig()}
    )


def connectivity_preflight_case(config: WorkArenaConfig) -> dict[str, object]:
    preflight_config = WorkArenaConfig.model_validate(
        config.model_dump(mode="json")
        | {"purpose": "workarena_connectivity", "knowledge": KnowledgeConfig()}
    )
    return {
        "instance_host": preflight_config.instance_host,
        "seed": preflight_config.seed,
        "fixed_config_sha256": preflight_config.fixed_config_sha256,
        "source_config_sha256": preflight_config.source_config_sha256,
    }


def active_research_store(path: Path) -> tuple[Store, KnowledgeVersion]:
    store = Store(path)
    source = knowledge("Research baseline instruction.", research=True)
    register_version(store, source)
    decide(
        store,
        source.oku_id,
        decision("initialize", "research-init", 0, target_version=source.version),
    )
    return store, source


def test_real_e2_initialize_activate_rollback_freezes_are_immutable(tmp_path):
    store = Store(tmp_path / "evidence")
    source_v1 = knowledge("Engineering baseline.")
    register_version(store, source_v1)
    decide(
        store,
        source_v1.oku_id,
        decision("initialize", "initialize-v1", 0, target_version=1),
    )

    config = SmokeConfig(knowledge=KnowledgeConfig(enabled=False))
    first_dir = tmp_path / "runs" / "initialize-v1"
    frozen_v1 = freeze_selection(
        first_dir, config, read_active(store, source_v1.oku_id), source_v1.oku_id
    )
    first_bytes = {
        name: (first_dir / name).read_bytes()
        for name in ("resolved_config.json", SNAPSHOT_NAME, RECEIPT_NAME)
    }
    first_receipt = json.loads(first_bytes[RECEIPT_NAME])
    assert frozen_v1.config.knowledge.path == SNAPSHOT_NAME
    assert frozen_v1.config.knowledge.enabled is False
    assert first_receipt["pointer"]["version"] == 1
    assert first_receipt["decision"]["request"]["action"] == "initialize"

    revised = "Engineering revised instruction."
    created = create_candidate(store, candidate(source_v1, revised))
    decide(
        store,
        source_v1.oku_id,
        decision("activate", "activate-v2", 1, candidate_id=created.candidate_id),
    )
    second_dir = tmp_path / "runs" / "activate-v2"
    freeze_selection(second_dir, config, read_active(store, source_v1.oku_id), source_v1.oku_id)
    second_receipt = json.loads((second_dir / RECEIPT_NAME).read_bytes())
    assert second_receipt["pointer"]["version"] == 2
    assert second_receipt["decision"]["request"]["action"] == "activate"

    decide(
        store,
        source_v1.oku_id,
        decision("rollback", "rollback-v1", 2, target_version=1),
    )
    third_dir = tmp_path / "runs" / "rollback-v1"
    freeze_selection(third_dir, config, read_active(store, source_v1.oku_id), source_v1.oku_id)
    third_receipt = json.loads((third_dir / RECEIPT_NAME).read_bytes())
    assert third_receipt["pointer"]["version"] == 1
    assert third_receipt["pointer"]["revision"] == 3
    assert third_receipt["decision"]["request"]["action"] == "rollback"
    assert {
        name: (first_dir / name).read_bytes()
        for name in ("resolved_config.json", SNAPSHOT_NAME, RECEIPT_NAME)
    } == first_bytes


def test_research_k_off_freezes_baseline_and_refuses_research_activation(tmp_path):
    store, source = active_research_store(tmp_path / "evidence")
    config = research_config()
    run_dir = tmp_path / "runs" / "research-k-off"
    frozen = freeze_selection(run_dir, config, read_active(store, source.oku_id), source.oku_id)
    assert frozen.config.purpose == "workarena_oku_replay"
    assert frozen.config.knowledge.enabled is False
    assert frozen.config.knowledge.path == SNAPSHOT_NAME
    snapshot = KnowledgeVersion.model_validate_json((run_dir / SNAPSHOT_NAME).read_bytes())
    receipt = json.loads((run_dir / RECEIPT_NAME).read_bytes())
    assert snapshot == source
    assert receipt["pointer"]["revision"] == 1
    assert receipt["decision"]["request"]["action"] == "initialize"

    pair_id = import_pair(
        store,
        Path("docs/evidence/asset-sort-pair-result.json"),
        Path("docs/evidence/asset-sort-pair-provenance.json"),
    )
    attempted = candidate(source, "Unvalidated research candidate.", pair_id)
    created = create_candidate(store, attempted)
    with pytest.raises(StoreError) as error:
        decide(
            store,
            source.oku_id,
            decision("activate", "research-activate", 1, candidate_id=created.candidate_id),
        )
    assert error.value.code == "research_validation_required"
    assert read_active(store, source.oku_id).knowledge == source


def test_candidate_trial_freezes_pending_candidate_without_changing_active(tmp_path):
    store, source = active_research_store(tmp_path / "evidence")
    pair_id = import_pair(
        store,
        Path("docs/evidence/asset-sort-pair-result.json"),
        Path("docs/evidence/asset-sort-pair-provenance.json"),
    )
    target_content = "Candidate target remains pending during its isolated trial."
    pending = create_candidate(store, candidate(source, target_content, pair_id))
    config = WorkArenaConfig.model_validate(
        research_config().model_dump(mode="json")
        | {"knowledge": KnowledgeConfig(enabled=True, path="pending-snapshot.json")}
    )
    run_dir = tmp_path / "runs" / "candidate-trial"

    frozen = freeze_candidate_selection(run_dir, config, store, pending.candidate_id, source.oku_id)
    receipt = validate_frozen_selection(
        run_dir,
        frozen.config,
        {
            "mode": "run",
            "knowledge_selection_schema": 1,
            "knowledge_selection_mode": "candidate_trial",
        },
    )

    assert isinstance(receipt, CandidateTrialReceipt)
    assert receipt.candidate_id == pending.candidate_id
    assert receipt.source == source
    assert receipt.target.content == target_content
    assert frozen.config.knowledge.enabled is True
    assert (
        KnowledgeVersion.model_validate_json((run_dir / SNAPSHOT_NAME).read_bytes())
        == receipt.target
    )
    assert read_active(store, source.oku_id).knowledge == source


def test_unverified_candidate_validation_cannot_activate_research_knowledge(tmp_path):
    store, source = active_research_store(tmp_path / "evidence")
    pair_id = import_pair(
        store,
        Path("docs/evidence/asset-sort-pair-result.json"),
        Path("docs/evidence/asset-sort-pair-provenance.json"),
    )
    pending = create_candidate(store, candidate(source, "Candidate target.", pair_id))
    comparison = create_comparison(
        store,
        ComparisonCreate(
            protocol_id="offline-unverified-candidate",
            comparison_type="version",
            candidate_id=pending.candidate_id,
            pairs=[
                RunPair(
                    pair_key="case-1",
                    control_run_id="missing-control",
                    treatment_run_id="missing-treatment",
                )
            ],
        ),
    )
    validation = validate_candidate(
        store,
        CandidateValidationCreate(
            candidate_id=pending.candidate_id,
            comparison_ids=[comparison.result.comparison_id],
        ),
    )

    assert comparison.result.causal_isolation == "unverified"
    assert comparison.result.causal_effect == "unknown"
    assert validation.receipt.status == "insufficient_evidence"
    with pytest.raises(StoreError) as error:
        decide(
            store,
            source.oku_id,
            DecisionCreate(
                operation_id="unverified-candidate-activate",
                action="activate",
                actor="offline-c2-fixture",
                reason="Insufficient evidence must not activate research knowledge.",
                expected_revision=1,
                candidate_id=pending.candidate_id,
                basis="research_validation",
                validation_id=validation.receipt.validation_id,
            ),
        )
    assert error.value.code == "research_validation_required"
    assert read_active(store, source.oku_id).knowledge == source


def test_scope_mismatch_preexisting_run_and_partial_freeze_fail_closed(tmp_path, monkeypatch):
    store = Store(tmp_path / "evidence")
    source = knowledge("Engineering baseline.")
    register_version(store, source)
    decide(store, source.oku_id, decision("initialize", "init", 0, target_version=1))
    selection = read_active(store, source.oku_id)
    config = SmokeConfig()

    wrong_dir = tmp_path / "wrong-scope"
    with pytest.raises(ValueError, match="active_selection_scope_mismatch"):
        freeze_selection(wrong_dir, config, selection, "different-oku")
    assert not wrong_dir.exists()

    existing = tmp_path / "existing"
    existing.mkdir()
    sentinel = existing / "keep.txt"
    sentinel.write_text("existing content")
    with pytest.raises(FileExistsError):
        freeze_selection(existing, config, selection, source.oku_id)
    assert sentinel.read_text() == "existing content"

    import web_agent_governance.runtime.knowledge_freeze as freeze

    original_write = freeze._write_exclusive
    count = 0

    def fail_second_write(path: Path, raw: bytes) -> tuple[int, int]:
        nonlocal count
        count += 1
        if count == 2:
            raise OSError("injected partial freeze failure")
        return original_write(path, raw)

    monkeypatch.setattr(freeze, "_write_exclusive", fail_second_write)
    partial = tmp_path / "partial"
    with pytest.raises(OSError, match="injected partial"):
        freeze_selection(partial, config, selection, source.oku_id)
    assert not partial.exists()


def test_directory_fsync_failure_removes_partial_freeze(tmp_path, monkeypatch):
    store = Store(tmp_path / "evidence")
    source = knowledge("Engineering baseline.")
    register_version(store, source)
    decide(
        store,
        source.oku_id,
        decision("initialize", "fsync-init", 0, target_version=1),
    )
    selection = read_active(store, source.oku_id)
    import web_agent_governance.runtime.knowledge_freeze as freeze

    original_fsync = freeze.os.fsync
    calls = 0

    def fail_directory_fsync(fd: int) -> None:
        nonlocal calls
        calls += 1
        if calls == 4:
            raise OSError("injected directory fsync failure")
        original_fsync(fd)

    monkeypatch.setattr(freeze.os, "fsync", fail_directory_fsync)
    run_dir = tmp_path / "fsync-failure"
    with pytest.raises(OSError, match="injected directory fsync failure"):
        freeze_selection(run_dir, SmokeConfig(), selection, source.oku_id)
    assert calls == 4
    assert not run_dir.exists()


def test_explicit_evidence_preflight_does_not_create_missing_store(tmp_path):
    missing = tmp_path / "does-not-exist" / "evidence"
    with pytest.raises(StoreError) as error:
        open_existing_store(missing)
    assert error.value.code == "data_store_unavailable"
    assert not missing.exists()
    assert not missing.parent.exists()


@pytest.mark.parametrize("invalid_schema", ["empty", "unrelated"])
def test_existing_non_e2_database_is_rejected_without_mutating_bytes(tmp_path, invalid_schema):
    root = tmp_path / "evidence"
    root.mkdir()
    index_path = root / "index.sqlite3"
    if invalid_schema == "empty":
        index_path.touch()
    else:
        with sqlite3.connect(index_path) as db:
            db.execute("CREATE TABLE unrelated (value TEXT)")
    original_bytes = index_path.read_bytes()

    with pytest.raises(StoreError) as error:
        open_existing_store(root)

    assert error.value.code == "data_store_unavailable"
    assert index_path.read_bytes() == original_bytes


def test_existing_current_e2_database_passes_read_only_preflight(tmp_path):
    root = tmp_path / "evidence"
    Store(root)

    existing = open_existing_store(root)

    assert existing.root == root.resolve()


@pytest.mark.parametrize(
    "damage",
    [
        "pointer_version",
        "pointer_hash",
        "pointer_decision_id",
        "pointer_revision",
        "decision_selected_version",
        "decision_revision",
        "snapshot_hash",
        "snapshot_purpose",
        "snapshot_scope",
        "config_purpose",
    ],
)
def test_freeze_rejects_pointer_decision_hash_purpose_and_revision_mismatches(tmp_path, damage):
    store, source = active_research_store(tmp_path / "evidence")
    selection = read_active(store, source.oku_id)
    pointer = selection.pointer
    decision_view = selection.decision
    snapshot = selection.knowledge
    config = research_config()

    if damage == "pointer_version":
        pointer = pointer.model_copy(update={"version": pointer.version + 1})
    elif damage == "pointer_hash":
        pointer = pointer.model_copy(update={"content_sha256": "0" * 64})
    elif damage == "pointer_decision_id":
        pointer = pointer.model_copy(update={"decision_id": "00000000-0000-4000-8000-000000000099"})
    elif damage == "pointer_revision":
        pointer = pointer.model_copy(update={"revision": pointer.revision + 1})
    elif damage == "decision_selected_version":
        decision_view = decision_view.model_copy(
            update={"selected_version": selection.pointer.version + 1}
        )
    elif damage == "decision_revision":
        decision_view = decision_view.model_copy(
            update={"resulting_revision": selection.pointer.revision + 1}
        )
    elif damage == "snapshot_hash":
        snapshot = snapshot.model_copy(update={"content_sha256": "0" * 64})
    elif damage == "snapshot_purpose":
        snapshot = snapshot.model_copy(update={"purpose": "engineering_smoke"})
    elif damage == "snapshot_scope":
        snapshot = snapshot.model_copy(update={"scope_task": "wkg.click-confirm"})
    else:
        config = SmokeConfig()

    damaged = selection.model_copy(
        update={"pointer": pointer, "decision": decision_view, "knowledge": snapshot}
    )
    target = tmp_path / "must-not-freeze"
    with pytest.raises(ValueError):
        freeze_selection(target, config, damaged, source.oku_id)
    assert not target.exists()


def test_stale_selection_freezes_its_original_version_after_active_changes(tmp_path):
    store = Store(tmp_path / "evidence")
    source = knowledge("Engineering baseline.")
    register_version(store, source)
    decide(
        store,
        source.oku_id,
        decision("initialize", "stale-selection-init", 0, target_version=1),
    )
    stale_selection = read_active(store, source.oku_id)

    created = create_candidate(store, candidate(source, "Engineering revised instruction."))
    decide(
        store,
        source.oku_id,
        decision("activate", "stale-selection-activate-v2", 1, candidate_id=created.candidate_id),
    )
    assert read_active(store, source.oku_id).pointer.version == 2
    run_dir = tmp_path / "runs" / "stale-selection"
    freeze_selection(run_dir, SmokeConfig(), stale_selection, source.oku_id)
    receipt = json.loads((run_dir / RECEIPT_NAME).read_bytes())
    frozen = KnowledgeVersion.model_validate_json((run_dir / SNAPSHOT_NAME).read_bytes())
    assert receipt["pointer"]["version"] == 1
    assert receipt["pointer"]["revision"] == 1
    assert frozen == source
    assert read_active(store, source.oku_id).pointer.version == 2


@pytest.mark.parametrize(
    "operation_state",
    [
        "missing",
        "operation_not_dict",
        "marker_stripped",
        "operation_and_sidecar_removed",
        "invalid_marker",
        "invalid_mode",
    ],
)
def test_research_runner_requires_selection_marker_before_agentlab_import(
    tmp_path, monkeypatch, operation_state
):
    import builtins

    from web_agent_governance.runtime import runner

    evidence, source = active_research_store(tmp_path / "evidence")
    config = research_config()
    run_dir = tmp_path / "research-run"
    frozen = freeze_selection(run_dir, config, read_active(evidence, source.oku_id), source.oku_id)
    assert frozen.config.purpose == "workarena_oku_replay"
    assert (run_dir / SNAPSHOT_NAME).is_file()
    assert (run_dir / RECEIPT_NAME).is_file()
    if operation_state == "operation_not_dict":
        (run_dir / "operation.json").write_text("[]\n")
    elif operation_state == "marker_stripped":
        write_json(run_dir / "operation.json", {"mode": "run"})
    elif operation_state == "operation_and_sidecar_removed":
        (run_dir / SNAPSHOT_NAME).unlink()
        (run_dir / RECEIPT_NAME).unlink()
    elif operation_state == "invalid_marker":
        write_json(run_dir / "operation.json", {"mode": "run", "knowledge_selection_schema": 2})
    elif operation_state == "invalid_mode":
        write_json(run_dir / "operation.json", {"mode": "check", "knowledge_selection_schema": 1})

    original_import = builtins.__import__
    agentlab_imports = []

    def reject_agentlab_import(name, *args, **kwargs):
        if name == "agentlab" or name.startswith("agentlab."):
            agentlab_imports.append(name)
            raise AssertionError("AgentLab import must follow research selection validation")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", reject_agentlab_import)
    expected_error = (
        "knowledge_selection_marker_invalid"
        if operation_state in {"invalid_marker", "invalid_mode"}
        else "knowledge_selection_marker_required"
    )
    with pytest.raises(ValueError, match=expected_error):
        runner.run(run_dir)
    assert agentlab_imports == []


def test_asset_tag_connectivity_check_is_allowed_but_model_run_is_blocked(
    tmp_path, monkeypatch, capsys
):
    from web_agent_governance import cli
    from web_agent_governance.runtime import workarena

    config = connectivity_asset_tag_config()
    actual_workarena_cli = workarena.workarena_cli
    config_path = tmp_path / "connectivity-asset-tag.json"
    config_path.write_text(config.model_dump_json())
    checked: dict[str, object] = {}

    def offline_check(received_config, mode, root, **kwargs):
        checked.update(config=received_config, mode=mode, root=root, kwargs=kwargs)
        return 0

    monkeypatch.setattr(workarena, "DEFAULT_ROOT", tmp_path / "workarena")
    monkeypatch.setattr(workarena, "workarena_cli", offline_check)
    monkeypatch.setattr(cli, "load_dotenv", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        cli,
        "model_route",
        lambda *_args: ("deepseek", "https://api.deepseek.com", "DEEPSEEK_API_KEY"),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["wkg", "workarena-check", "--allow-instance", "--config", str(config_path)],
    )
    assert cli.main() == 0
    assert checked["config"].fixed_config == config.fixed_config
    assert checked["mode"] == "check"

    monkeypatch.setattr(
        cli,
        "model_route",
        lambda *_args: pytest.fail("model key routing must not run for this blocked command"),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "wkg",
            "workarena-run",
            "--allow-instance",
            "--allow-api",
            "--config",
            str(config_path),
        ],
    )
    with pytest.raises(SystemExit):
        cli.main()
    assert "preflight-only" in capsys.readouterr().err

    monkeypatch.setattr(
        workarena,
        "credentials",
        lambda *_args: pytest.fail("credentials must not be read for this blocked command"),
    )
    with pytest.raises(workarena.WorkArenaError, match="asset_tag_connectivity_is_preflight_only"):
        actual_workarena_cli(config, "run", tmp_path / "direct-run")


def test_asset_tag_connectivity_check_writes_research_matching_preflight_offline(
    tmp_path, monkeypatch
):
    from web_agent_governance.contracts import ArtifactRef, CleanupEvidence, EnvironmentEvidence
    from web_agent_governance.runtime import supervisor, workarena
    from web_agent_governance.runtime.workarena_resources import load_ledger, save_ledger

    config = connectivity_asset_tag_config()
    expected_case = connectivity_preflight_case(research_config())
    root = tmp_path / "workarena"
    monkeypatch.setattr(workarena, "DEFAULT_ROOT", root)
    monkeypatch.setattr(
        workarena,
        "credentials",
        lambda _config: (config.instance_host, ("offline", "unused")),
    )
    monkeypatch.setattr(workarena, "environment_update", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        "web_agent_governance.provenance.provenance", lambda *_args, **_kwargs: None
    )
    check_ids = iter((1, 2))

    def freeze(run_dir, received_config):
        evidence = EnvironmentEvidence(
            run_id=run_dir.name,
            canonical_task_id=received_config.task_name,
            adapter_id=workarena.ADAPTER_ID,
            seed=received_config.seed,
            fixed_config=received_config.fixed_config,
            fixed_config_sha256=received_config.fixed_config_sha256,
            source_config_sha256=received_config.source_config_sha256,
            instance_host=received_config.instance_host,
            instance_label=received_config.instance_label,
            workarena_version="0.5.3",
            source_files={
                name: ArtifactRef(path=f"{name}.json", sha256=received_config.source_config_sha256)
                for name in ("task_config", "task_evaluator", "task_base", "instance")
            },
            setup_status="completed",
            cleanup_status="remote_cleanup_unknown",
            initially_solved=False,
            goal=received_config.fixed_config.goal,
            initial_sort=["asset_tag", "asc"],
        )
        write_json(run_dir / "environment-evidence.json", evidence.model_dump(mode="json"))
        return evidence

    def execute(run_dir, control, attempt, _owner, _wall, **_kwargs):
        ledger_path = Path(json.loads((run_dir / "operation.json").read_bytes())["ledger_path"])
        ledger = load_ledger(ledger_path)
        check_id = next(check_ids)
        nonce = f"00000000-0000-4000-8000-{check_id:012x}"
        ledger.state = "own_user_recorded"
        ledger.create_attempted = True
        ledger.user_sysid = f"{check_id:032x}"
        ledger.nonce = nonce
        save_ledger(ledger_path, ledger)
        write_json(
            control,
            {
                "run_id": run_dir.name,
                "attempt_id": attempt,
                "nonce": nonce,
                "stopped": True,
            },
        )
        write_json(run_dir / "check-result.json", {"status": "initialized", "model_calls": 0})
        return supervisor.ExecutionOutcome(0, True, None)

    def cleanup(run_dir, _config, _control, _data_root, _ledger_path, *_args):
        result = CleanupEvidence(
            run_id=run_dir.name,
            instance_host=config.instance_host,
            status="resource_cleanup_confirmed",
            reason="offline_fixture",
            process_stopped=True,
            user_absent=True,
            roles_empty=True,
            preferences_empty=True,
        )
        write_json(run_dir / "cleanup-summary.json", result.model_dump(mode="json"))
        return result

    monkeypatch.setattr(workarena, "freeze_environment", freeze)
    monkeypatch.setattr(supervisor, "execute", execute)
    monkeypatch.setattr(workarena, "supervised_cleanup", cleanup)

    assert workarena.workarena_cli(config, "check", root, rounds=2) == 0

    preflight = json.loads((root / "control" / "preflight.json").read_bytes())
    assert preflight["status"] == "consistent"
    assert preflight["case"] == expected_case
    assert len(preflight["checks"]) == 2


def test_research_run_reads_active_once_and_freezes_before_execute(tmp_path, monkeypatch):
    from web_agent_governance.evidence import governance
    from web_agent_governance.runtime import supervisor, workarena

    evidence, source = active_research_store(tmp_path / "evidence")
    config = research_config()
    root = tmp_path / "workarena"
    monkeypatch.setattr(workarena, "DEFAULT_ROOT", root)
    (root / "control").mkdir(parents=True)
    write_json(
        root / "control" / "preflight.json",
        {"status": "consistent", "case": connectivity_preflight_case(config)},
    )
    monkeypatch.setattr(
        workarena,
        "credentials",
        lambda _config: (config.instance_host, ("offline", "unused")),
    )
    monkeypatch.setattr(workarena, "freeze_environment", lambda _run_dir, _config: None)
    monkeypatch.setattr(workarena, "environment_update", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        "web_agent_governance.provenance.provenance", lambda *_args, **_kwargs: None
    )

    read_count = 0
    original_read_active = governance.read_active

    def counted_read_active(store: Store, oku_id: str):
        nonlocal read_count
        read_count += 1
        return original_read_active(store, oku_id)

    monkeypatch.setattr(governance, "read_active", counted_read_active)
    executed: list[Path] = []

    def stop_before_worker(run_dir: Path, *_args, **_kwargs):
        executed.append(run_dir)
        frozen = json.loads((run_dir / "resolved_config.json").read_bytes())
        operation = json.loads((run_dir / "operation.json").read_bytes())
        receipt = json.loads((run_dir / RECEIPT_NAME).read_bytes())
        assert frozen["knowledge"]["path"] == SNAPSHOT_NAME
        assert (
            KnowledgeVersion.model_validate_json((run_dir / SNAPSHOT_NAME).read_bytes()).oku_id
            == source.oku_id
        )
        assert operation["knowledge_selection_schema"] == 1
        assert receipt["pointer"]["revision"] == 1
        # 只有「明确的停止未确认」信号才归入 runtime_stop_unconfirmed；
        # 泛化的 worker 崩溃已按基础设施失败单独分流并触发 fail_batch。
        raise workarena.WorkArenaError("runtime_stop_unconfirmed")

    monkeypatch.setattr(supervisor, "execute", stop_before_worker)
    with pytest.raises(workarena.WorkArenaError, match="runtime_stop_unconfirmed"):
        workarena.workarena_cli(
            config,
            "run",
            root,
            evidence_store=evidence,
            oku_id=source.oku_id,
        )
    assert read_count == 1
    assert len(executed) == 1


def test_post_freeze_preparation_failure_removes_owned_run_and_ledger(tmp_path, monkeypatch):
    from web_agent_governance.runtime import supervisor, workarena

    evidence, source = active_research_store(tmp_path / "evidence")
    config = research_config()
    root = tmp_path / "workarena"
    monkeypatch.setattr(workarena, "DEFAULT_ROOT", root)
    (root / "control").mkdir(parents=True)
    write_json(
        root / "control" / "preflight.json",
        {"status": "consistent", "case": connectivity_preflight_case(config)},
    )
    monkeypatch.setattr(
        workarena,
        "credentials",
        lambda _config: (config.instance_host, ("offline", "unused")),
    )
    monkeypatch.setattr(workarena, "freeze_environment", lambda *_args: None)
    monkeypatch.setattr(
        "web_agent_governance.provenance.provenance",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("preparation failure")),
    )
    monkeypatch.setattr(
        supervisor,
        "execute",
        lambda *_args: pytest.fail("worker must not start after preparation failure"),
    )

    with pytest.raises(workarena.WorkArenaError, match="run_preparation_failed"):
        workarena.workarena_cli(
            config,
            "run",
            root,
            evidence_store=evidence,
            oku_id=source.oku_id,
        )
    assert list((root / "runs").iterdir()) == []
    assert list((root / "control").glob("*.ledger.json")) == []
    assert list((root / "control").glob("*.ledger.json.tmp*")) == []


def test_post_freeze_cleanup_preserves_replaced_inode(tmp_path, monkeypatch):
    from web_agent_governance.runtime import workarena

    evidence, source = active_research_store(tmp_path / "evidence")
    config = research_config()
    root = tmp_path / "workarena"
    monkeypatch.setattr(workarena, "DEFAULT_ROOT", root)
    (root / "control").mkdir(parents=True)
    write_json(
        root / "control" / "preflight.json",
        {"status": "consistent", "case": connectivity_preflight_case(config)},
    )
    monkeypatch.setattr(
        workarena,
        "credentials",
        lambda _config: (config.instance_host, ("offline", "unused")),
    )
    monkeypatch.setattr(workarena, "freeze_environment", lambda *_args: None)
    replacement_paths: list[Path] = []

    def replace_snapshot_then_fail(run_dir, **_kwargs):
        snapshot = run_dir / SNAPSHOT_NAME
        replacement = run_dir / "replacement.tmp"
        replacement.write_bytes(b"replacement must survive cleanup\n")
        replacement_paths.append(snapshot)
        import os

        os.replace(replacement, snapshot)
        raise RuntimeError("replacement failure")

    monkeypatch.setattr("web_agent_governance.provenance.provenance", replace_snapshot_then_fail)
    with pytest.raises(workarena.WorkArenaError, match="run_preparation_failed"):
        workarena.workarena_cli(
            config,
            "run",
            root,
            evidence_store=evidence,
            oku_id=source.oku_id,
        )
    assert len(replacement_paths) == 1
    assert replacement_paths[0].read_bytes() == b"replacement must survive cleanup\n"
    assert replacement_paths[0].parent.exists()


@pytest.mark.parametrize(
    "command,config_purpose,extra,expected",
    [
        (
            "workarena-check",
            "workarena_oku_replay",
            ["--oku-id", "x"],
            "do not accept evidence selection",
        ),
        (
            "workarena-config-probe",
            "workarena_oku_replay",
            [],
            "require workarena-check or workarena-run",
        ),
        (
            "workarena-run",
            "workarena_oku_replay",
            ["--allow-api"],
            "--evidence-data-root and --oku-id",
        ),
        (
            "workarena-run",
            "workarena_oku_replay",
            ["--allow-api", "--evidence-data-root", "/tmp/evidence", "--oku-id", "  "],
            "--evidence-data-root and --oku-id",
        ),
        (
            "workarena-run",
            "workarena_connectivity",
            ["--allow-api", "--evidence-data-root", "/tmp/evidence", "--oku-id", "x"],
            "require workarena_oku_replay",
        ),
    ],
)
def test_cli_rejects_research_or_evidence_arguments_outside_allowed_run(
    tmp_path, monkeypatch, capsys, command, config_purpose, extra, expected
):
    from web_agent_governance.cli import main

    case = (
        WorkArenaFixedConfig(
            goal='Sort the "assets" list by the following fields:\n - Asset tag (descending)',
            sort_fields=("asset_tag",),
        )
        if config_purpose == "workarena_oku_replay"
        else WorkArenaFixedConfig()
    )
    config = WorkArenaConfig(
        purpose=config_purpose,
        knowledge=(
            KnowledgeConfig(enabled=False, path="snapshot.json")
            if config_purpose == "workarena_oku_replay"
            else KnowledgeConfig()
        ),
        fixed_config=case,
        source_config_sha256="a" * 64,
        fixed_config_sha256=fixed_config_sha256(case),
        instance_host="https://workarenapublic25.service-now.com",
        instance_label="offline-cli",
    )
    config_path = tmp_path / "config.json"
    config_path.write_text(config.model_dump_json())
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "wkg",
            command,
            "--allow-instance",
            "--config",
            str(config_path),
            *extra,
        ],
    )
    with pytest.raises(SystemExit):
        main()
    # parser error prints one stable, explicit reason without contacting services.
    assert expected in capsys.readouterr().err
