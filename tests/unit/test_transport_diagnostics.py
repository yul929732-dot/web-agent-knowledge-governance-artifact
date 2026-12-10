"""运输分类和零模型失败证据全离线检查；异常原文不得落盘。"""

import json
import socket
import ssl
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from web_agent_governance.contracts import WorkArenaConfig
from web_agent_governance.evidence.export import public_artifact
from web_agent_governance.runtime import workarena
from web_agent_governance.runtime.transport_diagnostics import (
    ExceptionNode,
    TransportDiagnostics,
    classify_transport_exception,
)

requests = pytest.importorskip("requests")
url = pytest.importorskip("urllib3.exceptions")

SECRET = "SECRET https://private-user:private-password@private-host"


@pytest.fixture(autouse=True)
def no_network_or_secrets(monkeypatch):
    monkeypatch.setattr(socket, "socket", Mock(side_effect=AssertionError("socket forbidden")))
    monkeypatch.setattr(requests, "request", Mock(side_effect=AssertionError("HTTP forbidden")))
    original = Path.open

    def guarded(path, *args, **kwargs):
        assert path.name != ".env"
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded)


def test_nested_certificate_cycle_and_safe_metadata():
    actual = ssl.SSLCertVerificationError(1, SECRET)
    actual.verify_code = 20
    actual.verify_message = SECRET
    actual.library = "SSL"
    actual.reason = "CERTIFICATE_VERIFY_FAILED"
    wrapped = url.SSLError(actual)
    retry = url.MaxRetryError(None, SECRET, reason=wrapped)
    error = requests.exceptions.SSLError(retry)
    actual.__context__ = error
    result = classify_transport_exception(error)
    assert result.outcome == "transport_failure"
    assert [node.category for node in result.exception_nodes] == [
        "requests_ssl",
        "urllib3_max_retry",
        "urllib3_ssl",
        "ssl_cert_verification",
    ]
    assert result.exception_nodes[-1].verify_code == 20
    assert result.exception_nodes[-1].ssl_library == "SSL"
    assert result.exception_nodes[-1].ssl_reason == "CERTIFICATE_VERIFY_FAILED"
    assert not result.exception_tree_truncated
    assert "private" not in result.model_dump_json() and "SECRET" not in result.model_dump_json()


@pytest.mark.parametrize(
    "error,category",
    [
        (ssl.SSLEOFError(1, SECRET), "ssl_eof"),
        (ssl.SSLZeroReturnError(1, SECRET), "ssl_zero_return"),
        (ssl.SSLError(1, SECRET), "ssl_error"),
        (requests.exceptions.ProxyError(SECRET), "requests_proxy"),
        (requests.exceptions.ConnectTimeout(SECRET), "connect_timeout"),
        (requests.exceptions.ReadTimeout(SECRET), "read_timeout"),
        (url.ProtocolError(SECRET), "urllib3_protocol"),
        (url.TimeoutError(SECRET), "urllib3_timeout"),
    ],
)
def test_transport_categories(error, category):
    result = classify_transport_exception(error)
    assert result.outcome == "transport_failure"
    assert result.exception_nodes[0].category == category
    assert "SECRET" not in result.model_dump_json()


def test_http_false_response_only_status_without_body():
    class Response(requests.Response):
        @property
        def text(self):
            pytest.fail("response text forbidden")

        @property
        def content(self):
            pytest.fail("response content forbidden")

    response = Response()
    response.status_code = 403
    assert not response
    result = classify_transport_exception(requests.HTTPError(SECRET, response=response))
    assert result.outcome == "http_failure" and result.exception_nodes[0].http_status == 403
    response.status_code = True
    assert (
        classify_transport_exception(requests.HTTPError(response=response))
        .exception_nodes[0]
        .http_status
        is None
    )


def test_unknown_strings_and_ssl_whitelist():
    class PrivateException(Exception):
        def __str__(self):
            pytest.fail("exception string forbidden")

        def __repr__(self):
            pytest.fail("exception repr forbidden")

    unknown = classify_transport_exception(PrivateException(SECRET, "CERTIFICATE_VERIFY_FAILED"))
    assert unknown.outcome == "unknown_failure"
    assert unknown.exception_nodes[0].category == "unknown"
    error = ssl.SSLCertVerificationError(1, SECRET)
    error.reason = SECRET
    error.library = SECRET
    error.verify_code = True
    node = classify_transport_exception(error).exception_nodes[0]
    assert node.ssl_reason == "unknown" and node.ssl_library == "unknown"
    assert node.verify_code is None
    assert classify_transport_exception(ValueError(SECRET)).outcome == "unknown_failure"


