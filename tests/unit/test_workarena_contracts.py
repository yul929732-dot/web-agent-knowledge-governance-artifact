"""无网络验证有限case、冻结来源、版本分派与SQL前拒绝。"""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from web_agent_governance.contracts import (
    CleanupEvidence,
    EnvironmentEvidence,
    EpisodeV2,
    KnowledgeConfig,
    KnowledgeVersion,
    ModelConfig,
    WorkArenaConfig,
    WorkArenaFixedConfig,
    fixed_config_sha256,
    parse_episode,
    parse_run_config,
)
from web_agent_governance.evidence.export import (
    artifact_ref,
    publish_episode,
    read_back,
    sha256_bytes,
    write_json,
)
from web_agent_governance.evidence.governance import decide, read_active, register_version
from web_agent_governance.evidence.governance_contracts import DecisionCreate
from web_agent_governance.evidence.publication import import_run
from web_agent_governance.evidence.store import Store, StoreError
from web_agent_governance.runtime.knowledge_freeze import RECEIPT_NAME, freeze_selection


def make_workarena_run(
    root: Path, *, research: bool = False, research_enabled: bool = False, batch: bool = False
) -> EpisodeV2:
    case = (
        WorkArenaFixedConfig(
            goal='Sort the "assets" list by the following fields:\n - Asset tag (descending)',
            sort_fields=("asset_tag",),
        )
        if research
        else WorkArenaFixedConfig()
    )
    root.parent.mkdir(parents=True, exist_ok=True)
    source_config_raw = json.dumps([case.model_dump(mode="json")]).encode()
    cfg = WorkArenaConfig(
        purpose="workarena_oku_replay" if research else "workarena_connectivity",
        knowledge=(
            KnowledgeConfig(enabled=research_enabled, path="pending-snapshot.json")
            if research
            else KnowledgeConfig()
        ),
        fixed_config=case,
        model=ModelConfig(max_calls=36 if batch else 8),
        max_steps=18 if batch else 8,
        source_config_sha256=sha256_bytes(source_config_raw),
        fixed_config_sha256=fixed_config_sha256(case),
        instance_host="https://workarenapublic25.service-now.com",
        instance_label="offline",
    )
    if research:
        store = Store(root.parent / "evidence")
        content = "Synthetic research baseline for C2 read-back validation."
        knowledge = KnowledgeVersion(
            oku_id="offline-c2-readback",
            version=1,
            purpose="workarena_oku_replay",
            scope_task=cfg.task_name,
            content=content,
            content_sha256=sha256_bytes(content.encode()),
        )
        register_version(store, knowledge)
        decide(
            store,
            knowledge.oku_id,
            DecisionCreate(
                operation_id="readback-init",
                action="initialize",
                actor="offline-fixture",
                reason="Mechanical read-back validation only.",
                expected_revision=0,
                target_version=1,
                basis="baseline_selection",
            ),
        )
        frozen = freeze_selection(root, cfg, read_active(store, knowledge.oku_id), knowledge.oku_id)
        cfg = frozen.config
        write_json(
            root / "operation.json",
            {"mode": "run", "knowledge_selection_schema": 1},
        )
    else:
        root.mkdir(exist_ok=True)
        write_json(root / "resolved_config.json", cfg.model_dump(mode="json"))
    for filename in ("task_evaluator", "task_base", "instance"):
        path = root / "frozen-sources" / (filename + ".py")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# offline fixture source\n")
    source = root / "frozen-sources" / "task.json"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(source_config_raw)
    write_json(
        root / "compatibility.json",
        dict(
            time="2026-10-13T00:00:00Z",
            commit=None,
            dirty=None,
            purpose=cfg.purpose,
            packages={"browsergym-workarena": "0.5.3"},
        ),
    )
    write_json(
        root / "worker-result.json",
        dict(
            status="budget_exceeded",
            evaluation=dict(reward=0, terminated=False, truncated=True, steps=1),
            browser_version="offline-browser",
        ),
    )
    write_json(
        root / "upstream" / "offline" / "summary_info.json",
        dict(
            cum_reward=0,
            n_steps=1,
            terminated=False,
            truncated=True,
        ),
    )
    write_json(
        root / "task-summary.json",
        dict(
            source=artifact_ref(
                root, root / "upstream" / "offline" / "summary_info.json"
            ).model_dump(),
            reward=0,
            steps=1,
            terminated=False,
            truncated=True,
        ),
    )
    cleanup = CleanupEvidence(
        run_id=root.name,
        instance_host=cfg.instance_host,
        status="remote_cleanup_unknown",
        reason="offline_no_remote_probe",
        process_stopped=True,
    )
    environment = EnvironmentEvidence(
        run_id=root.name,
        canonical_task_id=cfg.task_name,
        adapter_id="offline-adapter",
        seed=cfg.seed,
        fixed_config=case,
        fixed_config_sha256=cfg.fixed_config_sha256,
        source_config_sha256=cfg.source_config_sha256,
        instance_host=cfg.instance_host,
        instance_label=cfg.instance_label,
        workarena_version="0.5.3",
        source_files={
            "task_config": artifact_ref(root, source),
            **{
                name: artifact_ref(root, root / "frozen-sources" / (name + ".py"))
                for name in ("task_evaluator", "task_base", "instance")
            },
        },
        browser_version="offline-browser",
        setup_status="unknown",
        cleanup_status=cleanup.status,
    )
    write_json(root / "environment-evidence.json", environment.model_dump(mode="json"))
    write_json(root / "cleanup-summary.json", cleanup.model_dump(mode="json"))
    episode = publish_episode(root)
    assert isinstance(episode, EpisodeV2)
    return episode


