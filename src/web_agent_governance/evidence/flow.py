"""三种治理策略的隔离Evidence流；只登记已完成的离线/受控研究步骤。"""

import json
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, model_validator

from web_agent_governance.contracts import Contract, KnowledgeVersion, WorkArenaConfig
from web_agent_governance.evidence.export import read_back, utc_now
from web_agent_governance.evidence.governance import (
    _decision,
    decide,
    get_candidate,
    register_version,
)
from web_agent_governance.evidence.governance_contracts import DecisionCreate
from web_agent_governance.evidence.policy import PolicyAction, get_policy
from web_agent_governance.evidence.research import (
    ResearchCriteria,
    _assessment,
    _event_usage,
    get_comparison,
    get_validation,
)
from web_agent_governance.evidence.store import Store, StoreError, open_existing_store

FlowId = Annotated[str, Field(pattern=r"^flow_[0-9a-f]{64}$")]
FlowName = Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=r"^[a-z0-9._-]+$")]
StepName = Annotated[
    str, StringConstraints(min_length=1, max_length=96, pattern=r"^[A-Za-z0-9._-]+$")
]
FlowStrategy = Literal["no_governance", "retirement_only", "full_policy"]

# 沿用 research.ComparisonResult 的既有结论枚举，不新造概念。FlowView 的
# 三个字段按已登记证据计算，证据不足回落到各自默认值，历史记录仍可读回。
CausalIsolation = Literal["unverified", "verified"]
CausalEffect = Literal["unknown", "supported", "not_supported"]
CriteriaStatus = Literal["not_provided", "incomplete", "not_evaluated_unverified", "met", "not_met"]


class FlowContract(Contract):
    """Reject unrecognized workflow fields at the persistence/API boundary."""


class FlowCase(FlowContract):
    case_id: FlowName
    config: WorkArenaConfig
    phase: Literal["calibration", "formal", "validation"] = Field(
        default="formal", exclude_if=lambda v: v == "formal"
    )
    position: int = Field(default=0, ge=0, exclude_if=lambda v: v == 0)
    window: int | None = Field(default=None, ge=1, le=2, exclude_if=lambda v: v is None)
    block: Literal["candidate", "sufficiency"] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )

    @model_validator(mode="after")
    def research_case(self) -> "FlowCase":
        if (
            self.config.purpose != "workarena_oku_replay"
            or not self.config.knowledge.enabled
            or self.config.knowledge.path != "knowledge-snapshot.json"
        ):
            raise ValueError("Every policy-flow case must enable its frozen knowledge snapshot")
        return self


class FlowBudget(FlowContract):
    max_model_calls: int = Field(ge=1, le=10_000, strict=True)
    max_prompt_tokens: int = Field(ge=1, le=1_000_000_000, strict=True)
    max_steps: int = Field(ge=1, le=10_000, strict=True)
    max_guard_read_queries: int = Field(default=0, ge=0, le=100_000, strict=True)
    max_state_read_queries: int = Field(default=0, ge=0, le=100_000, strict=True)
    max_rule_read_queries: int = Field(
        default=0, ge=0, le=100_000, strict=True, exclude_if=lambda v: v == 0
    )


class FlowCreate(FlowContract):
    protocol_id: FlowName
    retirement_benefit: Literal["success", "tokens"] = Field(
        default="tokens", exclude_if=lambda v: v == "tokens"
    )
    protocol_version: Literal[1, 2] = Field(default=1, exclude_if=lambda v: v == 1)
    governance_windows: list[int] = Field(default_factory=list, exclude_if=lambda v: not v)
    strategy_order: list[FlowStrategy] = Field(
        default_factory=lambda: list(_STRATEGIES),
        exclude_if=lambda v: v == ["no_governance", "retirement_only", "full_policy"],
    )
    baseline: KnowledgeVersion
    cases: list[FlowCase] = Field(min_length=1, max_length=100)
    budget: FlowBudget
    criteria: ResearchCriteria

    @model_validator(mode="after")
    def fixed_strategy_protocol(self) -> "FlowCreate":
        if self.baseline.purpose != "workarena_oku_replay" or self.baseline.lifecycle != "active":
            raise ValueError("Policy flow requires an active WorkArena research baseline")
        if self.criteria.minimum_pairs is None:
            raise ValueError("Policy flow requires explicit sample and outcome thresholds")
        case_ids = [case.case_id for case in self.cases]
        if len(case_ids) != len(set(case_ids)):
            raise ValueError("Policy flow case IDs must be unique")
        if self.criteria.minimum_pairs > len(self.cases):
            raise ValueError("Policy flow sample threshold exceeds the frozen case set")
        seeds = [case.config.seed for case in self.cases]
        if len(seeds) != len(set(seeds)):
            raise ValueError("Policy flow cases must use distinct explicit seeds")
        for case in self.cases:
            config = case.config
            if config.task_name != self.baseline.scope_task:
                raise ValueError("Policy flow case task must match its baseline scope")
            if (
                config.max_steps > self.budget.max_steps
                or config.model.max_calls > self.budget.max_model_calls
                or config.model.max_input_tokens > self.budget.max_prompt_tokens
            ):
                raise ValueError("A case-level model or step budget exceeds the flow budget")
        if self.protocol_version == 2:
            main = sorted(
                (c for c in self.cases if c.phase != "validation"), key=lambda c: c.position
            )
            if [c.position for c in main] != list(range(1, 13)):
                raise ValueError("Experiment requires 12 ordered main cases")
            if [c.phase for c in main] != ["calibration"] * 4 + ["formal"] * 8:
                raise ValueError("Experiment requires 4 calibration and 8 formal cases")
            if self.governance_windows != [4, 8] or sorted(self.strategy_order) != sorted(
                _STRATEGIES
            ):
                raise ValueError("Experiment requires windows 4/8 and each strategy once")
            for window in (1, 2):
                for block in ("candidate", "sufficiency"):
                    cases = [
                        c
                        for c in self.cases
                        if c.phase == "validation" and c.window == window and c.block == block
                    ]
                    if len(cases) != 10:
                        raise ValueError(
                            "Each window needs ten independent cases per validation block"
                        )
            if len(self.cases) != 52 or any(
                c.window is not None or c.block is not None for c in main
            ):
                raise ValueError("Invalid experiment partition")
        return self


