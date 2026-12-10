"""对已有异常作有界白名单分类；不请求网络，不读取异常原文。"""

import ssl
from importlib import import_module
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

MAX_EXCEPTION_NODES = 12


class ExceptionNode(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    category: Literal[
        "ssl_cert_verification",
        "ssl_eof",
        "ssl_zero_return",
        "ssl_error",
        "json_decode",
        "http_error",
        "requests_ssl",
        "requests_proxy",
        "connect_timeout",
        "read_timeout",
        "requests_timeout",
        "requests_connection",
        "too_many_redirects",
        "urllib3_max_retry",
        "urllib3_ssl",
        "urllib3_proxy",
        "urllib3_protocol",
        "urllib3_timeout",
        "os_error",
        "value_error",
        "type_error",
        "unknown",
    ]
    ssl_library: Literal["SSL", "unknown"] = "unknown"
    ssl_reason: Literal[
        "CERTIFICATE_VERIFY_FAILED",
        "UNEXPECTED_EOF_WHILE_READING",
        "SSLV3_ALERT_HANDSHAKE_FAILURE",
        "TLSV1_ALERT_INTERNAL_ERROR",
        "WRONG_VERSION_NUMBER",
        "unknown",
    ] = "unknown"
    verify_code: int | None = None
    http_status: int | None = None


def exception_tree(error: BaseException) -> tuple[list[ExceptionNode], bool]:
    # requests/urllib3 只属于 runtime extra；server 质量检查不应被可选依赖拖住。
    req: Any = import_module("requests.exceptions")
    url: Any = import_module("urllib3.exceptions")

    classes = [
        (ssl.SSLCertVerificationError, "ssl_cert_verification"),
        (ssl.SSLEOFError, "ssl_eof"),
        (ssl.SSLZeroReturnError, "ssl_zero_return"),
        (ssl.SSLError, "ssl_error"),
        (req.JSONDecodeError, "json_decode"),
        (req.HTTPError, "http_error"),
        (req.SSLError, "requests_ssl"),
        (req.ProxyError, "requests_proxy"),
        (req.ConnectTimeout, "connect_timeout"),
        (req.ReadTimeout, "read_timeout"),
        (req.Timeout, "requests_timeout"),
        (req.ConnectionError, "requests_connection"),
        (req.TooManyRedirects, "too_many_redirects"),
        (url.MaxRetryError, "urllib3_max_retry"),
        (url.SSLError, "urllib3_ssl"),
        (url.ProxyError, "urllib3_proxy"),
        (url.ProtocolError, "urllib3_protocol"),
        (url.TimeoutError, "urllib3_timeout"),
        (OSError, "os_error"),
        (ValueError, "value_error"),
        (TypeError, "type_error"),
    ]
    allowed_reasons = {
        "CERTIFICATE_VERIFY_FAILED",
        "UNEXPECTED_EOF_WHILE_READING",
        "SSLV3_ALERT_HANDSHAKE_FAILURE",
        "TLSV1_ALERT_INTERNAL_ERROR",
        "WRONG_VERSION_NUMBER",
    }
    # 仅遍历异常对象；字符串消息、URL、响应正文和 traceback locals 均不进入结果。
    pending = [error]
    visited: set[int] = set()
    nodes: list[ExceptionNode] = []
    truncated = False
    while pending and len(nodes) < MAX_EXCEPTION_NODES:
        current = pending.pop(0)
        if id(current) in visited:
            continue
        visited.add(id(current))
        node: dict[str, Any] = {
            "category": next(
                (label for cls, label in classes if isinstance(current, cls)), "unknown"
            )
        }
        if isinstance(current, ssl.SSLError):
            library = getattr(current, "library", None)
            reason = getattr(current, "reason", None)
            node["ssl_library"] = "SSL" if library == "SSL" else "unknown"
            node["ssl_reason"] = (
                reason if type(reason) is str and reason in allowed_reasons else "unknown"
            )
        if isinstance(current, ssl.SSLCertVerificationError):
            code = getattr(current, "verify_code", None)
            if type(code) is int:
                node["verify_code"] = code
        if isinstance(current, req.HTTPError):
            response = current.response
            if response is not None and type(response.status_code) is int:
                node["http_status"] = response.status_code
        nodes.append(ExceptionNode.model_validate(node))
        children = [current.__cause__, current.__context__, getattr(current, "reason", None)]
        truncated |= len(current.args) > MAX_EXCEPTION_NODES
        children.extend(current.args[:MAX_EXCEPTION_NODES])
        for child in children:
            if isinstance(child, BaseException) and id(child) not in visited:
                if len(pending) < MAX_EXCEPTION_NODES:
                    pending.append(child)
                else:
                    truncated = True
    return nodes, truncated or any(id(x) not in visited for x in pending)


class TransportDiagnostics(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    outcome: Literal["transport_failure", "http_failure", "unknown_failure"]
    exception_nodes: list[ExceptionNode] = Field(min_length=1, max_length=MAX_EXCEPTION_NODES)
    exception_tree_truncated: bool


def classify_transport_exception(error: BaseException) -> TransportDiagnostics:
    nodes, truncated = exception_tree(error)
    categories = {node.category for node in nodes}
    outcome: Literal["transport_failure", "http_failure", "unknown_failure"] = "unknown_failure"
    if "http_error" in categories:
        outcome = "http_failure"
    elif categories & {
        "ssl_cert_verification",
        "ssl_eof",
        "ssl_zero_return",
        "ssl_error",
        "requests_ssl",
        "requests_proxy",
        "connect_timeout",
        "read_timeout",
        "requests_timeout",
        "requests_connection",
        "urllib3_max_retry",
        "urllib3_ssl",
        "urllib3_proxy",
        "urllib3_protocol",
        "urllib3_timeout",
    }:
        outcome = "transport_failure"
    return TransportDiagnostics(
        outcome=outcome, exception_nodes=nodes, exception_tree_truncated=truncated
    )