def test_finite_case_and_purpose_dispatch(tmp_path):
    make_workarena_run(tmp_path / "run")
    data = json.loads((tmp_path / "run" / "resolved_config.json").read_bytes())
    assert isinstance(parse_run_config(data), WorkArenaConfig)
    assert parse_run_config({}).purpose == "engineering_smoke"
    for change in (
        {"purpose": "other"},
        {"seed": 1},
        {"max_steps": 31},
        {"knowledge": {"enabled": False, "path": "secret.json"}},
        {"instance_host": "https://workarenapublic25.service-now.com/?password=sentinel"},
        {"fixed_config_sha256": "0" * 64},
        {"task_name": "workarena.servicenow.other"},
        {"password": "sentinel"},
    ):
        with pytest.raises(ValueError):
            parse_run_config({**data, **change})
    assert (
        parse_run_config(
            {**data, "instance_host": "https://enterprise.service-now.com"}
        ).instance_host
        == "https://enterprise.service-now.com"
    )
    for bad in (
        "http://enterprise.service-now.com",
        "https://evil.example.com",
    ):
        with pytest.raises(ValueError):
            parse_run_config({**data, "instance_host": bad})


def test_v2_readback_preserves_cleanup_unknown(tmp_path):
    root = tmp_path / "run"
    episode = make_workarena_run(root)
    assert episode.integrity.status == "valid"
    assert read_back(root) == episode
    assert not (root / "operation.json").exists()
    assert not (root / RECEIPT_NAME).exists()
    assert episode.cleanup.status == "remote_cleanup_unknown"
    assert episode.status == "budget_exceeded"
    assert episode.conformance == episode.causal_effect == "unknown"
    assert episode.cost_usd is None


def test_markerless_legacy_research_readback_remains_compatible(tmp_path):
    root = tmp_path / "legacy-research"
    make_workarena_run(root, research=True)
    (root / "operation.json").unlink()
    (root / RECEIPT_NAME).unlink()

    episode = publish_episode(root)
    checked = read_back(root)

    assert episode.purpose == "workarena_oku_replay"
    assert checked == episode
    assert checked.integrity.status == "valid"
    # 兼容核对：causal_effect 枚举按已登记证据放宽后，历史冻结产物仍以默认值
    # 读回，不把「未验证配对」改写成任何因果结论；v1/v2 契约保持可读。
    assert checked.causal_effect == "unknown"
    assert checked.conformance == "unknown"


