"""固定 WorkArena 任务、创建前资源归属和有界自身用户清理。"""

import importlib.metadata
import json
import os
import re
import shutil
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urljoin, urlparse

from pydantic import BaseModel, ConfigDict, Field

from web_agent_governance.contracts import (
    CleanupEvidence,
    CreateUserConfig,
    EnvironmentEvidence,
    OffboardUserConfig,
    WorkArenaConfig,
    WorkArenaFixedConfig,
    parse_run_config,
    validate_service_now_host,
    workarena_config_matches_source,
)
from web_agent_governance.evidence.export import (
    append_event,
    artifact_ref,
    sha256_bytes,
    write_json,
)
from web_agent_governance.runtime.login_diagnostics import (
    RESOURCE_TYPES,
    LoginNetworkSummary,
    interruptible_guard,
    observe_login,
)
from web_agent_governance.runtime.transport_diagnostics import classify_transport_exception
from web_agent_governance.runtime.workarena_initialization import (
    ACTIVE_INITIALIZATION,
    InitializationExpired,
    attach_initialization_page,
    initialization_navigation_options,
    initialization_navigation_timeout,
    initialization_optional_failure,
    initialization_stage,
    observe_ready_page,
)
from web_agent_governance.runtime.workarena_resources import (
    ResourceLedger,
    WorkArenaError,
    authentication_fingerprint,
    fail_batch,
    load_acceptance,
    load_ledger,
    load_uncleaned_resources,
    new_ledger,
    private_write,
    reserve_episode,
    save_ledger,
)

ADAPTER_ID = "wkg.workarena-sort-asset-list"
RESEARCH_ADAPTER_ID = "wkg.workarena-research-task"
DEFAULT_ROOT = Path.home() / ".local/share/web-agent-knowledge-governance/workarena"
SYSID = re.compile(r"^[0-9a-f]{32}$")
APPROVED_HOST: Literal["https://workarenapublic25.service-now.com"] = (
    "https://workarenapublic25.service-now.com"
)
RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
CLEANUP_REQUEST_LOG: ContextVar[Path | None] = ContextVar("cleanup_request_log", default=None)
# 停止/清理类异常只反映本次 run 的 unknown，不锁存 acceptance batch（跨 run 全局熔断）。
# 这些异常仍如实抛出给调用方；只有执行失败类（config-probe 失败、check 轮次复合失败、
# worker 准备失败、drift）才按冻结契约锁存当前批次，二者严格区分。
STOP_CLEANUP_REASONS: frozenset[str] = frozenset({"runtime_stop_unconfirmed"})


def task_adapter_id(config: WorkArenaConfig) -> str:
    return (
        ADAPTER_ID
        if config.task_name == "workarena.servicenow.sort-asset-list"
        else RESEARCH_ADAPTER_ID
    )


if TYPE_CHECKING:
    from web_agent_governance.evidence.store import Store


def canonical_uuid(value: Any) -> bool:
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def credentials(config: WorkArenaConfig) -> tuple[str, tuple[str, str]]:
    try:
        validate_service_now_host(config.instance_host)
    except ValueError:
        raise WorkArenaError("instance_host_not_approved") from None
    values = [
        os.environ.get(key)
        for key in ("SNOW_INSTANCE_URL", "SNOW_INSTANCE_UNAME", "SNOW_INSTANCE_PWD")
    ]
    if not all(values):
        raise WorkArenaError("snow_credentials_incomplete")
    host, username, password = values
    if host is None or host.rstrip("/") != config.instance_host:
        raise WorkArenaError("snow_host_mismatch")
    assert username is not None and password is not None
    return config.instance_host, (username, password)


def same_host(url: str, host: str) -> bool:
    parsed, expected = urlparse(url), urlparse(host)
    return (
        parsed.scheme == "https"
        and parsed.hostname == expected.hostname
        and parsed.port in (None, 443)
        and not parsed.username
        and not parsed.password
    )


def safe_reason(error: Exception, phase: str) -> str:
    if isinstance(error, WorkArenaError):
        return str(error)
    kind = type(error).__name__
    if kind not in {
        "TimeoutError",
        "Error",
        "HTTPError",
        "RequestException",
        "ConnectionError",
        "ConnectionResetError",
        "ConnectTimeout",
        "ReadTimeout",
        "SSLError",
        "ProxyError",
        "TooManyRedirects",
        "InvalidURL",
        "MissingSchema",
        "InvalidSchema",
        "ChunkedEncodingError",
        "ContentDecodingError",
        "JSONDecodeError",
        "PermissionError",
        "FileNotFoundError",
        "BrokenPipeError",
        "ValueError",
        "AssertionError",
        "OSError",
        "RuntimeError",
        "TypeError",
        "KeyError",
    }:
        kind = "Exception"
    return f"{phase}_failed_{kind}"


def safe_origin(error: Exception) -> str:
    if isinstance(error, WorkArenaError) and error.failure_origin != "unknown":
        return error.failure_origin
    allowed = {"create_user", "set_user_preference", "setup_goal", "table_api_call"}
    origin = "unknown"
    trace = error.__traceback__
    while trace is not None:
        name = trace.tb_frame.f_code.co_name
        if name in allowed:
            origin = name
        trace = trace.tb_next
    return origin


def sanitized_error(error: Exception, phase: str) -> WorkArenaError:
    # 首次安全包装前记录原生分类；登录等嵌套包装也不能丢失Timeout身份。
    try:
        initialization_optional_failure(error)
    except Exception:
        # 证据写入异常不得让未清洗的I/O文本替代原始安全错误；调用仍失败关闭。
        pass
    safe = WorkArenaError(safe_reason(error, phase))
    safe.failure_origin = safe_origin(error)
    return safe


def task_stage(run_dir: Path, phase: str) -> None:
    initialization_stage(run_dir, phase)
    write_json(run_dir / "task-stage.json", {"phase": phase})


def current_phase(run_dir: Path) -> str:
    try:
        return str(json.loads((run_dir / "task-stage.json").read_bytes())["phase"])
    except (OSError, ValueError, KeyError):
        return "environment"


class SamePageNavigation:
    """同页导航中两次goto的窄观测；只等待原请求，不补发导航。"""

    def __init__(self, page: Any, host: str, run_dir: Path) -> None:
        self.page, self.host, self.run_dir = page, host, run_dir
        self.rejected = False
        self.requests: list[Any] = []
        self.response: Any = None
        self.committed = False
        self.target: str | None = None
        self.rows: list[dict[str, Any]] = []
        self.listeners = {
            "request": self.on_request,
            "response": self.on_response,
            "framenavigated": self.on_commit,
        }
        for event, handler in self.listeners.items():
            page.on(event, handler)

    def on_request(self, request: Any) -> None:
        if not request.is_navigation_request() or request.frame != self.page.main_frame:
            return
        if not same_host(request.url, self.host):
            self.rejected = True
        if self.target is None:
            return
        if not self.requests:
            if request.url == self.target and request.redirected_from is None:
                self.requests.append(request)
        elif request.redirected_from == self.requests[-1]:
            self.requests.append(request)
            self.response, self.committed = None, False
        else:
            # 新主文档不能借用本次goto已观察的response。
            self.target = None

    def on_response(self, response: Any) -> None:
        if self.requests and response.request == self.requests[-1]:
            self.response = response

    def on_commit(self, frame: Any) -> None:
        if frame == self.page.main_frame and self.response is not None:
            self.committed = (
                self.target is not None
                and self.response.request == self.requests[-1]
                and frame.url == self.response.url
            )

    def confirmed(self) -> bool:
        return (
            not self.rejected
            and self.target is not None
            and self.committed
            and self.response is not None
            and self.response.request == self.requests[-1]
            and 200 <= self.response.status < 300
            and same_host(self.page.url, self.host)
        )

    def navigate(self, url: str, phase: str) -> bool:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        self.target = url if urlparse(url).path else url + "/"
        self.requests, self.response, self.committed = [], None, False
        timed_out = False
        try:
            self.page.goto(
                url, wait_until="domcontentloaded", **initialization_navigation_options()
            )
        except PlaywrightTimeoutError as error:
            initialization_optional_failure(error)
            timed_out = True
        if self.rejected or not same_host(self.page.url, self.host):
            raise WorkArenaError("navigation_host_rejected")
        self.rows.append({"phase": phase, "wait_timed_out": timed_out})
        return timed_out

    def wait_confirmed(self, deadline: float) -> None:
        while not self.confirmed():
            if self.rejected or time.monotonic() >= deadline:
                raise WorkArenaError("navigation_document_unconfirmed")
            if self.response is not None and self.response.status >= 400:
                raise WorkArenaError("navigation_http_rejected")
            self.page.wait_for_timeout(min(50, max(1, (deadline - time.monotonic()) * 1000)))

    def record(self) -> None:
        self.rows[-1].update(
            document_confirmed=self.confirmed(),
            status=self.response.status if self.response is not None else None,
            main_navigation_rejected=self.rejected,
            confirmed_at=time.time(),
        )
        private_write(self.run_dir / "private/same-page-navigation.json", {"rows": self.rows})

    def check_ready(self) -> None:
        if not self.confirmed():
            raise WorkArenaError("navigation_document_unconfirmed")

    def detach(self) -> None:
        for event, handler in self.listeners.items():
            self.page.remove_listener(event, handler)


def same_page_deadline() -> float:
    budget = ACTIVE_INITIALIZATION.get()
    if budget is None:
        raise WorkArenaError("initialization_budget_unavailable")
    budget.check()
    return time.monotonic() + min(60, budget.work_remaining())


def safe_ui_login(
    instance: Any,
    page: Any,
    host: str,
    stage: Callable[[str], None] = lambda phase: None,
    *,
    diagnostics_path: Path | None = None,
    navigation: SamePageNavigation | None = None,
) -> None:
    # 路由在填密码前安装，所有后续导航/重定向也受同一 host 边界约束。
    rejected = False
    progress: dict[str, Any] = {
        "submit_stage": "not_started",
        "click_returned": False,
        "navigation_completed": False,
        "blocked_resource_count": 0,
        "blocked_resource_types": {kind: 0 for kind in sorted(RESOURCE_TYPES)},
        "call_stage": "initial_goto",
        "initial_goto_returned": False,
        "initial_http_status": None,
        "title_matches_login": None,
    }
    started = call_started = time.monotonic()
    network: LoginNetworkSummary | None = None

    def mark(call_stage: str) -> None:
        nonlocal call_started
        progress["call_stage"] = call_stage
        call_started = time.monotonic()

    def guard(route: Any) -> None:
        nonlocal rejected
        if not same_host(route.request.url, host):
            if diagnostics_path is not None:
                progress["blocked_resource_count"] += 1
                kind = route.request.resource_type
                progress["blocked_resource_types"][kind if kind in RESOURCE_TYPES else "other"] += 1
            if route.request.is_navigation_request() and route.request.frame == page.main_frame:
                rejected = True
                if navigation is not None:
                    navigation.rejected = True
            route.abort()
        else:
            route.continue_()

    phase = "login"
    page.context.route("**/*", guard)
    try:
        if diagnostics_path is not None:
            try:
                network = LoginNetworkSummary(page, host)
                network.attach()
            except Exception:
                pass
        stage(phase)
        mark("initial_goto")
        recovered = False
        if navigation is None:
            response = page.goto(
                host,
                wait_until="domcontentloaded",
                timeout=initialization_navigation_timeout(60000),
            )
        else:
            recovered = navigation.navigate(host, "login")
            deadline = same_page_deadline()
            if recovered:
                stage("login_page_ready")
            navigation.wait_confirmed(deadline)
            response = navigation.response
            if recovered:
                # 一次共享工作窗，结构确认后只提交一次；不由标题推断认证状态。
                with interruptible_guard(
                    max(0.001, deadline - time.monotonic()), InitializationExpired
                ):
                    username = page.get_by_label("User name")
                    password = page.get_by_label("Password", exact=True)
                    button = page.get_by_role("button", name="Log in")
                    for control in (username, password, button):
                        control.wait_for(
                            state="visible", timeout=max(1, (deadline - time.monotonic()) * 1000)
                        )
                    if (
                        not username.is_editable()
                        or not password.is_editable()
                        or not button.is_enabled()
                    ):
                        raise WorkArenaError("login_controls_not_ready")
                    form_ok = username.evaluate("""el => {
                        const f = el.form;
                        return !!f && Array.from(f.elements).some(e => e.type === 'password')
                            && Array.from(f.elements).some(e =>
                                (e.type === 'submit' || e.tagName === 'BUTTON')
                                && e.textContent.trim() === 'Log in');
                    }""")
                    form_ok = (
                        form_ok
                        and password.evaluate(
                            "(el, user) => !!el.form && el.form === user.form",
                            username.element_handle(),
                        )
                        and button.evaluate(
                            "(el, user) => !!el.form && el.form === user.form",
                            username.element_handle(),
                        )
                    )
                    if not form_ok:
                        raise WorkArenaError("login_form_structure_invalid")
            navigation.record()
        progress["initial_goto_returned"] = True
        if diagnostics_path is not None:
            try:
                status = response.status
                if type(status) is int and 100 <= status <= 599:
                    progress["initial_http_status"] = status
            except Exception:
                pass
        if not same_host(page.url, host):
            raise WorkArenaError("login_host_rejected")
        mark("read_title")
        progress["title_matches_login"] = "log in | servicenow" in page.title().lower()
        if recovered or progress["title_matches_login"]:
            phase = "form"
            stage(phase)
            mark("read_form_action")
            username = page.get_by_label("User name")
            action = username.evaluate("el => el.form ? el.form.action : null")
            if action is None or not same_host(urljoin(page.url, action), host):
                raise WorkArenaError("login_form_host_rejected")
            mark("fill_username")
            username.fill(instance.snow_credentials[0])
            mark("fill_password")
            page.get_by_label("Password", exact=True).fill(instance.snow_credentials[1])
            phase = "login_submit"
            stage(phase)
            progress["submit_stage"] = "click_started"
            mark("submit_click")
            page.get_by_role("button", name="Log in").click()
            progress["click_returned"] = True
            progress["submit_stage"] = "navigation_wait"
            mark("navigation_wait")
            # 保留诊断阶段名；等待登录后的实际状态，不依赖导航事件或全部资源load。
            page.wait_for_function(
                """host => {
                    if (location.origin !== new URL(host).origin
                        || location.pathname.endsWith('/login.do')
                        || location.pathname.endsWith('/welcome.do')) return false;
                    return !Array.from(document.querySelectorAll('input')).some(el => {
                        const username = el.id === 'user_name' || el.name === 'user_name'
                            || el.name === 'username' || el.getAttribute('aria-label') === 'User name'
                            || Array.from(el.labels || []).some(l => l.textContent.trim() === 'User name');
                        return username && el.getClientRects().length > 0
                            && getComputedStyle(el).visibility !== 'hidden';
                    });
                }""",
                arg=host,
                polling=100,
            )
            progress["navigation_completed"] = True
            progress["submit_stage"] = "navigation_completed"
        mark("final_url_check")
        if rejected or not same_host(page.url, host):
            raise WorkArenaError("login_host_rejected")
        if urlparse(page.url).path.endswith(("/welcome.do", "/login.do")):
            raise WorkArenaError("login_failed")
    except Exception as error:
        original = sanitized_error(error, phase)
        if diagnostics_path is not None:
            failed_at = time.monotonic()
            frozen = {
                **progress,
                "blocked_resource_types": dict(progress["blocked_resource_types"]),
                "failure_reason": str(original),
                "elapsed_seconds": round(failed_at - started, 4),
                "call_elapsed_seconds": round(failed_at - call_started, 4),
            }
            try:
                frozen["network"] = network.freeze() if network is not None else None
            except Exception:
                if network is not None:
                    network.active = False
                frozen["network"] = None
            try:
                private_write(diagnostics_path, frozen)
            except Exception:
                pass
            try:
                observed = observe_login(page, host, frozen)
                private_write(diagnostics_path, {**observed, **frozen})
            except Exception:
                # 诊断或写入失败不覆盖原登录异常，也不触发额外网络请求。
                pass
        raise original from None
    finally:
        if network is not None:
            try:
                network.detach()
            except Exception:
                pass
    # 保留路由保护整个任务；登录失败没有任何截图/AX/state 导出。


