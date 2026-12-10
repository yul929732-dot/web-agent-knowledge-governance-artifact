"""实验分区、计划分母、原始证据和失败门槛回归。"""

import json
from types import SimpleNamespace

import pytest

from web_agent_governance.contracts import KnowledgeVersion, WorkArenaConfig, fixed_config_sha256
from web_agent_governance.evidence import experiment
from web_agent_governance.evidence.experiment import (
    ExperimentProtocol,
    action_criteria,
    check_attempt,
    compile_protocol,
    next_work,
    prepare_experiment,
)
from web_agent_governance.evidence.experiment_report import build_report, measured, paired_interval
from web_agent_governance.evidence.flow import FlowStepRequest, append_flow_step
from web_agent_governance.evidence.isolation import merge_projection
from web_agent_governance.evidence.store import Store, StoreError


def protocol():
    from web_agent_governance.contracts import (
        CreateUserConfig,
        FilterIncidentConfig,
        OffboardUserConfig,
        WorkArenaFixedConfig,
    )

    units = []
    fixed = [
        WorkArenaFixedConfig(),
        FilterIncidentConfig(
            filter_columns=("state", "priority"), filter_kind="AND", filter_values=("1", "1")
        ),
        CreateUserConfig(
            template_record=dict(
                user_name="fixture",
                first_name="Fixture",
                last_name="User",
                email="fixture@example.test",
            )
        ),
        OffboardUserConfig(),
    ]
    for family, task in enumerate(
        ("sort-asset-list", "filter-incident-list", "create-user", "offboard-user")
    ):
        task = "workarena.servicenow." + task
        tables = (
            (("alm_asset", "asset_tag"),)
            if family == 0
            else (("incident", "number"),)
            if family == 1
            else (("sys_user", "user_name"),)
            if family == 2
            else (("sys_user", "user_name"), ("alm_hardware", "asset_tag"))
        )
        config = WorkArenaConfig(
            purpose="workarena_oku_replay",
            task_name=task,
            knowledge=dict(enabled=True, path="knowledge-snapshot.json"),
            fixed_config=fixed[family],
            source_config_sha256="a" * 64,
            fixed_config_sha256=fixed_config_sha256(fixed[family]),
            instance_host="https://workarenapublic25.service-now.com",
            instance_label="offline",
            state_capture=dict(
                protocol_id="offline",
                scope="Explicit fixture scope",
                collector="test",
                normalization_notes="Stable keys",
                queries=[
                    dict(table=t, fields=["sys_id", k], query="sys_idISNOTEMPTY", max_rows=20)
                    for t, k in tables
                ],
                identity_keys=dict(tables),
            ),
        )
        for condition in range(3):
            text = f"Offline fixture condition {condition}"
            baseline = KnowledgeVersion(
                oku_id=f"fixture-{family}-{condition}",
                version=1,
                purpose="workarena_oku_replay",
                scope_task=task,
                content=text,
                content_sha256=__import__("hashlib").sha256(text.encode()).hexdigest(),
            )
            units.append(
                dict(
                    baseline=baseline,
                    source=dict(
                        kind="constructed",
                        reference="test_experiment.py",
                        author="fixture",
                        rationale="Test conditions",
                    ),
                    configurations=[config],
                    budget=dict(
                        max_model_calls=1000,
                        max_prompt_tokens=10000000,
                        max_steps=1000,
                        max_state_read_queries=1000,
                    ),
                )
            )
    return ExperimentProtocol(protocol_id="offline", first_seed=100, units=units)


def prepared(tmp_path, monkeypatch):
    monkeypatch.setattr(
        experiment,
        "check_protocol",
        lambda p: {"ready": True, "protocol_sha256": experiment.digest(p.model_dump(mode="json"))},
    )
    store = Store(tmp_path / "store")
    return store, prepare_experiment(store, protocol(), tmp_path / "package")


