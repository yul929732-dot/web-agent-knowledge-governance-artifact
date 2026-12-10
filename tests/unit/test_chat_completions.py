"""固定出口、Haiku参数与历史配置边界；全部使用内存transport。"""

import hashlib
import json
import sys
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from pydantic import ValidationError

from web_agent_governance.contracts import ModelConfig
from web_agent_governance.runtime.chat_completions import (
    ChatCompletionsModel,
    ModelCallError,
    model_route,
)

MODEL = "claude-haiku-5-5"
URL = "https://toapis.cn/v1/chat/completions"
SECRET = "SYNTHETIC_TOAPIS_SECRET"


def completion():
    return {
        "id": "fixture",
        "object": "chat.completion",
        "created": 1,
        "model": MODEL,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "WKG_OK"},
                "finish_reason": "stop",
            }
        ],
    }


def test_haiku_wire_and_key_are_isolated_from_deepseek(tmp_path, monkeypatch):
    monkeypatch.setenv("TOAPIS_API_KEY", SECRET)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://unused.invalid")
    captured = []

    def respond(request):
        assert str(request.url) == URL and request.headers["authorization"] == "Bearer " + SECRET
        captured.append(json.loads(request.content))
        return httpx.Response(200, json=completion())

    path = tmp_path / "events.jsonl"
    model = ChatCompletionsModel(
        ModelConfig(model_name=MODEL, max_calls=1), path, httpx.MockTransport(respond)
    )
    try:
        assert (
            model([{"role": "user", "content": [{"type": "text", "text": "Return WKG_OK"}]}])[
                "content"
            ]
            == "WKG_OK"
        )
        body = captured[0]
        assert set(body) == {"model", "messages", "temperature", "max_tokens", "stream"}
        assert body["model"] == MODEL and body["max_tokens"] == 512 and body["stream"] is False
        records = [json.loads(x) for x in path.read_text().splitlines()]
        assert records[0]["provider"] == "toapis"
        assert records[0]["endpoint"] == {"host": "toapis.cn", "path": "/v1/chat/completions"}
        assert records[0]["body"] == body
        assert records[1]["response"]["model"] == MODEL and records[1]["cost_usd"] is None
        assert records[1]["response"]["usage"] is None
        assert (
            SECRET not in path.read_text()
            and SECRET not in (tmp_path / "requests/call-1.json").read_text()
        )
        assert model.client.max_retries == 0 and not model.client._client.follow_redirects
    finally:
        model.close()


def test_missing_target_key_never_falls_back(tmp_path, monkeypatch):
    monkeypatch.delenv("TOAPIS_API_KEY", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "wrong-provider-key")
    transport = httpx.MockTransport(lambda request: pytest.fail("must not send"))
    with pytest.raises(ModelCallError, match="TOAPIS_API_KEY is not configured"):
        ChatCompletionsModel(ModelConfig(model_name=MODEL), tmp_path / "events.jsonl", transport)
    assert not list(tmp_path.iterdir())


def test_redirect_does_not_forward_key_or_retry(tmp_path, monkeypatch):
    monkeypatch.setenv("TOAPIS_API_KEY", SECRET)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("TOAPIS_API_KEY=" + SECRET + "\n")
    calls = []

    def redirect(request):
        calls.append(str(request.url))
        return httpx.Response(
            307,
            headers={"location": "https://foreign.invalid/steal"},
            json={"error": {"message": SECRET}},
        )

    model = ChatCompletionsModel(
        ModelConfig(model_name=MODEL), tmp_path / "events.jsonl", httpx.MockTransport(redirect)
    )
    try:
        with pytest.raises(ModelCallError):
            model([{"role": "user", "content": "Test"}])
        assert calls == [URL]
        assert SECRET not in (tmp_path / "events.jsonl").read_text()
        assert json.loads((tmp_path / "events.jsonl").read_text().splitlines()[-1])["status"] == 307
    finally:
        model.close()


def test_default_model_config_has_identical_historical_serialization():
    # 从9783c46正式wheel取得的旧默认配置摘要；新增持久字段会破坏旧证据。
    assert (
        hashlib.sha256(ModelConfig().model_dump_json().encode()).hexdigest()
        == "ddc1f56f1983d0c22af27cf3d5b7be5ed3494e808b8013c339f5f3663cbd1354"
    )
    with pytest.raises(ValidationError):
        ModelConfig(model_name="arbitrary-model")
    with pytest.raises(ModelCallError):
        model_route("arbitrary-model")