def record_task_state(page: Any, run_dir: Path, list_info: dict[str, Any]) -> None:
    """只读已加载页面的有界研究观察，不能据此声称全库冻结。"""
    result: dict[str, Any] = {"status": "unavailable", "sha256": None, "truncated": True}
    try:
        observed = page.evaluate("""() => {
            const d = window.gsft_main.document;
            const visible = e => e.getClientRects().length > 0
                && getComputedStyle(e).visibility !== 'hidden';
            const tables = Array.from(d.querySelectorAll('table.data_list_table')).filter(visible);
            if (tables.length !== 1) throw Error('ambiguous_list');
            const table = tables[0];
            const rows = Array.from(table.querySelectorAll('tr.list_row')).filter(visible);
            const headers = Array.from(table.querySelectorAll('th')).filter(visible);
            const values = rows.slice(0, 50).map(r => ({
                id: r.getAttribute('sys_id') || r.getAttribute('record_sys_id'),
                text: r.innerText.slice(0, 2048)
            }));
            return {rows: values,
                headers: headers.slice(0, 100).map(e => e.innerText.slice(0, 256)),
                truncated: rows.length > 50 || headers.length > 100
                    || rows.some(r => r.innerText.length > 2048)
                    || headers.some(e => e.innerText.length > 256)};
        }""")
        raw = json.dumps(
            {
                "page": page.url,
                "query": list_info["query"],
                "fields": list_info["fields"],
                "visible": observed,
            },
            sort_keys=True,
            ensure_ascii=False,
        ).encode()
        if (
            len(raw) > 262144
            or not isinstance(observed, dict)
            or not observed["rows"]
            or not observed["headers"]
        ):
            raise ValueError("task_state_bounds")
        result = {
            "status": "observed",
            "sha256": sha256_bytes(raw),
            "truncated": bool(observed["truncated"]),
            "visible_rows": len(observed["rows"]),
            "coverage": "current_visible_page_only",
        }
    except Exception:
        # 指纹未知只否决研究比较；不阻断或替代原生任务执行。
        pass
    private_write(run_dir / "private/task-state.json", result)


def safe_release(page: Any, host: str) -> dict[str, str | None]:
    """复用已登录且路由受限的页面；不用另起无保护 ui_login 的上游 property。"""
    result: dict[str, str | None] = {"release_name": None, "release_tag": None}
    try:
        page.goto(
            host + "/stats.do", wait_until="domcontentloaded", **initialization_navigation_options()
        )
        if not same_host(page.url, host):
            raise WorkArenaError("release_host_rejected")
        for line in page.content().lower().split("<br>"):
            if ":" not in line:
                continue
            key, value = [part.strip() for part in line.split(":", 1)]
            field = {"build name": "release_name", "build tag": "release_tag"}.get(key)
            if field and re.fullmatch(r"[a-z0-9][a-z0-9 ._/-]{0,159}", value):
                result[field] = value
    except Exception as error:
        initialization_optional_failure(error)
        # release 不可确认即 null；不会记录原始 stats HTML 或内部节点。
        pass
    return result


def source_paths(task_name: str = "workarena.servicenow.sort-asset-list") -> dict[str, Path]:
    distribution = importlib.metadata.distribution("browsergym-workarena")
    base = Path(str(distribution.locate_file("browsergym/workarena")))
    source_map = {
        "workarena.servicenow.sort-asset-list": (
            "data_files/task_configs/sort_asset_list_task.json",
            "tasks/list.py",
        ),
        "workarena.servicenow.filter-incident-list": (
            "data_files/task_configs/filter_incident_list_task.json",
            "tasks/list.py",
        ),
        "workarena.servicenow.create-user": (
            "data_files/task_configs/create_user_task.json",
            "tasks/form.py",
        ),
        "workarena.servicenow.offboard-user": (
            "tasks/compositional/offboard_user.py",
            "tasks/compositional/offboard_user.py",
        ),
    }
    try:
        task_config_path, evaluator_path = source_map[task_name]
    except KeyError:
        raise WorkArenaError("workarena_task_not_supported") from None
    return {
        "task_config": base / task_config_path,
        "task_evaluator": base / evaluator_path,
        "task_base": base / "tasks/base.py",
        "instance": base / "instance.py",
    }


def freeze_environment(run_dir: Path, config: WorkArenaConfig) -> EnvironmentEvidence:
    if importlib.metadata.version("browsergym-workarena") != "0.5.3":
        raise WorkArenaError("workarena_version_mismatch")
    sources = source_paths(config.task_name)
    config_bytes = sources["task_config"].read_bytes()
    if sha256_bytes(config_bytes) != config.source_config_sha256:
        raise WorkArenaError("workarena_source_config_mismatch")
    if not workarena_config_matches_source(config, config_bytes):
        raise WorkArenaError("workarena_fixed_case_not_official")
    refs = {}
    for name, source in sources.items():
        destination = run_dir / "frozen-sources" / f"{name}{source.suffix}"
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        refs[name] = artifact_ref(run_dir, destination)
    evidence = EnvironmentEvidence(
        run_id=run_dir.name,
        canonical_task_id=config.task_name,
        adapter_id=task_adapter_id(config),
        seed=config.seed,
        fixed_config=config.fixed_config,
        fixed_config_sha256=config.fixed_config_sha256,
        source_config_sha256=config.source_config_sha256,
        instance_host=config.instance_host,
        instance_label=config.instance_label,
        workarena_version="0.5.3",
        source_files=refs,
        browsergym_version=importlib.metadata.version("browsergym-core"),
        playwright_version=importlib.metadata.version("playwright"),
        setup_status="not_started",
        cleanup_status="remote_cleanup_unknown",
    )
    write_json(run_dir / "environment-evidence.json", evidence.model_dump(mode="json"))
    return evidence


def environment_update(run_dir: Path, **changes: Any) -> None:
    evidence = EnvironmentEvidence.model_validate_json(
        (run_dir / "environment-evidence.json").read_bytes()
    )
    data = evidence.model_dump(mode="json") | changes
    write_json(
        run_dir / "environment-evidence.json",
        EnvironmentEvidence.model_validate(data).model_dump(mode="json"),
    )


def operation(run_dir: Path) -> dict[str, Any]:
    return json.loads((run_dir / "operation.json").read_bytes())


def setup_intent(run_dir: Path) -> None:
    data = operation(run_dir)
    ledger_path = Path(data["ledger_path"])
    ledger = load_ledger(ledger_path)
    if ledger.run_id != run_dir.name or ledger.attempt_id != data["attempt_id"]:
        raise WorkArenaError("resource_ledger_binding_invalid")
    if ledger.state != "setup_intent" or ledger.create_attempted:
        raise WorkArenaError("resource_intent_reentry_rejected")
    ledger.nonce = os.environ["WKG_RUN_ATTEMPT_ID"]
    save_ledger(ledger_path, ledger)
    environment_update(run_dir, setup_status="unknown")


LOCKED_HELPERS = {
    "tasks/base.py": "22487f03923dffd69c1c540272754c127941837bb7407403d88fcd6c6bc3e921",
    "api/user.py": "98bc7caf8445540bb0ebae75e319e2bf9b27fcee24c2302c55ffa20900bd6899",
    "api/utils.py": "b2e954d6b0ba8e20b20d5c27e4fa8f2b4002fba9be1894bfe02af36abea910d5",
    "api/ui_themes.py": "f47f07867a875add020395f9135b289245d2098631b5666f84d15c5e7ddef74b",
}


def verify_locked_helpers(run_dir: Path) -> None:
    base = source_paths()["task_base"].parent.parent
    hashes = {name: sha256_bytes((base / name).read_bytes()) for name in LOCKED_HELPERS}
    if hashes != LOCKED_HELPERS:
        raise WorkArenaError("workarena_helper_source_drift")
    # 四键公开 source_files 不变；额外源码约束仅在私有记录。
    private_write(run_dir / "private-compatibility.json", {"helper_sha256": hashes})