class FlowActivity(FlowContract):
    kind: Literal["audit", "candidate_generation", "human_review", "preflight"]
    method: Literal["human", "bounded_template", "zero_model_preflight"]
    source_ref: str = Field(min_length=1, max_length=1024)
    author_ref: str = Field(min_length=1, max_length=256)
    elapsed_seconds: float = Field(ge=0)
    model_calls: Literal[0] = 0
    state_read_queries: int = Field(default=0, ge=0, exclude_if=lambda v: v == 0)
    stage: Literal["experiment", "development"] = Field(
        default="experiment", exclude_if=lambda v: v == "experiment"
    )


class FlowRunSummary(FlowContract):
    strategy: FlowStrategy
    run_count: int = Field(ge=0)
    outcome_eligible_count: int = Field(ge=0)
    successes: int = Field(ge=0)
    task_failures: int = Field(ge=0)
    infrastructure_errors: int = Field(ge=0)
    budget_exhaustions: int = Field(ge=0)
    model_calls: int = Field(ge=0)
    environment_steps: int = Field(ge=0)
    unknown_step_counts: int = Field(ge=0)
    prompt_tokens: int | None = Field(default=None, ge=0)
    policy_decisions: int = Field(ge=0)
    governance_actions: list[str]
    guard_read_queries: int = Field(default=0, ge=0)
    state_read_queries: int = Field(default=0, ge=0)
    rule_read_queries: int = Field(default=0, ge=0)
    local_activities: list[FlowActivity] = Field(default_factory=list)
    attempts_by_role: dict[str, int] = Field(default_factory=dict)
    elapsed_seconds: float | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    estimated_cost: None = None
    formal_run_count: int = Field(default=0, ge=0)
    formal_planned_count: int = Field(default=0, ge=0)
    formal_unexecuted_count: int = Field(default=0, ge=0)
    formal_successes: int = Field(default=0, ge=0)
    formal_outcome_eligible_count: int = Field(default=0, ge=0)


class FlowStepRequest(FlowContract):
    strategy: FlowStrategy
    step_id: StepName
    step_type: Literal[
        "run",
        "comparison",
        "validation",
        "policy",
        "governance",
        "interrupt",
        "resume",
        "complete",
        "local_activity",
        "experiment",
    ]
    case_id: FlowName | None = None
    run_id: str | None = Field(default=None, min_length=1, max_length=128)
    retry_of: str | None = Field(default=None, min_length=1, exclude_if=lambda v: v is None)
    attempt_role: Literal[
        "formal",
        "calibration",
        "control",
        "candidate",
        "knowledge_off",
        "retry",
        "audit",
        "validation",
    ] = "formal"
    comparison_id: str | None = Field(default=None, pattern=r"^comparison_[0-9a-f]{64}$")
    validation_id: str | None = Field(default=None, pattern=r"^validation_[0-9a-f]{64}$")
    policy_id: str | None = Field(default=None, pattern=r"^policy_[0-9a-f]{64}$")
    decision_id: str | None = Field(default=None, min_length=1, max_length=128)
    action: PolicyAction | None = None
    activity: FlowActivity | None = None
    experiment_event: dict[str, object] | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def step_binding(self) -> "FlowStepRequest":
        if self.retry_of is not None and self.step_type != "run":
            raise ValueError("Retry linkage belongs to run steps")
        needs = {
            "experiment": self.experiment_event is not None,
            "run": self.run_id is not None and self.case_id is not None,
            "comparison": self.comparison_id is not None,
            "validation": self.validation_id is not None,
            "policy": self.policy_id is not None,
            "governance": self.action is not None,
            "interrupt": True,
            "resume": True,
            "complete": True,
            "local_activity": self.activity is not None,
        }
        if not needs[self.step_type]:
            raise ValueError("Flow step is missing the artifact reference it requires")
        references = [
            self.run_id,
            self.comparison_id,
            self.validation_id,
            self.policy_id,
            self.decision_id,
            self.case_id,
            self.action,
            self.activity,
            self.experiment_event,
        ]
        allowed_index = {
            "experiment": {8},
            "run": {0, 5},
            "comparison": {1},
            "validation": {2},
            "policy": {3},
            "governance": {3, 4, 6},
            "interrupt": set(),
            "resume": set(),
            "complete": set(),
            "local_activity": {7},
        }[self.step_type]
        if any(
            value is not None and index not in allowed_index
            for index, value in enumerate(references)
        ):
            raise ValueError("Flow step contains fields outside its declared step type")
        if self.step_type == "governance" and self.policy_id is None:
            raise ValueError("Governance actions must reference a persisted policy decision")
        if self.step_type == "interrupt" and self.strategy not in {
            "no_governance",
            "retirement_only",
            "full_policy",
        }:
            raise ValueError("Unknown flow strategy")
        return self


