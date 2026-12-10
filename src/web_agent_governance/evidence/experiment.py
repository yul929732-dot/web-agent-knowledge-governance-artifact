"""冻结实验协议、阶段检查和可恢复的人工作业。所有远程执行沿用 flow-run。"""

import json
from collections import Counter
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from web_agent_governance.contracts import Contract, KnowledgeVersion, WorkArenaConfig
from web_agent_governance.evidence.export import utc_now
from web_agent_governance.evidence.flow import (
    _STRATEGIES,
    FlowBudget,
    FlowCase,
    FlowCreate,
    FlowStepRequest,
    FlowStepView,
    FlowStrategy,
    create_flow,
    flow_steps,
    get_flow,
)
from web_agent_governance.evidence.research import ResearchCriteria
from web_agent_governance.evidence.store import Store, StoreError


def canonical(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value: object) -> str:
    return sha256(canonical(value).encode()).hexdigest()


class KnowledgeSource(Contract):
    kind: Literal["trace_derived", "documentation_derived", "constructed"]
    reference: str = Field(min_length=1)
    author: str = Field(min_length=1)
    rationale: str = Field(min_length=1)


class ExperimentUnit(Contract):
    baseline: KnowledgeVersion
    source: KnowledgeSource
    configurations: list[WorkArenaConfig] = Field(min_length=1)
    budget: FlowBudget


class ExperimentProtocol(Contract):
    schema_version: Literal[2] = 2
    compiler_version: Literal[1] = 1
    protocol_id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,47}$")
    units: list[ExperimentUnit] = Field(min_length=12, max_length=12)
    first_seed: int = Field(ge=0, le=98848)
    bootstrap_seed: int = 20261103
    bootstrap_samples: Literal[10000] = 10000
    retirement_benefit: Literal["success", "tokens"] = "tokens"

    @model_validator(mode="after")
    def balanced(self) -> "ExperimentProtocol":
        expected = {
            "workarena.servicenow." + name
            for name in ("sort-asset-list", "filter-incident-list", "create-user", "offboard-user")
        }
        counts = Counter(unit.baseline.scope_task for unit in self.units)
        if set(counts) != expected or set(counts.values()) != {3}:
            raise ValueError("Protocol requires three units in each of four task families")
        if len({u.baseline.oku_id for u in self.units}) != 12:
            raise ValueError("Each unit requires a unique OKU")
        models = {
            canonical(c.model.model_dump(mode="json")) for u in self.units for c in u.configurations
        }
        if len(models) != 1:
            raise ValueError("The primary experiment requires one frozen model configuration")
        for unit in self.units:
            if unit.baseline.placement != "language" or unit.baseline.lifecycle != "active":
                raise ValueError("Experiments start with active language baselines")
            for config in unit.configurations:
                if config.task_name != unit.baseline.scope_task or config.state_capture is None:
                    raise ValueError("Every case requires matching task scope and state capture")
                if config.state_capture.protocol_id != self.protocol_id:
                    raise ValueError("State capture must use the experiment protocol ID")
        return self


def action_criteria(action: str, retirement_benefit: str = "tokens") -> ResearchCriteria:
    common = dict(minimum_pairs=10, max_success_drop=0, max_regression_rate=0)
    if action == "REVISE" or action == "RETIRE" and retirement_benefit == "success":
        return ResearchCriteria(**common, min_success_gain=0.1)
    if action == "GUARD":
        return ResearchCriteria(**common, min_success_gain=0)
    return ResearchCriteria(
        **common,
        min_prompt_token_savings=1,
        min_relative_prompt_savings=0.1 if action == "DELEGATE" else None,
    )


