"""只保存固定页面谓词；附加观测不改变原登录结论。"""

import importlib
import signal
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import urlparse

OBSERVATION_SECONDS = 5.0
RESOURCE_TYPES = frozenset(
    {
        "document",
        "stylesheet",
        "image",
        "media",
        "font",
        "script",
        "xhr",
        "fetch",
        "eventsource",
        "websocket",
        "manifest",
        "other",
    }
)
MAX_NETWORK_COUNT = 10000
NETWORK_ERRORS = frozenset(
    {
        "net::ERR_ABORTED",
        "net::ERR_CONNECTION_CLOSED",
        "net::ERR_CONNECTION_RESET",
        "net::ERR_CONNECTION_REFUSED",
        "net::ERR_CONNECTION_TIMED_OUT",
        "net::ERR_TIMED_OUT",
        "net::ERR_NAME_NOT_RESOLVED",
        "net::ERR_HTTP2_PROTOCOL_ERROR",
        "net::ERR_SSL_PROTOCOL_ERROR",
        "net::ERR_CERT_AUTHORITY_INVALID",
        "net::ERR_CERT_DATE_INVALID",
        "net::ERR_CERT_COMMON_NAME_INVALID",
        "net::ERR_FAILED",
        "net::ERR_EMPTY_RESPONSE",
        "net::ERR_TOO_MANY_REDIRECTS",
        "net::ERR_TUNNEL_CONNECTION_FAILED",
        "unknown",
    }
)


class LoginNetworkSummary:
    """检查模式的有限缓存计数；不持有请求列表，不执行浏览器RPC。"""

    def __init__(self, page: Any, host: str) -> None:
        self.page, self.host = page, urlparse(host).hostname
        self.active = True
        self.truncated = False
        self.diagnostic_errors = 0
        self.main_document_status: int | None = None
        self.dom_seen = self.load_seen = False
        self.counts = {kind: 0 for kind in ("started", "finished", "failed")}
        self.types = {kind: dict(self.counts) for kind in sorted(RESOURCE_TYPES)}
        self.errors = dict.fromkeys(sorted(NETWORK_ERRORS), 0)
        self.handlers: dict[str, Callable[..., None]] = {
            "request": lambda request: self.resource("started", request),
            "requestfinished": lambda request: self.resource("finished", request),
            "requestfailed": lambda request: self.resource("failed", request),
            "response": self.response,
            # Playwright生命周期回调携带Page，不能把payload当成事件名。
            "domcontentloaded": lambda *args: self.lifecycle("domcontentloaded"),
            "load": lambda *args: self.lifecycle("load"),
        }
        self.attempted: list[str] = []

    def error(self) -> None:
        self.diagnostic_errors = min(MAX_NETWORK_COUNT, self.diagnostic_errors + 1)

    def increment(self, counts: dict[str, int], key: str) -> None:
        if counts[key] < MAX_NETWORK_COUNT:
            counts[key] += 1
        else:
            self.truncated = True

    def same_host(self, request: Any) -> bool:
        parsed = urlparse(request.url)
        return (
            parsed.scheme == "https"
            and parsed.hostname == self.host
            and parsed.port in (None, 443)
            and not parsed.username
            and not parsed.password
        )

    def attach(self) -> None:
        for event, handler in self.handlers.items():
            # on即使在注册后抛错，该项也应被卸载；失败不跳过其余事件。
            self.attempted.append(event)
            try:
                self.page.on(event, handler)
            except Exception:
                self.error()

    def resource(self, event: str, request: Any) -> None:
        if not self.active:
            return
        try:
            if not self.same_host(request):
                return
            kind = request.resource_type
            kind = kind if kind in RESOURCE_TYPES else "other"
            self.increment(self.counts, event)
            self.increment(self.types[kind], event)
            if event == "failed":
                failure = request.failure
                self.increment(self.errors, failure if failure in NETWORK_ERRORS else "unknown")
        except Exception:
            self.error()

    def response(self, response: Any) -> None:
        if not self.active:
            return
        try:
            request = response.request
            if (
                self.same_host(request)
                and request.is_navigation_request()
                and request.frame == self.page.main_frame
            ):
                status = response.status
                if type(status) is int and 100 <= status <= 599:
                    self.main_document_status = status
        except Exception:
            self.error()

    def lifecycle(self, event: str) -> None:
        if self.active:
            if event == "domcontentloaded":
                self.dom_seen = True
            elif event == "load":
                self.load_seen = True

    def freeze(self) -> dict[str, Any]:
        # 在附加DOM观测和close之前停止计数；关闭引发的取消不能改写失败证据。
        self.active = False
        pending = self.counts["started"] - self.counts["finished"] - self.counts["failed"]
        complete = not self.truncated and not self.diagnostic_errors and pending >= 0
        return {
            "main_document_status": self.main_document_status,
            "domcontentloaded_seen": self.dom_seen,
            "load_seen": self.load_seen,
            "resource_counts": dict(self.counts),
            "resource_types": {key: dict(value) for key, value in self.types.items()},
            "net_errors": dict(self.errors),
            "pending_count": pending if complete else None,
            "count_status": "observed" if complete else "unknown",
            "truncated": self.truncated,
            "diagnostic_errors": self.diagnostic_errors,
        }

    def detach(self) -> None:
        self.active = False
        for event in self.attempted:
            try:
                self.page.remove_listener(event, self.handlers[event])
            except Exception:
                self.error()