class FlowStepView(FlowContract):
    flow_id: FlowId
    sequence: int = Field(ge=1)
    request: FlowStepRequest
    status: Literal["completed", "blocked", "interrupted"]
    result: dict[str, object]
    result_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class FlowView(FlowContract):
    flow_id: FlowId
    created_at: str
    plan: FlowCreate
    status: Literal["ready", "running", "interrupted", "completed", "blocked"]
    evidence_roots: dict[FlowStrategy, str]
    strategy_summaries: list[FlowRunSummary]
    # 由 _flow_view 按已登记 comparison 证据计算后传入；默认值覆盖历史/证据不足记录。
    causal_isolation: CausalIsolation = "unverified"
    causal_effect: CausalEffect = "unknown"
    criteria_status: CriteriaStatus = "not_evaluated_unverified"
    # C-8：任一 comparison 解析失败即整体回落，这里单列回落原因码到 API 响应，
    # 不静默跳过；无损坏时为空列表，历史记录以默认值兜底可读回。
    assessment_reasons: list[str] = Field(default_factory=list)


class FlowPage(FlowContract):
    items: list[FlowView]
    next_cursor: FlowId | None = None


_STRATEGIES: tuple[FlowStrategy, ...] = (
    "no_governance",
    "retirement_only",
    "full_policy",
)


