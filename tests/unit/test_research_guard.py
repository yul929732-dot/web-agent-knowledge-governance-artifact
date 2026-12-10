"""研究比较与 Guard 判据的离线回归，不访问模型或 ServiceNow。"""

import pytest
from pydantic import ValidationError

from web_agent_governance.evidence import research
from web_agent_governance.evidence.research import (
    ComparisonCreate,
    ComparisonResult,
    PairAssessment,
    ResearchCriteria,
    RunAssessment,
    RunPair,
)
from web_agent_governance.evidence.store import Store
from web_agent_governance.runtime.guard import VisibleField, assess_offboard_delete


def test_unfrozen_shared_instance_pair_never_supports_causal_effect(tmp_path, monkeypatch):
    control = RunAssessment(
        run_id="control",
        status="succeeded",
        evidence_integrity="valid",
        exposure="absent",
        request_count=1,
        response_count=1,
        outcome_success=True,
    )
    treatment = RunAssessment(
        run_id="treatment",
        status="succeeded",
        evidence_integrity="valid",
        exposure="full",
        request_count=1,
        response_count=1,
        outcome_success=True,
    )
    pair = PairAssessment(
        pair_key="case-1",
        control=control,
        treatment=treatment,
        outcome_eligible=True,
        isolation="unverified",
        initial_state_matched=True,
        exposure_verified=True,
        success_delta=0,
        regression=False,
        prompt_token_savings=20,
        reasons=["shared_workarena_database_not_frozen"],
    )
    monkeypatch.setattr(research, "_pair_assessment", lambda _store, _request, _pair: pair)
    request = ComparisonCreate(
        protocol_id="offline-test",
        comparison_type="knowledge_on_off",
        pairs=[RunPair(pair_key="case-1", control_run_id="control", treatment_run_id="treatment")],
        criteria=ResearchCriteria(
            minimum_pairs=1,
            max_success_drop=0,
            max_regression_rate=0,
            min_prompt_token_savings=10,
        ),
    )

    result = research._result(
        Store(tmp_path / "evidence"), request, "comparison_" + "b" * 64, "a" * 64
    )

    assert result.pairs[0].initial_state_matched is True
    assert result.pairs[0].isolation == "unverified"
    assert result.causal_isolation == "unverified"
    assert result.causal_effect == "unknown"
    assert result.eligible_pair_count == 0
    assert result.mean_success_delta is None
    assert result.mean_prompt_token_savings is None
    assert result.criteria_status == "not_evaluated_unverified"
    assert result.status == "descriptive_only"
    with pytest.raises(ValidationError, match="cannot establish causal"):
        ComparisonResult.model_validate(
            result.model_dump(mode="json")
            | {
                "causal_effect": "supported",
                "status": "passed",
                "eligible_pair_count": 1,
                "mean_prompt_token_savings": 20,
            }
        )


def test_visible_guard_has_deterministic_allow_block_and_unknown_states():
    assert assess_offboard_delete([VisibleField("Assigned to", "")]).decision == "allow"
    assert assess_offboard_delete([VisibleField("assigned_to", "Casey User")]).decision == "block"
    assert assess_offboard_delete([VisibleField("assigned_to", None)]).decision == "unknown"
    assert assess_offboard_delete([VisibleField("asset_tag", "P12345678")]).decision == "unknown"


def test_research_model_identity_comes_from_public_response_events(tmp_path):
    events = tmp_path / "events.jsonl"
    events.write_text(
        '{"event":"http_request_prepared","provider":"configured-alias"}\n'
        '{"event":"http_response","response":{"model":"public-model-2026-10"}}\n'
        '{"event":"http_response","response":{}}\n'
    )

    assert research._observed_model_ids(events) == ["public-model-2026-10"]
