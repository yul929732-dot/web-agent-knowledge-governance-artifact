"""单轮原生reset的绝对初始化限与有限私有证据，不修改上游实现。"""

import time
from collections.abc import Callable
from contextlib import nullcontext
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast, get_args

from pydantic import Field

from web_agent_governance.runtime.login_diagnostics import (
    ObservationGuardUnavailable,
    bounded_observation,
    interruptible_guard,
)
from web_agent_governance.runtime.workarena_resources import (
    PrivateModel,
    WorkArenaError,
    private_write,
)

Phase = Literal[
    "env_reset",
    "instance_probe",
    "setup",
    "marker_preflight",
    "create_user",
    "setup_goal",
    "login",
    "login_page_ready",
    "form",
    "login_submit",
    "stats",
    "list_navigate",
    "list_wait_ready",
    "list_extract",
    "initial_state",
    "reset_observation",
    "selector_restore",
]
PHASES = frozenset(get_args(Phase))
INITIALIZATION_SECONDS = 180.0
WAIT_SECONDS = 60.0
DIAGNOSTIC_SECONDS = 3.0
SELECTOR_TIMEOUT_MS = 30000


class InitializationExpired(BaseException):
    """上游的Exception/retry不能吞掉绝对初始化时限。"""


class InitializationPolicy(PrivateModel):
    total_seconds: Literal[180] = 180
    wait_seconds: Literal[60] = 60
    selector_restore_ms: Literal[30000] = 30000
    diagnostic_seconds: Literal[3] = 3
    slow_mo_ms: Literal[1000] = 1000


class CompletionInitializationPolicy(PrivateModel):
    total_seconds: Literal[300] = 300
    work_seconds: Literal[297] = 297
    wait_seconds: Literal[60] = 60
    selector_restore_ms: Literal[30000] = 30000
    diagnostic_seconds: Literal[3] = 3
    slow_mo_ms: Literal[1000] = 1000


class ReadyWait(PrivateModel):
    gate: Literal["load_complete", "glide_list2"]
    phase: Phase
    started_seconds: float = Field(ge=0)
    elapsed_seconds: float = Field(default=0, ge=0)
    status: Literal["running", "completed", "failed"] = "running"
    reason: Literal["deadline", "timeout", "error"] | None = None


class InitializationPhase(PrivateModel):
    phase: Phase
    status: Literal["running", "completed", "failed"] = "running"
    started_seconds: float = Field(ge=0)
    elapsed_seconds: float = Field(default=0, ge=0)
    reason: Literal["timeout", "deadline", "error", "restore_failed"] | None = None


class InitializationDiagnostics(PrivateModel):
    status: Literal["complete", "unknown", "timed_out"] = "unknown"
    same_host: bool | None = None
    gsft_main_present: bool | None = None
    workarena_load_complete: bool | None = None
    glide_list2_present: bool | None = None
    visible_list_count: int | None = Field(default=None, ge=0, le=10000)


class InitializationEvidence(PrivateModel):
    schema_version: Literal[1] = 1
    run_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
    attempt_id: str
    nonce: str
    policy: InitializationPolicy | CompletionInitializationPolicy = Field(
        default_factory=InitializationPolicy
    )
    status: Literal["running", "ready", "failed"] = "running"
    phase: Phase = "env_reset"
    elapsed_seconds: float = Field(default=0, ge=0)
    ready_at: str | None = None
    selector_restored: bool = False
    phases: list[InitializationPhase] = Field(default_factory=list, max_length=32)
    diagnostics: InitializationDiagnostics = Field(default_factory=InitializationDiagnostics)
    ready_waits: list[ReadyWait] = Field(default_factory=list, max_length=64)


ACTIVE_INITIALIZATION: ContextVar["InitializationBudget | None"] = ContextVar(
    "workarena_initialization", default=None
)