class ObservationExpired(BaseException):
    """避免第三方 observer 的常规 Exception 处理吞掉总时限。"""


class ObservationGuardUnavailable(RuntimeError):
    """无法安装可中断总限时不得进入受保护调用。"""


@contextmanager
def interruptible_guard(seconds: float, expiration: type[BaseException]) -> Iterator[None]:
    """共享同步/greenlet总限；更早的外层guard保留自己的异常身份。"""
    if threading.current_thread() is not threading.main_thread() or seconds <= 0:
        raise ObservationGuardUnavailable
    started = time.monotonic()
    try:
        old_handler = signal.getsignal(signal.SIGALRM)
        old_delay, old_interval = signal.getitimer(signal.ITIMER_REAL)
    except (AttributeError, OSError, ValueError):
        raise ObservationGuardUnavailable from None
    try:
        get_current = importlib.import_module("greenlet").getcurrent
        caller = get_current()
    except ImportError:
        get_current, caller = None, None
    outer_first = old_delay > 0 and old_delay <= seconds

    def expire(signum: int, frame: Any) -> None:
        if outer_first and callable(old_handler):
            old_handler(signum, frame)
            # 非抛错外层handler也不能让本次受保护调用无界继续。
            raise expiration
        if get_current is not None and get_current() is not caller:
            caller.throw(expiration)
            return
        raise expiration

    installed = False
    try:
        signal.signal(signal.SIGALRM, expire)
        installed = True
        delay = min(seconds, old_delay) if old_delay > 0 else seconds
        signal.setitimer(signal.ITIMER_REAL, max(0.000001, delay - (time.monotonic() - started)))
    except (AttributeError, OSError, ValueError):
        if installed:
            signal.signal(signal.SIGALRM, old_handler)
        raise ObservationGuardUnavailable from None
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old_handler)
        remaining = max(0.000001, old_delay - (time.monotonic() - started)) if old_delay else 0
        signal.setitimer(signal.ITIMER_REAL, remaining, old_interval)


def bounded_observation(observer: Callable[[], None], seconds: float | None = None) -> str:
    """诊断只吞自己的到期；初始化BaseException不得被附加诊断转换成成功。"""
    try:
        with interruptible_guard(
            OBSERVATION_SECONDS if seconds is None else seconds, ObservationExpired
        ):
            observer()
        return "complete"
    except ObservationGuardUnavailable:
        return "guard_unavailable"
    except ObservationExpired:
        return "timed_out"
    except Exception:
        return "observer_error"


def observe_login(page: Any, host: str, progress: dict[str, Any]) -> dict[str, Any]:
    """cached URL/closed 先行；固定 DOM 谓词失败时保持 null，不保存异常内容。"""
    result = {
        **progress,
        "page_inspectable": None,
        "same_host": None,
        "path_class": None,
        "login_form_visible": None,
        "login_button_count": None,
        "observation_status": "guard_unavailable",
    }

    def cached() -> None:
        try:
            result["page_inspectable"] = not page.is_closed()
        except Exception:
            pass
        try:
            parsed, expected = urlparse(page.url), urlparse(host)
            result["same_host"] = (
                parsed.scheme == "https"
                and parsed.hostname == expected.hostname
                and parsed.port in (None, 443)
                and not parsed.username
                and not parsed.password
            )
            result["path_class"] = (
                "login"
                if parsed.path.endswith("/login.do")
                else "welcome"
                if parsed.path.endswith("/welcome.do")
                else "other"
            )
        except Exception:
            pass

    def observe() -> None:
        cached()
        if result["page_inspectable"] is not True:
            return
        count = page.get_by_role("button", name="Log in").count()
        if type(count) is int and count >= 0:
            result["login_button_count"] = count
        username = page.get_by_label("User name")
        if username.count() == 0:
            result["login_form_visible"] = False
            return
        # 同步纯 DOM predicate，不读 value/text，不执行页面操作或异步 Promise。
        visible = username.first.evaluate(
            "el => { const f = el.form; if (!f) return false; "
            "const s = getComputedStyle(f); return !!f.getClientRects().length "
            "&& s.visibility !== 'hidden' && s.display !== 'none'; }",
            timeout=500,
        )
        if type(visible) is bool:
            result["login_form_visible"] = visible

    result["observation_status"] = bounded_observation(observe)
    if result["observation_status"] == "guard_unavailable":
        # 未安装 guard 时仅读取 Playwright Python 对象的 cached 状态，无 DOM RPC。
        cached()
    return result
