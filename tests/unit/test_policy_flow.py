"""Decision Policy与三策略Evidence flow 的离线契约检查。"""

from datetime import UTC, datetime
from pathlib import Path

from web_agent_governance.contracts import (
    KnowledgeConfig,
    KnowledgeVersion,
    WorkArenaConfig,
    WorkArenaFixedConfig,
    fixed_config_sha256,
)
from web_agent_governance.evidence.export import sha256_bytes
from web_agent_governance.evidence.flow import (
    FlowBudget,
    FlowCase,
    FlowCreate,
    FlowStepRequest,
    append_flow_step,
    create_flow,
    flow_steps,
)
from web_agent_governance.evidence.policy import (
    PolicyComparisonFact,
    PolicyRequest,
    SourcedJudgment,
    _recommend,
)
from web_agent_governance.evidence.research import ResearchCriteria
from web_agent_governance.evidence.store import Store


def policy_request(values: dict[str, str]) -> PolicyRequest:
    defaults = {
        "knowledge_relation": "supported",
        "evidence_sufficiency": "sufficient",
        "interaction": "clear",
        "content_validity": "valid",
        "scope": "valid",
        "risk": "low",
        "determinizable": "no",
        "model_sufficiency": "insufficient",
    }
    defaults.update(values)
    asserted_at = datetime(2026, 10, 28, tzinfo=UTC)
    return PolicyRequest(
        oku_id="offline-policy",
        source_version=1,
        run_ids=["offline-run"],
        judgments=[
            SourcedJudgment(
                dimension=dimension,
                value=value,
                source_ref="offline-fixture.md#evidence",
                author_ref="offline-reviewer",
                asserted_at=asserted_at,
                rationale="Offline policy rule verification.",
            )
            for dimension, value in defaults.items()
        ],
    )


def test_policy_requires_evidence_before_recommending_actions():
    assert _recommend(policy_request({"knowledge_relation": "unknown"}), [])[0] == "WATCH"
    assert _recommend(policy_request({"knowledge_relation": "not_supported"}), [])[0] == "RESIDUAL"
    assert (
        _recommend(policy_request({"content_validity": "invalid", "scope": "local_mismatch"}), [])[
            0
        ]
        == "REVISE"
    )
    assert (
        _recommend(policy_request({"content_validity": "invalid", "scope": "global_invalid"}), [])[
            0
        ]
        == "RETIRE"
    )
    assert _recommend(policy_request({"risk": "high", "determinizable": "yes"}), [])[0] == "GUARD"

    comparison = PolicyComparisonFact(
        comparison_id="comparison_" + "a" * 64,
        comparison_type="knowledge_on_off",
        status="passed",
        causal_isolation="verified",
        causal_effect="supported",
        eligible_pair_count=2,
        model_sufficiency_contrast=True,
    )
    assert (
        _recommend(policy_request({"model_sufficiency": "sufficient"}), [comparison])[0]
        == "DELEGATE"
    )
    comparison = comparison.model_copy(
        update={"causal_isolation": "unverified", "causal_effect": "unknown"}
    )
    assert (
        _recommend(policy_request({"model_sufficiency": "sufficient"}), [comparison])[0] == "WATCH"
    )


def research_flow() -> FlowCreate:
    case = WorkArenaFixedConfig(
        goal='Sort the "assets" list by the following fields:\n - Asset tag (descending)',
        sort_fields=("asset_tag",),
    )
    config = WorkArenaConfig(
        purpose="workarena_oku_replay",
        seed=1,
        knowledge=KnowledgeConfig(enabled=True, path="knowledge-snapshot.json"),
        fixed_config=case,
        source_config_sha256="b" * 64,
        fixed_config_sha256=fixed_config_sha256(case),
        instance_host="https://workarenapublic25.service-now.com",
        instance_label="offline-flow",
    )
    content = "Frozen policy flow baseline."
    baseline = KnowledgeVersion(
        oku_id="offline-flow",
        version=1,
        purpose="workarena_oku_replay",
        scope_task=config.task_name,
        content=content,
        content_sha256=sha256_bytes(content.encode()),
    )
    return FlowCreate(
        protocol_id="offline-policy-flow",
        baseline=baseline,
        cases=[FlowCase(case_id="case-1", config=config)],
        budget=FlowBudget(max_model_calls=8, max_prompt_tokens=16_384, max_steps=8),
        criteria=ResearchCriteria(
            minimum_pairs=1,
            max_success_drop=0,
            max_regression_rate=0,
            min_prompt_token_savings=1,
        ),
    )


def test_policy_flow_uses_isolated_stores_and_records_interruptions(tmp_path):
    store = Store(tmp_path / "evidence")
    flow = create_flow(store, research_flow())
    assert flow.status == "ready"
    assert flow.causal_isolation == "unverified"
    assert flow.causal_effect == "unknown"
    assert len(set(flow.evidence_roots.values())) == 3
    for root in flow.evidence_roots.values():
        assert (tmp_path / "evidence" / "flows" / flow.flow_id).resolve() in Path(
            root
        ).resolve().parents

    interrupted = append_flow_step(
        store,
        flow.flow_id,
        FlowStepRequest(strategy="no_governance", step_id="interrupt-1", step_type="interrupt"),
    )
    resumed = append_flow_step(
        store,
        flow.flow_id,
        FlowStepRequest(strategy="no_governance", step_id="resume-1", step_type="resume"),
    )

    assert interrupted.status == "interrupted"
    assert resumed.status == "completed"
    assert [
        step.request.step_type for step in flow_steps(store, flow.flow_id, "no_governance")
    ] == [
        "interrupt",
        "resume",
    ]