def test_frozen_partitions_and_determinism():
    plans = compile_protocol(protocol())
    assert len(plans) == 12
    assert sum(c.phase == "formal" for p in plans for c in p.cases) * 3 == 288
    assert len({c.config.seed for p in plans for c in p.cases}) == 624
    assert plans == compile_protocol(protocol())
    assert action_criteria("DELEGATE").min_relative_prompt_savings == 0.1
    assert action_criteria("REVISE").min_success_gain == 0.1
    assert plans[0].strategy_order != plans[1].strategy_order


def test_sequence_roles_and_validation_control():
    plan = compile_protocol(protocol())[0]
    check_attempt(plan, [], "case-01", "calibration", "first")
    with pytest.raises(StoreError, match="preceding"):
        check_attempt(plan, [], "case-02", "calibration", "second")
    with pytest.raises(StoreError, match="phase"):
        check_attempt(plan, [], "case-01", "formal", "bad")
    steps = [
        SimpleNamespace(
            request=SimpleNamespace(
                experiment_event=None,
                step_type="run",
                case_id=f"case-{i:02}",
                attempt_role="calibration",
            )
        )
        for i in range(1, 5)
    ]
    with pytest.raises(StoreError, match="governance"):
        check_attempt(plan, steps, "case-05", "formal", "bad")
    with pytest.raises(StoreError, match="Control"):
        check_attempt(plan, steps, "case-13", "candidate", "bad")
    prior = SimpleNamespace(
        request=SimpleNamespace(
            step_type="run",
            case_id="case-13",
            attempt_role="control",
            experiment_event=None,
            step_id="failed-control",
        ),
        result={"assessment": {"status": "infrastructure_error"}},
    )
    with pytest.raises(StoreError, match="already"):
        check_attempt(plan, steps + [prior], "case-13", "control", "retry-control")
    check_attempt(plan, steps + [prior], "case-13", "control", "retry-control", "failed-control")


def test_empty_experiment_keeps_all_planned_slots(tmp_path, monkeypatch):
    store, manifest = prepared(tmp_path, monkeypatch)
    report = build_report(store, manifest["experiment_id"])
    assert len(report["slots"]) == 288
    assert all(
        s["planned"] == 96 and s["outcomes"]["unexecuted"] == 96 for s in report["summaries"]
    )
    assert report["contrasts"][0]["pairs"] == 96
    work = next_work(store, manifest["flow_ids"][0])
    assert work["attempts"][0]["role"] == "calibration"
    assert (
        json.loads((tmp_path / "package/manifest.json").read_bytes())["experiment_id"]
        == manifest["experiment_id"]
    )


def test_skip_slots_and_window_cannot_close_early(tmp_path, monkeypatch):
    store, manifest = prepared(tmp_path, monkeypatch)
    flow_id = manifest["flow_ids"][0]
    for i in range(1, 5):
        append_flow_step(
            store,
            flow_id,
            FlowStepRequest(
                strategy="no_governance",
                step_id=f"skip-{i}",
                step_type="experiment",
                experiment_event=dict(
                    kind="skip_case",
                    case_id=f"case-{i:02}",
                    author="reviewer",
                    reason="Stopped by operator",
                ),
            ),
        )
    append_flow_step(
        store,
        flow_id,
        FlowStepRequest(
            strategy="no_governance",
            step_id="close-1",
            step_type="experiment",
            experiment_event=dict(
                kind="close_window",
                window=1,
                outcome="keep",
                author="reviewer",
                reason="Static baseline",
            ),
        ),
    )
    with pytest.raises(StoreError, match="already"):
        append_flow_step(
            store,
            flow_id,
            FlowStepRequest(
                strategy="no_governance",
                step_id="close-again",
                step_type="experiment",
                experiment_event=dict(
                    kind="close_window",
                    window=1,
                    outcome="keep",
                    author="reviewer",
                    reason="Duplicate",
                ),
            ),
        )


def test_projection_conflicts_and_unknown_costs():
    assert merge_projection([{"sys_id": "1", "a": "x"}], [{"sys_id": "1", "b": "y"}]) == [
        {"sys_id": "1", "a": "x", "b": "y"}
    ]
    with pytest.raises(ValueError, match="Conflicting"):
        merge_projection([{"sys_id": "1", "a": "x"}], [{"sys_id": "1", "a": "y"}])
    assert measured([2, None]) == dict(value=None, known_sum=2, missing=1, count=2)
    assert paired_interval({"a": [0, 1], "b": [-1, 0]}, 42) == paired_interval(
        {"a": [0, 1], "b": [-1, 0]}, 42
    )


