"""有限策略流的逐批执行；先持久预留最坏额度，再调用既有受控运行入口。"""

import json
import uuid
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from web_agent_governance.contracts import KnowledgeConfig
from web_agent_governance.evidence.export import utc_now
from web_agent_governance.evidence.flow import (
    FlowContract,
    FlowStepRequest,
    FlowStrategy,
    FlowView,
    StepName,
    _canonical,
    _child_store,
    _digest,
    append_flow_step,
    flow_steps,
    get_flow,
)
from web_agent_governance.evidence.store import Store, StoreError


class FlowAttempt(FlowContract):
    attempt_id: StepName
    strategy: FlowStrategy
    case_id: str = Field(min_length=1, max_length=64)
    role: Literal[
        "formal",
        "calibration",
        "control",
        "candidate",
        "knowledge_off",
        "retry",
        "audit",
        "validation",
    ]
    retry_of: str | None = Field(default=None, min_length=1, exclude_if=lambda v: v is None)
    candidate_id: str | None = Field(default=None, pattern=r"^candidate_[0-9a-f]{64}$")

    @model_validator(mode="after")
    def candidate_role(self) -> "FlowAttempt":
        if (self.role == "candidate") != (self.candidate_id is not None):
            raise ValueError("Only a candidate attempt requires a candidate ID")
        return self


class FlowExecute(FlowContract):
    attempts: list[FlowAttempt] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def unique_attempts(self) -> "FlowExecute":
        keys = [(item.strategy, item.attempt_id) for item in self.attempts]
        if len(keys) != len(set(keys)):
            raise ValueError("Attempt IDs must be unique within a strategy")
        return self


class FlowExecutionView(FlowContract):
    flow_id: str
    attempts: list[dict[str, object]]
    flow: FlowView
    # AGENTS.md 第 10 条四类分别计数与 usage 未知事件（带原因码）随结果返回，
    # unknown 单列报告，不把未知当放行，也不静默吞异常。
    outcome_counts: dict[str, int] = Field(default_factory=dict)
    usage_unknown_events: list[dict[str, object]] = Field(default_factory=list)


def _write_once(path: Path, data: dict[str, object]) -> None:
    import os

    with path.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())


def _rejected_intent(path: Path) -> bool:
    identity = _digest(path.read_text(encoding="utf-8"))
    stem = path.name.removesuffix(".intent.json")
    for rejection in path.parent.glob(stem + ".rejected.*.json"):
        if json.loads(rejection.read_bytes()).get("intent_sha256") == identity:
            return True
    return False


def _record_rejection(
    stem: Path, request_sha256: str, reason: str, intent: Path | None = None
) -> None:
    _write_once(
        stem.with_name(stem.name + ".rejected." + uuid.uuid4().hex + ".json"),
        {
            "request_sha256": request_sha256,
            "reason": reason,
            "rejected_at": utc_now(),
            "remote_execution_started": False,
            "intent_sha256": _digest(intent.read_text(encoding="utf-8"))
            if intent is not None
            else None,
            "intent": json.loads(intent.read_bytes()) if intent is not None else None,
        },
    )
    if intent is not None:
        intent.unlink()


def _reservation_usage(directory: Path, strategy: FlowStrategy) -> dict[str, int]:
    totals = {
        "model_calls": 0,
        "prompt_tokens": 0,
        "steps": 0,
        "guard_read_queries": 0,
        "state_read_queries": 0,
        "rule_read_queries": 0,
    }
    for path in directory.glob("*.intent.json"):
        binding = path.with_name(path.name.removesuffix(".intent.json") + ".run.json")
        if not binding.exists() and _rejected_intent(path):
            continue
        data = json.loads(path.read_bytes())
        if data["request"]["strategy"] == strategy:
            # 未知中断占用完整预留；完成后只释放能够从公开产物核实的余额。
            charged = dict(data["reservation"])
            result_path = path.with_name(path.name.removesuffix(".intent.json") + ".result.json")
            if result_path.is_file():
                result = json.loads(result_path.read_bytes())["result"]
                metrics = {
                    "model_calls": result.get("prepared_requests"),
                    "steps": result.get("evaluation_steps"),
                    "guard_read_queries": result.get("guard_read_queries"),
                    "state_read_queries": result.get("state_read_queries"),
                    "rule_read_queries": result.get("rule_read_queries"),
                }
                for key, value in metrics.items():
                    if isinstance(value, int) and value >= 0:
                        charged[key] = value
                if result.get("prepared_requests") == result.get("public_responses"):
                    prompt = result.get("prompt_tokens")
                    if isinstance(prompt, int):
                        charged["prompt_tokens"] = prompt
                    elif result.get("prepared_requests") == 0:
                        charged["prompt_tokens"] = 0
            for key in totals:
                totals[key] += charged.get(key, 0)
    return totals


