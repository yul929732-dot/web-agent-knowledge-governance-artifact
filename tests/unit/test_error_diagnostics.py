"""服务方错误不可信；所有秘密与.env均为临时合成值。"""

import base64
import json

import httpx
import openai
import pytest

from web_agent_governance.contracts import ModelConfig
from web_agent_governance.runtime import chat_completions as C

KEY = "sk-SYNTHETIC_REQUEST_KEY"
LOCAL = "synthetic-local-password"


@pytest.fixture(autouse=True)
def synthetic_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("SNOW_INSTANCE_PWD=" + LOCAL + "\n")
    monkeypatch.setenv("TOAPIS_API_KEY", KEY)


def status_error(body):
    response = httpx.Response(
        400, request=httpx.Request("POST", "https://toapis.cn/v1/chat/completions")
    )
    return openai.BadRequestError("RAW_ERROR_MUST_NOT_ESCAPE", response=response, body=body)


@pytest.mark.parametrize("wrapped", [False, True])
def test_both_sdk_shapes_redact_all_four_fields(wrapped):
    body = {
        "code": LOCAL,
        "type": KEY,
        "param": "Bearer another-short-key",
        "message": "Invalid max_tokens: " + LOCAL,
    }
    data = C._safe_error_detail(status_error({"error": body} if wrapped else body), KEY)
    encoded = json.dumps(data)
    assert data["error_detail_status"] == "available"
    assert "Invalid max_tokens" in data["error_details"]["message"]
    assert all(
        value not in encoded
        for value in (KEY, LOCAL, "another-short-key", "RAW_ERROR_MUST_NOT_ESCAPE")
    )


@pytest.mark.parametrize(
    "body",
    [
        None,
        "not JSON",
        ["message"],
        {"error": []},
        {"message": {"nested": LOCAL}},
        {"message": 1},
        {"other": LOCAL},
        {"message": "x" * 8193},
    ],
)
def test_unknown_or_oversized_input_is_unavailable(body):
    assert C._safe_error_detail(status_error(body), KEY) == {
        "error_detail_status": "body_unavailable"
    }


def test_redact_before_truncating_secret_across_output_boundary():
    data = C._safe_error_detail(
        status_error({"message": "x " * 508 + LOCAL, "code": "c " * 150}), KEY
    )
    fields = data["error_details"]
    assert len(fields["message"]) <= 1024 and len(fields["code"]) <= 128
    assert "synthetic-local" not in fields["message"]


@pytest.mark.parametrize(
    "value",
    [
        "encoded%20value",
        r"escaped\u0073value",
        base64.b64encode(LOCAL.encode()).decode(),
        LOCAL.encode().hex(),
    ],
)
def test_encoded_content_is_rejected(value):
    assert (
        C._safe_error_detail(status_error({"message": value}), KEY)["error_detail_status"]
        == "body_unavailable"
    )


@pytest.mark.parametrize(
    "contents", [None, "BROKEN='unterminated", "SECRET=${MISSING}", "x" * 65537]
)
def test_incomplete_secret_collection_fails_closed(tmp_path, contents):
    path = tmp_path / ".env"
    if contents is None:
        path.unlink()
    else:
        path.write_text(contents)
    assert (
        C._safe_error_detail(status_error({"message": "otherwise safe"}), KEY)[
            "error_detail_status"
        ]
        == "body_unavailable"
    )


def test_sanitizer_failure_does_not_replace_original_safe_error(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "_error_secrets", lambda key: (_ for _ in ()).throw(RuntimeError(LOCAL)))
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(400, json={"error": {"message": LOCAL}})

    model = C.ChatCompletionsModel(
        ModelConfig(model_name="claude-haiku-5-5"),
        tmp_path / "events.jsonl",
        httpx.MockTransport(respond),
    )
    try:
        with pytest.raises(
            C.ModelCallError, match="Model request failed: BadRequestError"
        ) as error:
            model([{"role": "user", "content": "WKG_OK"}])
        assert error.value.__suppress_context__ and len(calls) == 1
        event = json.loads((tmp_path / "events.jsonl").read_text().splitlines()[-1])
        assert event["status"] == 400 and event["error_detail_status"] == "body_unavailable"
        assert LOCAL not in json.dumps(event)
    finally:
        model.close()


def test_default_and_success_paths_never_read_dotenv(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "_error_secrets", lambda key: pytest.fail("must not read dotenv"))
    ModelConfig()
    payload = {
        "id": "offline",
        "object": "chat.completion",
        "created": 1,
        "model": "claude-haiku-5-5",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "WKG_OK"},
                "finish_reason": "stop",
            }
        ],
    }
    model = C.ChatCompletionsModel(
        ModelConfig(model_name="claude-haiku-5-5"),
        tmp_path / "events.jsonl",
        httpx.MockTransport(lambda request: httpx.Response(200, json=payload)),
    )
    try:
        assert model([{"role": "user", "content": "WKG_OK"}])["content"] == "WKG_OK"
    finally:
        model.close()