class InitializationBudget:
    def __init__(
        self,
        run_dir: Path,
        host: str,
        attempt_id: str,
        nonce: str,
        policy: Literal["p2p", "p2q", "p2r"] = "p2p",
    ) -> None:
        self.run_dir, self.host = run_dir, host
        self.started = time.monotonic()
        self.completion_policy = policy in {"p2q", "p2r"}
        self.deadline = self.started + (300 if self.completion_policy else INITIALIZATION_SECONDS)
        self.page: Any = None
        self.navigation_check: Callable[[], None] | None = None
        self.navigation_detach: Callable[[], None] | None = None
        self.evidence = InitializationEvidence(
            run_id=run_dir.name,
            attempt_id=attempt_id,
            nonce=nonce,
            policy=CompletionInitializationPolicy()
            if self.completion_policy
            else InitializationPolicy(),
        )

    def remaining(self) -> float:
        return max(0.0, self.deadline - time.monotonic())

    def check(self) -> None:
        if self.work_remaining() <= 0:
            raise InitializationExpired

    def work_remaining(self) -> float:
        return max(0.0, self.remaining() - (3 if self.completion_policy else 0))

    def persist(self) -> None:
        self.evidence.elapsed_seconds = max(0.0, time.monotonic() - self.started)
        private_write(
            self.run_dir / "private/initialization.json", self.evidence.model_dump(mode="json")
        )

    def complete_phase(self, error: BaseException | None = None) -> None:
        if not self.evidence.phases or self.evidence.phases[-1].status != "running":
            return
        phase = self.evidence.phases[-1]
        phase.elapsed_seconds = max(0.0, time.monotonic() - self.started - phase.started_seconds)
        phase.status = "failed" if error is not None else "completed"
        if error is not None:
            phase.reason = (
                "deadline"
                if isinstance(error, InitializationExpired)
                else "timeout"
                if type(error).__name__ == "TimeoutError"
                else "error"
            )

    def stage(self, phase: str) -> None:
        self.check()
        if phase not in PHASES:
            raise WorkArenaError("initialization_phase_invalid")
        self.complete_phase()
        self.evidence.phase = cast(Phase, phase)
        self.evidence.phases.append(
            InitializationPhase(
                phase=cast(Phase, phase), started_seconds=max(0.0, time.monotonic() - self.started)
            )
        )
        if self.page is not None:
            self.page.set_default_timeout(min(WAIT_SECONDS, self.work_remaining()) * 1000)
        self.persist()

    def attach_page(self, page: Any) -> None:
        self.page = page
        self.check()
        page.set_default_timeout(min(WAIT_SECONDS, self.work_remaining()) * 1000)

    def navigation_timeout(self) -> float:
        self.check()
        return min(WAIT_SECONDS, self.work_remaining()) * 1000

    def observe_failure(self) -> None:
        seconds = min(DIAGNOSTIC_SECONDS, self.remaining())
        if self.page is None or seconds <= 0:
            return
        observation = InitializationDiagnostics()

        def observe() -> None:
            from web_agent_governance.runtime.workarena import same_host

            observation.same_host = same_host(self.page.url, self.host)
            if observation.same_host is not True:
                return
            # 固定谓词，无正文/URL/属性值；跨域iframe异常一律unknown。
            value = self.page.evaluate("""() => {
                const w = window.gsft_main;
                const present = typeof w !== 'undefined' && w !== null;
                return {gsft_main_present: present,
                    workarena_load_complete: present ? !!w.WORKARENA_LOAD_COMPLETE : null,
                    glide_list2_present: present ? typeof w.GlideList2 !== 'undefined' : null,
                    visible_list_count: present ? Math.min(10000,
                        Array.from(w.document.querySelectorAll('table.data_list_table'))
                            .filter(e => e.getClientRects().length > 0).length) : null};
            }""")
            if not isinstance(value, dict) or set(value) != {
                "gsft_main_present",
                "workarena_load_complete",
                "glide_list2_present",
                "visible_list_count",
            }:
                raise ValueError("invalid_predicates")
            validated = InitializationDiagnostics.model_validate(
                {"status": "complete", "same_host": True, **value}
            )
            self.evidence.diagnostics = validated

        status = bounded_observation(observe, seconds=seconds)
        if status != "complete":
            self.evidence.diagnostics = InitializationDiagnostics(
                status="timed_out" if status == "timed_out" else "unknown"
            )
        elif self.evidence.diagnostics.status != "complete":
            self.evidence.diagnostics = observation

    def run(self, reset: Callable[[], Any], page_getter: Callable[[], Any]) -> Any:
        token = ACTIVE_INITIALIZATION.set(self)
        error: BaseException | None = None
        result: Any = None
        try:
            try:
                with interruptible_guard(self.remaining(), InitializationExpired):
                    try:
                        work_guard = (
                            interruptible_guard(self.work_remaining(), InitializationExpired)
                            if self.completion_policy
                            else nullcontext()
                        )
                        with work_guard:
                            self.stage("env_reset")
                            result = reset()
                            if self.navigation_check is not None:
                                self.navigation_check()
                            self.check()
                            self.complete_phase()
                    except BaseException as caught:
                        error = caught
                        self.complete_phase(caught)
                        try:
                            self.observe_failure()
                        except BaseException:
                            # 外层到期/诊断错误不能替换已发生的原始初始化错误。
                            self.evidence.diagnostics = InitializationDiagnostics()
                    finally:
                        # setter是本地超时配置；成功/失败均尝试恢复，失败禁止模型。
                        try:
                            if self.page is None:
                                self.page = page_getter()
                            if self.page is None:
                                raise WorkArenaError("initialization_page_unavailable")
                            self.page.set_default_timeout(SELECTOR_TIMEOUT_MS)
                            self.evidence.selector_restored = True
                        except BaseException as restore_error:
                            if error is None:
                                error = restore_error
                            self.evidence.selector_restored = False
            except BaseException as caught:
                if error is None:
                    error = caught
                self.complete_phase(caught)
            if error is None and self.remaining() <= 0:
                error = InitializationExpired()
                self.complete_phase(error)
            self.evidence.status = "failed" if error is not None else "ready"
            if error is None:
                self.evidence.ready_at = datetime.now(UTC).isoformat()
            try:
                self.persist()
            except Exception:
                if error is None:
                    error = WorkArenaError("initialization_evidence_write_failed")
            if error is not None:
                if isinstance(error, InitializationExpired):
                    raise WorkArenaError("initialization_deadline_exhausted") from None
                if isinstance(error, ObservationGuardUnavailable):
                    raise WorkArenaError("initialization_guard_unavailable") from None
                raise error
            return result
        finally:
            try:
                if self.navigation_detach is not None:
                    self.navigation_detach()
            finally:
                ACTIVE_INITIALIZATION.reset(token)