def compile_protocol(protocol: ExperimentProtocol) -> list[FlowCreate]:
    plans = []
    for index, unit in enumerate(protocol.units):
        cases = []
        for position in range(52):
            variant = (0 if position < 8 else 1) if position < 12 else position
            base = unit.configurations[variant % len(unit.configurations)]
            config = WorkArenaConfig.model_validate(
                base.model_dump(mode="json")
                | {
                    "seed": protocol.first_seed + index * 100 + position,
                }
            )
            if position < 12:
                cases.append(
                    FlowCase(
                        case_id=f"case-{position + 1:02}",
                        config=config,
                        phase="calibration" if position < 4 else "formal",
                        position=position + 1,
                    )
                )
            else:
                slot = position - 12
                cases.append(
                    FlowCase(
                        case_id=f"case-{position + 1:02}",
                        config=config,
                        phase="validation",
                        window=slot // 20 + 1,
                        block="candidate" if slot % 20 < 10 else "sufficiency",
                    )
                )
        order = list(_STRATEGIES[index % 3 :] + _STRATEGIES[: index % 3])
        plans.append(
            FlowCreate(
                protocol_id=protocol.protocol_id,
                protocol_version=2,
                baseline=unit.baseline,
                cases=cases,
                budget=unit.budget,
                criteria=action_criteria("GUARD"),
                governance_windows=[4, 8],
                retirement_benefit=protocol.retirement_benefit,
                strategy_order=order,
            )
        )
    return plans


def check_protocol(protocol: ExperimentProtocol, verify_sources: bool = True) -> dict[str, object]:
    plans = compile_protocol(protocol)
    issues = []
    for unit in protocol.units:
        if "REPLACE" in unit.source.author:
            issues.append(f"{unit.baseline.oku_id}: replace the knowledge author placeholder")
        if any(
            c.state_capture is not None and "REPLACE" in c.state_capture.collector
            for c in unit.configurations
        ):
            issues.append(f"{unit.baseline.oku_id}: replace the state collector placeholder")
    for plan in plans:
        # 单次最坏预留必须可被总预算支付；实际调度继续逐次预留。
        for case in plan.cases:
            c = case.config
            if c.model.max_calls * c.model.max_input_tokens > plan.budget.max_prompt_tokens:
                issues.append(f"{plan.baseline.oku_id}: prompt reservation exceeds flow budget")
        if verify_sources:
            from web_agent_governance.contracts import workarena_config_matches_source
            from web_agent_governance.runtime.workarena import source_paths

            for config in {
                canonical(c.config.model_dump(mode="json")): c.config for c in plan.cases
            }.values():
                try:
                    raw = Path(source_paths(config.task_name)["task_config"]).read_bytes()
                    if (
                        sha256(raw).hexdigest() != config.source_config_sha256
                        or not workarena_config_matches_source(config, raw)
                    ):
                        issues.append(f"{plan.baseline.oku_id}: official source mismatch")
                        break
                except (OSError, ImportError, RuntimeError) as error:
                    issues.append(
                        f"{plan.baseline.oku_id}: runtime source unavailable ({type(error).__name__})"
                    )
                    break
    return {
        "ready": not issues,
        "issues": issues,
        "flows": 12,
        "main_cases": 144,
        # 分母口径：288 = 12 flows × 8 formal main cases × 3 strategies，是计划值
        # 而非已跑次数；报告须满足「已执行 + 未执行 + 各类异常 = 计划分母」恒等式。
        "formal_slots": 288,
        "calibration_slots": 144,
        "validation_cases": 480,
        "protocol_sha256": digest(protocol.model_dump(mode="json")),
    }