@pytest.mark.parametrize(
    "damage",
    [
        "missing_receipt",
        "receipt_hash",
        "snapshot_hash",
        "receipt_snapshot_binding",
        "marker",
    ],
)
def test_marked_c2_readback_requires_exact_sidecar_and_hashes(tmp_path, damage):
    root = tmp_path / "marked-run"
    episode = make_workarena_run(root, research=True)
    assert episode.integrity.status == "valid"
    assert any(ref.path == RECEIPT_NAME for ref in episode.artifact_manifest)
    if damage == "missing_receipt":
        (root / RECEIPT_NAME).unlink()
    elif damage == "receipt_hash":
        (root / RECEIPT_NAME).write_text("{}\n")
    elif damage == "snapshot_hash":
        snapshot_path = root / "knowledge-snapshot.json"
        snapshot_path.write_bytes(snapshot_path.read_bytes() + b" ")
    elif damage == "receipt_snapshot_binding":
        receipt_path = root / RECEIPT_NAME
        receipt = json.loads(receipt_path.read_bytes())
        receipt["snapshot_sha256"] = "0" * 64
        receipt_raw = (json.dumps(receipt, ensure_ascii=False, indent=2) + "\n").encode()
        receipt_path.write_bytes(receipt_raw)
        episode_path = root / "episode.json"
        episode_data = json.loads(episode_path.read_bytes())
        for reference in episode_data["artifact_manifest"]:
            if reference["path"] == RECEIPT_NAME:
                reference["sha256"] = sha256_bytes(receipt_raw)
        write_json(episode_path, episode_data)
    else:
        operation_path = root / "operation.json"
        operation_path.write_text('{"mode":"run"}\n')
    checked = read_back(root)
    assert checked.integrity.status == "integrity_error"
    assert checked.integrity.reasons


@pytest.mark.parametrize("field", ["canonical_task_id", "source_config_sha256", "cleanup_status"])
def test_environment_tampering_rejected_before_database(tmp_path, field):
    root = tmp_path / "run"
    make_workarena_run(root)
    raw = json.loads((root / "environment-evidence.json").read_bytes())
    raw[field] = "forged"
    write_json(root / "environment-evidence.json", raw)
    assert read_back(root).integrity.status == "integrity_error"
    store = Store(tmp_path / "console")
    with pytest.raises(StoreError, match="failed validation"):
        import_run(store, root)
    with store.connect() as db:
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0
    assert not list((store.root / "published").glob("*.json"))


@pytest.mark.parametrize("version", [0, 3, "2", True, None])
def test_declared_schema_never_legacy_import(tmp_path, version):
    root = tmp_path / "run"
    root.mkdir()
    write_json(root / "episode.json", {"schema_version": version, "status": "succeeded"})
    store = Store(tmp_path / "console")
    with pytest.raises(StoreError, match="schema is invalid"):
        import_run(store, root)
    with store.connect() as db:
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 0


def test_cleanup_cannot_claim_confirmed_from_404_only():
    with pytest.raises(ValidationError):
        CleanupEvidence(
            run_id="run",
            instance_host="https://workarenapublic25.service-now.com",
            status="resource_cleanup_confirmed",
            reason="404",
            process_stopped=True,
            user_absent=True,
        )


def test_parse_corrupt_v2_is_not_v1(tmp_path):
    episode = make_workarena_run(tmp_path / "run")
    data = episode.model_dump(mode="json")
    del data["environment"]
    with pytest.raises(ValueError):
        parse_episode(data)


def test_v2_api_summary_and_private_environment_artifacts(tmp_path):
    from fastapi.testclient import TestClient

    from web_agent_governance.api.app import create_app

    root = tmp_path / "run"
    make_workarena_run(root)
    store = Store(tmp_path / "console")
    assert import_run(store, root) == "run"
    client = TestClient(create_app(store.root), base_url="http://localhost:8000")
    response = client.get("/api/v1/runs/run/episode")
    assert response.status_code == 200
    episode = response.json()["episode"]
    assert episode["schema_version"] == 2
    assert episode["environment"]["canonical_task_id"] == "workarena.servicenow.sort-asset-list"
    assert episode["cleanup"]["status"] == "remote_cleanup_unknown"
    for name in ("environment-evidence.json", "cleanup-summary.json", "task-summary.json"):
        artifact_id = sha256_bytes(name.encode())[:24]
        assert client.get(f"/api/v1/runs/run/artifacts/{artifact_id}").status_code == 404


