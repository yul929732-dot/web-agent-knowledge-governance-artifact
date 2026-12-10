"""-B 离线回归：候选窗口、FlowView 聚合、flow_execution 降级恒等式与 verify-run。

不连接模型 / WorkArena 实例；execute_flow 的真实运行入口通过 monkeypatch 隔离，
只验证降级、四类计数、事件账本与分母恒等式这些离线可判定的行为。
"""

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from web_agent_governance.contracts import (
    KnowledgeConfig,
    KnowledgeVersion,
    WorkArenaConfig,
    WorkArenaFixedConfig,
    fixed_config_sha256,
)
from web_agent_governance.evidence import experiment as experiment_module
from web_agent_governance.evidence import flow as flow_module
from web_agent_governance.evidence import flow_execution as fe
from web_agent_governance.evidence import research as research_module
from web_agent_governance.evidence.export import sha256_bytes
from web_agent_governance.evidence.flow import FlowBudget, FlowCase, FlowCreate, create_flow
from web_agent_governance.evidence.research import ResearchCriteria
from web_agent_governance.evidence.store import Store, StoreError

REPO = Path(__file__).resolve().parents[2]


def _research_flow() -> FlowCreate:
    """最小 protocol v1 策略流（离线 fixture，不是真实研究计划）。"""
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


def _attempt(attempt_id: str) -> fe.FlowAttempt:
    return fe.FlowAttempt(
        attempt_id=attempt_id,
        strategy="full_policy",
        case_id="case-1",
        role="formal",
    )


def _counts() -> dict[str, int]:
    return {key: 0 for key in fe._OUTCOME_KEYS} | {"skip_case_registration_failed": 0}


# ---------------------------------------------------------------------------
# C-4 / candidate_window：区分「普通库无窗口」与「治理流窗口未到」两种 None
# ---------------------------------------------------------------------------


def _fake_flow_state(strategy: str = "full_policy") -> tuple[object, list, str]:
    # _window_state 在下列各用例里被 monkeypatch，plan 内容不会被读取。
    return SimpleNamespace(), [], strategy


def test_candidate_window_state_not_in_flow(tmp_path):
    store = Store(tmp_path / "evidence")
    assert experiment_module.candidate_window_state(store) == (None, False)
    assert experiment_module.candidate_window(store) is None


def test_candidate_window_state_in_flow_window_not_reached(monkeypatch, tmp_path):
    monkeypatch.setattr(experiment_module, "context", lambda child: _fake_flow_state())
    monkeypatch.setattr(
        experiment_module, "_window_state", lambda plan, steps: (set(), set(), None)
    )
    store = Store(tmp_path / "evidence")
    # 调度层仍拿到 WATCH/None，但 in_flow=True 让候选创建层不得据此创建无绑定候选。
    assert experiment_module.candidate_window_state(store) == (None, True)
    assert experiment_module.candidate_window(store) is None


def test_candidate_window_state_in_flow_window_open(monkeypatch, tmp_path):
    monkeypatch.setattr(experiment_module, "context", lambda child: _fake_flow_state())
    monkeypatch.setattr(
        experiment_module, "_window_state", lambda plan, steps: ({1}, {"case-1"}, 2)
    )
    store = Store(tmp_path / "evidence")
    assert experiment_module.candidate_window_state(store) == (2, True)
    assert experiment_module.candidate_window(store) == 2


def test_candidate_window_state_rejects_static_strategy(monkeypatch, tmp_path):
    monkeypatch.setattr(
        experiment_module, "context", lambda child: _fake_flow_state("no_governance")
    )
    store = Store(tmp_path / "evidence")
    with pytest.raises(StoreError) as caught:
        experiment_module.candidate_window_state(store)
    assert caught.value.code == "flow_strategy_action_forbidden"


# ---------------------------------------------------------------------------
# C-8 / FlowView 聚合：任一 comparison 解析失败即整体回落并单列原因码
# ---------------------------------------------------------------------------


def _comparison_step(raw: dict) -> SimpleNamespace:
    return SimpleNamespace(request=SimpleNamespace(step_type="comparison"), result={"result": raw})


def test_flow_assessment_downgrades_on_any_parse_failure(monkeypatch):
    good = {"ok": True}
    bad = {"broken": True}

    def fake_validate(raw):
        if raw is bad:
            raise ValueError("corrupt comparison record")
        # 一条 verified/supported 记录：旧实现会因这条而把 unknown 抬成因果结论。
        return SimpleNamespace(
            causal_isolation="verified", causal_effect="supported", criteria_status="met"
        )

    monkeypatch.setattr(research_module.ComparisonResult, "model_validate", fake_validate)
    isolation, effect, criteria, reasons = flow_module._flow_assessment(
        [_comparison_step(good), _comparison_step(bad)]
    )
    assert (isolation, effect, criteria) == (
        "unverified",
        "unknown",
        "not_evaluated_unverified",
    )
    assert reasons == ["comparison_parse_failed"]


def test_flow_assessment_aggregates_when_all_records_valid(monkeypatch):
    monkeypatch.setattr(
        research_module.ComparisonResult,
        "model_validate",
        lambda raw: SimpleNamespace(
            causal_isolation="verified", causal_effect="supported", criteria_status="met"
        ),
    )
    isolation, effect, criteria, reasons = flow_module._flow_assessment(
        [_comparison_step({"a": 1}), _comparison_step({"b": 2})]
    )
    assert (isolation, effect, criteria) == ("verified", "supported", "met")
    assert reasons == []


# ---------------------------------------------------------------------------
# C-10 / 辅助函数：事件原因码、skip_case 登记返回值
# ---------------------------------------------------------------------------