def prepare_experiment(
    store: Store, protocol: ExperimentProtocol, output: Path
) -> dict[str, object]:
    checked = check_protocol(protocol)
    if not checked["ready"]:
        raise StoreError("experiment_configuration_invalid", canonical(checked), 422)
    raw = canonical(protocol.model_dump(mode="json"))
    experiment_id = "experiment_" + sha256(raw.encode()).hexdigest()
    output.mkdir(parents=True, exist_ok=True)
    flow_ids = []
    for index, plan in enumerate(compile_protocol(protocol)):
        view = create_flow(store, plan)
        flow_ids.append(view.flow_id)
        case_directory = output / f"cases-{index + 1:02}"
        case_directory.mkdir(exist_ok=True)
        for case in plan.cases:
            (case_directory / f"{case.case_id}.json").write_text(
                canonical(case.config.model_dump(mode="json")) + "\n", encoding="utf-8"
            )
        (output / f"flow-{index + 1:02}.json").write_text(
            canonical(plan.model_dump(mode="json")) + "\n", encoding="utf-8"
        )
    with store.connect() as db:
        db.execute(
            "INSERT OR IGNORE INTO experiments VALUES(?,?,?,?,?)",
            (experiment_id, utc_now(), raw, sha256(raw.encode()).hexdigest(), canonical(flow_ids)),
        )
    manifest = {"experiment_id": experiment_id, "flow_ids": flow_ids, **checked}
    (output / "protocol.json").write_text(raw + "\n", encoding="utf-8")
    (output / "manifest.json").write_text(canonical(manifest) + "\n", encoding="utf-8")
    (output / "review-template.json").write_text(
        canonical(
            {
                "author": "REQUIRED",
                "reason": "REQUIRED",
                "window": 1,
                "kind": "close_window",
                "outcome": "keep",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return manifest


class ExperimentEvent(Contract):
    kind: Literal["close_window", "skip_case", "restore", "wait"]
    author: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    window: int | None = Field(default=None, ge=1, le=2)
    case_id: str | None = None
    policy_id: str | None = None
    decision_id: str | None = None
    outcome: Literal["keep", "activated", "retired", "rejected", "insufficient_evidence"] | None = (
        None
    )
    waiting_for: Literal["human_review", "reset", "recovery"] | None = None


def events(steps: list[FlowStepView]) -> list[ExperimentEvent]:
    return [
        ExperimentEvent.model_validate(s.request.experiment_event)
        for s in steps
        if s.request.step_type == "experiment" and s.request.experiment_event is not None
    ]


def skipped_slots(steps: list[FlowStepView]) -> set[tuple[str, FlowStrategy]]:
    """：执行器的 skip_case 登记（带作者/原因）经此计入分母与顺序 gate，
    让「未执行」对象单列成可核验账本，不从计划分母消失。"""
    return {
        (str(s.request.experiment_event["case_id"]), s.request.strategy)
        for s in steps
        if s.request.experiment_event and s.request.experiment_event.get("kind") == "skip_case"
    }


def _window_state(
    plan: FlowCreate, steps: list[FlowStepView]
) -> tuple[set[int | None], set[str | None], int | None]:
    """治理窗口的已登记事实，供 close_window / check_attempt / candidate_window 三处共用。

    返回 (已关闭窗口集合, 已完成主序列 case_id 集合, 当前可达且未关闭的开放窗口)。
    开放窗口为 None 表示「窗口未到 / 前缀未完成 / 全部关闭」：这是尚未执行的调度
    状态，不是异常，调用方返回 WATCH/None 并单列等待，绝不伪造窗口已到达。
    三处各自的阻断码与顺序 gate 保持原样（校验收敛整组不在本轮范围）。
    """
    closed = {e.window for e in events(steps) if e.kind == "close_window"}
    done: set[str | None] = {
        s.request.case_id
        for s in steps
        if s.request.step_type == "run" and s.request.attempt_role in {"formal", "calibration"}
    }
    done.update(c for c, _ in skipped_slots(steps))
    window = next((w for w in (1, 2) if w not in closed), None)
    if window is not None and any(
        c.position <= plan.governance_windows[window - 1] and c.case_id not in done
        for c in plan.cases
        if c.phase != "validation"
    ):
        window = None
    return closed, done, window


def check_attempt(
    plan: FlowCreate,
    steps: list[FlowStepView],
    case_id: str,
    role: str,
    attempt_id: str,
    retry_of: str | None = None,
) -> None:
    case = next((c for c in plan.cases if c.case_id == case_id), None)
    if case is None:
        raise StoreError("flow_case_mismatch", "Unknown frozen case")
    # 复用 _window_state 的已登记事实；以下顺序 gate 与阻断码保持原样。
    closed, completed, _open_window = _window_state(plan, steps)
    if case.phase != "validation":
        if role == "retry":
            if case.case_id not in completed:
                raise StoreError(
                    "retry_origin_required", "First planned attempt must precede retry"
                )
            return
        if role != case.phase or case.case_id in completed:
            # 此处顺序 gate 的冲突判定保持原样；execute_flow 里 experiment_slots
            # 表冲突已改「记未执行后继续」，不再抛错中断整批。
            raise StoreError("formal_slot_conflict", "Case phase or first-attempt slot conflicts")
        if any(
            c.position < case.position and c.case_id not in completed
            for c in plan.cases
            if c.phase != "validation"
        ):
            raise StoreError("experiment_sequence", "Complete preceding main cases first")
        if any(
            case.position > boundary and window not in closed
            for window, boundary in enumerate(plan.governance_windows, 1)
        ):
            raise StoreError("experiment_window_pending", "Close the preceding governance window")
    else:
        boundary = plan.governance_windows[(case.window or 1) - 1]
        if case.window in closed or any(
            c.position <= boundary and c.case_id not in completed
            for c in plan.cases
            if c.phase != "validation"
        ):
            raise StoreError(
                "experiment_validation_window", "Validation belongs to an open reached window"
            )
        allowed = (
            {"control", "candidate"} if case.block == "candidate" else {"control", "knowledge_off"}
        )
        if role not in allowed:
            raise StoreError("experiment_validation_role", "Role conflicts with validation block")
        prior = [s for s in steps if s.request.case_id == case_id and s.request.step_type == "run"]
        repeated = any(s.request.attempt_role == role for s in prior)
        origin = next(
            (s for s in prior if s.request.step_id == retry_of and s.request.attempt_role == role),
            None,
        )
        infrastructure_failure = (
            origin is not None
            and origin == next((s for s in reversed(prior) if s.request.attempt_role == role), None)
            and isinstance(assessment := origin.result.get("assessment"), dict)
            and assessment.get("status") == "infrastructure_error"
        )
        if repeated and not infrastructure_failure:
            raise StoreError(
                "experiment_pair_repeated",
                "Frozen pair side already exists; retry its latest infrastructure failure",
            )
        if role != "control" and not any(s.request.attempt_role == "control" for s in prior):
            raise StoreError("experiment_control_required", "Control precedes treatment and reset")


def process_event(
    child: Store,
    flow_id: str,
    strategy: FlowStrategy,
    request: FlowStepRequest,
    plan: FlowCreate,
    previous: list[FlowStepView],
) -> dict[str, object]:
    if plan.protocol_version != 2:
        raise StoreError("experiment_protocol_required", "Experiment events require protocol v2")
    event = ExperimentEvent.model_validate(request.experiment_event)
    if event.kind == "close_window":
        if event.window is None or event.outcome is None:
            raise StoreError("experiment_window_fields", "Window and outcome required")
        closed, done, _open_window = _window_state(plan, previous)
        if event.window in closed:
            raise StoreError("experiment_window_closed", "Window already closed")
        if any(
            c.position <= plan.governance_windows[event.window - 1] and c.case_id not in done
            for c in plan.cases
            if c.phase != "validation"
        ):
            raise StoreError("experiment_window_not_reached", "Window prefix remains incomplete")
        if strategy == "no_governance":
            if event.outcome != "keep" or event.policy_id or event.decision_id:
                raise StoreError(
                    "flow_strategy_action_forbidden", "Static strategy closes with keep"
                )
        else:
            policy_steps = [
                s
                for s in previous
                if s.request.step_type == "policy" and s.request.policy_id == event.policy_id
            ]
            if not policy_steps:
                raise StoreError("flow_policy_unregistered", "Window requires its recorded policy")
            from web_agent_governance.evidence.policy import get_policy

            policy, _ = get_policy(child, event.policy_id or "")
            recommendation = policy.decision.recommendation
            if (
                event.outcome == "keep"
                and recommendation not in {"KEEP", "WATCH", "RESIDUAL", "INTERACTION_PENDING"}
                and strategy != "retirement_only"
            ):
                raise StoreError(
                    "experiment_outcome_mismatch",
                    "An intervention needs a decision or insufficient-evidence outcome",
                )
            if event.outcome in {"activated", "retired", "rejected"}:
                if not event.decision_id or not any(
                    s.request.decision_id == event.decision_id
                    for s in previous
                    if s.request.step_type == "governance"
                ):
                    raise StoreError(
                        "flow_decision_receipt_required", "Window requires recorded human decision"
                    )
    elif event.kind == "skip_case":
        case = next((c for c in plan.cases if c.case_id == event.case_id), None)
        if case is None or case.phase == "validation":
            raise StoreError("experiment_skip_case", "Only main sequence cases have outcome slots")
        check_attempt(plan, previous, case.case_id, case.phase, request.step_id)
    elif event.kind == "restore":
        from web_agent_governance.evidence.governance import _decision, read_active

        with child.connect() as db:
            row = db.execute(
                "SELECT * FROM knowledge_decisions WHERE decision_id=?", (event.decision_id,)
            ).fetchone()
            if row is None:
                raise StoreError("restore_receipt_missing", "Restore requires persisted decision")
            receipt = _decision(db, row)
        if receipt.request.action != "rollback" or receipt.oku_id != plan.baseline.oku_id:
            raise StoreError("restore_receipt_mismatch", "Restore must target this OKU")
        active = read_active(child, plan.baseline.oku_id).knowledge
        if active.version != receipt.selected_version:
            raise StoreError("restore_active_mismatch", "Restored version must be active")
        return {
            "event": event.model_dump(mode="json"),
            "restored_snapshot_sha256": digest(active.model_dump(mode="json")),
        }
    elif event.waiting_for is None:
        raise StoreError("experiment_wait_reason", "Waiting event requires a work category")
    return {"event": event.model_dump(mode="json"), "recorded_at": utc_now()}


def next_work(store: Store, flow_id: str) -> dict[str, object]:
    flow = get_flow(store, flow_id)
    if flow.plan.protocol_version != 2:
        raise StoreError("experiment_protocol_required", "Use protocol v2 for scheduling")
    main = sorted((c for c in flow.plan.cases if c.phase != "validation"), key=lambda c: c.position)
    for case in main:
        for strategy in flow.plan.strategy_order:
            steps = flow_steps(store, flow_id, strategy)
            if any(
                s.request.case_id == case.case_id
                and s.request.attempt_role in {"formal", "calibration"}
                and s.request.step_type == "run"
                for s in steps
            ) or (case.case_id, strategy) in skipped_slots(steps):
                continue
            try:
                check_attempt(flow.plan, steps, case.case_id, case.phase, f"main-{case.case_id}")
            except StoreError as error:
                return {
                    "status": "waiting",
                    "strategy": strategy,
                    "reason": error.code,
                    "windows": [e.model_dump(mode="json") for e in events(steps)],
                }
            if flow.status not in {"ready", "running"}:
                return {"status": "waiting", "reason": flow.status, "strategy": strategy}
            return {
                "status": "ready",
                "flow_id": flow_id,
                "attempts": [
                    {
                        "attempt_id": f"main-{case.case_id}",
                        "strategy": strategy,
                        "case_id": case.case_id,
                        "role": case.phase,
                    }
                ],
            }
    return {"status": "complete", "flow_id": flow_id, "planned_formal_per_strategy": 8}


def context(child: Store) -> tuple[FlowCreate, list[FlowStepView], FlowStrategy] | None:
    """按已有的隔离store布局定位父流；普通研究库继续使用旧协议。"""
    if len(child.root.parents) < 4 or child.root.parent.name not in _STRATEGIES:
        return None
    parent_root = child.root.parents[3]
    if not (parent_root / "index.sqlite3").is_file():
        return None
    from typing import cast

    strategy = cast(FlowStrategy, child.root.parent.name)
    parent = Store(parent_root)
    flow_id = child.root.parents[1].name
    flow = get_flow(parent, flow_id)
    if flow.plan.protocol_version != 2:
        return None
    return flow.plan, flow_steps(parent, flow_id, strategy), strategy


def candidate_window_state(child: Store) -> tuple[int | None, bool]:
    """返回 (当前开放窗口或 None, 是否处于治理流隔离子流)。

    C-4：把「窗口是否开放」与「是否在治理流里」一起返回，让候选创建层区分两种 None：
      - 普通研究库（in_flow=False）：没有窗口概念，候选可不带窗口绑定（历史行为，
        validation_evidence 对 state is None 不做窗口校验）；
      - 治理流但窗口未到（in_flow=True, window=None）：这是调度层的 WATCH 信号，
        候选创建层不得据此创建无绑定候选，否则会被 validation_evidence 永久标
        candidate_window_missing，成为无效候选。
    窗口未到 / 前缀未完成 / 全部关闭一律返回 window=None，不抛异常（F11'）。
    """
    state = context(child)
    if state is None:
        return None, False
    plan, steps, strategy = state
    if strategy == "no_governance":
        # 静态策略不具备候选生成能力，属显式禁止；与「窗口未到」是两回事，别串。
        raise StoreError("flow_strategy_action_forbidden", "Static strategy has no candidates")
    _closed, _done, window = _window_state(plan, steps)
    return window, True


def candidate_window(child: Store) -> int | None:
    window, _in_flow = candidate_window_state(child)
    # 窗口未到 / 前缀未完成 / 全部关闭一律返回 None：这是尚未执行的调度状态，
    # 由上层给出 WATCH 或等待并单列，不再抛 experiment_window_not_reached 当异常。
    # C-4：这个 None 只对调度层是 WATCH；候选创建层请用 candidate_window_state 的
    # in_flow 判断，不得据此创建无窗口绑定的无效候选。本函数语义保持不变。
    return window


def _batch_bindings(
    child: Store,
    plan: FlowCreate,
    steps: list[FlowStepView],
    cases: list[FlowCase],
    comparison: object,
    treatment_role: str,
) -> list[str]:
    from web_agent_governance.evidence.flow import _check_case_config
    from web_agent_governance.evidence.research import ComparisonResult, _assessment

    if not isinstance(comparison, ComparisonResult):
        return ["frozen_batch_binding_mismatch"]
    registered = {step.request.run_id: step for step in steps if step.request.step_type == "run"}
    case_ids = {case.case_id for case in cases}
    matched = []
    for pair in comparison.pairs:
        control = registered.get(pair.control.run_id)
        treatment = registered.get(pair.treatment.run_id)
        if (
            control is None
            or treatment is None
            or control.request.case_id not in case_ids
            or control.request.case_id != treatment.request.case_id
            or control.request.attempt_role != "control"
            or treatment.request.attempt_role != treatment_role
            or control.sequence >= treatment.sequence
            or pair.isolation != "verified"
            or not pair.exposure_verified
            or not pair.outcome_eligible
        ):
            return ["frozen_batch_binding_mismatch"]
        # 选取同一轮中、试跑之前最近的control，不拼接不同重试轮次。
        prior_controls = [
            step
            for step in steps
            if step.request.step_type == "run"
            and step.request.case_id == control.request.case_id
            and step.request.attempt_role == "control"
            and step.sequence < treatment.sequence
        ]
        if max(step.sequence for step in prior_controls) != control.sequence:
            return ["frozen_batch_retry_mismatch"]
        for run in (pair.control, pair.treatment):
            _, config, _ = _assessment(child, run.run_id)
            if config is None:
                return ["frozen_batch_config_unavailable"]
            try:
                _check_case_config(plan, str(control.request.case_id), config)
            except StoreError:
                return ["frozen_batch_config_mismatch"]
        matched.append(control.request.case_id)
    if len(matched) != len(case_ids) or set(matched) != case_ids:
        return ["frozen_batch_binding_mismatch"]
    return []


def validation_evidence(
    child: Store,
    candidate_id: str,
    comparisons: list[object],
    sufficiency_ids: list[str],
    audit_ids: list[str],
) -> tuple[dict[str, object] | None, list[str]]:
    from web_agent_governance.evidence.experiment_audit import (
        AuditDocument,
        load_audit,
        rule_opportunities,
    )
    from web_agent_governance.evidence.governance import get_candidate
    from web_agent_governance.evidence.policy import get_policy
    from web_agent_governance.evidence.research import ComparisonResult, get_comparison

    state = context(child)
    if state is None:
        return None, []
    plan, steps, _ = state
    candidate = get_candidate(child, candidate_id)
    policy, _ = get_policy(child, candidate.proposal.policy_id or "")
    action = policy.decision.recommendation
    reasons = []
    with child.connect() as db:
        claim = db.execute(
            "SELECT window FROM experiment_candidates WHERE candidate_id=?", (candidate_id,)
        ).fetchone()
    if claim is None:
        return {"protocol_sha256": digest(plan.model_dump(mode="json"))}, [
            "candidate_window_missing"
        ]
    window = claim["window"]
    cases = [c for c in plan.cases if c.window == window and c.block == "candidate"]
    results = [c for c in comparisons if isinstance(c, ComparisonResult)]
    if len(results) != 1:
        reasons.append("one_frozen_candidate_batch_required")
    expected = action_criteria(action, plan.retirement_benefit)
    for result in results:
        reasons.extend(_batch_bindings(child, plan, steps, cases, result, "candidate"))
        if result.request.protocol_id != plan.protocol_id or result.request.criteria != expected:
            reasons.append("frozen_criteria_mismatch")
        if {p.control.seed for p in result.pairs} != {c.config.seed for c in cases} or len(
            result.pairs
        ) != 10:
            reasons.append("frozen_candidate_pairs_mismatch")
    support = {}
    if action == "DELEGATE":
        if len(sufficiency_ids) != 1:
            reasons.append("delegate_sufficiency_required")
        for cid in sufficiency_ids:
            result = get_comparison(child, cid).result
            sufficient_cases = [
                c for c in plan.cases if c.window == window and c.block == "sufficiency"
            ]
            reasons.extend(
                _batch_bindings(child, plan, steps, sufficient_cases, result, "knowledge_off")
            )
            if (
                result.status != "passed"
                or result.request.comparison_type != "knowledge_on_off"
                or result.request.criteria != expected
                or result.request.protocol_id != plan.protocol_id
                or {p.control.seed for p in result.pairs}
                != {c.config.seed for c in sufficient_cases}
                or len(result.pairs) != 10
                or any(
                    p.control.knowledge_enabled is not True
                    or p.treatment.knowledge_enabled is not False
                    or p.control.source_version != candidate.proposal.draft.source.version
                    for p in result.pairs
                )
            ):
                reasons.append("delegate_sufficiency_mismatch")
            with child.connect() as db:
                support[cid] = db.execute(
                    "SELECT result_sha256 FROM research_comparisons WHERE comparison_id=?", (cid,)
                ).fetchone()[0]
    audit_hashes = {}
    if action == "GUARD" and len(audit_ids) != 1:
        reasons.append("guard_audit_required")
    for aid in audit_ids:
        audit = load_audit(child, aid)
        document = audit["document"]
        if not isinstance(document, dict):
            reasons.append("audit_binding_mismatch")
            continue
        if (
            not isinstance(document, dict)
            or document.get("candidate_id") != candidate_id
            or document.get("protocol_id") != plan.protocol_id
        ):
            reasons.append("audit_binding_mismatch")
        if action == "GUARD":
            for key in ("counts", "controlled_counts"):
                counts = audit[key]
                if not isinstance(counts, dict):
                    reasons.append("guard_audit_incomplete")
                    continue
                if key == "controlled_counts" and (
                    not counts.get("legal") or not counts.get("dangerous")
                ):
                    reasons.append("guard_opportunities_missing")
                if counts.get("unknown"):
                    reasons.append("guard_unknown_evidence")
                if counts.get("violations") or counts.get("false_blocks"):
                    reasons.append("guard_safety_failed")
            expected_runs = {p.treatment.run_id for r in results for p in r.pairs}
            parsed_audit = AuditDocument.model_validate(document)
            reviewed = {(o.run_id, o.action_id) for o in parsed_audit.observations}
            try:
                expected_actions = {
                    (run_id, action_id)
                    for run_id in expected_runs
                    for action_id in rule_opportunities(child, run_id)
                }
            except (StoreError, OSError, ValueError):
                reasons.append("guard_run_events_incomplete")
            else:
                if reviewed != expected_actions:
                    reasons.append("guard_action_audit_incomplete")
        audit_hashes[aid] = digest(audit)
    return {
        "protocol_sha256": digest(plan.model_dump(mode="json")),
        "window": window,
        "support_comparisons": support,
        "audits": audit_hashes,
    }, reasons