def test_tree_and_args_bounded():
    error = Exception(SECRET)
    for _ in range(15):
        parent = Exception(SECRET)
        parent.__cause__ = error
        error = parent
    result = classify_transport_exception(error)
    assert len(result.exception_nodes) == 12 and result.exception_tree_truncated
    result = classify_transport_exception(Exception(*(Exception(SECRET) for _ in range(100))))
    assert len(result.exception_nodes) == 12 and result.exception_tree_truncated
    assert "SECRET" not in result.model_dump_json()


def test_pydantic_boundary_rejects_extra_unknown_and_coercion():
    for data in (
        {"category": "ssl_error", "message": SECRET},
        {"category": SECRET},
        {"category": "ssl_error", "verify_code": "20"},
    ):
        with pytest.raises(ValidationError):
            ExceptionNode.model_validate(data)
    data = classify_transport_exception(ssl.SSLError(1, SECRET)).model_dump()
    with pytest.raises(ValidationError):
        TransportDiagnostics.model_validate({**data, "message": SECRET})
    with pytest.raises(ValidationError):
        TransportDiagnostics.model_validate(
            {**data, "exception_nodes": data["exception_nodes"] * 13}
        )


def install_env(monkeypatch, tmp_path, error):
    calls = []

    class Env:
        def __init__(self, **kwargs):
            calls.append("construct")
            self.task = SimpleNamespace(validate=lambda page, chat: (0, False, "", {}))
            self.page = None

        def reset(self, seed):
            calls.append("reset")
            workarena.task_stage(tmp_path, "validate")
            if error is not None:
                raise error
            return {"chat_messages": ()}, {}

        def close(self):
            calls.append("close")

    monkeypatch.setitem(sys.modules, "browsergym.core.env", SimpleNamespace(BrowserEnv=Env))
    monkeypatch.setattr(workarena, "task_adapter", lambda *args: object())
    return calls, WorkArenaConfig.model_validate_json(
        Path("configs/workarena-sort.json").read_bytes()
    )


def test_zero_check_failure_records_original_first_and_private_evidence(
    tmp_path, monkeypatch, caplog
):
    calls, config = install_env(monkeypatch, tmp_path, requests.exceptions.SSLError(SECRET))
    original = workarena.private_write

    def write_private(path, data):
        result = json.loads((tmp_path / "check-result.json").read_bytes())
        assert result["status"] == "error" and result["phase"] == "validate"
        assert result["reason"] == "validate_failed_SSLError"
        calls.append("diagnostics")
        original(path, data)

    monkeypatch.setattr(workarena, "private_write", write_private)
    assert workarena.zero_model_check(tmp_path, config) == 1
    assert calls == ["construct", "reset", "diagnostics", "close"]
    path = tmp_path / "private/transport-diagnostics.json"
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert not public_artifact(path.relative_to(tmp_path))
    assert (
        TransportDiagnostics.model_validate_json(path.read_bytes()).outcome == "transport_failure"
    )
    assert "SECRET" not in caplog.text
    for artifact in tmp_path.rglob("*.json"):
        assert (
            "SECRET" not in artifact.read_text() and "private-password" not in artifact.read_text()
        )


@pytest.mark.parametrize("stage", ["classify", "write"])
def test_extra_diagnostics_failure_does_not_mask_original_or_close(tmp_path, monkeypatch, stage):
    calls, config = install_env(monkeypatch, tmp_path, ssl.SSLError(1, SECRET))
    target = "classify_transport_exception" if stage == "classify" else "private_write"
    monkeypatch.setattr(workarena, target, Mock(side_effect=RuntimeError(SECRET)))
    assert workarena.zero_model_check(tmp_path, config) == 1
    assert calls == ["construct", "reset", "close"]
    result = json.loads((tmp_path / "check-result.json").read_bytes())
    assert result["reason"] == "validate_failed_SSLError"
    assert json.loads((tmp_path / "close-result.json").read_bytes())["status"] == "closed"
    assert not (tmp_path / "private/transport-diagnostics.json").exists()


@pytest.mark.parametrize("error", [None, ValueError(SECRET)])
def test_success_unchanged_and_unknown_failure_no_private_evidence(tmp_path, monkeypatch, error):
    calls, config = install_env(monkeypatch, tmp_path, error)
    writer = Mock(side_effect=AssertionError("no diagnostic write expected"))
    monkeypatch.setattr(workarena, "private_write", writer)
    if error is None:
        monkeypatch.setattr(workarena, "classify_transport_exception", writer)
    assert workarena.zero_model_check(tmp_path, config) == (0 if error is None else 1)
    assert calls == ["construct", "reset", "close"]
    writer.assert_not_called()
    assert not (tmp_path / "private").exists()
    if error is None:
        assert json.loads((tmp_path / "check-result.json").read_bytes()) == {
            "status": "initialized",
            "model_calls": 0,
            "phase": "validated",
            "evaluation": {"reward": 0, "terminated": False, "steps": 0},
        }
