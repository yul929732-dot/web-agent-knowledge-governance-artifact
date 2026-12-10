"""有界清理读取可重试瞬时网络错误；写入保持一次请求。"""

import json
import time
from types import SimpleNamespace

import pytest

requests = pytest.importorskip("requests")

from web_agent_governance.runtime.workarena import (  # noqa: E402
    APPROVED_HOST,
    CLEANUP_REQUEST_LOG,
    bounded_request,
)
from web_agent_governance.runtime.workarena_resources import WorkArenaError  # noqa: E402


def test_cleanup_get_retries_once_and_records_both_attempts(tmp_path, monkeypatch):
    calls = []

    def request(method, url, **kwargs):
        calls.append((method, kwargs["timeout"]))
        if len(calls) == 1:
            raise requests.exceptions.ReadTimeout()
        return SimpleNamespace(
            status_code=200,
            url=url,
            iter_content=lambda **kwargs: iter([b'{"result": []}']),
            close=lambda: None,
        )

    monkeypatch.setattr(requests, "request", request)
    log = tmp_path / "requests.jsonl"
    token = CLEANUP_REQUEST_LOG.set(log)
    try:
        assert (
            bounded_request(
                APPROVED_HOST,
                ("offline", "secret"),
                "GET",
                "sys_user",
                deadline=time.monotonic() + 60,
            )
            == []
        )
    finally:
        CLEANUP_REQUEST_LOG.reset(token)
    assert len(calls) == 2
    events = [json.loads(line) for line in log.read_text().splitlines()]
    assert [e["attempt"] for e in events if e["event"] == "cleanup_http_attempt"] == [1, 2]
    assert sum(e["event"] == "cleanup_http_error" for e in events) == 1
    assert "secret" not in log.read_text()


def test_cleanup_delete_timeout_is_not_retried(monkeypatch):
    calls = []

    def request(method, url, **kwargs):
        calls.append(method)
        raise requests.exceptions.ReadTimeout()

    monkeypatch.setattr(requests, "request", request)
    with pytest.raises(WorkArenaError):
        bounded_request(
            APPROVED_HOST,
            ("offline", "secret"),
            "DELETE",
            "sys_user/" + "a" * 32,
            deadline=time.monotonic() + 60,
        )
    assert calls == ["DELETE"]


def test_get_retries_body_error_only_after_closing_response(monkeypatch):
    calls = []
    closed = []

    def request(method, url, **kwargs):
        del method, kwargs
        assert not calls or closed == [1]
        calls.append(1)

        def chunks(**kwargs):
            del kwargs
            if len(calls) == 1:
                yield b'{"partial":'
                raise requests.exceptions.ConnectionError("private detail")
            yield b'{"result": [1]}'

        return SimpleNamespace(
            status_code=200, url=url, iter_content=chunks, close=lambda: closed.append(len(calls))
        )

    monkeypatch.setattr(requests, "request", request)
    assert bounded_request(
        APPROVED_HOST, ("offline", "secret"), "GET", "sys_user", deadline=time.monotonic() + 60
    ) == [1]
    assert len(calls) == 2
    assert closed == [1, 2]


@pytest.mark.parametrize("failure", ["large", "json", "status", "redirect", "close"])
def test_get_nontransient_failures_are_not_retried(monkeypatch, failure):
    calls = []

    def request(method, url, **kwargs):
        del method, kwargs
        calls.append(1)

        def close():
            if failure == "close":
                raise OSError("private")

        body = b"x" * 65537 if failure == "large" else b"bad json"
        return SimpleNamespace(
            status_code=500 if failure == "status" else 200,
            url="https://foreign.invalid/" if failure == "redirect" else url,
            iter_content=lambda **kwargs: iter([body]),
            close=close,
        )

    monkeypatch.setattr(requests, "request", request)
    with pytest.raises(WorkArenaError):
        bounded_request(
            APPROVED_HOST, ("offline", "secret"), "GET", "sys_user", deadline=time.monotonic() + 60
        )
    assert len(calls) == 1


def test_get_body_error_twice_and_without_deadline(monkeypatch):
    calls = []

    def request(method, url, **kwargs):
        del method, kwargs
        calls.append(1)

        def chunks(**kwargs):
            del kwargs
            raise requests.exceptions.ConnectionError("private")
            yield b""

        return SimpleNamespace(status_code=200, url=url, iter_content=chunks, close=lambda: None)

    monkeypatch.setattr(requests, "request", request)
    with pytest.raises(WorkArenaError):
        bounded_request(
            APPROVED_HOST, ("offline", "secret"), "GET", "sys_user", deadline=time.monotonic() + 60
        )
    assert len(calls) == 2
    calls.clear()
    with pytest.raises(WorkArenaError):
        bounded_request(APPROVED_HOST, ("offline", "secret"), "GET", "sys_user")
    assert len(calls) == 1


def test_deadline_expires_between_attempts(monkeypatch):
    calls = []
    now = [1.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])

    def request(method, url, **kwargs):
        del method, url, kwargs
        calls.append(1)
        now[0] = 3.0
        raise requests.exceptions.ReadTimeout()

    monkeypatch.setattr(requests, "request", request)
    with pytest.raises(WorkArenaError, match="cleanup_deadline_exhausted"):
        bounded_request(APPROVED_HOST, ("offline", "secret"), "GET", "sys_user", deadline=2.0)
    assert len(calls) == 1


def test_delete_close_error_does_not_retry(monkeypatch):
    calls = []

    def request(method, url, **kwargs):
        del kwargs
        calls.append(method)

        def close():
            raise OSError("private")

        return SimpleNamespace(status_code=204, url=url, close=close)

    monkeypatch.setattr(requests, "request", request)
    with pytest.raises(WorkArenaError, match="bounded_response_close_failed"):
        bounded_request(
            APPROVED_HOST,
            ("offline", "secret"),
            "DELETE",
            "sys_user/" + "a" * 32,
            deadline=time.monotonic() + 60,
        )
    assert calls == ["DELETE"]


def test_custom_transport_body_failure_is_not_retried():
    calls = []

    def request(method, url, **kwargs):
        del method, kwargs
        calls.append(1)

        def chunks(**kwargs):
            del kwargs
            raise requests.exceptions.ConnectionError("private")
            yield b""

        return SimpleNamespace(status_code=200, url=url, iter_content=chunks, close=lambda: None)

    with pytest.raises(WorkArenaError):
        bounded_request(
            APPROVED_HOST,
            ("offline", "secret"),
            "GET",
            "sys_user",
            transport=SimpleNamespace(request=request),
            deadline=time.monotonic() + 60,
        )
    assert len(calls) == 1