# AGENTS.md 第 10 条四类分别计数，unknown 单列报告，不把未知当放行。
_OUTCOME_KEYS = (
    "task_failures",
    "infrastructure_errors",
    "budget_exhaustions",
    "not_executed",
)
# skip_case 的登记作者：执行器自动登记，原因码随事件给出，不伪装成人工决策。
_SKIP_AUTHOR = "flow-execution-auto"


def _check_denominator(planned: int, executed: int, outcome_counts: dict[str, int]) -> None:
    """恒等式：本批计划分母必须由「已执行 + 未执行 + 各类异常」完全解释，
    不指望账本「自然反映」；任何 attempt 从所有集合消失都是 unknown 当 allow 的变体。
    C-10：登记失败的 case 仍计入 not_executed（分母已解释），但必须单列计数，
    计数若超过未执行数即账本缺口，按分母不一致处理。抽成命名函数便于离线回归。
    """
    anomalies = sum(outcome_counts[key] for key in _OUTCOME_KEYS if key != "not_executed")
    skip_failures = outcome_counts.get("skip_case_registration_failed", 0)
    if (
        planned != executed + outcome_counts["not_executed"]
        or anomalies > executed
        or skip_failures > outcome_counts["not_executed"]
    ):
        raise StoreError(
            "flow_denominator_mismatch",
            "Planned denominator is not accounted for by executed/unexecuted/anomalies",
        )


def _execution_event(
    *,
    event: str,
    reason_code: str,
    flow_id: str,
    attempt: FlowAttempt,
    **extra: object,
) -> dict[str, object]:
    """结构化事件：含原因码、对象、时间戳与 flow/case 标识，不含凭据或环境内容。"""
    return {
        "event": event,
        "reason_code": reason_code,
        "flow_id": flow_id,
        "strategy": attempt.strategy,
        "case_id": attempt.case_id,
        "attempt_id": attempt.attempt_id,
        "role": attempt.role,
        "recorded_at": utc_now(),
        **extra,
    }


def _append_execution_event(directory: Path, event: dict[str, object]) -> None:
    """追加到 flow 执行目录的事件账本；与已发布 run_dir 分离，不进发布 manifest。"""
    with (directory / "flow-execution-events.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")


def _classify_result(result: dict[str, object]) -> tuple[str | None, str | None]:
    payload = result.get("result")
    assessment = payload.get("assessment") if isinstance(payload, dict) else None
    status = assessment.get("status") if isinstance(assessment, dict) else None
    count = (
        {
            "task_failed": "task_failures",
            "infrastructure_error": "infrastructure_errors",
            "budget_exceeded": "budget_exhaustions",
        }.get(status)
        if isinstance(status, str)
        else None
    )
    halt = (
        str(status or result.get("status"))
        if (
            result.get("status") != "completed"
            or status in {"infrastructure_error", "budget_exceeded"}
        )
        else None
    )
    return count, halt


def _prior_skip(directory: Path, attempt: FlowAttempt) -> list[dict[str, object]]:
    path = directory / "flow-execution-events.jsonl"
    if not path.exists():
        return []
    return [
        event
        for line in path.read_text(encoding="utf-8").splitlines()
        if (event := json.loads(line)).get("strategy") == attempt.strategy
        and event.get("attempt_id") == attempt.attempt_id
    ]


