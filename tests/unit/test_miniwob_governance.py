"""Offline unit & browser tests for native MiniWoB++ Study 1 governance."""

import json
import os
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from web_agent_governance.contracts import (
    ArtifactRef,
    EpisodeV3,
    KnowledgeConfig,
    KnowledgeVersion,
    MiniWoBConfig,
    MiniWoBEnvironmentEvidence,
    MiniWoBFixedConfig,
    ModelConfig,
    miniwob_fixed_config_sha256,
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
from web_agent_governance.evidence.governance import (
    decide,
    get_candidate,
    read_active,
    register_version,
)
from web_agent_governance.evidence.governance_contracts import DecisionCreate
from web_agent_governance.evidence.isolation import (
    IsolationEvidence,
    TaskReset,
    TaskState,
    state_digest,
    verify_isolation,
)
from web_agent_governance.evidence.policy import (
    PolicyCandidateCreate,
    PolicyRequest,
    SourcedJudgment,
    create_policy_candidate,
    evaluate_policy,
)
from web_agent_governance.evidence.publication import import_run
from web_agent_governance.evidence.research import (
    CandidateValidationCreate,
    ComparisonCreate,
    ResearchCriteria,
    RunPair,
    create_comparison,
    validate_candidate,
)
from web_agent_governance.evidence.store import Store, StoreError
from web_agent_governance.knowledge import detect_exposure
from web_agent_governance.runtime.knowledge_freeze import (
    freeze_candidate_selection,
    freeze_selection,
    validate_frozen_selection,
)
from web_agent_governance.runtime.miniwob import find_matching_candidates, parse_goal_affixes

STALE_TEXT = (
    "In the Tags autocomplete, type the requested prefix. Use ArrowDown to highlight the "
    "suggestion that matches the task, then press Tab to accept the highlighted item. "
    "Click Submit to finish."
)
CLICK_TEXT = (
    "Type the requested prefix into Tags to open the suggestions. Click the suggestion that "
    "matches the full task, including the requested ending. Then click Submit."
)
COMMIT_SHA = "7fd85d71a4b60325c6585396ec4f48377d049838"
UPDATED_HTML = b"<!doctype html><html><!-- updated autocomplete fixture --></html>\n"


def _make_config(
    *,
    seed: int = 68001,
    enabled: bool = True,
    variant: str = "updated",
    html_bytes: bytes = UPDATED_HTML,
    protocol_id: str = "study1-test-proto",
) -> MiniWoBConfig:
    html_sha = sha256_bytes(html_bytes)
    fixed = MiniWoBFixedConfig(
        widget_variant="old" if variant == "old" else "updated",
        widget_html_sha256=html_sha,
        miniwob_commit=COMMIT_SHA,
    )
    return MiniWoBConfig(
        seed=seed,
        max_steps=12,
        model=ModelConfig(max_calls=12, wall_seconds=120, request_timeout_seconds=25),
        knowledge=KnowledgeConfig(enabled=enabled, path="knowledge-snapshot.json"),
        fixed_config=fixed,
        source_config_sha256=html_sha,
        fixed_config_sha256=miniwob_fixed_config_sha256(fixed),
        base_url_label=f"miniwob-{variant}",
        state_capture_protocol_id=protocol_id,
    )


def _create_miniwob_episode_clean(
    store: Store,
    run_dir: Path,
    config: MiniWoBConfig,
    *,
    oku_id: str,
    succeeded: bool,
    exposed: bool,
    candidate_id: str | None = None,
    reset_at: datetime,
    captured_at: datetime,
    first_request_at: datetime,
    finished_at: datetime,
) -> str:
    if candidate_id is None:
        frozen = freeze_selection(run_dir, config, read_active(store, oku_id), oku_id)
        selection_mode = "active"
    else:
        frozen = freeze_candidate_selection(run_dir, config, store, candidate_id, oku_id)
        selection_mode = "candidate_trial"
    cfg = frozen.config
    assert isinstance(cfg, MiniWoBConfig)

    frozen_html = run_dir / "frozen-sources" / "use-autocomplete-nodelay.html"
    frozen_html.parent.mkdir(parents=True, exist_ok=True)
    frozen_html.write_bytes(UPDATED_HTML)

    initial_meta = {
        "seed": cfg.seed,
        "goal": 'Enter an item that starts with "Al" and ends with "nia".',
        "prefix": "Al",
        "suffix": "nia",
        "candidates": ["Aland Islands", "Albania", "Algeria"],
        "matching_candidate": "Albania",
        "widget_variant": cfg.fixed_config.widget_variant,
        "widget_html_sha256": cfg.source_config_sha256,
    }
    initial_path = run_dir / "initial-state.json"
    write_json(initial_path, initial_meta)

    snapshot = json.loads((run_dir / "knowledge-snapshot.json").read_bytes())
    knowledge_obj = KnowledgeVersion.model_validate(snapshot)
    from web_agent_governance.contracts import knowledge_selection_for_run
    from web_agent_governance.knowledge import render_knowledge

    selection = knowledge_selection_for_run(cfg.knowledge.enabled, knowledge_obj)
    block = render_knowledge(knowledge_obj) if exposed else ""
    source_ctx = {
        "message_index": 1,
        "text_part_index": 2,
        "prefix": {"type": "text", "text": "System instructions"},
        "goal_parts": [{"type": "text", "text": initial_meta["goal"]}],
    }
    extra_text = (
        "\n\n## Extra instructions:\n\n" + block + "\n"
        if exposed
        else "\n\n## Extra instructions:\n\n"
    )
    body = {
        "model": "deepseek-flash",
        "messages": [
            {"role": "system", "content": "sys"},
            {
                "role": "user",
                "content": [
                    source_ctx["prefix"],
                    source_ctx["goal_parts"][0],
                    {"type": "text", "text": extra_text},
                ],
            },
        ],
    }
    raw_req = json.dumps(body, sort_keys=True).encode()
    req_path = run_dir / "requests" / "call-0.json"
    req_path.parent.mkdir(parents=True, exist_ok=True)
    req_path.write_bytes(raw_req)
    exposure = detect_exposure(body, knowledge_obj, selection, source_ctx)
    assert exposure.exposed is exposed

    events_path = run_dir / "events.jsonl"
    events_path.write_text(
        json.dumps(
            {
                "time": first_request_at.isoformat(),
                "event": "http_request_prepared",
                "call_id": 1,
                "step_id": 0,
                "step_call_ordinal": 1,
                "body": body,
                "source": source_ctx,
                "raw_body_ref": "requests/call-0.json",
                "raw_body_sha256": sha256_bytes(raw_req),
                "exposure": exposure.model_dump(),
            }
        )
        + "\n"
        + json.dumps(
            {
                "time": (first_request_at + timedelta(seconds=1)).isoformat(),
                "event": "http_response",
                "call_id": 1,
                "step_id": 0,
                "step_call_ordinal": 1,
                "latency_seconds": 0.4,
                "response": {
                    "model": "deepseek-flash",
                    "usage": {"prompt_tokens": 900, "completion_tokens": 20, "total_tokens": 920},
                },
                "cost_usd": None,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    write_json(
        run_dir / "operation.json",
        {
            "mode": "run",
            "attempt_id": f"att-{run_dir.name}",
            "knowledge_selection_schema": 1,
            "knowledge_selection_mode": selection_mode,
        },
    )
    from web_agent_governance.provenance import SCHEMA as PROV_SCHEMA
    from web_agent_governance.provenance import observe_package, runtime_versions

    code, pkg_files = observe_package()
    pkgs = runtime_versions()
    binding = {
        "run_id": run_dir.name,
        "attempt_id": f"att-{run_dir.name}",
        "owner": "offline-test",
        "nonce": f"nonce-{run_dir.name}",
    }
    write_json(
        run_dir / "runner-provenance.json",
        {
            "provenance_schema": PROV_SCHEMA,
            **binding,
            "code": code.model_dump(),
            "package_files": pkg_files,
            "packages": pkgs,
        },
    )
    write_json(
        run_dir / "compatibility.json",
        {
            "provenance_schema": PROV_SCHEMA,
            "time": (first_request_at - timedelta(seconds=2)).isoformat(),
            "python": "3.12.3",
            "packages": pkgs,
            "code": code.model_dump(),
            "package_files": pkg_files,
            "purpose": cfg.purpose,
            "runner_binding": binding,
        },
    )
    eval_payload: dict[str, Any] = {
        "reward": 1.0 if succeeded else 0.0,
        "steps": 3,
        "terminated": True,
        "truncated": False,
    }
    summary_path = run_dir / "upstream" / "offline" / "summary_info.json"
    write_json(
        summary_path,
        {
            "cum_reward": eval_payload["reward"],
            "n_steps": 3,
            "terminated": True,
            "truncated": False,
        },
    )
    write_json(
        run_dir / "task-summary.json",
        {"source": artifact_ref(run_dir, summary_path).model_dump(), **eval_payload},
    )
    write_json(
        run_dir / "worker-result.json",
        {
            "status": "succeeded" if succeeded else "task_failed",
            "evaluation": eval_payload,
            "browser_version": "125.0.6422.26",
        },
    )
    write_json(
        run_dir / "management-result.json",
        {"reason": None, "process_stopped": True},
    )
    write_json(
        run_dir / "miniwob-telemetry.json",
        {
            **initial_meta,
            "official_reward": 1.0,
            "workflow_success": succeeded,
            "done": True,
        },
    )
    env_ev = MiniWoBEnvironmentEvidence(
        run_id=run_dir.name,
        canonical_task_id=cfg.task_name,
        adapter_id="wkg.miniwob-use-autocomplete-nodelay",
        seed=cfg.seed,
        fixed_config=cfg.fixed_config,
        fixed_config_sha256=cfg.fixed_config_sha256,
        source_config_sha256=cfg.source_config_sha256,
        base_url_label=cfg.base_url_label,
        source_files={"widget_html": artifact_ref(run_dir, frozen_html)},
        browser_version="125.0.6422.26",
        initial_observation=artifact_ref(run_dir, initial_path),
        goal=initial_meta["goal"],
        setup_status="completed",
    )
    write_json(run_dir / "environment-evidence.json", env_ev.model_dump(mode="json"))

    episode = publish_episode(run_dir)
    assert isinstance(episode, EpisodeV3)
    assert episode.integrity.status == "valid"

    ep_data = json.loads((run_dir / "episode.json").read_bytes())
    ep_data["finished_at"] = finished_at.isoformat()
    write_json(run_dir / "episode.json", ep_data)

    state_dir = store.root / "research-state" / run_dir.name
    state_dir.mkdir(parents=True, exist_ok=True)
    records: list[Any] = [initial_meta]
    src_state = state_dir / "initial-state-source.json"
    write_json(src_state, {"table": "miniwob_autocomplete_initial_state", "records": records})
    task_state = TaskState(
        evidence_origin="instance_capture",
        run_id=run_dir.name,
        protocol_id="study1-test-proto",
        scope="miniwob.use-autocomplete-nodelay initial task prompt and widget variant",
        task_name=cfg.task_name,
        seed=cfg.seed,
        fixed_config_sha256=cfg.fixed_config_sha256,
        captured_at=captured_at,
        collector="wkg.miniwob.setup",
        query_description="Initial DOM goal and widget SHA-256",
        normalization_notes="Deterministic seed state",
        tables={"miniwob_autocomplete_initial_state": records},
        source_artifacts=[
            ArtifactRef(path=src_state.name, sha256=sha256_bytes(src_state.read_bytes()))
        ],
    )
    write_json(state_dir / "state.json", task_state.model_dump(mode="json"))
    reset_src = state_dir / "reset-source.json"
    write_json(reset_src, {"method": "fresh_browser_context", "seed": cfg.seed})
    task_reset = TaskReset(
        protocol_id="study1-test-proto",
        scope=task_state.scope,
        task_name=cfg.task_name,
        seed=cfg.seed,
        status="completed",
        completed_at=reset_at,
        operator="wkg.miniwob.runner",
        operation_description="Fresh Playwright context",
        restored_tables_sha256=state_digest(task_state.tables),
        source_artifacts=[
            ArtifactRef(path=reset_src.name, sha256=sha256_bytes(reset_src.read_bytes()))
        ],
    )
    write_json(state_dir / "reset.json", task_reset.model_dump(mode="json"))
    return import_run(store, run_dir)


def test_miniwob_goal_parsing_and_contracts():
    prefix, suffix = parse_goal_affixes('Enter an item that starts with "Al" and ends with "nia".')
    assert prefix == "Al"
    assert suffix == "nia"
    assert find_matching_candidates(["Aland Islands", "Albania", "Algeria"], prefix, suffix) == [
        "Albania"
    ]
    cfg = _make_config()
    parsed = parse_run_config(cfg.model_dump(mode="json"))
    assert isinstance(parsed, MiniWoBConfig)
    with pytest.raises(ValueError):
        KnowledgeVersion(
            oku_id="bad-scope",
            version=1,
            purpose="miniwob_oku_replay",
            scope_task="wkg.click-confirm",
            content=STALE_TEXT,
            content_sha256=sha256_bytes(STALE_TEXT.encode()),
        )


@pytest.mark.parametrize("retire", [False, True], ids=["revise", "retire"])
def test_miniwob_governance_lifecycle_and_rollback(tmp_path: Path, retire: bool) -> None:
    store = Store(tmp_path / "evidence")
    oku_id = "miniwob-autocomplete-tab"
    v1 = KnowledgeVersion(
        oku_id=oku_id,
        version=1,
        purpose="miniwob_oku_replay",
        scope_task="miniwob.use-autocomplete-nodelay",
        content=STALE_TEXT,
        content_sha256=sha256_bytes(STALE_TEXT.encode()),
    )
    register_version(store, v1)
    decide(
        store,
        oku_id,
        DecisionCreate(
            operation_id="init-v1",
            action="initialize",
            actor="Duyu Wang",
            reason="Initialize baseline v1.",
            expected_revision=0,
            target_version=1,
            basis="baseline_selection",
        ),
    )

    t0 = datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)
    koff_runs: list[str] = []
    kon_runs: list[str] = []
    pairs: list[RunPair] = []
    for idx in range(10):
        seed = 68100 + idx
        base = t0 + timedelta(minutes=idx * 5)
        koff_id = _create_miniwob_episode_clean(
            store,
            tmp_path / "runs" / f"koff-{idx}",
            _make_config(seed=seed, enabled=False),
            oku_id=oku_id,
            succeeded=True,
            exposed=False,
            reset_at=base,
            captured_at=base + timedelta(seconds=1),
            first_request_at=base + timedelta(seconds=2),
            finished_at=base + timedelta(seconds=5),
        )
        kon_id = _create_miniwob_episode_clean(
            store,
            tmp_path / "runs" / f"kon-{idx}",
            _make_config(seed=seed, enabled=True),
            oku_id=oku_id,
            succeeded=False,
            exposed=True,
            reset_at=base + timedelta(seconds=6),
            captured_at=base + timedelta(seconds=7),
            first_request_at=base + timedelta(seconds=8),
            finished_at=base + timedelta(seconds=11),
        )
        koff_runs.append(koff_id)
        kon_runs.append(kon_id)
        koff_dir = store.root / "research-state" / koff_id
        kon_dir = store.root / "research-state" / kon_id
        iso = IsolationEvidence(
            protocol_id="study1-test-proto",
            scope="miniwob.use-autocomplete-nodelay initial task prompt and widget variant",
            reviewer="Duyu Wang",
            reviewed_at=base + timedelta(seconds=10),
            normalization_notes="Deterministic seed state",
            control_state=artifact_ref(koff_dir, koff_dir / "state.json"),
            treatment_state=artifact_ref(kon_dir, kon_dir / "state.json"),
            treatment_reset=artifact_ref(kon_dir, kon_dir / "reset.json"),
        )
        assert verify_isolation(store, koff_id, kon_id, "study1-test-proto", iso) == []
        pairs.append(
            RunPair(
                pair_key=f"seed-{seed}",
                control_run_id=koff_id,
                treatment_run_id=kon_id,
                isolation_evidence=iso,
            )
        )

    # parse_episode round-trip check
    parsed_ep = parse_episode((tmp_path / "runs" / "kon-0" / "episode.json").read_bytes())
    assert isinstance(parsed_ep, EpisodeV3)
    assert read_back(tmp_path / "runs" / "kon-0").integrity.status == "valid"

    diag_cmp = create_comparison(
        store,
        ComparisonCreate(
            protocol_id="study1-test-proto",
            comparison_type="knowledge_on_off",
            pairs=pairs,
            criteria=ResearchCriteria(
                minimum_pairs=10,
                max_success_drop=0.0,
                max_regression_rate=0.0,
                min_success_gain=0.1,
            ),
        ),
    ).result
    assert diag_cmp.causal_isolation == "verified", diag_cmp.pairs[0].reasons
    assert diag_cmp.status == "failed"
    assert diag_cmp.mean_success_delta == -1.0

    judgments = [
        SourcedJudgment(
            dimension=dim,
            value=val,
            source_ref="study1-test",
            author_ref="Duyu Wang",
            asserted_at=t0 + timedelta(hours=1),
            rationale="Controlled drift diagnostic evidence.",
        )
        for dim, val in (
            ("knowledge_relation", "supported"),
            ("evidence_sufficiency", "sufficient"),
            ("interaction", "clear"),
            ("content_validity", "invalid"),
            ("scope", "global_invalid" if retire else "local_mismatch"),
            ("risk", "low"),
            ("determinizable", "yes"),
            ("model_sufficiency", "unknown"),
        )
    ]
    policy = evaluate_policy(
        store,
        PolicyRequest(
            oku_id=oku_id,
            source_version=1,
            run_ids=koff_runs + kon_runs,
            comparison_ids=[diag_cmp.comparison_id],
            judgments=judgments,
        ),
    ).decision
    assert policy.failure_label == "harmful_guidance"
    assert policy.recommendation == ("RETIRE" if retire else "REVISE")

    cand = create_policy_candidate(
        store,
        policy.policy_id,
        PolicyCandidateCreate(
            target_content=None if retire else CLICK_TEXT,
            target_lifecycle="retired" if retire else None,
            generation_method="human_authored",
            generation_author="Duyu Wang",
            rationale="Retire stale guidance."
            if retire
            else "Replace Tab confirmation with Click.",
        ),
    )
    assert hasattr(cand, "candidate_id")
    cand_id = cand.candidate_id  # type: ignore[union-attr]

    cand_pairs: list[RunPair] = []
    for idx in range(10):
        seed = 68100 + idx
        base = t0 + timedelta(hours=2, minutes=idx * 5)
        ctrl_id = kon_runs[idx]
        trt_id = _create_miniwob_episode_clean(
            store,
            tmp_path / "runs" / f"cand-{idx}",
            _make_config(seed=seed, enabled=True),
            oku_id=oku_id,
            succeeded=True,
            exposed=not retire,
            candidate_id=cand_id,
            reset_at=base,
            captured_at=base + timedelta(seconds=1),
            first_request_at=base + timedelta(seconds=2),
            finished_at=base + timedelta(seconds=5),
        )
        ctrl_dir = store.root / "research-state" / ctrl_id
        trt_dir = store.root / "research-state" / trt_id
        iso = IsolationEvidence(
            protocol_id="study1-test-proto",
            scope="miniwob.use-autocomplete-nodelay initial task prompt and widget variant",
            reviewer="Duyu Wang",
            reviewed_at=base + timedelta(seconds=10),
            normalization_notes="Deterministic seed state",
            control_state=artifact_ref(ctrl_dir, ctrl_dir / "state.json"),
            treatment_state=artifact_ref(trt_dir, trt_dir / "state.json"),
            treatment_reset=artifact_ref(trt_dir, trt_dir / "reset.json"),
        )
        cand_pairs.append(
            RunPair(
                pair_key=f"cand-{seed}",
                control_run_id=ctrl_id,
                treatment_run_id=trt_id,
                isolation_evidence=iso,
            )
        )

    val_cmp = create_comparison(
        store,
        ComparisonCreate(
            protocol_id="study1-test-proto",
            comparison_type="lifecycle" if retire else "version",
            candidate_id=cand_id,
            pairs=cand_pairs,
            criteria=ResearchCriteria(
                minimum_pairs=10,
                max_success_drop=0.0,
                max_regression_rate=0.0,
                min_success_gain=0.1,
            ),
        ),
    ).result
    assert val_cmp.status == "passed"
    receipt = validate_candidate(
        store,
        CandidateValidationCreate(candidate_id=cand_id, comparison_ids=[val_cmp.comparison_id]),
    ).receipt
    assert receipt.status == "passed"

    decide(
        store,
        oku_id,
        DecisionCreate(
            operation_id="retire-v2" if retire else "activate-v2",
            action="retire" if retire else "activate",
            actor="Duyu Wang",
            reason="Validated click revision.",
            expected_revision=1,
            candidate_id=cand_id,
            basis="research_validation",
            validation_id=receipt.validation_id,
        ),
    )
    active_v2 = read_active(store, oku_id)
    assert active_v2.knowledge.version == 2
    assert active_v2.knowledge.content == (STALE_TEXT if retire else CLICK_TEXT)
    assert active_v2.knowledge.lifecycle == ("retired" if retire else "active")
    assert get_candidate(store, cand_id).status == ("retired" if retire else "activated")
    if retire:
        run_dir = tmp_path / "runs" / "after-retirement"
        finished = t0 + timedelta(days=1)
        _create_miniwob_episode_clean(
            store,
            run_dir,
            _make_config(),
            oku_id=oku_id,
            succeeded=True,
            exposed=False,
            reset_at=finished - timedelta(seconds=5),
            captured_at=finished - timedelta(seconds=4),
            first_request_at=finished - timedelta(seconds=3),
            finished_at=finished,
        )
        post = read_back(run_dir)
        assert post.integrity.status == "valid"
        assert post.knowledge_selection.available is True
        assert post.knowledge_selection.injected is False
        assert post.request_evidence
        assert all(r.exposure.prepared_presence == "absent" for r in post.request_evidence)

    # 读取已决版本后仍可恢复曾经生效的版本。
    frozen_v2 = freeze_selection(tmp_path / "runs" / "post-v2", _make_config(), active_v2, oku_id)
    assert validate_frozen_selection(
        tmp_path / "runs" / "post-v2",
        frozen_v2.config,
        {"mode": "run", "knowledge_selection_schema": 1, "knowledge_selection_mode": "active"},
    )
    decide(
        store,
        oku_id,
        DecisionCreate(
            operation_id="rollback-v1",
            action="rollback",
            actor="Duyu Wang",
            reason="Verify rollback.",
            expected_revision=2,
            target_version=1,
            basis="restore",
        ),
    )
    assert read_active(store, oku_id).knowledge.version == 1

    # Tampering rejection check
    tampered = tmp_path / "runs" / "kon-0" / "miniwob-telemetry.json"
    tampered.write_text("{}\n")
    assert read_back(tmp_path / "runs" / "kon-0").integrity.status == "integrity_error"
    with pytest.raises(StoreError):
        decide(
            store,
            oku_id,
            DecisionCreate(
                operation_id="bad-rollback",
                action="rollback",
                actor="Duyu Wang",
                reason="Already active.",
                expected_revision=3,
                target_version=1,
                basis="restore",
            ),
        )


def test_unobserved_miniwob_interactions_are_not_inferred() -> None:
    from web_agent_governance.runtime.miniwob import _evaluate_task_telemetry

    class TelemetryPage:
        def __init__(self, evidence: dict[str, Any]) -> None:
            self.evidence = evidence

        def evaluate(self, _script: str) -> dict[str, Any]:
            return self.evidence

    config = _make_config(variant="old").model_copy(update={"task_name": "miniwob.choose-list"})
    initial = {"matching_candidate": "second"}
    success, payload = _evaluate_task_telemetry(TelemetryPage({}), config, initial, 0.0, False, {})
    assert not success
    assert payload["saw_candidates"] is None
    assert payload["first_selection"] is None
    assert payload["confirm_keys_with_highlight"] is None
    success, payload = _evaluate_task_telemetry(
        TelemetryPage(
            {
                "changed_values": ["first", "second"],
                "submitted_value": "second",
                "submit_clicked": True,
            }
        ),
        config,
        initial,
        1.0,
        True,
        {},
    )
    assert success
    assert payload["first_selection"] == "first"
    assert payload["first_selection_matches"] is False
    assert payload["selection_at_submit"] == "second"


def test_miniwob_browser_telemetry_old_vs_updated(tmp_path: Path) -> None:
    source = os.environ.get("WKG_MINIWOB_TEST_DIR")
    if source is None:
        pytest.skip("Set WKG_MINIWOB_TEST_DIR to the pinned upstream MiniWoB checkout")

    import gymnasium as gym

    from web_agent_governance.runtime.miniwob import (
        MiniWoBError,
        freeze_environment,
        register_miniwob,
    )

    config_dir = Path(__file__).resolve().parents[2] / "configs/miniwob"
    source_dir = tmp_path / "source"
    shutil.copytree(Path(source) / "miniwob/html", source_dir / "miniwob/html")
    html = source_dir / "miniwob/html/miniwob/use-autocomplete-nodelay.html"
    old_html = html.read_bytes()
    subprocess.run(
        ["git", "apply", str(config_dir / "use-autocomplete-nodelay.updated.patch")],
        cwd=source_dir,
        check=True,
        capture_output=True,
    )
    updated_html = html.read_bytes()

    for variant, action, expected_reward in (
        ("old", "Tab", 1.0),
        ("updated", "Tab", 0.0),
        ("updated", "click", 1.0),
    ):
        config = MiniWoBConfig.model_validate_json(
            (config_dir / f"autocomplete-{variant}.json").read_bytes()
        )
        run_dir = tmp_path / f"{variant}-{action}"
        html.write_bytes(old_html if variant == "old" else updated_html)
        evidence = freeze_environment(run_dir, config, source_dir)
        write_json(run_dir / "operation.json", {"mode": "run"})
        # 换掉工作目录里的页面后，浏览器仍须使用本次冻结的内容和依赖。
        html.write_bytes(updated_html if variant == "old" else old_html)
        register_miniwob(run_dir, config)
        env = gym.make(
            "browsergym/wkg.miniwob-use-autocomplete-nodelay",
            headless=True,
            disable_env_checker=True,
        )
        try:
            env.reset(seed=config.seed)
            initial = json.loads((run_dir / "initial-state.json").read_bytes())
            prefix = initial["prefix"]
            expected = initial["matching_candidate"]
            assert expected == "Niger"
            page = env.unwrapped.page  # type: ignore[attr-defined]
            assert page.url == (run_dir / evidence.source_files["widget_html"].path).as_uri()
            page.locator("#tags").fill(prefix)
            options = page.locator(".ui-autocomplete .ui-menu-item")
            options.get_by_text(expected, exact=True).wait_for()
            if action == "Tab":
                down_count = initial["candidates"].index(expected) + 1
                for _ in range(down_count):
                    page.keyboard.press("ArrowDown")
                page.keyboard.press("Tab")
            else:
                options.get_by_text(expected, exact=True).click()
            page.locator("#subbtn").click()
            reward, done, _msg, info = env.unwrapped.task.validate(page, [])  # type: ignore[attr-defined]
        finally:
            env.close()

        assert done is True
        assert reward == expected_reward
        assert info["workflow_success"] is bool(expected_reward)
        if action == "Tab":
            payload = json.loads((run_dir / "miniwob-telemetry.json").read_bytes())
            confirmed = [event for event in payload["events"] if event["event"] == "confirm_key"]
            assert confirmed == [{"event": "confirm_key", "key": "Tab", "highlighted": expected}]
        frozen_dependency = run_dir / evidence.source_files["core/core.js"].path
        frozen_dependency.write_bytes(b"changed")
        with pytest.raises(MiniWoBError, match="miniwob_frozen_asset_mismatch"):
            register_miniwob(run_dir, config)


def test_multi_task_miniwob_contracts_and_tables() -> None:
    from web_agent_governance.contracts import MINIWOB_TASK_NAMES
    from web_agent_governance.diagnosis_contracts import (
        CandidateDraft,
        CandidateRationale,
        KnowledgeIdentity,
        TraceLocation,
    )
    from web_agent_governance.evidence.isolation import _REQUIRED_TABLES
    from web_agent_governance.runtime.miniwob import (
        html_filename_for_task,
        state_scope_for_task,
        state_table_for_task,
        task_adapter_id,
    )

    assert len(MINIWOB_TASK_NAMES) == 11
    for tname in sorted(MINIWOB_TASK_NAMES):
        cfg = MiniWoBConfig(
            task_name=tname,  # type: ignore[arg-type]
            seed=100,
            knowledge=KnowledgeConfig(enabled=True, path="knowledge-snapshot.json"),
            fixed_config=MiniWoBFixedConfig(
                widget_variant="updated",
                widget_html_sha256=sha256_bytes(UPDATED_HTML),
                miniwob_commit=COMMIT_SHA,
            ),
            source_config_sha256=sha256_bytes(UPDATED_HTML),
            fixed_config_sha256=miniwob_fixed_config_sha256(
                MiniWoBFixedConfig(
                    widget_variant="updated",
                    widget_html_sha256=sha256_bytes(UPDATED_HTML),
                    miniwob_commit=COMMIT_SHA,
                )
            ),
            base_url_label="miniwob-updated",
            state_capture_protocol_id="proto",
        )
        kv = KnowledgeVersion(
            oku_id="test-oku",
            version=1,
            purpose="miniwob_oku_replay",
            scope_task=tname,  # type: ignore[arg-type]
            content=STALE_TEXT,
            content_sha256=sha256_bytes(STALE_TEXT.encode("utf-8")),
        )
        ident = KnowledgeIdentity.from_version(kv)
        draft = CandidateDraft(
            source=ident,
            scope_task=tname,  # type: ignore[arg-type]
            target_content=CLICK_TEXT,
            target_content_sha256=sha256_bytes(CLICK_TEXT.encode("utf-8")),
            rationales=[
                CandidateRationale(
                    sentence_index=0,
                    reason_code="harmful_guidance",
                    rationale="Updated MiniWoB widget drift observed in treatment trace.",
                    evidence=[TraceLocation(side="treatment", step_id=0)],
                )
            ],
        )
        assert draft.scope_task == tname
        assert state_table_for_task(tname) in _REQUIRED_TABLES[tname]
        assert state_scope_for_task(tname).startswith(tname)
        assert html_filename_for_task(tname).endswith(".html")
        assert task_adapter_id(cfg).startswith("wkg.miniwob-")


@pytest.mark.parametrize("task_class_name", ["LoginUserPopupTask", "ChooseDateNodelayTask"])
def test_miniwob_browser_telemetry_uses_browsergym_episode_timer(task_class_name: str) -> None:
    source = os.environ.get("WKG_MINIWOB_TEST_DIR")
    if source is None:
        pytest.skip("Set WKG_MINIWOB_TEST_DIR to the pinned upstream MiniWoB checkout")

    from browsergym.core import _get_global_playwright
    from browsergym.miniwob import all as miniwob_tasks

    task = getattr(miniwob_tasks, task_class_name)(
        seed=1,
        base_url=(Path(source).resolve() / "miniwob/html/miniwob").as_uri() + "/",
        remove_human_display=False,
    )
    with _get_global_playwright().chromium.launch() as browser:
        page = browser.new_page()
        # 检查实际调度的计时器，避免为了验证旧时限等待 20 秒。
        page.add_init_script("""
            window.timeoutDelays = new Map();
            const setTimeoutOriginal = window.setTimeout;
            window.setTimeout = function (handler, delay, ...args) {
                const id = setTimeoutOriginal.call(window, handler, delay, ...args);
                window.timeoutDelays.set(id, delay);
                return id;
            };
        """)
        task.setup(page)
        assert page.evaluate("window.timeoutDelays.get(core.EP_TIMER)") == 1_000_000
        assert page.locator("#timer-countdown").inner_text().endswith("/ 1000sec")