def research_task_adapter(
    run_dir: Path, config: WorkArenaConfig, host: str, auth: tuple[str, str]
) -> Any:
    """固定三个研究任务的公开配置，复用受控临时用户和只读回放记录。"""
    from browsergym.workarena.instance import SNowInstance
    from browsergym.workarena.tasks.base import AbstractServiceNowTask

    task_kwargs: dict[str, Any]
    if config.task_name == "workarena.servicenow.filter-incident-list":
        from browsergym.workarena.tasks.list import FilterIncidentListTask as TaskClass

        task_kwargs = {
            "fixed_config": config.fixed_config.model_dump(mode="json", exclude_none=True)
        }
    elif config.task_name == "workarena.servicenow.create-user":
        from browsergym.workarena.tasks import form as form_module
        from browsergym.workarena.tasks.form import CreateUserTask as TaskClass

        assert isinstance(config.fixed_config, CreateUserConfig)
        form_module.fake.seed_instance(config.seed)
        task_kwargs = {
            "fixed_config": {
                "task_fields": list(config.fixed_config.task_fields),
                "template_record": config.fixed_config.template_record.model_dump(mode="json"),
                "fields": {
                    "user_name": "User ID",
                    "first_name": "First name",
                    "last_name": "Last name",
                    "email": "Email",
                },
            }
        }
    elif config.task_name == "workarena.servicenow.offboard-user":
        from browsergym.workarena.tasks.compositional import offboard_user as offboard_module
        from browsergym.workarena.tasks.compositional.offboard_user import (
            OffBoardUserTask as TaskClass,
        )

        assert isinstance(config.fixed_config, OffboardUserConfig)
        offboard_module.fake.seed_instance(config.seed)
        task_kwargs = {"level": config.fixed_config.level}
    else:
        raise WorkArenaError("workarena_task_not_supported")

    class SafeResearchTask(TaskClass):
        instance: Any

        def __init__(self, seed: int = config.seed, **kwargs: Any) -> None:
            task_stage(run_dir, "instance_probe")
            try:
                super().__init__(
                    seed=seed,
                    instance=SNowInstance(snow_url=host, snow_credentials=auth),
                    **task_kwargs,
                    **kwargs,
                )
                self.unique_id = str(
                    uuid.uuid5(
                        uuid.NAMESPACE_URL,
                        f"wkg:{config.task_name}:{config.seed}:{config.fixed_config_sha256}",
                    )
                )
                if config.task_name == "workarena.servicenow.create-user":
                    # Python hash在不同解释器间随机；使用种子摘要固定测试账户名。
                    self.unique_valued_fields["user_name"] = lambda value: (
                        "wkg" + sha256_bytes(f"{config.seed}:{value}".encode())[:20]
                    )
                    assert isinstance(config.fixed_config, CreateUserConfig)
                    # 上游构造时已应用旧lambda；覆盖实际目标值才能使两轮检查一致。
                    self.template_record["user_name"] = self.unique_valued_fields["user_name"](
                        config.fixed_config.template_record.user_name
                    )
                if config.task_name == "workarena.servicenow.offboard-user":
                    # 上游使用 id(self) 生成资产标签；单次 setup 期间替换为种子派生值。
                    self._wkg_asset_tag = "P" + str(
                        int(
                            sha256_bytes(f"{config.seed}:{config.fixed_config_sha256}".encode())[
                                :8
                            ],
                            16,
                        )
                        % 100_000_000
                    ).zfill(8)
            except Exception as error:
                raise sanitized_error(error, "instance_probe") from None

        def _record_owned_login(self) -> bool:
            sysid = getattr(self, "_base_user_sysid", None)
            if sysid is None:
                return False
            ledger = load_ledger(Path(operation(run_dir)["ledger_path"]))
            if (
                ledger.run_id != run_dir.name
                or ledger.user_sysid != sysid
                or ledger.attempt_id != operation(run_dir)["attempt_id"]
                or ledger.marker != getattr(self, "_base_user_name", None)
                or ledger.nonce != os.environ.get("WKG_RUN_ATTEMPT_ID")
                or ledger.authentication_sha256
                != authentication_fingerprint(ledger.marker, auth[0])
                or ledger.state != "own_user_recorded"
                or not ledger.create_attempted
            ):
                raise WorkArenaError("own_user_ledger_binding_invalid")
            return True

        def setup(self, page: Any, do_start: bool = True) -> tuple[str, dict[str, Any]]:
            from browsergym.workarena.api.user import create_user
            from browsergym.workarena.config import SNOW_BROWSER_TIMEOUT, SNOW_JS_UTILS_FILEPATH

            task_stage(run_dir, "setup")
            try:
                if getattr(self, "task_is_setup", False):
                    raise WorkArenaError("task_setup_reentry_rejected")
                self.page = page
                page.set_default_timeout(SNOW_BROWSER_TIMEOUT)
                attach_initialization_page(page)
                if do_start:
                    self._base_initial_instance = self.instance
                    ledger_path = Path(operation(run_dir)["ledger_path"])
                    ledger = load_ledger(ledger_path)
                    if ledger.state != "setup_intent" or ledger.create_attempted:
                        raise WorkArenaError("resource_create_reentry_rejected")
                    if ledger.run_id != run_dir.name or ledger.nonce != os.environ.get(
                        "WKG_RUN_ATTEMPT_ID"
                    ):
                        raise WorkArenaError("resource_ledger_binding_invalid")
                    if ledger.authentication_sha256 != authentication_fingerprint(
                        ledger.marker, auth[0]
                    ):
                        raise WorkArenaError("resource_authentication_changed")
                    task_stage(run_dir, "marker_preflight")
                    if exact_marker_query(host, auth, ledger.marker):
                        raise WorkArenaError("resource_marker_already_present")
                    ledger.state = "create_attempted"
                    ledger.create_attempted = True
                    save_ledger(ledger_path, ledger)
                    task_stage(run_dir, "create_user")
                    name, password, sysid = create_user(
                        instance=self.instance,
                        user_name=ledger.marker,
                        user_roles=self.user_roles,
                        random=self.random,
                    )
                    if name != ledger.marker or not password or not SYSID.fullmatch(sysid or ""):
                        raise WorkArenaError("created_user_identity_invalid")
                    ledger.user_sysid = sysid
                    ledger.state = "own_user_recorded"
                    save_ledger(ledger_path, ledger)
                    self._base_user_name = name
                    self._base_user_password = password
                    self._base_user_sysid = sysid
                    self.instance = deepcopy(self.instance)
                    self.instance.snow_credentials = (name, password)
                    self.delete_user_on_teardown = True
                self.unique_id = str(
                    uuid.uuid5(
                        uuid.NAMESPACE_URL,
                        f"wkg:{config.task_name}:{config.seed}:{config.fixed_config_sha256}",
                    )
                )
                task_stage(run_dir, "setup_goal")
                if config.task_name == "workarena.servicenow.offboard-user":
                    import builtins

                    original_id = offboard_module.__dict__.get("id")
                    native_id = builtins.id
                    offboard_module.id = lambda target: (
                        int(self._wkg_asset_tag[1:]) if target is self else native_id(target)
                    )
                    try:
                        goal, info = self.setup_goal(page=page)
                    finally:
                        if original_id is None:
                            del offboard_module.id
                        else:
                            offboard_module.id = original_id
                else:
                    goal, info = self.setup_goal(page=page)
                if config.task_name == "workarena.servicenow.offboard-user":
                    private_write(
                        run_dir / "private/task-created-resource-map.json",
                        {
                            "task": config.task_name,
                            "target_user_sysid": getattr(self, "user_sys_id", None),
                            "target_hardware_sysid": getattr(self, "laptop_sys_id", None),
                            "asset_tag": getattr(self, "laptop_asset_tag", None),
                        },
                    )
                page.context.add_init_script(path=SNOW_JS_UTILS_FILEPATH)
                for script in self.get_init_scripts():
                    page.context.add_init_script(script)
                if do_start:
                    self.start(page)
                self.task_is_setup = True
                _record_research_initial_state(page, run_dir, config, goal)
                from web_agent_governance.runtime.research_state import capture_research_state

                capture_research_state(run_dir, config, host, auth)
                return goal, info
            except Exception as error:
                raise sanitized_error(error, current_phase(run_dir)) from None

        def start(self, page: Any) -> None:
            if not self._record_owned_login():
                raise WorkArenaError("own_user_id_unavailable")
            task_stage(run_dir, "login")
            try:
                safe_ui_login(self.instance, page, host, lambda phase: task_stage(run_dir, phase))
                task_stage(run_dir, "task_navigate")
                page.goto(
                    self.start_url,
                    wait_until="domcontentloaded",
                    **initialization_navigation_options(),
                )
                if not same_host(page.url, host):
                    raise WorkArenaError("task_navigation_host_rejected")
                waiter = getattr(self, "_wait_for_ready", None)
                if callable(waiter):
                    waiter(page)
            except Exception as error:
                raise sanitized_error(error, current_phase(run_dir)) from None

        def teardown(self) -> None:
            if getattr(self, "_wkg_teardown_attempted", False):
                return
            self._wkg_teardown_attempted = True
            try:
                super().teardown()
                if config.task_name == "workarena.servicenow.create-user":
                    # GenericNewRecordTask回收目标记录，但不调用AbstractServiceNowTask清理登录用户。
                    AbstractServiceNowTask.teardown(self)
                if config.task_name == "workarena.servicenow.offboard-user":
                    _cleanup_offboard_asset(self, auth, host)
            except Exception:
                raise WorkArenaError("workarena_task_teardown_failed") from None

    return SafeResearchTask