def _canonical(value: FlowContract) -> str:
    return json.dumps(
        value.model_dump(mode="json"), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def _digest(raw: str) -> str:
    return sha256(raw.encode("utf-8")).hexdigest()


def _strategy_root(store: Store, flow_id: str, strategy: FlowStrategy) -> Path:
    return store.root / "flows" / flow_id / strategy / "evidence"


def _child_store(store: Store, flow_id: str, strategy: FlowStrategy) -> Store:
    root = _strategy_root(store, flow_id, strategy)
    if not (root / "index.sqlite3").is_file():
        raise StoreError("flow_store_missing", "Isolated strategy Evidence root is missing", 404)
    return open_existing_store(root)


def _initialize_strategy(
    store: Store, flow_id: str, strategy: FlowStrategy, baseline: KnowledgeVersion
) -> str:
    root = _strategy_root(store, flow_id, strategy)
    child = Store(root)
    register_version(child, baseline)
    decide(
        child,
        baseline.oku_id,
        DecisionCreate(
            operation_id=f"{flow_id[0:40]}-{strategy}-baseline",
            action="initialize",
            actor="policy-flow-bootstrap",
            reason="Initialize an isolated strategy store with the frozen baseline",
            expected_revision=0,
            target_version=baseline.version,
            basis="baseline_selection",
        ),
    )
    return str(root)


def create_flow(store: Store, request: FlowCreate) -> FlowView:
    request = FlowCreate.model_validate_json(request.model_dump_json())
    raw = _canonical(request)
    flow_id = "flow_" + _digest(raw)
    for strategy in _STRATEGIES:
        _initialize_strategy(store, flow_id, strategy, request.baseline)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        old = db.execute(
            "SELECT created_at,plan_json,plan_sha256,status FROM policy_flows WHERE flow_id=?",
            (flow_id,),
        ).fetchone()
        if old is None:
            created = utc_now()
            db.execute(
                "INSERT INTO policy_flows(flow_id,created_at,plan_json,plan_sha256,status) VALUES(?,?,?,?,?)",
                (flow_id, created, raw, _digest(raw), "ready"),
            )
            db.commit()
        else:
            if _digest(old["plan_json"]) != old["plan_sha256"] or old["plan_json"] != raw:
                raise StoreError("flow_integrity_error", "Policy flow identity does not match")
            db.commit()
            created = old["created_at"]
    return _flow_view(store, flow_id, created, request, "ready" if old is None else old["status"])


def _read_steps(
    store: Store, flow_id: str, strategy: FlowStrategy | None = None
) -> list[FlowStepView]:
    with store.connect() as db:
        rows = db.execute(
            "SELECT sequence,flow_id,strategy,step_id,step_type,status,request_json,result_json,result_sha256 "
            "FROM policy_flow_steps WHERE flow_id=? AND (? IS NULL OR strategy=?) ORDER BY sequence",
            (flow_id, strategy, strategy),
        ).fetchall()
    steps = []
    for row in rows:
        if _digest(row["result_json"]) != row["result_sha256"]:
            raise StoreError("flow_integrity_error", "Policy flow step failed verification")
        request = FlowStepRequest.model_validate_json(row["request_json"])
        result = json.loads(row["result_json"])
        steps.append(
            FlowStepView(
                flow_id=row["flow_id"],
                sequence=row["sequence"],
                request=request,
                status=row["status"],
                result=result,
                result_sha256=row["result_sha256"],
            )
        )
    return steps


def _run_costs(run_dir: Path) -> dict[str, int | float | None]:
    _prepared, _responses, _prompt, completion, total = _event_usage(run_dir / "events.jsonl")
    queries = 0
    state_queries = 0
    rule_queries = 0
    event_path = run_dir / "events.jsonl"
    if event_path.is_file():
        for line in event_path.read_bytes().splitlines():
            try:
                event = json.loads(line)
                rule_queries += isinstance(event, dict) and event.get("event") == "rule_read_query"
                queries += isinstance(event, dict) and event.get("event") == "guard_read_query"
                state_queries += (
                    isinstance(event, dict) and event.get("event") == "research_state_read_query"
                )
            except ValueError:
                continue
    elapsed = None
    try:
        timing = json.loads((run_dir / "supervision-timing.json").read_bytes())
        elapsed = float(timing["execution_seconds"]) + float(timing["stop_confirmation_seconds"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    # 已发布raw不可追加文件；这里只读取原有执行与清理计时。
    try:
        cleanup = json.loads((run_dir / "cleanup-timing.json").read_bytes())
        elapsed = (
            elapsed
            + float(cleanup["execution_seconds"])
            + float(cleanup["stop_confirmation_seconds"])
            if elapsed is not None
            else None
        )
    except (OSError, ValueError, KeyError, TypeError):
        elapsed = None
    return {
        "guard_read_queries": queries,
        "rule_read_queries": rule_queries,
        "state_read_queries": state_queries,
        "elapsed_seconds": elapsed,
        "completion_tokens": completion,
        "total_tokens": total,
    }


def _execution_elapsed(child: Store, strategy: FlowStrategy, step_id: str) -> float | None:
    path = child.root.parent.parent / "execution" / f"{strategy}.{step_id}.timing.json"
    try:
        return float(json.loads(path.read_bytes())["elapsed_seconds"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _sum_known(costs: list[dict[str, int | float | None]], key: str) -> float | None:
    values = [item[key] for item in costs]
    return (
        sum(float(value) for value in values if value is not None)
        if all(value is not None for value in values)
        else None
    )


def _sum_known_int(costs: list[dict[str, int | float | None]], key: str) -> int | None:
    value = _sum_known(costs, key)
    return int(value) if value is not None else None


def _summary_for_strategy(store: Store, flow_id: str, strategy: FlowStrategy) -> FlowRunSummary:
    child = _child_store(store, flow_id, strategy)
    steps = _read_steps(store, flow_id, strategy)
    run_steps = [step for step in steps if step.request.step_type == "run"]
    run_ids = list(dict.fromkeys(step.request.run_id for step in run_steps if step.request.run_id))
    assessments = [_assessment(child, run_id)[0] for run_id in run_ids]
    calls: list[int] = []
    prompts: list[int] = []
    environment_steps = 0
    unknown_step_counts = 0
    prompt_complete = True
    for run_id in run_ids:
        row = child.row(run_id)
        run_dir = Path(row["run_dir"])
        prepared, responses, prompt, _completion, _total = _event_usage(run_dir / "events.jsonl")
        calls.append(prepared)
        try:
            episode = read_back(run_dir)
            evaluation = getattr(episode, "evaluation", None)
            if evaluation is not None and evaluation.steps is not None:
                environment_steps += evaluation.steps
            else:
                unknown_step_counts += 1
        except (OSError, RuntimeError, StoreError, ValueError, TypeError):
            unknown_step_counts += 1
        if prepared == 0 and responses == 0:
            prompts.append(0)
        elif prompt is None:
            prompt_complete = False
        else:
            prompts.append(prompt)
    costs = [_run_costs(Path(child.row(run_id)["run_dir"])) for run_id in run_ids]
    for index, run_id in enumerate(run_ids):
        step = next(item for item in run_steps if item.request.run_id == run_id)
        timing = _execution_elapsed(child, strategy, step.request.step_id)
        if timing is not None:
            costs[index]["elapsed_seconds"] = timing
    roles: dict[str, int] = {}
    for step in run_steps:
        roles[step.request.attempt_role] = roles.get(step.request.attempt_role, 0) + 1
    policies = [step for step in steps if step.request.step_type == "policy"]
    actions = [
        str(step.result["action"])
        for step in steps
        if step.request.step_type == "governance" and isinstance(step.result.get("action"), str)
    ]
    eligible = [
        item
        for item in assessments
        if item.status in {"succeeded", "task_failed"}
        and item.evidence_integrity == "valid"
        and item.setup_completed is True
    ]
    formal_ids = {
        step.request.run_id for step in run_steps if step.request.attempt_role == "formal"
    }
    formal_eligible = [item for item in eligible if item.run_id in formal_ids]
    elapsed = _sum_known(costs, "elapsed_seconds")
    if elapsed is not None:
        elapsed += sum(
            step.request.activity.elapsed_seconds
            for step in steps
            if step.request.activity is not None
        )
    return FlowRunSummary(
        strategy=strategy,
        run_count=len(assessments),
        outcome_eligible_count=len(eligible),
        successes=sum(item.outcome_success is True for item in eligible),
        task_failures=sum(item.status == "task_failed" for item in assessments),
        infrastructure_errors=sum(item.status == "infrastructure_error" for item in assessments),
        budget_exhaustions=sum(item.status == "budget_exceeded" for item in assessments),
        model_calls=sum(calls),
        environment_steps=environment_steps,
        unknown_step_counts=unknown_step_counts,
        prompt_tokens=sum(prompts) if prompt_complete else None,
        policy_decisions=len(policies),
        governance_actions=actions,
        guard_read_queries=sum(int(item["guard_read_queries"] or 0) for item in costs),
        state_read_queries=sum(int(item["state_read_queries"] or 0) for item in costs),
        local_activities=[
            step.request.activity for step in steps if step.request.activity is not None
        ],
        attempts_by_role=roles,
        elapsed_seconds=elapsed,
        completion_tokens=_sum_known_int(costs, "completion_tokens"),
        total_tokens=_sum_known_int(costs, "total_tokens"),
        formal_planned_count=sum(c.phase == "formal" for c in _load_plan(store, flow_id).cases),
        formal_unexecuted_count=max(
            0, sum(c.phase == "formal" for c in _load_plan(store, flow_id).cases) - len(formal_ids)
        ),
        rule_read_queries=sum(int(c["rule_read_queries"] or 0) for c in costs),
        formal_run_count=len(formal_ids),
        formal_successes=sum(item.outcome_success is True for item in formal_eligible),
        formal_outcome_eligible_count=len(formal_eligible),
    )


def _flow_assessment(
    steps: list[FlowStepView],
) -> tuple[CausalIsolation, CausalEffect, CriteriaStatus, list[str]]:
    """按已登记 comparison 证据聚合 FlowView 的三个结论字段，并单列回落原因码。

    沿用 research.ComparisonResult 的既有枚举，不新造概念。证据缺失、彼此不一致
    或历史记录无法解析时一律回落到 unverified / unknown / not_evaluated_unverified：
    unknown 是单列报告而非放行，且未验证隔离绝不报告因果效应。
    C-8：任一条 comparison 解析失败即整体回落并单列原因码，不再静默 continue；
    否则剩余记录全 verified 时，会把本应 unknown 的结论抬成 verified/supported。
    """
    from web_agent_governance.evidence.research import ComparisonResult

    results: list[ComparisonResult] = []
    reasons: list[str] = []
    for step in steps:
        if step.request.step_type != "comparison":
            continue
        raw = step.result.get("result")
        if not isinstance(raw, dict):
            continue
        try:
            results.append(ComparisonResult.model_validate(raw))
        except (ValueError, TypeError, KeyError):
            # 部分损坏记录不再被跳过：单列原因码，末尾整体回落；按码去重避免重复累积。
            if "comparison_parse_failed" not in reasons:
                reasons.append("comparison_parse_failed")
    if not results or reasons:
        # 解析失败或缺证据：整体回落，绝不报告因果结论。
        return "unverified", "unknown", "not_evaluated_unverified", reasons
    verified = all(item.causal_isolation == "verified" for item in results)
    isolation: CausalIsolation = "verified" if verified else "unverified"
    effect: CausalEffect = "unknown"
    if verified and all(item.causal_effect == results[0].causal_effect for item in results):
        effect = results[0].causal_effect
    criteria: CriteriaStatus = "not_evaluated_unverified"
    if all(item.criteria_status == results[0].criteria_status for item in results) and results[
        0
    ].criteria_status in {"met", "not_met"}:
        criteria = results[0].criteria_status
    return isolation, effect, criteria, reasons


def _flow_view(
    store: Store,
    flow_id: str,
    created_at: str,
    plan: FlowCreate,
    status: Literal["ready", "running", "interrupted", "completed", "blocked"],
) -> FlowView:
    roots = {strategy: str(_strategy_root(store, flow_id, strategy)) for strategy in _STRATEGIES}
    # 唯一构造点按已登记证据计算并传入；无证据（新建/历史流）由默认值兜底。
    # C-8：解析失败原因码一并单列到 FlowView，不静默跳过。
    isolation, effect, criteria, assessment_reasons = _flow_assessment(_read_steps(store, flow_id))
    return FlowView(
        flow_id=flow_id,
        created_at=created_at,
        plan=plan,
        status=status,
        evidence_roots=roots,
        strategy_summaries=[
            _summary_for_strategy(store, flow_id, strategy) for strategy in _STRATEGIES
        ],
        causal_isolation=isolation,
        causal_effect=effect,
        criteria_status=criteria,
        assessment_reasons=assessment_reasons,
    )


def get_flow(store: Store, flow_id: str) -> FlowView:
    with store.connect() as db:
        row = db.execute("SELECT * FROM policy_flows WHERE flow_id=?", (flow_id,)).fetchone()
    if row is None:
        raise StoreError("flow_not_found", "Unknown policy flow", 404)
    if _digest(row["plan_json"]) != row["plan_sha256"]:
        raise StoreError("flow_integrity_error", "Policy flow plan failed verification")
    plan = FlowCreate.model_validate_json(row["plan_json"])
    return _flow_view(store, flow_id, row["created_at"], plan, row["status"])


def flow_page(store: Store, limit: int = 20, cursor: str | None = None) -> FlowPage:
    with store.connect() as db:
        rows = db.execute(
            "SELECT flow_id FROM policy_flows WHERE flow_id>? ORDER BY flow_id LIMIT ?",
            (cursor or "", limit + 1),
        ).fetchall()
    items = [get_flow(store, row["flow_id"]) for row in rows[:limit]]
    return FlowPage(
        items=items,
        next_cursor=rows[limit - 1]["flow_id"] if len(rows) > limit else None,
    )


def _recorded_run_ids(steps: list[FlowStepView]) -> set[str]:
    return {
        step.request.run_id
        for step in steps
        if step.request.step_type == "run" and step.request.run_id is not None
    }


def _check_case_config(plan: FlowCreate, case_id: str, config_data: dict[str, object]) -> None:
    case = next((item for item in plan.cases if item.case_id == case_id), None)
    expected = case.config.model_dump(mode="json") if case is not None else None
    actual = dict(config_data)
    if expected is not None:
        actual["knowledge"] = expected["knowledge"]
    if expected is None or actual != expected:
        raise StoreError("flow_case_mismatch", "Run config does not match the frozen flow case")


def _flow_action(
    store: Store, strategy: FlowStrategy, request: FlowStepRequest, plan: FlowCreate
) -> dict[str, object]:
    assert request.policy_id is not None and request.action is not None
    policy, _ = get_policy(store, request.policy_id)
    action = request.action
    if strategy == "no_governance":
        raise StoreError(
            "flow_strategy_action_forbidden", "No Governance records no policy actions"
        )
    if strategy == "retirement_only" and action not in {"KEEP", "RETIRE"}:
        raise StoreError("flow_strategy_action_forbidden", "Retirement Only permits KEEP or RETIRE")
    if policy.decision.recommendation != action:
        raise StoreError(
            "flow_policy_action_mismatch", "Recorded action differs from its policy result"
        )
    if request.decision_id is None:
        if action in {"RETIRE", "REVISE", "GUARD", "DELEGATE"}:
            raise StoreError(
                "flow_decision_receipt_required",
                "A state change requires a governance decision receipt",
            )
        return {"action": action, "policy_id": request.policy_id, "e2_decision": None}
    with store.connect() as db:
        row = db.execute(
            "SELECT * FROM knowledge_decisions WHERE decision_id=?", (request.decision_id,)
        ).fetchone()
    if row is None:
        raise StoreError(
            "flow_decision_not_found", "Governance decision receipt is unavailable", 404
        )
    decision = _decision(db, row)
    if decision.request.candidate_id is not None:
        candidate = get_candidate(store, decision.request.candidate_id)
        if candidate.proposal.policy_id != request.policy_id:
            raise StoreError(
                "flow_decision_policy_mismatch", "Decision candidate belongs to another Policy"
            )
    allowed_actions = {
        "KEEP": set(),
        "REVISE": {"activate"},
        "GUARD": {"activate"},
        "DELEGATE": {"activate"},
        "RETIRE": {"retire"},
        "WATCH": {"reject"},
        "RESIDUAL": {"reject"},
        "INTERACTION_PENDING": {"reject"},
    }
    if decision.request.action not in allowed_actions[action]:
        raise StoreError(
            "flow_decision_action_mismatch",
            "Governance decision does not implement the policy action",
        )
    if strategy == "retirement_only" and decision.request.action != "retire":
        raise StoreError(
            "flow_strategy_action_forbidden", "Retirement Only cannot activate or reject candidates"
        )
    return {
        "action": action,
        "policy_id": request.policy_id,
        "e2_decision": decision.model_dump(mode="json"),
    }


def _step_result(
    child: Store,
    flow_id: str,
    strategy: FlowStrategy,
    request: FlowStepRequest,
    plan: FlowCreate,
    previous: list[FlowStepView],
) -> tuple[Literal["completed", "blocked", "interrupted"], dict[str, object]]:
    if request.step_type == "experiment":
        from web_agent_governance.evidence.experiment import process_event

        return "completed", process_event(child, flow_id, strategy, request, plan, previous)
    if request.step_type == "local_activity":
        assert request.activity is not None
        return "completed", {"activity": request.activity.model_dump(mode="json")}
    if request.step_type == "run":
        assert request.run_id is not None and request.case_id is not None
        assessment, config_data, meta = _assessment(child, request.run_id)
        if config_data is None or meta is None:
            raise StoreError("flow_run_unavailable", "Flow run cannot be read back", 404)
        _check_case_config(plan, request.case_id, config_data)
        if plan.protocol_version == 2:
            from web_agent_governance.evidence.experiment import check_attempt

            check_attempt(
                plan,
                previous,
                request.case_id,
                request.attempt_role,
                request.step_id,
                request.retry_of,
            )
        if (request.attempt_role == "candidate") != (assessment.candidate_id is not None):
            raise StoreError(
                "flow_attempt_role_mismatch", "Candidate trial requires the candidate role"
            )
        knowledge = config_data.get("knowledge")
        if isinstance(knowledge, dict) and knowledge.get("enabled") != (
            request.attempt_role != "knowledge_off"
        ):
            raise StoreError(
                "flow_attempt_role_mismatch",
                "Knowledge-off configuration requires its explicit role",
            )
        if _recorded_run_ids(previous) and request.run_id in _recorded_run_ids(previous):
            raise StoreError("flow_run_already_recorded", "Run already belongs to a flow step")
        row = child.row(request.run_id)
        run_dir = Path(row["run_dir"])
        prepared, responses, prompt, _completion, _total = _event_usage(run_dir / "events.jsonl")
        episode = read_back(run_dir)
        evaluation = getattr(episode, "evaluation", None)
        current_steps = evaluation.steps if evaluation is not None else None
        if current_steps is None and assessment.status == "infrastructure_error":
            current_steps = 0
        used_calls = 0
        used_prompt = 0
        used_steps = 0
        used_prompt_complete = True
        used_run_ids = _recorded_run_ids(previous)
        for run_id in used_run_ids:
            existing = child.row(run_id)
            previous_calls, previous_responses, previous_prompt, _c, _t = _event_usage(
                Path(existing["run_dir"]) / "events.jsonl"
            )
            used_calls += previous_calls
            prior_step = next((step for step in previous if step.request.run_id == run_id), None)
            previous_steps = prior_step.result.get("evaluation_steps") if prior_step else None
            if isinstance(previous_steps, int):
                used_steps += previous_steps
            if previous_calls == 0 and previous_responses == 0:
                continue
            if previous_prompt is None:
                used_prompt_complete = False
            else:
                used_prompt += previous_prompt
        calls = used_calls + prepared
        current_prompt = 0 if prepared == 0 and responses == 0 else prompt
        prompt_tokens = (
            used_prompt + current_prompt
            if current_prompt is not None and used_prompt_complete
            else None
        )
        total_steps = used_steps + current_steps if current_steps is not None else None
        reasons = []
        if prompt_tokens is None and (prepared or calls):
            reasons.append("actual_prompt_token_usage_unknown")
        if total_steps is None:
            reasons.append("actual_environment_steps_unknown")
        queries_total = int(_run_costs(run_dir)["guard_read_queries"] or 0)
        for run_id in used_run_ids:
            queries_total += int(
                _run_costs(Path(child.row(run_id)["run_dir"]))["guard_read_queries"] or 0
            )
        if queries_total > plan.budget.max_guard_read_queries:
            reasons.append("flow_guard_query_budget_exceeded")
        state_total = int(_run_costs(run_dir)["state_read_queries"] or 0)
        for run_id in used_run_ids:
            state_total += int(
                _run_costs(Path(child.row(run_id)["run_dir"]))["state_read_queries"] or 0
            )
        state_total += sum(
            s.request.activity.state_read_queries
            for s in previous
            if s.request.activity is not None
        )
        rule_total = sum(
            int(_run_costs(Path(child.row(r)["run_dir"]))["rule_read_queries"] or 0)
            for r in used_run_ids | {request.run_id}
        )
        if rule_total > plan.budget.max_rule_read_queries:
            reasons.append("flow_rule_query_budget_exceeded")
        if state_total > plan.budget.max_state_read_queries:
            reasons.append("flow_state_query_budget_exceeded")
        if calls > plan.budget.max_model_calls:
            reasons.append("flow_model_call_budget_exceeded")
        if total_steps is not None and total_steps > plan.budget.max_steps:
            reasons.append("flow_step_budget_exceeded")
        if prompt_tokens is not None and prompt_tokens > plan.budget.max_prompt_tokens:
            reasons.append("flow_prompt_token_budget_exceeded")
        status: Literal["completed", "blocked", "interrupted"] = (
            "interrupted" if reasons else "completed"
        )
        costs = _run_costs(run_dir)
        timing = _execution_elapsed(child, strategy, request.step_id)
        if timing is not None:
            costs["elapsed_seconds"] = timing
        return status, {
            "case_id": request.case_id,
            "assessment": assessment.model_dump(mode="json"),
            "prepared_requests": prepared,
            "public_responses": responses,
            "prompt_tokens": prompt,
            "strategy_calls_total": calls,
            "strategy_prompt_tokens_total": prompt_tokens,
            "evaluation_steps": current_steps,
            "strategy_environment_steps_total": total_steps,
            "snapshot_sha256": sha256(json.dumps(meta[1], sort_keys=True).encode()).hexdigest()
            if meta is not None and meta[1] is not None
            else None,
            "reasons": reasons,
            **costs,
        }
    if request.step_type == "comparison":
        assert request.comparison_id is not None
        comparison = get_comparison(child, request.comparison_id).result
        used = _recorded_run_ids(previous)
        referenced = {
            run_id
            for pair in comparison.request.pairs
            for run_id in (pair.control_run_id, pair.treatment_run_id)
        }
        if not referenced.issubset(used):
            raise StoreError(
                "flow_comparison_runs_unregistered", "Comparison uses runs outside this flow"
            )
        return "completed", {
            "comparison_id": comparison.comparison_id,
            "result": comparison.model_dump(mode="json"),
        }
    if request.step_type == "validation":
        assert request.validation_id is not None
        receipt = get_validation(child, request.validation_id).receipt
        return "completed", {"validation": receipt.model_dump(mode="json")}
    if request.step_type == "policy":
        assert request.policy_id is not None
        policy, source = get_policy(child, request.policy_id)
        if not set(source.run_ids).issubset(_recorded_run_ids(previous)):
            raise StoreError("flow_policy_runs_unregistered", "Policy uses runs outside this flow")
        comparisons = {
            step.request.comparison_id
            for step in previous
            if step.request.step_type == "comparison"
        }
        if not set(source.comparison_ids).issubset(comparisons):
            raise StoreError(
                "flow_policy_comparison_unregistered", "Policy uses comparisons outside this flow"
            )
        recommendation = policy.decision.recommendation
        if strategy == "no_governance":
            raise StoreError(
                "flow_strategy_action_forbidden", "No Governance cannot record a policy decision"
            )
        if strategy == "retirement_only" and recommendation not in {"KEEP", "RETIRE"}:
            return "completed", {
                "effective_action": "KEEP",
                "policy_id": request.policy_id,
                "recommendation": recommendation,
                "reason": "retirement_only_action_out_of_scope",
            }
        return "completed", {"policy": policy.decision.model_dump(mode="json")}
    if request.step_type == "governance":
        if request.policy_id not in {
            step.request.policy_id for step in previous if step.request.step_type == "policy"
        }:
            raise StoreError(
                "flow_policy_unregistered", "Governance action must follow a recorded policy step"
            )
        result = _flow_action(child, strategy, request, plan)
        decision = result.get("e2_decision")
        if isinstance(decision, dict):
            request_data = decision.get("request")
            validation_id = (
                request_data.get("validation_id") if isinstance(request_data, dict) else None
            )
            if validation_id is not None and validation_id not in {
                step.request.validation_id
                for step in previous
                if step.request.step_type == "validation"
            }:
                raise StoreError(
                    "flow_validation_not_registered",
                    "Governance receipt validation must be a prior flow step",
                )
        return "completed", result
    if request.step_type == "interrupt":
        return "interrupted", {"reason": "user_recorded_interruption"}
    if request.step_type == "resume":
        return "completed", {"reason": "user_recorded_resume"}
    return "completed", {"reason": "all_strategy_cases_recorded"}


def append_flow_step(store: Store, flow_id: str, request: FlowStepRequest) -> FlowStepView:
    request = FlowStepRequest.model_validate_json(request.model_dump_json())
    plan_view = get_flow(store, flow_id)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        prior = db.execute(
            "SELECT sequence,step_type,status,request_json,result_json,result_sha256 "
            "FROM policy_flow_steps WHERE flow_id=? AND strategy=? AND step_id=?",
            (flow_id, request.strategy, request.step_id),
        ).fetchone()
        request_raw = _canonical(request)
        if prior is not None:
            if (
                _canonical(FlowStepRequest.model_validate_json(prior["request_json"]))
                != request_raw
                or _digest(prior["result_json"]) != prior["result_sha256"]
            ):
                raise StoreError(
                    "flow_step_id_conflict", "Step ID was already used with another request"
                )
            db.commit()
            return FlowStepView(
                flow_id=flow_id,
                sequence=prior["sequence"],
                request=request,
                status=prior["status"],
                result=json.loads(prior["result_json"]),
                result_sha256=prior["result_sha256"],
            )
        status_now = db.execute(
            "SELECT status FROM policy_flows WHERE flow_id=?", (flow_id,)
        ).fetchone()
        if status_now is None:
            raise StoreError("flow_not_found", "Unknown policy flow", 404)
        current_status = status_now["status"]
        if current_status in {"completed", "blocked"}:
            raise StoreError("flow_not_open", "Completed or blocked flow cannot accept new steps")
        if request.step_type == "interrupt" and current_status not in {"ready", "running"}:
            raise StoreError("flow_interrupt_state_invalid", "Only an open flow can be interrupted")
        if request.step_type == "resume" and current_status != "interrupted":
            raise StoreError("flow_resume_state_invalid", "Flow is not interrupted")
        if request.step_type not in {"resume", "interrupt"} and current_status == "interrupted":
            raise StoreError("flow_interrupted", "Resume the flow before appending work")
        db.commit()
    child = _child_store(store, flow_id, request.strategy)
    previous = _read_steps(store, flow_id, request.strategy)
    if request.step_type == "complete":
        seen = {
            (step.request.case_id, step.request.strategy)
            for step in _read_steps(store, flow_id)
            if step.request.step_type == "run" and step.request.attempt_role == "formal"
        }
        required = {
            (case.case_id, strategy)
            for case in plan_view.plan.cases
            if case.phase == "formal"
            for strategy in _STRATEGIES
        }
        if plan_view.plan.protocol_version == 2:
            from web_agent_governance.evidence.experiment import skipped_slots

            seen.update(skipped_slots(_read_steps(store, flow_id)))
        if not required.issubset(seen):
            raise StoreError(
                "flow_cases_incomplete", "Every frozen case needs one run per strategy"
            )
    status, result = _step_result(
        child, flow_id, request.strategy, request, plan_view.plan, previous
    )
    result_raw = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        sequence = db.execute(
            "SELECT COALESCE(MAX(sequence),0)+1 FROM policy_flow_steps"
        ).fetchone()[0]
        db.execute(
            "INSERT INTO policy_flow_steps(flow_id,strategy,step_id,step_type,status,request_json,result_json,result_sha256) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (
                flow_id,
                request.strategy,
                request.step_id,
                request.step_type,
                status,
                request_raw,
                result_raw,
                _digest(result_raw),
            ),
        )
        if status == "interrupted":
            flow_status = "interrupted"
        elif status == "blocked":
            flow_status = "blocked"
        elif request.step_type == "resume":
            flow_status = "running"
        elif request.step_type == "complete":
            flow_status = "completed"
        else:
            flow_status = "running"
        db.execute("UPDATE policy_flows SET status=? WHERE flow_id=?", (flow_status, flow_id))
        db.commit()
    return FlowStepView(
        flow_id=flow_id,
        sequence=sequence,
        request=request,
        status=status,
        result=result,
        result_sha256=_digest(result_raw),
    )


def flow_steps(
    store: Store, flow_id: str, strategy: FlowStrategy | None = None
) -> list[FlowStepView]:
    get_flow(store, flow_id)
    return _read_steps(store, flow_id, strategy)


def _load_plan(store: Store, flow_id: str) -> FlowCreate:
    with store.connect() as db:
        row = db.execute(
            "SELECT plan_json,plan_sha256 FROM policy_flows WHERE flow_id=?", (flow_id,)
        ).fetchone()
    if row is None or _digest(row["plan_json"]) != row["plan_sha256"]:
        raise StoreError("flow_integrity_error", "Frozen plan is unavailable")
    return FlowCreate.model_validate_json(row["plan_json"])