def _release_slot(store: Store, flow_id: str, attempt: FlowAttempt) -> None:
    """：记未执行时释放/复用该 case 的正式槽位，同 case 重试不再撞 formal_slot_conflict。

    C-16 回滚/审计口径：按 gate-fix-plan 第 9 节，experiment_slots 属单向状态，
    写入的槽位不能靠 revert 代码回滚。这里的 DELETE 是「释放供同 case 重试复用」，
    不是撤销历史登记；删除动作必须由同一分支的 case_not_executed / case_degraded /
    skip_case 等带原因码事件账本审计（见 _append_execution_event）。槽位一旦删除
    不可从代码回滚恢复，只能靠重跑 attempt 重新占位或依审计账本追溯，绝不能把
    删槽位当作「该 case 从未登记」的静默放行。
    """
    with store.connect() as db:
        db.execute(
            "DELETE FROM experiment_slots WHERE flow_id=? AND strategy=? AND case_id=? AND attempt_id=?",
            (flow_id, attempt.strategy, attempt.case_id, attempt.attempt_id),
        )


def _record_skip_case(
    store: Store,
    directory: Path,
    flow_id: str,
    attempt: FlowAttempt,
    reason_code: str,
) -> bool:
    """：落到执行手册既有 skip_case 机制（带作者/原因），不能只记状态。

    登记失败（顺序 gate / validation 窗口等刻意约束）不抛给上层中断整批，
    写带原因码的事件后返回 False，由调用方计入未执行账本。
    """
    try:
        append_flow_step(
            store,
            flow_id,
            FlowStepRequest(
                strategy=attempt.strategy,
                step_id=f"skip-{attempt.strategy}-{attempt.attempt_id}",
                step_type="experiment",
                experiment_event={
                    "kind": "skip_case",
                    "author": _SKIP_AUTHOR,
                    "reason": reason_code,
                    "case_id": attempt.case_id,
                },
            ),
        )
        return True
    except (StoreError, ValueError, OSError) as error:
        _append_execution_event(
            directory,
            _execution_event(
                event="skip_case_registration_failed",
                reason_code=str(getattr(error, "code", type(error).__name__)),
                flow_id=flow_id,
                attempt=attempt,
                author=_SKIP_AUTHOR,
                reason=reason_code,
            ),
        )
        return False


def _usage_unknown_event(
    flow_id: str, attempt: FlowAttempt, step_id: str, field: str, reason_code: str
) -> dict[str, object]:
    """：usage 记 None 并单列原因码，不把「没采到」与「预算耗尽」混成一类。"""
    return _execution_event(
        event="usage_unknown",
        reason_code=reason_code,
        flow_id=flow_id,
        attempt=attempt,
        step_id=step_id,
        usage_field=field,
        usage=None,
    )