def test_usage_unknown_event_carries_reason_code_and_none_usage():
    event = fe._usage_unknown_event(
        "flow_x", _attempt("a1"), "s1", "model_calls", "prepared_requests_unknown"
    )
    assert event["event"] == "usage_unknown"
    assert event["reason_code"] == "prepared_requests_unknown"
    assert event["usage_field"] == "model_calls"
    assert event["usage"] is None
    assert event["flow_id"] == "flow_x"


def test_record_skip_case_returns_false_and_logs_event_on_failure(tmp_path, monkeypatch):
    store = Store(tmp_path / "evidence")
    directory = tmp_path / "execution"
    directory.mkdir()

    def boom(*args, **kwargs):
        raise StoreError("injected_registration_failure", "offline fixture")

    monkeypatch.setattr(fe, "append_flow_step", boom)
    assert (
        fe._record_skip_case(store, directory, "flow_x", _attempt("a1"), "usage_unknown") is False
    )
    events = (directory / "flow-execution-events.jsonl").read_text(encoding="utf-8")
    assert "skip_case_registration_failed" in events
    assert "injected_registration_failure" in events


# ---------------------------------------------------------------------------
# C-9 / 分母恒等式：正面解释完整、分母缺口与登记失败缺口都抛 mismatch
# ---------------------------------------------------------------------------


def test_check_denominator_accepts_fully_explained_batch():
    counts = _counts()
    counts["not_executed"] = 2
    fe._check_denominator(2, 0, counts)


def test_check_denominator_rejects_unexplained_batch():
    counts = _counts()
    counts["not_executed"] = 1
    with pytest.raises(StoreError) as caught:
        fe._check_denominator(2, 0, counts)
    assert caught.value.code == "flow_denominator_mismatch"


def test_check_denominator_rejects_skip_failures_exceeding_not_executed():
    counts = _counts()
    counts["not_executed"] = 1
    counts["skip_case_registration_failed"] = 2
    with pytest.raises(StoreError) as caught:
        fe._check_denominator(1, 0, counts)
    assert caught.value.code == "flow_denominator_mismatch"


# ---------------------------------------------------------------------------
# C-9 / execute_flow 离线降级链：usage_unknown → case_not_executed → 四类计数
# ---------------------------------------------------------------------------


def _bad_usage_step() -> SimpleNamespace:
    # 已登记的 run step 缺失 usage 字段：触发 usage_unknown 降级分支，
    # 让该 attempt 记未执行并继续，不触碰真实运行入口。
    return SimpleNamespace(
        request=SimpleNamespace(activity=None, step_type="run", step_id="s1"),
        result={},
    )


def _run_degraded_batch(tmp_path, monkeypatch, skip_registered: bool):
    store = Store(tmp_path / "evidence")
    flow = create_flow(store, _research_flow())
    monkeypatch.setattr(fe, "flow_steps", lambda *args, **kwargs: [_bad_usage_step()])
    monkeypatch.setattr(fe, "_record_skip_case", lambda *args, **kwargs: skip_registered)
    attempts = fe.FlowExecute(attempts=[_attempt("a1"), _attempt("a2")])
    view = fe.execute_flow(store, flow.flow_id, attempts, allow_instance=True, allow_api=True)
    directory = store.root / "flows" / flow.flow_id / "execution"
    return view, directory


def test_execute_flow_usage_unknown_is_reported_not_released(tmp_path, monkeypatch):
    view, directory = _run_degraded_batch(tmp_path, monkeypatch, skip_registered=True)
    assert view.attempts == []  # 无 attempt 真正执行
    assert view.outcome_counts["not_executed"] == 2
    assert view.outcome_counts["skip_case_registration_failed"] == 0
    assert set(fe._OUTCOME_KEYS) <= set(view.outcome_counts)
    assert view.usage_unknown_events  # usage_unknown 单列且带原因码
    assert all(e["usage"] is None and e["reason_code"] for e in view.usage_unknown_events)
    events = (directory / "flow-execution-events.jsonl").read_text(encoding="utf-8")
    assert "case_not_executed" in events
    assert "usage_unknown" in events


def test_execute_flow_skip_registration_failure_is_counted(tmp_path, monkeypatch):
    # C-10：_record_skip_case 返回 False 时，计数如实反映到报告，不再被忽略。
    view, directory = _run_degraded_batch(tmp_path, monkeypatch, skip_registered=False)
    assert view.outcome_counts["not_executed"] == 2
    assert view.outcome_counts["skip_case_registration_failed"] == 2
    events = (directory / "flow-execution-events.jsonl").read_text(encoding="utf-8")
    assert "case_not_executed" in events


# ---------------------------------------------------------------------------
# C-9 / verify-run：cli.py 由 -C 独占，本轮只用 subprocess 如实验证能否跑通
# ---------------------------------------------------------------------------


def _wkg(*args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONPATH": "src"}
    return subprocess.run(
        ["uv", "run", "wkg", *args],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )


def test_verify_run_cli_is_registered():
    proc = _wkg("verify-run", "--help")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "--run-id" in proc.stdout


def test_verify_run_cli_recomputes_from_raw_artifacts(tmp_path):
    from web_agent_governance import cli
    from web_agent_governance.evidence.export import publish_episode, write_json
    from web_agent_governance.evidence.publication import import_run

    source = tmp_path / "run"
    source.mkdir()
    write_json(source / "resolved_config.json", {})
    cli.provenance(source)
    write_json(source / "worker-result.json", {"status": "succeeded"})
    publish_episode(source)
    store = Store(tmp_path / "data")
    run_id = import_run(store, source)

    proc = _wkg("verify-run", "--run-id", run_id, "--data-root", str(store.root))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["status"] == "verified" and payload["run_id"] == run_id