def test_old_flow_metadata_remains_absent():
    from test_policy_flow import research_flow

    raw = research_flow().model_dump(mode="json")
    assert "protocol_version" not in raw
    assert "phase" not in raw["cases"][0]


def test_api_next_and_report_keep_planned_denominator(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from web_agent_governance.api.app import create_app

    store, manifest = prepared(tmp_path, monkeypatch)
    client = TestClient(create_app(store.root), base_url="http://127.0.0.1:8000")
    response = client.get(f"/api/v1/research/flows/{manifest['flow_ids'][0]}/next")
    assert response.status_code == 200
    assert response.json()["attempts"][0]["role"] == "calibration"
    report = client.get(f"/api/v1/research/experiments/{manifest['experiment_id']}/report")
    assert report.status_code == 200
    assert [r["planned"] for r in report.json()["summaries"]] == [96, 96, 96]


def test_guard_freeze_accepts_explicit_shared_observation_budget(tmp_path):
    from web_agent_governance.evidence.governance import decide, read_active, register_version
    from web_agent_governance.evidence.governance_contracts import DecisionCreate
    from web_agent_governance.runtime.knowledge_freeze import freeze_selection

    unit = protocol().units[-1]
    knowledge = KnowledgeVersion.model_validate(
        unit.baseline.model_dump(mode="json")
        | {
            "placement": "guard",
            "guard_predicate": {"kind": "offboard_unassign_before_user_delete"},
        }
    )
    store = Store(tmp_path / "evidence")
    register_version(store, knowledge)
    decide(
        store,
        knowledge.oku_id,
        DecisionCreate(
            operation_id="fixture-init",
            action="initialize",
            actor="fixture",
            reason="Offline frozen baseline",
            expected_revision=0,
            target_version=1,
            basis="baseline_selection",
        ),
    )
    config = unit.configurations[0]
    selection = read_active(store, knowledge.oku_id)
    with pytest.raises(ValueError, match="budget"):
        freeze_selection(tmp_path / "rejected", config, selection, knowledge.oku_id)
    config = WorkArenaConfig.model_validate(
        config.model_dump(mode="json") | {"rule_observation_queries": 2}
    )
    frozen = freeze_selection(tmp_path / "accepted", config, selection, knowledge.oku_id)
    assert frozen.config.rule_observation_queries == 2


def test_second_window_guard_retirement_checks_actual_placement(tmp_path, monkeypatch):
    from web_agent_governance.evidence import research
    from web_agent_governance.evidence.research import ComparisonCreate, RunAssessment, RunPair

    unit = protocol().units[-1]
    source = unit.baseline.model_dump(mode="json") | {
        "placement": "guard",
        "guard_predicate": {"kind": "offboard_unassign_before_user_delete"},
    }
    target = source | {"lifecycle": "retired"}

    def assess(store, run_id):
        fact = RunAssessment(
            run_id=run_id,
            status="succeeded",
            evidence_integrity="valid",
            setup_completed=True,
            outcome_success=True,
            exposure="absent",
            knowledge_enabled=True,
            request_count=1,
            response_count=1,
            code_sha256="a" * 64,
            observed_model_ids=["fixture-model"],
        )
        return fact, unit.configurations[0], ({}, source if run_id == "control" else target)

    monkeypatch.setattr(research, "_assessment", assess)
    monkeypatch.setattr(research, "_compatible", lambda *args: (True, True, []))
    monkeypatch.setattr(research, "verify_isolation", lambda *args: [])
    pair = RunPair(pair_key="fixture", control_run_id="control", treatment_run_id="treatment")
    request = ComparisonCreate(protocol_id="offline", comparison_type="lifecycle", pairs=[pair])
    result = research._pair_assessment(Store(tmp_path), request, pair)
    assert result.exposure_verified