def execute_flow(
    store: Store,
    flow_id: str,
    request: FlowExecute,
    *,
    allow_instance: bool = False,
    allow_api: bool = False,
) -> FlowExecutionView:
    """顺序执行显式attempt；同ID恢复只读回已绑定产物，不重新调用模型。"""
    import fcntl

    from web_agent_governance.evidence.publication import import_run
    from web_agent_governance.runtime.workarena import require_matching_preflight, workarena_cli
    from web_agent_governance.runtime.workarena_resources import WorkArenaError

    if not allow_instance or not allow_api:
        raise StoreError(
            "flow_execution_authorization_required",
            "Explicit instance and API authorization required",
        )
    request = FlowExecute.model_validate_json(request.model_dump_json())
    directory = store.root / "flows" / flow_id / "execution"
    directory.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, object]] = []
    outcome_counts = {key: 0 for key in _OUTCOME_KEYS}
    # C-10：skip_case 登记失败单列计数，随 FlowExecutionView 返回如实反映；
    # 不并入 _OUTCOME_KEYS，避免污染四类分母恒等式的 anomalies 求和。
    outcome_counts["skip_case_registration_failed"] = 0
    usage_unknown_events: list[dict[str, object]] = []
    # 降级后不再 break 中断整批；后续 attempt 逐个记未执行并继续遍历。
    halted_reason: str | None = None
    with (directory / "execution.lock").open("a") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise StoreError("flow_execution_busy", "This flow already has an executor") from None
        for attempt in request.attempts:
            identity = _digest(_canonical(attempt))
            stem = directory / (attempt.strategy + "." + attempt.attempt_id)
            intent_path = stem.with_name(stem.name + ".intent.json")
            binding_path = stem.with_name(stem.name + ".run.json")
            result_path = stem.with_name(stem.name + ".result.json")
            if intent_path.exists() and result_path.exists():
                intent = json.loads(intent_path.read_bytes())
                if intent["request_sha256"] != identity:
                    raise StoreError(
                        "flow_attempt_conflict", "Attempt ID has another frozen request"
                    )
                cached = json.loads(result_path.read_bytes())
                results.append(cached)
                count, cached_halt = _classify_result(cached)
                if count:
                    outcome_counts[count] += 1
                halted_reason = halted_reason or cached_halt
                continue
            if halted_reason is not None:
                # 当前 case 记未执行后继续 —— skip_case 登记（带作者/原因）、
                # 四类计数、释放/复用槽位、带原因码事件；循环继续遍历整批，不中断。
                outcome_counts["not_executed"] += 1
                prior = _prior_skip(directory, attempt)
                already_recorded = any(event.get("event") == "case_not_executed" for event in prior)
                failed_before = any(
                    event.get("event") == "skip_case_registration_failed" for event in prior
                )
                if failed_before:
                    outcome_counts["skip_case_registration_failed"] += 1
                skipped = any(
                    step.request.step_id == f"skip-{attempt.strategy}-{attempt.attempt_id}"
                    for step in flow_steps(store, flow_id, attempt.strategy)
                )
                if not already_recorded:
                    _append_execution_event(
                        directory,
                        _execution_event(
                            event="case_not_executed",
                            reason_code=halted_reason,
                            flow_id=flow_id,
                            attempt=attempt,
                        ),
                    )
                if (
                    not skipped
                    and not failed_before
                    and not _record_skip_case(store, directory, flow_id, attempt, halted_reason)
                ):
                    outcome_counts["skip_case_registration_failed"] += 1
                if not already_recorded or not (skipped or failed_before):
                    _release_slot(store, flow_id, attempt)
                continue
            view = get_flow(store, flow_id)
            if intent_path.exists() and not binding_path.exists() and _rejected_intent(intent_path):
                intent_path.unlink()
            if intent_path.exists():
                intent = json.loads(intent_path.read_bytes())
                if intent["request_sha256"] != identity:
                    raise StoreError(
                        "flow_attempt_conflict", "Attempt ID has another frozen request"
                    )
                if not binding_path.exists():
                    raise StoreError(
                        "flow_attempt_unresolved",
                        "Interrupted attempt has no run binding; inspect it before authorizing another attempt",
                    )
                run_dir = Path(json.loads(binding_path.read_bytes())["run_dir"])
                if not (run_dir / "episode.json").is_file():
                    raise StoreError(
                        "flow_attempt_unresolved",
                        "Bound run is unfinished; recover and clean up that run before resuming",
                    )
            else:
                if view.status not in {"ready", "running"}:
                    raise StoreError(
                        "flow_not_open", "Resume an interrupted flow before executing work"
                    )
                case = next(
                    (item for item in view.plan.cases if item.case_id == attempt.case_id), None
                )
                if case is None:
                    raise StoreError("flow_case_mismatch", "Attempt is not a frozen flow case")
                if view.plan.protocol_version == 2:
                    from web_agent_governance.evidence.experiment import check_attempt

                    check_attempt(
                        view.plan,
                        flow_steps(store, flow_id, attempt.strategy),
                        attempt.case_id,
                        attempt.role,
                        attempt.attempt_id,
                        attempt.retry_of,
                    )
                if view.plan.protocol_version == 2 and attempt.role in {"formal", "calibration"}:
                    from web_agent_governance.evidence.experiment import next_work

                    expected = next_work(store, flow_id)
                    proposed = expected.get("attempts")
                    if (
                        expected.get("status") != "ready"
                        or not isinstance(proposed, list)
                        or not proposed
                        or proposed[0].get("strategy") != attempt.strategy
                        or proposed[0].get("case_id") != attempt.case_id
                    ):
                        raise StoreError(
                            "experiment_strategy_order", "Follow the frozen next-work order"
                        )
                if attempt.role == "retry":
                    if (
                        attempt.retry_of is None
                        or not (
                            directory / f"{attempt.strategy}.{attempt.retry_of}.result.json"
                        ).is_file()
                    ):
                        raise StoreError(
                            "retry_origin_required", "Retry requires a completed original attempt"
                        )
                config = case.config
                from web_agent_governance.evidence.governance import get_candidate, read_active

                child = _child_store(store, flow_id, attempt.strategy)
                active = read_active(child, view.plan.baseline.oku_id).knowledge
                if attempt.strategy == "no_governance" and active != view.plan.baseline:
                    raise StoreError(
                        "flow_strategy_state_mismatch",
                        "No Governance must retain its frozen baseline",
                    )
                if attempt.strategy == "no_governance" and attempt.candidate_id is not None:
                    raise StoreError(
                        "flow_strategy_action_forbidden",
                        "No Governance cannot trial governance candidates",
                    )
                if attempt.strategy == "retirement_only":
                    if (
                        active.content != view.plan.baseline.content
                        or active.placement != view.plan.baseline.placement
                    ):
                        raise StoreError(
                            "flow_strategy_state_mismatch",
                            "Retirement Only cannot change content or placement",
                        )
                    if attempt.candidate_id is not None:
                        candidate = get_candidate(child, attempt.candidate_id)
                        if candidate.proposal.target_lifecycle != "retired":
                            raise StoreError(
                                "flow_strategy_action_forbidden",
                                "Retirement Only can trial retirement candidates only",
                            )
                reservation = {
                    "model_calls": config.model.max_calls,
                    "prompt_tokens": config.model.max_calls * config.model.max_input_tokens,
                    "steps": config.max_steps,
                    "guard_read_queries": config.guard_read_queries,
                    "rule_read_queries": config.rule_observation_queries,
                    "state_read_queries": sum(
                        query.max_rows // 1000 + 1 for query in config.state_capture.queries
                    )
                    if config.state_capture is not None
                    else 0,
                }
                used = _reservation_usage(directory, attempt.strategy)
                # 五处原先抛 flow_usage_unknown 的分支改成 usage 记 None + 事件单列，
                # 不抛 StoreError 中断整批；used 仍是 dict[str,int]，避免预算比较与
                # experiment_report.py:249/:255 的 TypeError。
                attempt_usage_unknown: list[dict[str, object]] = []
                # 手工导入的已有run也必须占用额度，不能在执行入口漏账。
                for step in flow_steps(store, flow_id, attempt.strategy):
                    if step.request.activity is not None:
                        used["state_read_queries"] += step.request.activity.state_read_queries
                    if step.request.step_type != "run":
                        continue
                    if (
                        directory / f"{attempt.strategy}.{step.request.step_id}.intent.json"
                    ).exists():
                        continue
                    step_id = str(step.request.step_id)
                    prepared = step.result.get("prepared_requests")
                    if isinstance(prepared, int):
                        used["model_calls"] += prepared
                    else:
                        attempt_usage_unknown.append(
                            _usage_unknown_event(
                                flow_id,
                                attempt,
                                step_id,
                                "model_calls",
                                "prepared_requests_unknown",
                            )
                        )
                    tokens = step.result.get("prompt_tokens")
                    steps = step.result.get("evaluation_steps")
                    if isinstance(tokens, int) and isinstance(steps, int):
                        used["prompt_tokens"] += tokens
                        used["steps"] += steps
                    else:
                        attempt_usage_unknown.append(
                            _usage_unknown_event(
                                flow_id,
                                attempt,
                                step_id,
                                "prompt_tokens/evaluation_steps",
                                "registered_usage_incomplete",
                            )
                        )
                    queries = step.result.get("guard_read_queries")
                    if isinstance(queries, int):
                        used["guard_read_queries"] += queries
                    else:
                        attempt_usage_unknown.append(
                            _usage_unknown_event(
                                flow_id,
                                attempt,
                                step_id,
                                "guard_read_queries",
                                "guard_usage_unknown",
                            )
                        )
                    state_queries = step.result.get("state_read_queries")
                    if isinstance(state_queries, int):
                        used["state_read_queries"] += state_queries
                    else:
                        attempt_usage_unknown.append(
                            _usage_unknown_event(
                                flow_id,
                                attempt,
                                step_id,
                                "state_read_queries",
                                "state_query_usage_unknown",
                            )
                        )
                    rule_queries = step.result.get("rule_read_queries", 0)
                    if isinstance(rule_queries, int):
                        used["rule_read_queries"] += rule_queries
                    else:
                        attempt_usage_unknown.append(
                            _usage_unknown_event(
                                flow_id,
                                attempt,
                                step_id,
                                "rule_read_queries",
                                "rule_query_usage_unknown",
                            )
                        )
                if attempt_usage_unknown:
                    # usage 未知是单列报告，不是 0 放行：usage 记 None、带原因码事件落盘，
                    # 当前 attempt 记未执行后继续，不抛 StoreError 中断整批。
                    for event in attempt_usage_unknown:
                        _append_execution_event(directory, event)
                    usage_unknown_events.extend(attempt_usage_unknown)
                    outcome_counts["not_executed"] += 1
                    _append_execution_event(
                        directory,
                        _execution_event(
                            event="case_not_executed",
                            reason_code="usage_unknown",
                            flow_id=flow_id,
                            attempt=attempt,
                        ),
                    )
                    if not _record_skip_case(store, directory, flow_id, attempt, "usage_unknown"):
                        outcome_counts["skip_case_registration_failed"] += 1
                    _release_slot(store, flow_id, attempt)
                    continue
                limits = {
                    "model_calls": view.plan.budget.max_model_calls,
                    "prompt_tokens": view.plan.budget.max_prompt_tokens,
                    "steps": view.plan.budget.max_steps,
                    "guard_read_queries": view.plan.budget.max_guard_read_queries,
                    "rule_read_queries": view.plan.budget.max_rule_read_queries,
                    "state_read_queries": view.plan.budget.max_state_read_queries,
                }
                if any(used[key] + reservation[key] > limits[key] for key in limits):
                    raise StoreError(
                        "flow_budget_unavailable",
                        "Remaining flow allowance cannot cover this attempt's approved maximum",
                    )
                if attempt.role == "knowledge_off":
                    config = config.model_copy(
                        update={
                            "knowledge": KnowledgeConfig(
                                enabled=False, path="knowledge-snapshot.json"
                            )
                        }
                    )
                child = _child_store(store, flow_id, attempt.strategy)
                try:
                    require_matching_preflight(config)
                except WorkArenaError as error:
                    _record_rejection(stem, identity, str(error))
                    raise StoreError("flow_preflight_rejected", str(error)) from None
                slot_conflict = False
                if view.plan.protocol_version == 2 and attempt.role in {"formal", "calibration"}:
                    with store.connect() as db:
                        db.execute("BEGIN IMMEDIATE")
                        slot = db.execute(
                            "SELECT attempt_id FROM experiment_slots WHERE flow_id=? AND strategy=? AND case_id=?",
                            (flow_id, attempt.strategy, attempt.case_id),
                        ).fetchone()
                        if slot is not None and slot[0] != attempt.attempt_id:
                            # 已有 slot 且 attempt_id 不同不再抛 formal_slot_conflict
                            # 中断整批；记未执行 + 带原因码事件后继续遍历，不删除已有
                            # 槽位（那是该 case 已登记的第一尝试），避免破坏既有记录。
                            slot_conflict = True
                            db.rollback()
                        else:
                            db.execute(
                                "INSERT OR IGNORE INTO experiment_slots VALUES(?,?,?,?)",
                                (flow_id, attempt.strategy, attempt.case_id, attempt.attempt_id),
                            )
                            db.commit()
                    if slot_conflict:
                        outcome_counts["not_executed"] += 1
                        _append_execution_event(
                            directory,
                            _execution_event(
                                event="case_not_executed",
                                reason_code="formal_slot_conflict",
                                flow_id=flow_id,
                                attempt=attempt,
                            ),
                        )
                        if not _record_skip_case(
                            store, directory, flow_id, attempt, "formal_slot_conflict"
                        ):
                            outcome_counts["skip_case_registration_failed"] += 1
                        continue
                _write_once(
                    intent_path,
                    {
                        "request": attempt.model_dump(mode="json"),
                        "request_sha256": identity,
                        "reservation": reservation,
                        "created_at": utc_now(),
                    },
                )

                def bind_run(path: Path) -> None:
                    _write_once(
                        binding_path, {"run_dir": str(path.resolve()), "created_at": utc_now()}
                    )

                import time

                started = time.monotonic()
                try:
                    workarena_cli(
                        config,
                        "run",
                        evidence_store=child,
                        oku_id=view.plan.baseline.oku_id,
                        candidate_id=attempt.candidate_id,
                        run_created=bind_run,
                    )
                except WorkArenaError as error:
                    if not binding_path.exists():
                        # 既有入口保证callback先于execute；仅其稳定前置拒绝可以释放额度。
                        _record_rejection(stem, identity, str(error), intent_path)
                        raise StoreError("flow_attempt_rejected", str(error)) from None
                    raise StoreError(
                        "flow_runtime_stopped",
                        "Runtime stopped; inspect and recover the bound attempt before resuming",
                    ) from None
                except RuntimeError:
                    raise StoreError(
                        "flow_runtime_stopped",
                        "Runtime stopped; inspect and recover the bound attempt before resuming",
                    ) from None
                finally:
                    if binding_path.exists():
                        timing_path = stem.with_name(stem.name + ".timing.json")
                        if not timing_path.exists():
                            _write_once(
                                timing_path, {"elapsed_seconds": time.monotonic() - started}
                            )
                if not binding_path.exists():
                    raise StoreError(
                        "flow_attempt_unresolved", "Runtime returned without a bound run"
                    )
                run_dir = Path(json.loads(binding_path.read_bytes())["run_dir"])
            child = _child_store(store, flow_id, attempt.strategy)
            run_id = import_run(child, run_dir)
            step = append_flow_step(
                store,
                flow_id,
                FlowStepRequest(
                    strategy=attempt.strategy,
                    step_id=attempt.attempt_id,
                    step_type="run",
                    case_id=attempt.case_id,
                    run_id=run_id,
                    attempt_role=attempt.role,
                    retry_of=attempt.retry_of,
                ),
            )
            result: dict[str, object] = {
                "attempt": attempt.model_dump(mode="json"),
                "run_id": run_id,
                "run_dir": str(run_dir),
                "status": step.status,
                "result": step.result,
            }
            _write_once(result_path, result)
            results.append(result)
            count, halted_reason = _classify_result(result)
            if count:
                outcome_counts[count] += 1
            if halted_reason is not None:
                status = halted_reason
                # 当前 case 已执行但降级：写带原因码事件、释放其槽位供同 case 重试复用；
                # 不再 break 中断整批，剩余 attempt 逐个记未执行并继续遍历（见循环开头）。
                reason_code = str(status or step.status)
                _append_execution_event(
                    directory,
                    _execution_event(
                        event="case_degraded",
                        reason_code=reason_code,
                        flow_id=flow_id,
                        attempt=attempt,
                    ),
                )
                _release_slot(store, flow_id, attempt)
                halted_reason = reason_code
    # 分母恒等式与单列计数：见 _check_denominator。
    _check_denominator(len(request.attempts), len(results), outcome_counts)
    return FlowExecutionView(
        flow_id=flow_id,
        attempts=results,
        flow=get_flow(store, flow_id),
        outcome_counts=outcome_counts,
        usage_unknown_events=usage_unknown_events,
    )