READY_PREDICATES = {
    "typeof window.gsft_main !== 'undefined' && window.gsft_main.WORKARENA_LOAD_COMPLETE": "load_complete",
    "window.gsft_main.GlideList2 !== undefined": "glide_list2",
}


class ReadyObservationPage:
    """只观测锁定官方wait的调用边界，真实Page仍执行原表达式并返回原结果。"""

    def __init__(self, page: Any, budget: InitializationBudget) -> None:
        self.page, self.budget = page, budget

    def __getattr__(self, name: str) -> Any:
        return getattr(self.page, name)

    def wait_for_function(self, expression: str, *args: Any, **kwargs: Any) -> Any:
        budget = self.budget
        budget.check()
        if expression not in READY_PREDICATES or len(budget.evidence.ready_waits) >= 64:
            raise WorkArenaError("initialization_ready_contract_changed")
        record = ReadyWait(
            gate=cast(Literal["load_complete", "glide_list2"], READY_PREDICATES[expression]),
            phase=budget.evidence.phase,
            started_seconds=max(0.0, time.monotonic() - budget.started),
        )
        budget.evidence.ready_waits.append(record)
        budget.persist()
        # 原生函数两次独立wait各限60秒；剩余工作窗更短时必须收缩。
        kwargs["timeout"] = min(
            float(kwargs.get("timeout", WAIT_SECONDS * 1000)),
            WAIT_SECONDS * 1000,
            budget.work_remaining() * 1000,
        )
        try:
            budget.check()
            result = self.page.wait_for_function(expression, *args, **kwargs)
        except BaseException as error:
            record.status = "failed"
            record.reason = (
                "deadline"
                if isinstance(error, InitializationExpired)
                else "timeout"
                if type(error).__name__ == "TimeoutError"
                else "error"
            )
            record.elapsed_seconds = max(
                0.0, time.monotonic() - budget.started - record.started_seconds
            )
            try:
                budget.persist()
            except Exception:
                pass
            raise
        record.status = "completed"
        record.elapsed_seconds = max(
            0.0, time.monotonic() - budget.started - record.started_seconds
        )
        budget.persist()
        return result


def observe_ready_page(page: Any) -> Any:
    budget = ACTIVE_INITIALIZATION.get()
    if budget is None or not budget.completion_policy:
        return page
    return ReadyObservationPage(page, budget)


def initialization_stage(run_dir: Path, phase: str) -> None:
    active = ACTIVE_INITIALIZATION.get()
    if active is not None and active.run_dir == run_dir:
        active.stage(phase)


def attach_initialization_page(page: Any) -> None:
    active = ACTIVE_INITIALIZATION.get()
    if active is not None:
        active.attach_page(page)


def initialization_navigation_timeout(default: float) -> float:
    active = ACTIVE_INITIALIZATION.get()
    return active.navigation_timeout() if active is not None else default


def initialization_navigation_options() -> dict[str, float]:
    active = ACTIVE_INITIALIZATION.get()
    return {"timeout": active.navigation_timeout()} if active is not None else {}


def initialization_optional_failure(error: Exception) -> None:
    active = ACTIVE_INITIALIZATION.get()
    if active is not None:
        active.complete_phase(error)
        active.persist()