def test_v2_summary_survives_management_override(tmp_path):
    root = tmp_path / "run"
    make_workarena_run(root)
    assert publish_episode(root, status_override="cancelled").status == "budget_exceeded"
    assert read_back(root).integrity.status == "valid"


def test_summary_source_tampering_rejected(tmp_path):
    root = tmp_path / "run"
    make_workarena_run(root)
    write_json(root / "upstream" / "offline" / "summary_info.json", {"cum_reward": 1})
    assert read_back(root).integrity.status == "integrity_error"


def test_success_keeps_task_assessment_when_close_management_failed(tmp_path):
    root = tmp_path / "run"
    make_workarena_run(root)
    evaluation = dict(reward=1, steps=1, terminated=True, truncated=False)
    source = root / "upstream" / "offline" / "summary_info.json"
    write_json(source, dict(cum_reward=1, n_steps=1, terminated=True, truncated=False))
    write_json(
        root / "task-summary.json",
        {
            "source": artifact_ref(root, source).model_dump(),
            **evaluation,
        },
    )
    write_json(
        root / "worker-result.json",
        dict(
            status="succeeded",
            evaluation=evaluation,
            browser_version="offline-browser",
        ),
    )
    write_json(
        root / "management-result.json",
        dict(
            reason="close_wall_timeout",
            process_stopped=True,
        ),
    )
    episode = publish_episode(root, status_override="error")
    assert isinstance(episode, EpisodeV2)
    assert episode.status == "succeeded"
    assert episode.management_reason == "close_wall_timeout"
    assert episode.cleanup.status == "remote_cleanup_unknown"
    assert read_back(root).integrity.status == "valid"


def test_acceptance_private_artifacts_excluded_from_actual_episode(tmp_path):
    root = tmp_path / "run"
    make_workarena_run(root)
    private_names = (
        "private-compatibility.json",
        "acceptance.json",
        "budget.json",
        "test.ledger.json",
        "reservation-test.json",
    )
    for name in private_names:
        write_json(root / name, {"private": "PRIVATE_RESOURCE_SENTINEL"})
    episode = publish_episode(root)
    assert episode.integrity.status == "valid"
    assert not set(private_names).intersection(ref.path for ref in episode.artifact_manifest)
    assert "PRIVATE_RESOURCE_SENTINEL" not in episode.model_dump_json()