def test_first_call_timing_is_once_and_includes_later_browser_time(tmp_path, monkeypatch):
    from web_agent_governance.contracts import ModelTimingPolicy
    from web_agent_governance.runtime import chat_completions as chat

    monkeypatch.setenv("TOAPIS_API_KEY", SECRET)
    clock = [100.0]
    monkeypatch.setattr(chat.time, "monotonic", lambda: clock[0])
    sent = []

    def respond(request):
        sent.append(True)
        return httpx.Response(200, json=completion())

    model = ChatCompletionsModel(
        ModelConfig(model_name=MODEL, max_calls=24, wall_seconds=360),
        tmp_path / "events.jsonl",
        httpx.MockTransport(respond),
        timing=ModelTimingPolicy(start="first_call"),
    )
    try:
        assert model.deadline is None
        clock[0] += 300  # 初始化不会吃掉本策略的活动窗。
        model([{"role": "user", "content": "fixture"}])
        assert model.deadline == 760
        clock[0] += 20
        model([{"role": "user", "content": "parse retry or next action"}])
        assert model.deadline == 760
        clock[0] = 760
        with pytest.raises(chat.BudgetExceeded):
            model([{"role": "user", "content": "expired"}])
        assert len(sent) == 2
        rows = [json.loads(line) for line in (tmp_path / "events.jsonl").read_text().splitlines()]
        assert sum(r["event"] == "model_budget_started" for r in rows) == 1
        prepared = [r for r in rows if r["event"] == "http_request_prepared"]
        assert [r["remaining_wall_seconds"] for r in prepared] == [360, 340]
    finally:
        model.close()


def test_first_call_timing_starts_before_message_validation(tmp_path, monkeypatch):
    from web_agent_governance.contracts import ModelTimingPolicy

    monkeypatch.setenv("TOAPIS_API_KEY", SECRET)
    model = ChatCompletionsModel(
        ModelConfig(model_name=MODEL),
        tmp_path / "events.jsonl",
        httpx.MockTransport(lambda _: pytest.fail("no invalid request")),
        timing=ModelTimingPolicy(start="first_call"),
    )
    try:
        with pytest.raises(ModelCallError):
            model([{"role": "user", "content": [{"type": "image"}]}])
        assert model.deadline is not None and model.calls == 0
    finally:
        model.close()


def test_normalization_crossing_deadline_never_prepares_or_sends(tmp_path, monkeypatch):
    from web_agent_governance.contracts import ModelTimingPolicy
    from web_agent_governance.runtime import chat_completions as chat

    monkeypatch.setenv("TOAPIS_API_KEY", SECRET)
    clock = [100.0]
    monkeypatch.setattr(chat.time, "monotonic", lambda: clock[0])

    class SlowMessages:
        def __iter__(self):
            clock[0] += 361
            yield {"role": "user", "content": "fixture"}

    model = ChatCompletionsModel(
        ModelConfig(model_name=MODEL, wall_seconds=360),
        tmp_path / "events.jsonl",
        httpx.MockTransport(lambda _: pytest.fail("expired normalization must not send")),
        timing=ModelTimingPolicy(start="first_call"),
    )
    try:
        with pytest.raises(chat.BudgetExceeded):
            model(SlowMessages())
        assert model.calls == 0 and not (tmp_path / "requests").exists()
        events = [json.loads(line) for line in (tmp_path / "events.jsonl").read_text().splitlines()]
        assert [event["event"] for event in events] == ["model_budget_started", "budget_exceeded"]
    finally:
        model.close()


def test_output_limit_2048_accepts_and_2049_rejects():
    assert ModelConfig(max_output_tokens=2048).max_output_tokens == 2048
    assert ModelConfig().max_output_tokens == 512
    with pytest.raises(ValidationError):
        ModelConfig(max_output_tokens=2049)


def test_explicit_2048_output_is_sent_to_official_wire(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "SYNTHETIC_OFFICIAL_KEY")
    monkeypatch.delenv("DEEPSEEK_BASE_URL", raising=False)
    captured = []

    def respond(request):
        assert str(request.url) == "https://api.deepseek.com/chat/completions"
        captured.append(json.loads(request.content))
        payload = completion()
        payload["model"] = "deepseek-flash"
        return httpx.Response(200, json=payload)

    model = ChatCompletionsModel(
        ModelConfig(max_output_tokens=2048, max_calls=1),
        tmp_path / "events.jsonl",
        httpx.MockTransport(respond),
    )
    try:
        assert model([{"role": "user", "content": "Return WKG_OK"}])["content"] == "WKG_OK"
        assert len(captured) == 1
        assert captured[0]["max_tokens"] == 2048
        assert captured[0]["thinking"] == {"type": "disabled"}
        assert captured[0]["model"] == "deepseek-flash"
    finally:
        model.close()


@pytest.mark.parametrize("target_key", [True, False])
def test_workarena_cli_requires_only_selected_key(tmp_path, monkeypatch, target_key):
    from web_agent_governance import cli
    from web_agent_governance.runtime import workarena

    data = json.loads(Path("configs/workarena-sort.json").read_text())
    data["model"]["model_name"] = MODEL
    config = tmp_path / "haiku.json"
    config.write_text(json.dumps(data))
    monkeypatch.setattr(cli, "load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "wrong-provider-key")
    monkeypatch.delenv("TOAPIS_API_KEY", raising=False)
    if target_key:
        monkeypatch.setenv("TOAPIS_API_KEY", SECRET)
    invoke = Mock(return_value=0)
    monkeypatch.setattr(workarena, "workarena_cli", invoke)
    monkeypatch.setattr(
        sys,
        "argv",
        ["wkg", "workarena-run", "--config", str(config), "--allow-instance", "--allow-api"],
    )
    if target_key:
        assert cli.main() == 0 and invoke.call_count == 1
    else:
        with pytest.raises(SystemExit) as raised:
            cli.main()
        assert raised.value.code == 2
        invoke.assert_not_called()
