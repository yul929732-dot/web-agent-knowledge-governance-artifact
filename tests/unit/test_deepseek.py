import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from web_agent_governance.contracts import ModelConfig
from web_agent_governance.runtime.deepseek import BudgetExceeded, DeepSeekChatModel, ModelCallError


def completion(usage: object = None) -> dict:
    return {
        "id": "test-response",
        "object": "chat.completion",
        "created": 1,
        "model": "deepseek-flash",
        "usage": usage,
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": "WKG_OK"},
            }
        ],
    }


def events(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_actual_wire_parameters_budget_and_secret_isolation(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "local-test-secret")
    captured = []
    outgoing = []

    def respond(request):
        outgoing.append(str(request.url))
        captured.append(json.loads(request.content))
        return httpx.Response(
            200, json=completion({"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7})
        )

    path = tmp_path / "events.jsonl"
    model = DeepSeekChatModel(ModelConfig(max_calls=1), path, httpx.MockTransport(respond))
    try:
        result = model([{"role": "user", "content": "Test"}])
        assert result["content"] == "WKG_OK"
        assert captured[0]["thinking"] == {"type": "disabled"}
        assert captured[0]["max_tokens"] == 512
        assert captured[0]["temperature"] == 0
        assert "max_completion_tokens" not in captured[0]
        with pytest.raises(BudgetExceeded):
            model([{"role": "user", "content": "Parser retry"}])
        assert len(captured) == 1
        assert model.client.max_retries == 0
        saved = events(path)
        assert saved[0]["body"] == captured[0]
        assert outgoing == ["https://api.deepseek.com/chat/completions"]
        assert saved[0]["provider"] == "deepseek"
        assert saved[0]["endpoint"] == {"host": "api.deepseek.com", "path": "/chat/completions"}
        assert saved[1]["response"]["usage"]["total_tokens"] == 7
        assert saved[1]["cost_usd"] is None
        assert "local-test-secret" not in path.read_text()
    finally:
        model.close()


def test_http_error_is_not_retried_or_saved_verbatim(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "local-test-secret")
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("SNOW_INSTANCE_PWD=sensitive-error-body\n")
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(429, json={"error": {"message": "sensitive-error-body"}})

    path = tmp_path / "events.jsonl"
    model = DeepSeekChatModel(ModelConfig(), path, httpx.MockTransport(respond))
    try:
        with pytest.raises(ModelCallError) as error:
            model([{"role": "user", "content": "Test"}])
        assert len(calls) == 1
        assert error.value.__suppress_context__
        assert "sensitive-error-body" not in str(error.value)
        assert "sensitive-error-body" not in path.read_text()
        assert events(path)[-1]["status"] == 429
    finally:
        model.close()


def test_missing_usage_stays_unknown(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "local-test-secret")
    path = tmp_path / "events.jsonl"
    model = DeepSeekChatModel(
        ModelConfig(),
        path,
        httpx.MockTransport(lambda request: httpx.Response(200, json=completion())),
    )
    try:
        model([{"role": "user", "content": "Test"}])
        assert events(path)[-1]["response"]["usage"] is None
        assert events(path)[-1]["cost_usd"] is None
    finally:
        model.close()


def test_expired_deadline_never_sends(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "local-test-secret")
    model = DeepSeekChatModel(
        ModelConfig(),
        tmp_path / "events.jsonl",
        httpx.MockTransport(lambda request: pytest.fail("Unexpected request")),
    )
    model.deadline = 0
    try:
        with pytest.raises(BudgetExceeded):
            model([{"role": "user", "content": "Test"}])
    finally:
        model.close()


def test_parse_retry_byte_limit_applies_to_each_request(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "local-test-secret")
    path = tmp_path / "events.jsonl"
    model = DeepSeekChatModel(
        ModelConfig(max_request_bytes=1024),
        path,
        httpx.MockTransport(lambda request: httpx.Response(200, json=completion())),
    )
    try:
        model([{"role": "user", "content": "Small first request"}])
        with pytest.raises(BudgetExceeded):
            model([{"role": "user", "content": "Large parse retry" * 200}])
        assert model.calls == 1
        assert model.get_stats() == {"provider_http_calls": 1}
        assert events(path)[-1]["reason"] == "request_bytes"
    finally:
        model.close()


def test_cli_import_does_not_load_runtime():
    # 独立进程避免完整 runtime 测试先导入 AgentLab 后污染模块状态。
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import web_agent_governance.cli; "
            "assert 'agentlab' not in sys.modules; "
            "assert 'web_agent_governance.runtime.agentlab_adapter' not in sys.modules",
        ],
        check=True,
    )


@pytest.mark.parametrize(
    "override",
    [
        "https://proxy.invalid",
        "https://user:secret@api.deepseek.com",
        "https://api.deepseek.com?secret=value",
    ],
)
def test_unsupported_endpoint_fails_without_leaking(tmp_path, monkeypatch, override):
    from web_agent_governance.runtime.deepseek import ModelCallError

    monkeypatch.setenv("DEEPSEEK_BASE_URL", override)
    with pytest.raises(ModelCallError) as caught:
        DeepSeekChatModel(ModelConfig(), tmp_path / "events.jsonl")
    assert override not in str(caught.value) and "secret" not in str(caught.value)
    assert not (tmp_path / "events.jsonl").exists()