def test_36_requests_flow_through_real_pair_readback_and_diagnosis(tmp_path):
    from web_agent_governance.contracts import knowledge_selection_for_run
    from web_agent_governance.diagnosis_contracts import (
        AnnotationDocument,
        AnnotationProvenance,
        BehaviorJudgment,
        KnowledgeSentenceRef,
        SentenceAnnotation,
        TraceLocation,
    )
    from web_agent_governance.evidence.pair import evaluate_pair
    from web_agent_governance.evidence.pair_index import import_pair
    from web_agent_governance.knowledge import detect_exposure, render_knowledge
    from web_agent_governance.knowledge_diagnosis import build_diagnosis

    store = Store(tmp_path / "index")
    roots = [tmp_path / "off" / "control", tmp_path / "on" / "treatment"]
    snapshot = None
    for enabled, root in zip((False, True), roots, strict=True):
        make_workarena_run(root, research=True, research_enabled=enabled, batch=True)
        snapshot = KnowledgeVersion.model_validate_json(
            (root / "knowledge-snapshot.json").read_bytes()
        )
        selection = knowledge_selection_for_run(enabled, snapshot)
        prefix = {"type": "text", "text": "instructions"}
        extra = (
            "\n\n## Extra instructions:\n\n" + render_knowledge(snapshot) + "\n" if enabled else ""
        )
        source = {"message_index": 0, "text_part_index": 1, "prefix": prefix, "goal_parts": []}
        (root / "steps.jsonl").write_text(
            "".join(json.dumps({"step_id": step}) + "\n" for step in range(18))
        )
        events = []
        for call_id in range(1, 37):
            body = {
                "messages": [{"role": "user", "content": [prefix, {"type": "text", "text": extra}]}]
            }
            raw = json.dumps(body).encode()
            body_ref = f"requests/{call_id}.json"
            (root / "requests").mkdir(exist_ok=True)
            (root / body_ref).write_bytes(raw)
            context = {
                "call_id": call_id,
                "step_id": (call_id - 1) // 2,
                "step_call_ordinal": (call_id - 1) % 2 + 1,
            }
            events.append(
                {
                    "event": "http_request_prepared",
                    **context,
                    "body": body,
                    "source": source,
                    "raw_body_ref": body_ref,
                    "raw_body_sha256": sha256_bytes(raw),
                    "exposure": detect_exposure(body, snapshot, selection, source).model_dump(
                        mode="json"
                    ),
                }
            )
            events.append(
                {"event": "http_response", **context, "response": {"model": "claude-haiku-5-5"}}
            )
        (root / "events.jsonl").write_text("".join(json.dumps(event) + "\n" for event in events))
        write_json(
            root / "agent_config.json",
            {"snapshot": snapshot.model_dump(mode="json"), "selected": enabled},
        )
        episode = publish_episode(root)
        assert episode.integrity.status == "valid", episode.integrity.reasons
        assert read_back(root).integrity.status == "valid"
        assert len(episode.request_evidence) == 36
        import_run(store, root)

    assert snapshot is not None
    pair = evaluate_pair(*roots)
    result_path = tmp_path / "pair.json"
    result_path.write_text(pair.model_dump_json())
    provenance = json.loads(Path("docs/evidence/asset-sort-pair-provenance.json").read_bytes())
    provenance.update(
        source_phase="synthetic-offline-regression",
        source_integrity="synthetic fixture only",
        raw_transfer_status="synthetic fixture only",
    )
    provenance_path = tmp_path / "pair-provenance.json"
    write_json(provenance_path, provenance)
    pair_id = import_pair(store, result_path, provenance_path)
    text = snapshot.content.encode()
    annotation = AnnotationDocument(
        source_knowledge=snapshot,
        provenance=AnnotationProvenance(
            authorship="agent_authored", calibration_status="pending_human_calibration"
        ),
        sentences=[
            SentenceAnnotation(
                sentence=KnowledgeSentenceRef(
                    index=0, start_byte=0, end_byte=len(text), substring_sha256=sha256_bytes(text)
                ),
                control=BehaviorJudgment(
                    status="unknown",
                    reason_codes=["synthetic_fixture"],
                    evidence=[TraceLocation(side="control", request_call_id=1)],
                ),
                treatment=BehaviorJudgment(
                    status="unknown",
                    reason_codes=["synthetic_fixture"],
                    evidence=[TraceLocation(side="treatment", request_call_id=1)],
                ),
            )
        ],
    )
    built = build_diagnosis(store, pair_id, annotation.model_dump_json().encode())
    assert len(built.diagnosis.control.prepared_requests) == 36
    assert len(built.diagnosis.treatment.prepared_requests) == 36


def test_episode_causal_effect_reason_constraint(tmp_path):
    """B-7/C-12：causal_effect_reason 放宽为有效枚举后，理由必须与结论自洽。

    历史冻结产物以默认值 unknown/no_valid_pair（或缺字段兜底）仍可读回；
    supported/not_supported 配对应 verified_pair_* 理由可写入 Episode 并读回；
    no_valid_pair 或错配理由被拒，unknown 不得用已验证配对理由伪装成有因果证据。
    """
    from web_agent_governance.contracts import _check_causal_effect_reason

    episode = make_workarena_run(tmp_path / "run")
    raw = episode.model_dump(mode="json")
    assert raw["causal_effect"] == "unknown" and raw["causal_effect_reason"] == "no_valid_pair"
    assert parse_episode(raw).causal_effect == "unknown"
    # 历史冻结产物若缺理由字段，默认值 no_valid_pair 兜底仍可读回。
    legacy = {key: value for key, value in raw.items() if key != "causal_effect_reason"}
    assert parse_episode(legacy).causal_effect_reason == "no_valid_pair"
    for effect, reason in (
        ("supported", "verified_pair_supported"),
        ("not_supported", "verified_pair_not_supported"),
    ):
        # B-7：三值放宽后，已验证配对理由让 supported/not_supported 可写入且读回。
        written = EpisodeV2.model_validate(
            raw | {"causal_effect": effect, "causal_effect_reason": reason}
        )
        assert parse_episode(written.model_dump(mode="json")).causal_effect == effect
        # no_valid_pair 与错配理由仍一律拒（AGENTS.md 第 9 条）。
        mismatched = (
            "verified_pair_not_supported" if effect == "supported" else "verified_pair_supported"
        )
        for bad_reason in ("no_valid_pair", mismatched):
            with pytest.raises(ValidationError, match="valid-pair reason"):
                EpisodeV2.model_validate(
                    raw | {"causal_effect": effect, "causal_effect_reason": bad_reason}
                )
    # 共享约束同时覆盖 EpisodeV1 侧（V1 无现成完整离线 fixture，测纯约束函数）。
    _check_causal_effect_reason("unknown", "no_valid_pair")
    _check_causal_effect_reason("unknown", "unknown")
    with pytest.raises(ValueError, match="no_valid_pair/unknown reason"):
        _check_causal_effect_reason("unknown", "verified_pair_supported")
    for effect in ("supported", "not_supported"):
        with pytest.raises(ValueError, match="valid-pair reason"):
            _check_causal_effect_reason(effect, "no_valid_pair")