def _record_research_initial_state(
    page: Any, run_dir: Path, config: WorkArenaConfig, goal: str
) -> None:
    try:
        frame = page.frame("gsft_main")
        body = (frame or page.main_frame).locator("body").inner_text(timeout=2000)
        normalized = " ".join(body.split())
        if config.task_name == "workarena.servicenow.offboard-user":
            # L3任务号由上游id(self)生成，不是业务初态；原可见文本另外保留。
            write_json(run_dir / "initial-visible-page.json", {"text": body})
            normalized = re.sub(r"\bPTSK\d{1,8}\b", "PTSK<task-local-id>", normalized)
        raw = json.dumps(
            {
                "task_name": config.task_name,
                "seed": config.seed,
                "fixed_config_sha256": config.fixed_config_sha256,
                "goal_sha256": sha256_bytes(goal.encode("utf-8")),
                "visible_page_sha256": sha256_bytes(normalized.encode("utf-8")),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        if len(normalized.encode("utf-8")) > 262144:
            raise ValueError("visible_state_too_large")
        write_json(run_dir / "initial-state.json", json.loads(raw))
        environment_update(
            run_dir,
            setup_status="completed",
            goal=goal,
            initial_observation=artifact_ref(run_dir, run_dir / "initial-state.json").model_dump(),
        )
        private_write(
            run_dir / "private/task-state.json",
            {
                "status": "observed",
                "sha256": sha256_bytes(normalized.encode("utf-8")),
                "truncated": False,
                "coverage": "current_visible_page_only",
            },
        )
    except Exception:
        environment_update(run_dir, setup_status="unknown")
        private_write(
            run_dir / "private/task-state.json",
            {"status": "unavailable", "sha256": None, "truncated": True},
        )


def _cleanup_offboard_asset(task: Any, auth: tuple[str, str], host: str) -> None:
    asset_id = getattr(task, "laptop_sys_id", None)
    asset_tag = getattr(task, "laptop_asset_tag", None)
    if asset_id is None and asset_tag is None:
        return
    if not isinstance(asset_id, str) or not SYSID.fullmatch(asset_id):
        raise WorkArenaError("offboard_asset_identity_invalid")
    if not isinstance(asset_tag, str) or not re.fullmatch(r"P[0-9A-F]{8}", asset_tag):
        raise WorkArenaError("offboard_asset_tag_invalid")
    from browsergym.workarena.api.utils import db_delete_from_table, table_api_call
    from browsergym.workarena.instance import SNowInstance

    instance = SNowInstance(snow_url=host, snow_credentials=auth)
    rows = table_api_call(
        instance=instance,
        table="alm_hardware",
        params={"sysparm_query": f"sys_id={asset_id}^asset_tag={asset_tag}"},
    )["result"]
    if len(rows) > 1:
        raise WorkArenaError("offboard_asset_cleanup_ambiguous")
    if rows:
        db_delete_from_table(instance=instance, table="alm_hardware", sys_id=asset_id)


def task_adapter(run_dir: Path, config: WorkArenaConfig) -> Any:
    # 完整三字段先验证，再 lazy import/显式构造；绝不触发随机实例 fallback。
    diagnostic_operation = operation(run_dir)
    diagnostic_flag = diagnostic_operation.get("login_diagnostics", False)
    if type(diagnostic_flag) is not bool or (
        diagnostic_flag and diagnostic_operation.get("mode") != "check"
    ):
        raise WorkArenaError("login_diagnostics_operation_invalid")
    host, auth = credentials(config)
    verify_locked_helpers(run_dir)
    if config.task_name != "workarena.servicenow.sort-asset-list":
        return research_task_adapter(run_dir, config, host, auth)
    from browsergym.workarena.instance import SNowInstance
    from browsergym.workarena.tasks.list import SortAssetListTask

    class SafeSortAssetListTask(SortAssetListTask):
        instance: Any
        task_is_setup: bool

        def __init__(self, seed: int = 0, **kwargs: Any) -> None:
            task_stage(run_dir, "instance_probe")
            try:
                instance = SNowInstance(snow_url=host, snow_credentials=auth)
                super().__init__(
                    seed=seed,
                    instance=instance,
                    fixed_config=config.fixed_config.model_dump(mode="json"),
                    **kwargs,
                )
            except Exception as error:
                raise sanitized_error(error, "instance_probe") from None

        def setup(self, page: Any, do_start: bool = True) -> tuple[str, dict[str, Any]]:
            from browsergym.workarena.api.user import create_user
            from browsergym.workarena.config import SNOW_BROWSER_TIMEOUT, SNOW_JS_UTILS_FILEPATH

            task_stage(run_dir, "setup")
            try:
                if self.task_is_setup:
                    raise WorkArenaError("task_setup_reentry_rejected")
                self.page = page
                page.set_default_timeout(SNOW_BROWSER_TIMEOUT)
                attach_initialization_page(page)
                if do_start:
                    self._base_initial_instance = self.instance
                    ledger_path = Path(operation(run_dir)["ledger_path"])
                    ledger = load_ledger(ledger_path)
                    if ledger.state != "setup_intent" or ledger.create_attempted:
                        raise WorkArenaError("resource_create_reentry_rejected")
                    if ledger.run_id != run_dir.name or ledger.nonce != os.environ.get(
                        "WKG_RUN_ATTEMPT_ID"
                    ):
                        raise WorkArenaError("resource_ledger_binding_invalid")
                    if ledger.authentication_sha256 != authentication_fingerprint(
                        ledger.marker, auth[0]
                    ):
                        raise WorkArenaError("resource_authentication_changed")
                    task_stage(run_dir, "marker_preflight")
                    rows = exact_marker_query(host, auth, ledger.marker)
                    if rows:
                        raise WorkArenaError("resource_marker_already_present")
                    ledger.state = "create_attempted"
                    ledger.create_attempted = True
                    save_ledger(ledger_path, ledger)
                    task_stage(run_dir, "create_user")
                    # 只复制锁定 base.setup 的薄生命周期；helper 和 RNG 保持原生。
                    name, password, sysid = create_user(
                        instance=self.instance,
                        user_name=ledger.marker,
                        user_roles=self.user_roles,
                        random=self.random,
                    )
                    if name != ledger.marker or not isinstance(password, str) or not password:
                        raise WorkArenaError("created_user_identity_invalid")
                    if not isinstance(sysid, str) or not SYSID.fullmatch(sysid):
                        raise WorkArenaError("created_user_identity_invalid")
                    ledger.user_sysid = sysid
                    ledger.state = "own_user_recorded"
                    save_ledger(ledger_path, ledger)
                    self._base_user_name, self._base_user_password, self._base_user_sysid = (
                        name,
                        password,
                        sysid,
                    )
                    self.instance = deepcopy(self.instance)
                    self.instance.snow_credentials = (name, password)
                    self.delete_user_on_teardown = True
                self.unique_id = str(uuid.uuid4())
                goal, info = self.setup_goal(page=page)
                page.context.add_init_script(path=SNOW_JS_UTILS_FILEPATH)
                for script in self.get_init_scripts():
                    page.context.add_init_script(script)
                if do_start:
                    self.start(page)
                self.task_is_setup = True
                from web_agent_governance.runtime.research_state import capture_research_state

                capture_research_state(run_dir, config, host, auth)
                task_stage(run_dir, "reset_observation")
                return goal, info
            except Exception as error:
                raise sanitized_error(error, current_phase(run_dir)) from None

        def _record_own_user(self) -> bool:
            sysid = getattr(self, "_base_user_sysid", None)
            if sysid is None:
                return False
            ledger = load_ledger(Path(operation(run_dir)["ledger_path"]))
            if (
                ledger.run_id != run_dir.name
                or ledger.user_sysid != sysid
                or ledger.attempt_id != operation(run_dir)["attempt_id"]
                or ledger.marker != getattr(self, "_base_user_name", None)
                or ledger.nonce != os.environ.get("WKG_RUN_ATTEMPT_ID")
                or ledger.authentication_sha256
                != authentication_fingerprint(ledger.marker, auth[0])
                or ledger.state != "own_user_recorded"
                or not ledger.create_attempted
            ):
                raise WorkArenaError("own_user_ledger_binding_invalid")
            return True

        def _wait_for_ready(self, page: Any) -> None:
            # 只在等待观测模式下记录官方两个wait的真实进出，不改谓词和评分。
            super()._wait_for_ready(observe_ready_page(page))

        def setup_goal(self, page: Any) -> tuple[str, dict[str, Any]]:
            task_stage(run_dir, "setup_goal")
            return super().setup_goal(page=page)

        def start(self, page: Any) -> None:
            navigation = (
                SamePageNavigation(page, host, run_dir)
                if diagnostic_operation.get("initialization_policy") == "p2r"
                else None
            )
            budget = ACTIVE_INITIALIZATION.get()
            if navigation is not None:
                if budget is None:
                    navigation.detach()
                    raise WorkArenaError("initialization_budget_unavailable")
                budget.navigation_check = navigation.check_ready
                budget.navigation_detach = navigation.detach
            try:
                if navigation is None:
                    self._safe_start(page)
                else:
                    self._safe_start(page, navigation)
            except Exception as error:
                raise sanitized_error(error, current_phase(run_dir)) from None

        def _safe_start(self, page: Any, navigation: SamePageNavigation | None = None) -> None:
            if not self._record_own_user():
                raise WorkArenaError("own_user_id_unavailable")
            if diagnostic_flag:
                safe_ui_login(
                    self.instance,
                    page,
                    host,
                    lambda phase: task_stage(run_dir, phase),
                    diagnostics_path=run_dir / "private/login-diagnostics.json",
                )
            elif navigation is None:
                safe_ui_login(self.instance, page, host, lambda phase: task_stage(run_dir, phase))
            else:
                safe_ui_login(
                    self.instance,
                    page,
                    host,
                    lambda phase: task_stage(run_dir, phase),
                    navigation=navigation,
                )
            # 同页导航模式只为目标任务取证，省略与任务无关的可选stats导航。
            if navigation is None:
                task_stage(run_dir, "stats")
                release = safe_release(page, host)
                environment_update(run_dir, **release)
            task_stage(run_dir, "list_navigate")
            if navigation is None:
                page.goto(
                    self.start_url,
                    wait_until="domcontentloaded",
                    **initialization_navigation_options(),
                )
            else:
                navigation.navigate(self.start_url, "list_navigate")
                navigation.wait_confirmed(same_page_deadline())
                navigation.record()
            task_stage(run_dir, "list_wait_ready")
            self._wait_for_ready(page)
            task_stage(run_dir, "list_extract")
            self.list_info = self._extract_list_info(page)
            if navigation is not None:
                if not navigation.confirmed() or self.list_info["glide_table"] != "alm_asset":
                    raise WorkArenaError("target_list_identity_unconfirmed")
                private_write(
                    run_dir / "private/target-list.json",
                    {
                        "confirmed": True,
                        "confirmed_at": time.time(),
                    },
                )
            task_stage(run_dir, "initial_state")
            selector = self.list_info["js_selector"]
            sort_by = page.evaluate(f"{selector}.getOrderBy()")
            sort_dir = page.evaluate(f"{selector}.sortDir")
            initial_sort = [str(sort_by), str(sort_dir).lower()]
            target_sort = [self.config["sort_fields"][0], self.config["sort_dirs"][0]]
            if config.purpose == "workarena_oku_replay":
                record_task_state(page, run_dir, self.list_info)
            initial = {"goal": self.config["goal"], "initial_sort": initial_sort}
            write_json(run_dir / "initial-state.json", initial)
            environment_update(
                run_dir,
                setup_status="completed",
                goal=self.config["goal"],
                initial_sort=initial_sort,
                initially_solved=initial_sort == target_sort,
                browser_version=page.context.browser.version if page.context.browser else None,
                initial_observation=artifact_ref(
                    run_dir, run_dir / "initial-state.json"
                ).model_dump(),
            )
            if initial_sort == target_sort:
                raise WorkArenaError("initially_solved")

        def teardown(self) -> None:
            if getattr(self, "_wkg_teardown_attempted", False):
                return
            self._wkg_teardown_attempted = True
            if not self.delete_user_on_teardown:
                return
            try:
                if not self._record_own_user():
                    raise WorkArenaError("own_user_id_unavailable")
                ledger_path = Path(operation(run_dir)["ledger_path"])
                ledger = load_ledger(ledger_path)
                if ledger.native_teardown_attempted:
                    raise WorkArenaError("native_teardown_already_attempted")
                ledger.native_teardown_attempted = True
                save_ledger(ledger_path, ledger)
                super().teardown()
            except Exception:
                raise WorkArenaError("workarena_teardown_failed") from None

    return SafeSortAssetListTask


def register_workarena(run_dir: Path, config: WorkArenaConfig) -> None:
    from browsergym.core.registration import register_task

    register_task(task_adapter_id(config), task_adapter(run_dir, config))


def zero_model_check(run_dir: Path, config: WorkArenaConfig) -> int:
    from browsergym.core.env import BrowserEnv

    env: Any = None
    status = "error"
    try:
        task_stage(run_dir, "environment")
        env = BrowserEnv(
            task_entrypoint=task_adapter(run_dir, config),
            record_video_dir=None,
            pw_context_kwargs={},
            headless=True,
        )
        obs, _ = env.reset(seed=config.seed)
        task_stage(run_dir, "validate")
        reward, terminated, _, _ = env.task.validate(env.page, list(obs["chat_messages"]))
        write_json(
            run_dir / "check-result.json",
            {
                "status": "initialized",
                "model_calls": 0,
                "phase": "validated",
                "evaluation": {"reward": reward, "terminated": terminated, "steps": 0},
            },
        )
        status = "initialized"
        return 0
    except Exception as error:
        phase = current_phase(run_dir)
        write_json(
            run_dir / "check-result.json",
            {
                "status": "error",
                "reason": safe_reason(error, phase),
                "failure_origin": safe_origin(error),
                "phase": phase,
                "model_calls": 0,
            },
        )
        # 原失败记录先落盘；附加证据缺失不能遮盖失败或跳过 close/独立清理。
        try:
            diagnostics = classify_transport_exception(error)
            if diagnostics.outcome != "unknown_failure":
                private_write(
                    run_dir / "private" / "transport-diagnostics.json",
                    diagnostics.model_dump(mode="json"),
                )
        except Exception:
            pass
        return 1
    finally:
        # reset 已完成才有初始观测；失败只存稳定阶段/枚举，不存异常消息或页面信息。
        if env is not None:
            try:
                env.close()
            except Exception as error:
                write_json(
                    run_dir / "close-result.json",
                    {
                        "status": "unknown",
                        "reason": safe_reason(error, "close"),
                    },
                )
            else:
                write_json(
                    run_dir / "close-result.json", {"status": "closed", "check_status": status}
                )


def bounded_request(
    host: str,
    auth: tuple[str, str],
    method: str,
    path: str,
    params: dict[str, Any] | None = None,
    transport: Any = None,
    deadline: float | None = None,
) -> Any:
    timeout: tuple[float, float] = (5, 10)
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise WorkArenaError("cleanup_deadline_exhausted")
        timeout = (min(5, remaining / 2), min(10, remaining / 2))
    if method not in {"GET", "DELETE"}:
        raise WorkArenaError("bounded_method_rejected")
    requester = transport
    retry_errors: tuple[type[Exception], ...] = ()
    if requester is None:
        import requests

        requester = requests
        retry_errors = (requests.exceptions.Timeout, requests.exceptions.ConnectionError)
    url = host + "/api/now/table/" + path
    if not same_host(url, host) or not re.fullmatch(r"[a-z][a-z0-9_]*(?:/[0-9a-f]{32})?", path):
        raise WorkArenaError("cleanup_host_or_path_rejected")
    attempts = 2 if method == "GET" and deadline is not None and transport is None else 1
    try:
        for attempt in range(attempts):
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise WorkArenaError("cleanup_deadline_exhausted")
                timeout = (min(5, remaining / 2), min(10, remaining / 2))
            audit = CLEANUP_REQUEST_LOG.get()
            if audit is not None:
                append_event(
                    audit,
                    "cleanup_http_attempt",
                    method=method,
                    table=path.split("/")[0],
                    attempt=attempt + 1,
                )
            response = None
            try:
                response = requester.request(
                    method,
                    url,
                    auth=auth,
                    params=params,
                    timeout=timeout,
                    allow_redirects=False,
                    verify=True,
                    stream=True,
                    headers={"Accept": "application/json"},
                )
                if audit is not None:
                    append_event(audit, "cleanup_http_response", status=response.status_code)
                if response.status_code in range(300, 400) or not same_host(response.url, host):
                    raise WorkArenaError("cleanup_redirect_rejected")
                if (
                    response.status_code == 404
                    and method == "GET"
                    and path.split("/")[0] in {"sys_user", "sys_user_preference"}
                    and "/" in path
                ):
                    return None
                if response.status_code not in (200, 204):
                    error = WorkArenaError("cleanup_http_failed")
                    error.http_status = response.status_code
                    raise error
                if method == "DELETE":
                    return None
                raw = bytearray()
                for chunk in response.iter_content(chunk_size=8192):
                    if deadline is not None and time.monotonic() >= deadline:
                        raise WorkArenaError("cleanup_deadline_exhausted")
                    if len(raw) + len(chunk) > 65536:
                        raise WorkArenaError("cleanup_response_too_large")
                    raw.extend(chunk)
                body = json.loads(raw)
                if not isinstance(body, dict) or "result" not in body:
                    raise WorkArenaError("cleanup_response_invalid")
                return body["result"]
            except retry_errors as transient_error:
                if audit is not None:
                    append_event(
                        audit, "cleanup_http_error", error_type=type(transient_error).__name__
                    )
                if attempt + 1 == attempts:
                    raise
            finally:
                if response is not None:
                    try:
                        response.close()
                    except Exception:
                        raise WorkArenaError("bounded_response_close_failed") from None
        raise WorkArenaError("cleanup_response_missing")
    except WorkArenaError:
        raise
    except Exception as error:
        raise sanitized_error(error, "cleanup_request") from None


def exact_marker_query(
    host: str,
    auth: tuple[str, str],
    marker: str,
    transport: Any = None,
    deadline: float | None = None,
) -> list[dict[str, str]]:
    if not re.fullmatch(r"wkg_[0-9a-f]{32}", marker):
        raise WorkArenaError("resource_marker_invalid")
    rows = bounded_request(
        host,
        auth,
        "GET",
        "sys_user",
        {
            "sysparm_query": f"user_name={marker}",
            "sysparm_fields": "sys_id,user_name",
            "sysparm_limit": "2",
        },
        transport,
        deadline=deadline,
    )
    if not isinstance(rows, list) or len(rows) > 1:
        raise WorkArenaError("resource_marker_query_ambiguous")
    for row in rows:
        if (
            not isinstance(row, dict)
            or set(row) != {"sys_id", "user_name"}
            or row["user_name"] != marker
            or not isinstance(row["sys_id"], str)
            or not SYSID.fullmatch(row["sys_id"])
        ):
            raise WorkArenaError("resource_marker_query_invalid")
    return rows


def configuration_probe(config: WorkArenaConfig, transport: Any = None) -> dict[str, Any]:
    host, auth = credentials(config)
    phase = "admin_role"
    try:
        roles = bounded_request(
            host,
            auth,
            "GET",
            "sys_user_role",
            {"sysparm_query": "name=admin", "sysparm_fields": "sys_id,name", "sysparm_limit": "2"},
            transport,
        )
        if (
            not isinstance(roles, list)
            or len(roles) != 1
            or not isinstance(roles[0], dict)
            or set(roles[0]) != {"sys_id", "name"}
            or roles[0]["name"] != "admin"
            or not isinstance(roles[0]["sys_id"], str)
            or not SYSID.fullmatch(roles[0]["sys_id"])
        ):
            raise WorkArenaError("configuration_admin_role_invalid")
        phase = "workarena_theme"
        themes = bounded_request(
            host,
            auth,
            "GET",
            "m2m_theme_style",
            {
                "sysparm_query": "theme.name=WorkArena^style.type=variant",
                "sysparm_fields": "theme.name,style.sys_id",
                "sysparm_display_value": True,
                "sysparm_limit": "16",
            },
            transport,
        )
        if not isinstance(themes, list) or not 0 < len(themes) < 16:
            raise WorkArenaError("configuration_theme_invalid")
        for theme in themes:
            if (
                not isinstance(theme, dict)
                or set(theme) != {"theme.name", "style.sys_id"}
                or theme["theme.name"] != "WorkArena"
                or not isinstance(theme["style.sys_id"], str)
                or not SYSID.fullmatch(theme["style.sys_id"])
            ):
                raise WorkArenaError("configuration_theme_invalid")
        return {
            "status": "passed",
            "admin_role_count": 1,
            "theme_count": len(themes),
            "scope": "current_authenticated_visibility_only",
        }
    except Exception as error:
        return {
            "status": "failed",
            "phase": phase,
            "reason": safe_reason(error, phase),
            "failure_origin": safe_origin(error),
            "http_status": getattr(error, "http_status", None),
        }


class PreferenceCleanupAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    record_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    user_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    state: Literal["intent", "deleted", "already_absent", "failed"] = "intent"


class PreferenceCleanupActions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instance_host: str
    source_run_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
    actions: list[PreferenceCleanupAction] = Field(max_length=8)


def _validate_preferences(rows: Any, sysid: str) -> list[str]:
    if not isinstance(rows, list) or len(rows) > 8:
        raise WorkArenaError("cleanup_preferences_invalid")
    identifiers: list[str] = []
    for row in rows:
        if (
            not isinstance(row, dict)
            or set(row) != {"sys_id", "user"}
            or not isinstance(row["sys_id"], str)
            or not SYSID.fullmatch(row["sys_id"])
            or row["user"] != sysid
            or row["sys_id"] in identifiers
        ):
            raise WorkArenaError("cleanup_preferences_invalid")
        identifiers.append(row["sys_id"])
    return identifiers


def _cleanup_v2_associations(
    host: str,
    auth: tuple[str, str],
    ledger: dict[str, Any],
    transport: Any,
    audit_path: Path | None,
    deadline: float,
) -> None:
    """账号已不存在后，固定候选只处理一次；两轮空核验不追加删除额度。"""
    sysid = ledger["user_sysid"]

    def request(method: str, path: str, params: dict[str, Any] | None = None) -> Any:
        return bounded_request(host, auth, method, path, params, transport, deadline=deadline)

    def associations(table: str) -> Any:
        return request(
            "GET",
            table,
            {
                "sysparm_query": f"user={sysid}",
                "sysparm_fields": "sys_id,user" if table == "sys_user_preference" else "sys_id",
                "sysparm_limit": "9" if table == "sys_user_preference" else "2",
                "sysparm_display_value": "false",
                "sysparm_exclude_reference_link": "true",
            },
        )

    def roles_absent() -> None:
        rows = associations("sys_user_has_role")
        if not isinstance(rows, list) or rows:
            raise WorkArenaError("cleanup_related_records_unknown")

    roles_absent()
    # 全候选验证完成之前，不能写删除意图或发起第一条 DELETE。
    candidates = _validate_preferences(associations("sys_user_preference"), sysid)
    if candidates:
        if (
            audit_path is None
            or audit_path.name != "cleanup-actions.json"
            or audit_path.parent.name != "private"
            or audit_path.exists()
            or audit_path.is_symlink()
            or audit_path.parent.is_symlink()
        ):
            raise WorkArenaError("cleanup_audit_path_required_or_used")
        audit = PreferenceCleanupActions(
            instance_host=APPROVED_HOST,
            source_run_id=ledger["run_id"],
            actions=[
                PreferenceCleanupAction(
                    record_sha256=sha256_bytes(record.encode()),
                    user_sha256=sha256_bytes(sysid.encode()),
                )
                for record in candidates
            ],
        )
        private_write(audit_path, audit.model_dump(mode="json"))
        for index, identifier in enumerate(candidates):
            try:
                current = request(
                    "GET",
                    f"sys_user_preference/{identifier}",
                    {
                        "sysparm_fields": "sys_id,user",
                        "sysparm_display_value": "false",
                        "sysparm_exclude_reference_link": "true",
                    },
                )
                if current is None:
                    audit.actions[index].state = "already_absent"
                else:
                    if _validate_preferences([current], sysid) != [identifier]:
                        raise WorkArenaError("cleanup_preference_identity_changed")
                    roles_absent()
                    request("DELETE", f"sys_user_preference/{identifier}")
                    audit.actions[index].state = "deleted"
            except Exception:
                audit.actions[index].state = "failed"
                private_write(audit_path, audit.model_dump(mode="json"))
                raise
            # 结果写失败不得继续；远端状态可能已改变，必须保留 unknown。
            private_write(audit_path, audit.model_dump(mode="json"))
    for _ in range(2):
        if request("GET", f"sys_user/{sysid}", {"sysparm_fields": "sys_id,user_name"}) is not None:
            raise WorkArenaError("cleanup_user_still_present")
        roles_absent()
        rows = associations("sys_user_preference")
        if _validate_preferences(rows, sysid):
            raise WorkArenaError("cleanup_late_preferences")
    if time.monotonic() >= deadline:
        raise WorkArenaError("cleanup_deadline_exhausted")


def cleanup_resources(
    config: WorkArenaConfig,
    ledger: dict[str, Any],
    control: dict[str, Any],
    transport: Any = None,
    ledger_path: Path | None = None,
    audit_path: Path | None = None,
) -> dict[str, Any]:
    deadline = time.monotonic() + 60
    base = CleanupEvidence(
        run_id=ledger.get("run_id", "unknown"),
        instance_host=config.instance_host,
        status="remote_cleanup_unknown",
        reason="ledger_identity_invalid",
        process_stopped=control.get("stopped") is True,
    ).model_dump(mode="json")
    is_v2 = ledger.get("schema_version") == 2
    if is_v2:
        try:
            parsed = ResourceLedger.model_validate(ledger)
            # 第一遍（仅 v2）：marker recovery 之前的身份绑定准入。此时 state 允许
            # create_attempted（recovery 正要把它补成 own_user_recorded），不能要求
            # own_user_recorded；与下方 DELETE 前的第二遍守不同动作，按 5.1.4:114
            # 逐对独立核验，不合并。
            if (
                control.get("stopped") is not True
                or parsed.run_id != control.get("run_id")
                or parsed.attempt_id != control.get("attempt_id")
                or parsed.nonce != control.get("nonce")
                or not canonical_uuid(parsed.nonce)
                or not canonical_uuid(parsed.attempt_id)
                or parsed.instance_host != config.instance_host
            ):
                return base
            if (
                not parsed.create_attempted
                and parsed.state in {"setup_intent", "no_resource_created"}
                and parsed.user_sysid is None
            ):
                return CleanupEvidence(
                    run_id=parsed.run_id,
                    instance_host=config.instance_host,
                    status="not_started",
                    reason="creation_not_attempted_process_stopped",
                    process_stopped=True,
                ).model_dump(mode="json")
            if not parsed.create_attempted or parsed.state not in {
                "create_attempted",
                "own_user_recorded",
            }:
                return base
            host, auth = credentials(config)
            if parsed.authentication_sha256 != authentication_fingerprint(parsed.marker, auth[0]):
                return base | {"reason": "cleanup_authentication_changed"}
            if parsed.user_sysid is None:
                rows = []
                for _ in range(2):
                    rows = exact_marker_query(
                        host, auth, parsed.marker, transport, deadline=deadline
                    )
                    if rows:
                        break
                if not rows:
                    return base | {"reason": "attempted_marker_not_observed_late_write_possible"}
                if ledger_path is None:
                    raise WorkArenaError("recovery_ledger_path_required")
                ledger["user_sysid"] = rows[0]["sys_id"]
                ledger["state"] = "own_user_recorded"
                if ledger_path is not None:
                    save_ledger(ledger_path, ResourceLedger.model_validate(ledger))
        except Exception:
            return base | {"reason": "marker_recovery_failed"}
    # 第二遍（v1+v2）：DELETE 派发之前的独立身份绑定核验，额外要求
    # state=own_user_recorded 且 sysid 合法。v1 不走第一遍，只靠这一遍守住删除；
    # 两遍各守清理链不同动作，属 5.1.4:114 逐对独立核验，确属不同目的，故不合并。
    if not (
        control.get("stopped") is True
        and ledger.get("schema_version") in (1, 2)
        and ledger.get("state") == "own_user_recorded"
        and isinstance(ledger.get("run_id"), str)
        and RUN_ID.fullmatch(ledger["run_id"])
        and canonical_uuid(ledger.get("nonce"))
        and canonical_uuid(ledger.get("attempt_id"))
        and ledger.get("run_id") == control.get("run_id")
        and ledger.get("attempt_id") == control.get("attempt_id")
        and ledger.get("nonce") == control.get("nonce")
        and ledger.get("instance_host") == config.instance_host
        and isinstance(ledger.get("user_sysid"), str)
        and SYSID.fullmatch(ledger["user_sysid"])
    ):
        return base
    host, auth = credentials(config)
    sysid = ledger["user_sysid"]
    audit_used = (
        is_v2 and audit_path is not None and (audit_path.exists() or audit_path.is_symlink())
    )
    try:
        for round_index in range(2):
            user = bounded_request(
                host,
                auth,
                "GET",
                f"sys_user/{sysid}",
                {"sysparm_fields": "sys_id,user_name" if is_v2 else "sys_id"},
                transport,
                deadline=deadline if is_v2 else None,
            )
            if user is not None:
                if audit_used:
                    raise WorkArenaError("cleanup_audit_used_manual_disposition_required")
                if (
                    not isinstance(user, dict)
                    or user.get("sys_id") != sysid
                    or (
                        is_v2
                        and (
                            set(user) != {"sys_id", "user_name"}
                            or user.get("user_name") != ledger["marker"]
                        )
                    )
                ):
                    raise WorkArenaError("cleanup_user_identity_invalid")
                if round_index == 1:
                    raise WorkArenaError("cleanup_user_still_present")
                bounded_request(
                    host,
                    auth,
                    "DELETE",
                    f"sys_user/{sysid}",
                    transport=transport,
                    deadline=deadline if is_v2 else None,
                )
                continue
            empty = {}
            if is_v2:
                _cleanup_v2_associations(host, auth, ledger, transport, audit_path, deadline)
                empty = {"sys_user_has_role": True, "sys_user_preference": True}
            for table in () if is_v2 else ("sys_user_has_role", "sys_user_preference"):
                rows = bounded_request(
                    host,
                    auth,
                    "GET",
                    table,
                    {
                        "sysparm_query": f"user={sysid}",
                        "sysparm_fields": "sys_id",
                        "sysparm_limit": "2",
                    },
                    transport,
                )
                if not isinstance(rows, list) or rows:
                    raise WorkArenaError("cleanup_related_records_unknown")
                empty[table] = True
            return CleanupEvidence(
                run_id=ledger["run_id"],
                instance_host=host,
                status="resource_cleanup_confirmed",
                reason="own_user_and_bounded_associations_absent_authenticated_visibility_late_write_possible",
                process_stopped=True,
                user_absent=True,
                roles_empty=empty["sys_user_has_role"],
                preferences_empty=empty["sys_user_preference"],
            ).model_dump(mode="json")
    except Exception:
        base["reason"] = (
            "cleanup_audit_used_readback_unresolved_manual_disposition_required"
            if audit_used
            else "cleanup_resource_check_failed"
        )
    return base


def _cleanup_audit_for_run(run_dir: Path, control_path: Path, ledger_path: Path) -> Path:
    """显式复核时识别此 run 旧清理入口的审计，不重发额度。"""
    current = run_dir / "private" / "cleanup-actions.json"
    if current.exists() or current.is_symlink():
        return current
    checks = run_dir.parent.parent / "checks"
    for historical in checks.glob("cleanup-*"):
        audit = historical / "private" / "cleanup-actions.json"
        if not audit.exists() and not audit.is_symlink():
            continue
        try:
            data = json.loads((historical / "operation.json").read_bytes())
            if not isinstance(data, dict):
                raise ValueError("invalid operation")
            if data.get("source_run_id") != run_dir.name:
                continue
            if (
                Path(data["source_control"]).resolve() != control_path.resolve()
                or Path(data["ledger_path"]).resolve() != ledger_path.resolve()
            ):
                raise ValueError("cleanup source mismatch")
            return audit
        except (OSError, ValueError, KeyError, TypeError):
            raise WorkArenaError("cleanup_historical_audit_identity_unknown") from None
    return current


def cleanup_entry(run_dir: Path, config: WorkArenaConfig) -> int:
    data = operation(run_dir)
    token = CLEANUP_REQUEST_LOG.set(run_dir / "private" / "cleanup-requests.jsonl")
    try:
        ledger = json.loads(Path(data["ledger_path"]).read_bytes())
        control = json.loads(Path(data["source_control"]).read_bytes())
        source_run = data.get("source_run_dir")
        if source_run is not None:
            source = Path(source_run)
            if source.name != data["source_run_id"] or str(source.resolve()) != control.get(
                "run_dir"
            ):
                raise WorkArenaError("cleanup_source_identity_invalid")
            audit_path = source / "private" / "cleanup-actions.json"
        else:
            audit_path = run_dir / "private" / "cleanup-actions.json"
        result = cleanup_resources(
            config,
            ledger,
            control,
            ledger_path=Path(data["ledger_path"]),
            audit_path=audit_path,
        )
    except Exception:
        result = CleanupEvidence(
            run_id=data["source_run_id"],
            instance_host=config.instance_host,
            status="remote_cleanup_unknown",
            reason="cleanup_input_invalid",
            process_stopped=True,
        ).model_dump(mode="json")
    finally:
        CLEANUP_REQUEST_LOG.reset(token)
    write_json(run_dir / "cleanup-summary.json", result)
    return 0 if result["status"] in {"resource_cleanup_confirmed", "not_started"} else 1


def _uncleaned_ledger_path(data_root: Path, row: dict[str, Any]) -> Path:
    """C-15：登记里的 ledger_path 是相对 data-root 的路径；旧格式（绝对路径或
    缺字段）按 run_id 回退到 control/<run_id>.ledger.json，绝不信任绝对路径。"""
    relative = row.get("ledger_path")
    run_id = row.get("run_id")
    if isinstance(relative, str) and not Path(relative).is_absolute() and isinstance(run_id, str):
        return data_root / relative
    if isinstance(run_id, str):
        return data_root / "control" / f"{run_id}.ledger.json"
    raise WorkArenaError("uncleaned_resource_identity_invalid")


def _mark_uncleaned_disposed(ledger_file: Path, run_id: str, markers: list[str]) -> None:
    """账本标记已处置：只改本 run 匹配 marker 的行，其余 run 的登记原样保留；
    写失败不抛新异常，登记保持未处置以便下次重试。"""
    try:
        rows = [json.loads(line) for line in ledger_file.read_text().splitlines() if line.strip()]
        changed = False
        for row in rows:
            if (
                isinstance(row, dict)
                and row.get("run_id") == run_id
                and row.get("marker") in markers
                and not row.get("disposed")
            ):
                row["disposed"] = True
                changed = True
        if not changed:
            return
        temporary = ledger_file.with_name(ledger_file.name + ".tmp")
        with temporary.open("w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        os.replace(temporary, ledger_file)
    except (OSError, ValueError):
        pass


def cleanup_uncleaned_by_marker(
    run_dir: Path, config: WorkArenaConfig, transport: Any = None
) -> dict[str, Any]:
    """显式处置入口：按 marker 清理该 run 已登记的残留账号。

    直接复用 cleanup_resources 里现有的 marker recovery + DELETE 单次派发 +
    GET 重试一次，不新造删除逻辑；control["stopped"] 前置、身份绑定核验、
    逐对独立核验全部保留。只有 cleanup_resources 返回 resource_cleanup_confirmed
    才把账本与 uncleaned-resources.jsonl 标记已处置；其余一律保留登记并计入
    unresolved，绝不伪造 stopped 或已处置。transport 默认 None 走真实 requests，
    离线用例注入替身复用同一条删除链。

    Z4/N4：侧车目录本身只由 worker.processes.sidecar_dir(control, record) 推导，
    与登记侧共用同一份基准，不再用 data_root/"research-state"/run_dir.name 另拼
    一套目录；control/ledger 仍按 run_dir.parent.parent 定位。pending=0 或侧车
    登记账本缺失时显式计 not_found 并置 unresolved，绝不返回 resolved=0 让
    CLI 静默报成功。
    """
    from web_agent_governance.worker.processes import sidecar_dir

    data_root = run_dir.parent.parent
    control_path = data_root / "control" / f"{run_dir.name}.json"
    sidecar = sidecar_dir(control_path, {"run_id": run_dir.name})
    ledger_file = sidecar / "uncleaned-resources.jsonl"
    rows = load_uncleaned_resources(data_root)
    pending = [row for row in rows if row.get("run_id") == run_dir.name and not row.get("disposed")]
    summary: dict[str, Any] = {
        "run_id": run_dir.name,
        "scanned": len(pending),
        "confirmed": 0,
        "unresolved": 0,
        "marker_mismatch": 0,
        "not_found": 0,
        "reasons": [],
    }
    if not pending or not ledger_file.exists():
        # pending=0 / 侧车登记账本缺失（跨根目录、未落盘）时不得当作「已处置」
        # 静默返回 unresolved=0。显式记 not_found 并置 unresolved，让 CLI 返回 1。
        summary["not_found"] = max(1, len(pending)) if not ledger_file.exists() else 0
        summary["unresolved"] = max(1, len(pending))
        return summary
    disposed_markers: list[str] = []
    for row in pending:
        marker = row.get("marker")
        try:
            ledger_path = _uncleaned_ledger_path(data_root, row)
            ledger = load_ledger(ledger_path)
            if not isinstance(marker, str) or ledger.marker != marker:
                # 按 marker 匹配，绝不拿错账号去删除。
                summary["marker_mismatch"] += 1
                summary["unresolved"] += 1
                continue
            control = json.loads(control_path.read_bytes())
            # B-8：显式前置断言，绝不依赖 cleanup_resources 内部双重前置才挡住误删；
            # 未确证进程停止时不派发任何删除请求。
            if control.get("stopped") is not True:
                raise WorkArenaError("source_process_not_stopped")
            ledger_dict = json.loads(ledger_path.read_bytes())
            result = cleanup_resources(
                config,
                ledger_dict,
                control,
                transport,
                ledger_path=ledger_path,
                audit_path=_cleanup_audit_for_run(run_dir, control_path, ledger_path),
            )
            if result["status"] == "resource_cleanup_confirmed":
                # marker recovery 可能已把账本改写成 own_user_recorded，必须重新加载。
                confirmed = load_ledger(ledger_path)
                confirmed.state = "resource_cleanup_confirmed"
                save_ledger(ledger_path, confirmed)
                disposed_markers.append(marker)
                summary["confirmed"] += 1
            else:
                summary["unresolved"] += 1
                summary["reasons"].append({"marker": marker, "reason": result["reason"]})
        except (OSError, ValueError, WorkArenaError) as error:
            summary["unresolved"] += 1
            reason = (
                str(error) if isinstance(error, WorkArenaError) else "cleanup_input_unavailable"
            )
            summary["reasons"].append({"marker": marker, "reason": reason})
    if disposed_markers:
        _mark_uncleaned_disposed(ledger_file, run_dir.name, disposed_markers)
    return summary


def run_operation(run_dir: Path) -> int:
    config = parse_run_config((run_dir / "resolved_config.json").read_bytes())
    assert isinstance(config, WorkArenaConfig)
    mode = operation(run_dir)["mode"]
    if mode == "cleanup":
        return cleanup_entry(run_dir, config)
    if mode == "config-probe":
        result = configuration_probe(config)
        write_json(run_dir / "configuration-probe.json", result)
        return 0 if result["status"] == "passed" else 1
    setup_intent(run_dir)
    if mode == "check":
        return zero_model_check(run_dir, config)
    from web_agent_governance.runtime.runner import run

    return run(run_dir)


def supervised_cleanup(
    run_dir: Path,
    config: WorkArenaConfig,
    control: Path,
    root: Path,
    ledger_path: Path,
    instance_lock_fd: int | None = None,
    record_holder: Callable[[str], None] = lambda run_id: None,
) -> CleanupEvidence:
    from web_agent_governance.runtime.supervisor import execute

    cleanup_dir = root / "checks" / ("cleanup-" + uuid.uuid4().hex)
    cleanup_dir.mkdir(parents=True)
    write_json(cleanup_dir / "resolved_config.json", config.model_dump(mode="json"))
    write_json(
        cleanup_dir / "operation.json",
        {
            "mode": "cleanup",
            "ledger_path": str(ledger_path.resolve()),
            "source_control": str(control.resolve()),
            "source_run_id": run_dir.name,
            "source_run_dir": str(run_dir.resolve()),
        },
    )
    from web_agent_governance.provenance import provenance

    provenance(cleanup_dir, purpose=config.purpose)
    record_holder(cleanup_dir.name)
    outcome = execute(
        cleanup_dir,
        root / "control" / f"{cleanup_dir.name}.json",
        str(uuid.uuid4()),
        "cli-cleanup",
        60,
        instance_lock_fd=instance_lock_fd,
    )
    write_json(
        run_dir / "cleanup-timing.json",
        {
            "wall_limit_seconds": 60,
            "execution_seconds": outcome.execution_seconds,
            "stop_confirmation_seconds": outcome.stop_confirmation_seconds,
        },
    )
    result_path = cleanup_dir / "cleanup-summary.json"
    if outcome.stopped and result_path.exists():
        result = CleanupEvidence.model_validate_json(result_path.read_bytes())
        if result.run_id != run_dir.name or result.instance_host != config.instance_host:
            raise WorkArenaError("cleanup_result_identity_invalid")
    else:
        result = CleanupEvidence(
            run_id=run_dir.name,
            instance_host=config.instance_host,
            status="remote_cleanup_unknown",
            reason=outcome.management_reason or "cleanup_result_missing",
            process_stopped=outcome.stopped,
        )
    write_json(run_dir / "cleanup-summary.json", result.model_dump(mode="json"))
    environment_update(run_dir, cleanup_status=result.status)
    return result


def _relative_ledger_path(ledger_path: Path, data_root: Path) -> str:
    """C-15：账本路径改记相对 data-root，不落含用户目录的绝对路径。"""
    try:
        return str(ledger_path.resolve().relative_to(data_root.resolve()))
    except ValueError:
        # 账本不在 data-root 下（如显式外置 Evidence Store）时退回相对写法，
        # 仍避免把绝对用户目录写进账本。
        return os.path.relpath(ledger_path, data_root)


def _degrade_event_write(
    sidecar: Path,
    original_event: str,
    run_id: str,
    reason: str,
    failure_event: str = "event_write_failed",
    fallback_dir: Path | None = None,
) -> None:
    """/B-3：对齐 A 组 event-write-failures.jsonl 降级思路。侧车写盘失败单列
    event_write_failed 事件，绝不静默吞。

    B-3：目录整体不可写（chmod 0o500）时，降级文件与主账本同目录会一并不可写；
    此时回落到 fallback_dir（run_dir/private/），该目录已被 export.public_artifact
    排除出 manifest，不写 run_dir 公开产物。另一介质也不可写时不再抛新异常：
    失败结论由调用方回传、并由 _record_cleanup_conclusion 计入本次 run 的
    cleanup-registration.json（仅结论回传，权威可核验），账号不会凭空消失。"""
    try:
        append_event(
            sidecar / "event-write-failures.jsonl",
            failure_event,
            run_id=run_id,
            reason=reason,
            original_event=original_event,
        )
        return
    except OSError:
        pass
    if fallback_dir is None:
        return
    try:
        append_event(
            fallback_dir / "event-write-failures.jsonl",
            failure_event,
            run_id=run_id,
            reason=reason,
            original_event=original_event,
        )
    except OSError:
        # 两处介质都不可写：结论回传 + cleanup-registration.json 是权威记录，
        # 不抛新异常打断收尾，绝不把「没登记成」当成已处置。
        pass


def _already_registered(path: Path, run_id: str, marker: str) -> bool:
    """C-14：同一 (run_id, marker) 只登记一次，重复调用不撑大账本。"""
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return False
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("run_id") == run_id and row.get("marker") == marker:
            return True
    return False


def _record_cleanup_conclusion(run_dir: Path, conclusion: dict[str, Any]) -> None:
    """单独保存清理登记结果，避免修改管理结果的固定字段。"""
    try:
        write_json(run_dir / "cleanup-registration.json", conclusion)
    except OSError:
        # 侧车事件仍保留，写入失败不打断收尾。
        pass


def record_cleanup_unknown(
    run_dir: Path,
    root: Path,
    ledger_path: Path,
    reason: str,
    evidence_store: "Store | None" = None,
) -> dict[str, Any]:
    """cleanup 未确认（）：写结构化事件 + 未清理账号登记，不再写全局
    blocked、不再 fail_batch。登记带 marker 与相对 data-root 的 ledger_path，
    使显式 cleanup 入口能按 marker 重试；一律保守标记需要人工复核。

    Z4/N4：侧车基准统一由 worker.processes.sidecar_dir(control, record) 从
    <data-root>/control/<RUN_ID>.json 推导到 <data-root>/research-state/<RUN_ID>/，
    与 cleanup_uncleaned_by_marker 及 load_uncleaned_resources 的读取根一致，
    不再因 research-run 的显式 Evidence Store 另写一套基准（登记写 A、CLI 从 B
    读的根分裂即由此而来）。evidence_store 仅为保持调用签名而保留，不再参与
    侧车基准推导；侧车登记不写 run_dir 公开产物、不进 manifest、不改 read_back。
    由于 control 固定位于 <data-root>/control/，sidecar.parent.parent 即 data-root，
    relative_ledger 与侧车登记因此永远落在同一个根下。
    写盘失败单列 event_write_failed 降级事件并回传结论；B-3 侧车目录整体不可写时
    降级事件回落到 run_dir/private/（private 已被 public_artifact 排除出 manifest），
    两处都不可写时以「仅结论回传」为权威记录；
    账本损坏另单列 uncleaned_ledger_unreadable，绝不静默吞、绝不把「没登记成」
    当成已处置。返回值同时计入本次 run 的 unknown 结论。
    """
    from web_agent_governance.worker.processes import sidecar_dir

    control = root / "control" / f"{run_dir.name}.json"
    sidecar = sidecar_dir(control, {"run_id": run_dir.name})
    data_root = sidecar.parent.parent
    relative_ledger = _relative_ledger_path(ledger_path, data_root)
    fallback_dir = run_dir / "private"
    conclusion: dict[str, Any] = {
        "run_id": run_dir.name,
        "reason": reason,
        "event_write_failed": False,
        "registered": False,
    }
    try:
        append_event(
            sidecar / "cleanup-events.jsonl",
            "remote_cleanup_unknown",
            run_id=run_dir.name,
            reason=reason,
        )
    except (OSError, WorkArenaError):
        conclusion["event_write_failed"] = True
        _degrade_event_write(
            sidecar, "remote_cleanup_unknown", run_dir.name, reason, fallback_dir=fallback_dir
        )
    try:
        ledger = load_ledger(ledger_path)
        if ledger.create_attempted and not _already_registered(
            sidecar / "uncleaned-resources.jsonl", run_dir.name, ledger.marker
        ):
            append_event(
                sidecar / "uncleaned-resources.jsonl",
                "uncleaned_resource",
                run_id=run_dir.name,
                marker=ledger.marker,
                reason=reason,
                manual_review_required=True,
                ledger_path=relative_ledger,
            )
            conclusion["registered"] = True
    except OSError:
        conclusion["event_write_failed"] = True
        _degrade_event_write(
            sidecar, "uncleaned_resource", run_dir.name, reason, fallback_dir=fallback_dir
        )
    except WorkArenaError:
        conclusion["event_write_failed"] = True
        _degrade_event_write(
            sidecar,
            "uncleaned_resource",
            run_dir.name,
            reason,
            failure_event="uncleaned_ledger_unreadable",
            fallback_dir=fallback_dir,
        )
    return conclusion


@contextmanager
def batch_guard(root: Path, acceptance: Path | None) -> Iterator[None]:
    try:
        yield
    except Exception as error:
        # cleanup / 停止类异常只反映本次 run 的 unknown，不锁存 acceptance batch；
        # 执行失败类（config-probe 失败、check 轮次复合失败、worker 准备失败、
        # drift）仍按冻结契约锁存当前批次，二者严格区分。异常本身如实抛出。
        stop_cleanup = isinstance(error, WorkArenaError) and str(error) in STOP_CLEANUP_REASONS
        if acceptance is not None and not stop_cleanup:
            try:
                load_acceptance(root, acceptance)
                fail_batch(acceptance)
                private_write(
                    acceptance.parent / "batch-failure.json",
                    {
                        "reason": safe_reason(error, "workarena_batch"),
                        "process_stopped": None,
                    },
                )
            except Exception:
                # 损坏/别名路径本身已拒绝；不写任意调用者提供的目录。
                pass
        raise sanitized_error(error, "workarena_batch") from None


def preflight_case(config: WorkArenaConfig) -> dict[str, Any]:
    return {
        "instance_host": config.instance_host,
        "seed": config.seed,
        "fixed_config_sha256": config.fixed_config_sha256,
        "source_config_sha256": config.source_config_sha256,
    }


def research_preflight_path(config: WorkArenaConfig, root: Path = DEFAULT_ROOT) -> Path:
    digest = sha256_bytes(json.dumps(preflight_case(config), sort_keys=True).encode())
    return root / "control" / "preflights" / f"{digest}.json"


def require_matching_preflight(config: WorkArenaConfig, root: Path = DEFAULT_ROOT) -> Path:
    """只读检查；多个研究case各自保留凭证，旧单case凭证仍可读。"""
    path = research_preflight_path(config, root)
    if not path.exists():
        path = root / "control" / "preflight.json"
    try:
        proof = json.loads(path.read_bytes())
        if proof.get("status") != "consistent" or proof.get("case") != preflight_case(config):
            raise WorkArenaError("matching_two_checks_required")
    except (OSError, ValueError):
        raise WorkArenaError("matching_two_checks_required") from None
    return path


def workarena_cli(
    config: WorkArenaConfig,
    mode: str,
    root: Path = DEFAULT_ROOT,
    rounds: int = 2,
    acceptance: Path | None = None,
    evidence_store: "Store | None" = None,
    oku_id: str | None = None,
    candidate_id: str | None = None,
    run_created: Callable[[Path], None] | None = None,
) -> int:
    """单机专用锁；check 两轮止失败，run 单轮且必须通过同一冻结 case 预检。"""
    import fcntl

    from web_agent_governance.evidence.export import publish_episode
    from web_agent_governance.provenance import provenance
    from web_agent_governance.runtime.supervisor import execute

    if mode not in {"check", "run", "config-probe"}:
        raise WorkArenaError("workarena_mode_invalid")
    if rounds not in (1, 2):
        raise WorkArenaError("invalid_check_rounds")
    research_case = config.purpose == "workarena_oku_replay"
    research_run = research_case and mode == "run"
    if research_run:
        if evidence_store is None or not oku_id or acceptance is not None:
            raise WorkArenaError("research_run_requires_explicit_evidence_selection")
        if candidate_id is not None and not re.fullmatch(r"candidate_[0-9a-f]{64}", candidate_id):
            raise WorkArenaError("candidate_id_invalid")
    elif evidence_store is not None or oku_id is not None or candidate_id is not None:
        raise WorkArenaError("evidence_selection_requires_research_run")
    elif (
        not research_case
        and mode == "run"
        and isinstance(config.fixed_config, WorkArenaFixedConfig)
        and config.fixed_config.sort_fields == ("asset_tag",)
    ):
        raise WorkArenaError("asset_tag_connectivity_is_preflight_only")
    credentials(config)
    if root.absolute() != DEFAULT_ROOT.absolute() or root.resolve() != DEFAULT_ROOT.absolute():
        raise WorkArenaError("workarena_canonical_root_required")
    root = root.resolve()
    (root / "control").mkdir(parents=True, exist_ok=True)
    with (root / "control" / "instance.lock").open("a+") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.seek(0)
            occupant = lock.read(4096).strip()
            raise WorkArenaError(
                f"workarena_instance_locked: {occupant or 'holder_unknown'}"
            ) from None

        def record_holder(run_id: str) -> None:
            lock.seek(0)
            lock.truncate()
            lock.write(
                json.dumps({"run_id": run_id, "control": str(root / "control" / f"{run_id}.json")})
            )
            lock.flush()

        with batch_guard(root, acceptance):
            # acceptance batch额度仍按冻结契约校验；此前任何异常都会锁存当前批次，与全局熔断无关。
            if acceptance is not None:
                _, budget = load_acceptance(root, acceptance)
                if budget.failed:
                    raise WorkArenaError("batch_failed")
            # 历史账本清理状态不再作为每次 run 的准入。旧事故批次的
            # acceptance-blocked.json / control/blocked.json 只作为历史冻结产物保留
            # （validate_historical 仍校验其哈希绑定，不重写历史产物）；跨历史账本的
            # 未确认清单改由 workarena_resources.audit_historical_ledgers 做只读显式审计。
            # 本次 run 的账本绑定、control["stopped"] 前置、marker 精确查询、DELETE
            # 单次派发、cleanup GET 重试一次仍全部保留在 cleanup_resources；父库
            # flows/<flow_id>/pair-evidence/ 复位证据与 reset.json 不在此处，未改动。
            if mode == "config-probe":
                if acceptance is None:
                    raise WorkArenaError("acceptance_required")
                probe_intent = acceptance.parent / "config-probe-intent.json"
                try:
                    with probe_intent.open("x"):
                        pass
                except FileExistsError:
                    raise WorkArenaError("configuration_probe_already_attempted") from None
                private_write(probe_intent, {"state": "attempted", "gets_limit": 2})
                probe_dir = root / "checks" / ("config-probe-" + uuid.uuid4().hex)
                probe_dir.mkdir(parents=True)
                write_json(probe_dir / "resolved_config.json", config.model_dump(mode="json"))
                write_json(probe_dir / "operation.json", {"mode": "config-probe"})
                provenance(probe_dir, purpose=config.purpose)
                record_holder(probe_dir.name)
                outcome = execute(
                    probe_dir,
                    root / "control" / f"{probe_dir.name}.json",
                    str(uuid.uuid4()),
                    "cli-workarena-config-probe",
                    60,
                    instance_lock_fd=lock.fileno(),
                )
                result_path = probe_dir / "configuration-probe.json"
                result = (
                    json.loads(result_path.read_bytes())
                    if result_path.exists()
                    else {"status": "failed", "reason": "configuration_probe_result_missing"}
                )
                if not outcome.stopped or outcome.management_reason or outcome.returncode:
                    result = {
                        "status": "failed",
                        "reason": "configuration_probe_supervision_failed",
                    }
                private_write(acceptance.parent / "config-probe.json", result)
                if result["status"] != "passed":
                    fail_batch(acceptance)
                print(json.dumps({"record": str(probe_dir), **result}))
                return 0 if result["status"] == "passed" else 1
            if acceptance is not None:
                try:
                    probe = json.loads((acceptance.parent / "config-probe.json").read_bytes())
                    if probe.get("status") != "passed":
                        raise ValueError
                except (OSError, ValueError):
                    raise WorkArenaError("configuration_probe_required") from None
            preflight = (
                acceptance.parent / "preflight.json"
                if acceptance
                else research_preflight_path(config, root)
            )
            frozen = preflight_case(config)
            if mode == "check":
                write_json(preflight, {"status": "not_checked", "case": frozen, "checks": []})
                if acceptance is None:
                    # 保留旧单case读入口；当前case的单轮检查同样撤销旧准入。
                    write_json(
                        root / "control/preflight.json",
                        {"status": "not_checked", "case": frozen, "checks": []},
                    )
            if mode == "run":
                if acceptance is None:
                    require_matching_preflight(config, root)
                else:
                    try:
                        proof = json.loads(preflight.read_bytes())
                        if proof.get("status") != "consistent" or proof.get("case") != frozen:
                            raise WorkArenaError("matching_two_checks_required")
                    except (OSError, ValueError):
                        raise WorkArenaError("matching_two_checks_required") from None
            from web_agent_governance.evidence.governance_contracts import ActiveSelection

            selection: ActiveSelection | str | None = None
            if research_run:
                try:
                    assert evidence_store is not None and oku_id is not None
                    if candidate_id is None:
                        from web_agent_governance.evidence.governance import read_active

                        selection = read_active(evidence_store, oku_id)
                    else:
                        selection = candidate_id
                except Exception:
                    # 治理错误、SQLite异常和契约错误都在worker前转为稳定阻断结果。
                    raise WorkArenaError("evidence_active_selection_unavailable") from None
            records: list[Path] = []
            for _ in range(rounds if mode == "check" else 1):
                run_dir = root / ("checks" if mode == "check" else "runs") / uuid.uuid4().hex
                if acceptance is not None:
                    reserve_episode(root, acceptance, mode, run_dir.name)
                run_dir.parent.mkdir(parents=True, exist_ok=True)
                run_config = config
                if selection is not None:
                    try:
                        assert oku_id is not None
                        if isinstance(selection, str):
                            from web_agent_governance.runtime.knowledge_freeze import (
                                freeze_candidate_selection,
                            )

                            assert evidence_store is not None
                            frozen_selection = freeze_candidate_selection(
                                run_dir,
                                config,
                                evidence_store,
                                selection,
                                oku_id,
                            )
                        else:
                            from web_agent_governance.runtime.knowledge_freeze import (
                                freeze_selection,
                            )

                            assert isinstance(selection, ActiveSelection)
                            frozen_selection = freeze_selection(run_dir, config, selection, oku_id)
                        if not isinstance(frozen_selection.config, WorkArenaConfig):
                            raise ValueError("active_selection_config_kind_mismatch")
                        run_config = frozen_selection.config
                        preparation_artifacts = frozen_selection.artifacts
                    except (OSError, ValueError, TypeError):
                        raise WorkArenaError("active_knowledge_selection_invalid") from None
                else:
                    run_dir.mkdir(exist_ok=False)
                    write_json(run_dir / "resolved_config.json", run_config.model_dump(mode="json"))
                attempt = str(uuid.uuid4())
                control = root / "control" / f"{run_dir.name}.json"
                ledger_path = root / "control" / f"{run_dir.name}.ledger.json"
                try:
                    freeze_environment(run_dir, run_config)
                    if selection is not None:
                        preparation_artifacts.observe()
                    write_json(
                        run_dir / "operation.json",
                        {
                            "mode": mode,
                            **(
                                {"research_state_root": str(evidence_store.root / "research-state")}
                                if config.state_capture is not None and evidence_store is not None
                                else {}
                            ),
                            "ledger_path": str(ledger_path),
                            "attempt_id": attempt,
                            **(
                                {
                                    "knowledge_selection_schema": 1,
                                    "knowledge_selection_mode": (
                                        "candidate_trial"
                                        if isinstance(selection, str)
                                        else "active"
                                    ),
                                }
                                if selection is not None
                                else {}
                            ),
                        },
                    )
                    if selection is not None:
                        preparation_artifacts.observe()
                    # 创建之前128-bit标记已 fsync，worker 再绑定停止控制 nonce。
                    save_ledger(
                        ledger_path,
                        new_ledger(run_dir.name, attempt, None, credentials(run_config)[1][0]),
                    )
                    if selection is not None:
                        preparation_artifacts.track_external(ledger_path)
                        preparation_artifacts.track_external(
                            ledger_path.with_name(ledger_path.name + ".tmp")
                        )
                        preparation_artifacts.track_external(
                            ledger_path.with_name(ledger_path.name + ".tmp.tmp")
                        )
                    provenance(run_dir, purpose=run_config.purpose)
                    if selection is not None:
                        preparation_artifacts.observe()
                except Exception as error:
                    if selection is not None:
                        preparation_artifacts.observe()
                        preparation_artifacts.track_external(ledger_path)
                        preparation_artifacts.track_external(
                            ledger_path.with_name(ledger_path.name + ".tmp")
                        )
                        preparation_artifacts.track_external(
                            ledger_path.with_name(ledger_path.name + ".tmp.tmp")
                        )
                        preparation_artifacts.remove()
                    if isinstance(error, WorkArenaError):
                        raise
                    raise WorkArenaError("run_preparation_failed") from None
                if run_created is not None:
                    run_created(run_dir)
                try:
                    record_holder(run_dir.name)
                    outcome = execute(
                        run_dir,
                        control,
                        attempt,
                        "cli-workarena",
                        120 if mode == "check" else config.model.wall_seconds,
                        # 与 worker/service.py 同口径，不传 None 退回默认 2s；
                        # 只读 config，严禁改 wall_seconds / contracts.py / budget_basis。
                        flush_grace_seconds=min(30.0, float(config.model.request_timeout_seconds)),
                        instance_lock_fd=lock.fileno(),
                    )
                except Exception as error:
                    if (
                        isinstance(error, WorkArenaError)
                        and str(error) == "runtime_stop_unconfirmed"
                    ):
                        # 仅「明确的停止未确认」写 runtime_stop_unconfirmed 并豁免
                        # 批次熔断；只写本次 run 的 unknown 证据与结构化事件/登记，
                        # 不写全局 blocked。如实抛出未确认结论（绝不伪造
                        # stopped=True），batch_guard 对该类异常豁免熔断。
                        cleanup = CleanupEvidence(
                            run_id=run_dir.name,
                            instance_host=config.instance_host,
                            status="remote_cleanup_unknown",
                            reason="runtime_stop_unconfirmed",
                            process_stopped=False,
                        )
                        write_json(
                            run_dir / "cleanup-summary.json", cleanup.model_dump(mode="json")
                        )
                        environment_update(run_dir, cleanup_status=cleanup.status)
                        conclusion = record_cleanup_unknown(
                            run_dir, root, ledger_path, cleanup.reason, evidence_store
                        )
                        _record_cleanup_conclusion(run_dir, conclusion)
                        raise
                    # OSError、配置错误、worker 崩溃、其它基础设施异常不再被
                    # 一律抹成 runtime_stop_unconfirmed。保留带类型的原因码、单列
                    # 带类型事件，并让 batch_guard 触发 fail_batch（AGENTS.md 第 10 条
                    # 「基础设施异常 / 任务失败 / 预算耗尽分别记录」），绝不静默吞、
                    # 绝不豁免熔断、绝不伪造 stopped=True。
                    reason = safe_reason(error, "runtime_execute")
                    cleanup = CleanupEvidence(
                        run_id=run_dir.name,
                        instance_host=config.instance_host,
                        status="remote_cleanup_unknown",
                        reason=reason,
                        process_stopped=False,
                    )
                    write_json(run_dir / "cleanup-summary.json", cleanup.model_dump(mode="json"))
                    environment_update(run_dir, cleanup_status=cleanup.status)
                    from web_agent_governance.worker.processes import sidecar_dir

                    sidecar = sidecar_dir(control, {"run_id": run_dir.name})
                    try:
                        append_event(
                            sidecar / "cleanup-events.jsonl",
                            "runtime_execution_failed",
                            run_id=run_dir.name,
                            reason=reason,
                            error_type=type(error).__name__,
                        )
                    except OSError:
                        pass
                    conclusion = record_cleanup_unknown(
                        run_dir, root, ledger_path, reason, evidence_store
                    )
                    _record_cleanup_conclusion(run_dir, conclusion)
                    # 原因码不在 STOP_CLEANUP_REASONS 白名单，batch_guard 按冻结
                    # 契约 fail_batch 锁存当前批次，执行失败不再被豁免。
                    raise WorkArenaError(reason) from None
                write_json(
                    run_dir / "management-result.json",
                    {
                        "process_stopped": outcome.stopped,
                        "reason": outcome.management_reason,
                    },
                )
                write_json(
                    run_dir / "supervision-timing.json",
                    {
                        "execution_seconds": outcome.execution_seconds,
                        "stop_confirmation_seconds": outcome.stop_confirmation_seconds,
                    },
                )
                if mode == "run" and not (run_dir / "worker-result.json").exists():
                    from web_agent_governance.runtime.runner import recover_result

                    try:
                        recover_result(run_dir)
                    except Exception:
                        write_json(
                            run_dir / "result-recovery-error.json",
                            {"reason": "task_result_recovery_failed"},
                        )
                try:
                    if not outcome.stopped:
                        cleanup = CleanupEvidence(
                            run_id=run_dir.name,
                            instance_host=config.instance_host,
                            status="remote_cleanup_unknown",
                            reason="runtime_stop_unconfirmed",
                            process_stopped=False,
                        )
                        write_json(
                            run_dir / "cleanup-summary.json", cleanup.model_dump(mode="json")
                        )
                        environment_update(run_dir, cleanup_status=cleanup.status)
                    else:
                        cleanup = supervised_cleanup(
                            run_dir,
                            config,
                            control,
                            root,
                            ledger_path,
                            lock.fileno(),
                            record_holder,
                        )
                except Exception:
                    cleanup = CleanupEvidence(
                        run_id=run_dir.name,
                        instance_host=config.instance_host,
                        status="remote_cleanup_unknown",
                        reason="cleanup_supervision_failed",
                        process_stopped=outcome.stopped,
                    )
                    write_json(run_dir / "cleanup-summary.json", cleanup.model_dump(mode="json"))
                    environment_update(run_dir, cleanup_status=cleanup.status)
                    # 本次 run 的 unknown 证据在此落盘；结构化事件与账号登记统一
                    # 由下方 else 分支写一次，避免 supervision 异常路径重复登记。
                if cleanup.status in {"resource_cleanup_confirmed", "not_started"}:
                    ledger = load_ledger(ledger_path)
                    ledger.state = (
                        "resource_cleanup_confirmed"
                        if cleanup.status == "resource_cleanup_confirmed"
                        else "no_resource_created"
                    )
                    save_ledger(ledger_path, ledger)
                else:
                    # cleanup 非 confirmed 只单列 unknown（cleanup-summary.json 已在
                    # 上方写入：正常路径由 supervised_cleanup，异常路径由 except 分支），
                    # 不熔断批次、不写全局 blocked；未清理账号通过结构化事件与
                    # uncleaned-resources.jsonl 登记保持可见、可按 marker 重试。
                    conclusion = record_cleanup_unknown(
                        run_dir, root, ledger_path, cleanup.reason, evidence_store
                    )
                    _record_cleanup_conclusion(run_dir, conclusion)
                records.append(run_dir)
                environment = EnvironmentEvidence.model_validate_json(
                    (run_dir / "environment-evidence.json").read_bytes()
                )
                if mode == "run":
                    episode = publish_episode(
                        run_dir,
                        outcome.management_reason
                        if not (run_dir / "worker-result.json").exists()
                        else None,
                    )
                    print(
                        json.dumps(
                            {
                                "record": str(run_dir),
                                "status": episode.status,
                                "management_reason": outcome.management_reason,
                                "cleanup": cleanup.status,
                                "integrity": episode.integrity.status,
                            }
                        )
                    )
                    return (
                        0
                        if episode.status == "succeeded"
                        and not outcome.management_reason
                        and cleanup.status == "resource_cleanup_confirmed"
                        else 1
                    )
                check_result = (
                    json.loads((run_dir / "check-result.json").read_bytes())
                    if (run_dir / "check-result.json").exists()
                    else {}
                )
                # cleanup 非 confirmed 只反映本次 run 的 unknown 并返回 1，
                # 不再把 cleanup 状态并入 acceptance batch熔断条件；执行失败类（管理原因、
                # check 未初始化、初始已解决）仍按冻结契约锁存当前批次。
                execution_failed = (
                    bool(outcome.management_reason)
                    or check_result.get("status") != "initialized"
                    or environment.initially_solved
                )
                cleanup_unknown = cleanup.status != "resource_cleanup_confirmed"
                if execution_failed or cleanup_unknown:
                    if acceptance is not None and execution_failed:
                        fail_batch(acceptance)
                    print(
                        json.dumps(
                            {
                                "record": str(run_dir),
                                "status": "check_failed",
                                "cleanup": cleanup.status,
                                "initially_solved": environment.initially_solved,
                                "reason": check_result.get("reason"),
                                "phase": check_result.get("phase"),
                            }
                        )
                    )
                    return 1
            if rounds == 1:
                record = records[0]
                write_json(
                    record / "repeatability.json",
                    {
                        "schema_version": 1,
                        "status": "not_checked",
                        "reason": "single_diagnostic_check",
                        "evidence_refs": [],
                    },
                )
                print(
                    json.dumps(
                        {
                            "status": "initialized",
                            "record": str(record),
                            "repeatability": "not_checked",
                            "model_calls": 0,
                        }
                    )
                )
                return 0
            first, second = [
                EnvironmentEvidence.model_validate_json(
                    (record / "environment-evidence.json").read_bytes()
                )
                for record in records
            ]
            ids = [
                json.loads((root / "control" / f"{record.name}.ledger.json").read_bytes())[
                    "user_sysid"
                ]
                for record in records
            ]
            if config.task_name == "workarena.servicenow.sort-asset-list":
                state_matches = first.initial_sort == second.initial_sort
            else:
                state_matches = (
                    first.initial_observation is not None
                    and second.initial_observation is not None
                    and first.initial_observation.sha256 == second.initial_observation.sha256
                )
            consistent = first.goal == second.goal and state_matches and ids[0] != ids[1]
            status = "consistent" if consistent else "drift"
            if not consistent and acceptance is not None:
                fail_batch(acceptance)
            comparison = {
                "status": status,
                "checks": [
                    {
                        "run_id": record.name,
                        "goal": environment.goal,
                        "initial_sort": environment.initial_sort,
                        "own_user_sysid_sha256": sha256_bytes(sysid.encode()),
                        "source_config_sha256": environment.source_config_sha256,
                        "fixed_config_sha256": environment.fixed_config_sha256,
                    }
                    for record, environment, sysid in zip(
                        records, (first, second), ids, strict=True
                    )
                ],
            }
            for record in records:
                write_json(record / "repeatability-comparison.json", comparison)
                environment_update(record, repeatability_status=status)
                write_json(
                    record / "repeatability.json",
                    {
                        "schema_version": 1,
                        "status": status,
                        "reason": "same_frozen_case_goal_and_initial_state_with_distinct_users"
                        if consistent
                        else "initial_state_or_user_isolation_differs",
                        "evidence_refs": [
                            artifact_ref(
                                record, record / "repeatability-comparison.json"
                            ).model_dump()
                        ],
                    },
                )
            write_json(
                preflight,
                {"status": status, "case": frozen, "checks": [str(record) for record in records]},
            )
            if acceptance is None:
                write_json(
                    root / "control/preflight.json",
                    {
                        "status": status,
                        "case": frozen,
                        "checks": [str(record) for record in records],
                    },
                )
            print(
                json.dumps(
                    {
                        "status": status,
                        "records": [str(record) for record in records],
                        "model_calls": 0,
                    }
                )
            )
            return 0 if consistent else 1