@pytest.mark.parametrize(
    "management,expected_status,qualified",
    [
        ({"reason": "budget_exceeded", "process_stopped": True}, "budget_exceeded", False),
        ({"reason": "budget_exceeded", "process_stopped": False}, "budget_exceeded", False),
        ({"reason": None, "process_stopped": True}, "succeeded", True),
        (None, "succeeded", None),
    ],
)
def test_assessment_preserves_task_success_and_budget_evidence(
    tmp_path, management, expected_status, qualified
):
    from web_agent_governance.evidence.research import _assessment

    root = tmp_path / "run"
    make_workarena_run(root)
    evaluation = dict(reward=1, steps=1, terminated=True, truncated=False)
    source = root / "upstream/offline/summary_info.json"
    write_json(source, dict(cum_reward=1, n_steps=1, terminated=True, truncated=False))
    write_json(
        root / "task-summary.json",
        {"source": artifact_ref(root, source).model_dump(), **evaluation},
    )
    write_json(
        root / "worker-result.json",
        dict(status="succeeded", evaluation=evaluation, browser_version="offline-browser"),
    )
    if management is not None:
        write_json(root / "management-result.json", management)
    assert publish_episode(root).integrity.status == "valid"
    store = Store(tmp_path / "store")
    import_run(store, root)
    assessment, _, _ = _assessment(store, "run")
    assert assessment.status == expected_status
    assert assessment.outcome_success is True
    assert assessment.budget_qualified_success is qualified


def test_cleanup_registration_preserves_budget_management_binding(tmp_path):
    from web_agent_governance.evidence.research import _assessment
    from web_agent_governance.runtime.workarena import _record_cleanup_conclusion

    root = tmp_path / "run"
    make_workarena_run(root)
    evaluation = dict(reward=1, steps=1, terminated=True, truncated=False)
    source = root / "upstream/offline/summary_info.json"
    write_json(source, dict(cum_reward=1, n_steps=1, terminated=True, truncated=False))
    write_json(
        root / "task-summary.json",
        {"source": artifact_ref(root, source).model_dump(), **evaluation},
    )
    write_json(
        root / "worker-result.json",
        dict(status="succeeded", evaluation=evaluation, browser_version="offline-browser"),
    )
    management = {"reason": "budget_exceeded", "process_stopped": False}
    write_json(root / "management-result.json", management)
    conclusion = {
        "run_id": "run",
        "reason": "runtime_stop_unconfirmed",
        "event_write_failed": False,
        "registered": True,
    }
    _record_cleanup_conclusion(root, conclusion)
    episode = publish_episode(root)
    assert episode.integrity.status == "valid"
    assert json.loads((root / "management-result.json").read_text()) == management
    assert json.loads((root / "cleanup-registration.json").read_text()) == conclusion
    assert any(ref.path == "cleanup-registration.json" for ref in episode.artifact_manifest)
    store = Store(tmp_path / "store")
    import_run(store, root)
    assessment, _, _ = _assessment(store, "run")
    assert assessment.status == "budget_exceeded" and assessment.outcome_success is True
    assert assessment.budget_qualified_success is False
