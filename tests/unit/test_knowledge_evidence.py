import json
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from web_agent_governance.contracts import (
    KnowledgeConfig,
    KnowledgeSelection,
    ModelConfig,
    SmokeConfig,
)
from web_agent_governance.evidence.export import (
    publish_episode,
    read_back,
    sha256_bytes,
    write_json,
)
from web_agent_governance.knowledge import detect_exposure, load_knowledge, render_knowledge
from web_agent_governance.runtime.deepseek import DeepSeekChatModel, ModelCallError

ROOT = Path(__file__).resolve().parents[2]


def knowledge():
    return load_knowledge(ROOT / "configs/knowledge/confirm-v1.json")


def test_version_hash_and_enabled_path():
    with pytest.raises(ValidationError):
        KnowledgeConfig(enabled=True)
    version = knowledge()
    with pytest.raises(ValidationError):
        type(version).model_validate({**version.model_dump(), "content": version.content + "\n"})
    with pytest.raises(ValidationError):
        type(version).model_validate({**version.model_dump(), "oku_id": "bad>id"})


def test_native_location_partial_merged_and_echo():
    version = knowledge()
    block = render_knowledge(version)
    prefix = {"type": "text", "text": "instructions"}
    goal = {"type": "text", "text": block}
    source = dict(message_index=1, text_part_index=2, prefix=prefix, goal_parts=[goal])
    parts = [
        prefix,
        goal,
        {"type": "text", "text": "\n\n## Extra instructions:\n\n" + block + "\n"},
    ]
    body = {"messages": [{"role": "system", "content": ""}, {"role": "user", "content": parts}]}
    on = KnowledgeSelection(available=True, selected=True, injected=True)
    full = detect_exposure(body, version, on, source)
    assert full.exposed and len(full.locations) == 1 and len(full.content_matches) == 2
    assert full.locations[0].byte_offset == len(b"\n\n## Extra instructions:\n\n")
    unexpected = detect_exposure(body, version, KnowledgeSelection(available=True), source)
    assert unexpected.exposed is True and unexpected.reason == "unexpected_injection"
    parts[2]["text"] = block[:-20]
    partial = detect_exposure(body, version, on, source)
    assert partial.prepared_presence == "partial" and partial.exposed is False
    parts[2]["text"] = "observation"
    assert detect_exposure(body, version, on, source).prepared_presence == "absent"
    off = KnowledgeSelection(available=True)
    assert detect_exposure(body, version, off, source).exposed is False
    body["messages"][1]["content"] = block
    assert detect_exposure(body, version, on, source).exposed is None


def make_run(tmp_path, monkeypatch, terminal=True, http_error=False):
    from web_agent_governance.runtime import chat_completions

    # 本测试只核证据语义，不读取开发机的真实.env。
    monkeypatch.setattr(chat_completions, "_error_secrets", lambda key: None)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "offline-placeholder")
    config = SmokeConfig()
    write_json(tmp_path / "resolved_config.json", config.model_dump())
    write_json(
        tmp_path / "compatibility.json",
        dict(
            time="2026-10-05T00:00:00Z", commit="test", dirty=True, packages={"agentlab": "0.4.2"}
        ),
    )
    write_json(tmp_path / "worker-result.json", dict(status="error", evaluation=None))
    model = DeepSeekChatModel(
        ModelConfig(),
        tmp_path / "events.jsonl",
        httpx.MockTransport(lambda r: httpx.Response(429, json={"error": {"message": "test"}})),
    )
    try:
        with pytest.raises(ModelCallError):
            model([{"role": "user", "content": "test"}])
    finally:
        model.close()
    path = tmp_path / "events.jsonl"
    events = [json.loads(line) for line in path.read_text().splitlines()]
    # 合成非canonical原始JSON，不能以重新序列化的body代替byte hash。
    raw_path = tmp_path / events[0]["raw_body_ref"]
    raw = json.dumps(events[0]["body"], indent=3, ensure_ascii=True).encode()
    raw_path.write_bytes(raw)
    events[0]["raw_body_sha256"] = sha256_bytes(raw)
    if not terminal:
        events = events[:1]
    path.write_text("".join(json.dumps(e) + "\n" for e in events))
    return publish_episode(tmp_path)


def test_raw_roundtrip_http_failure_and_tampering(tmp_path, monkeypatch):
    episode = make_run(tmp_path, monkeypatch)
    assert episode.status == "error" and episode.integrity.status == "valid"
    assert read_back(tmp_path).integrity.status == "valid"
    request = episode.request_evidence[0]
    assert request.usage is None and request.cost_usd is None
    (tmp_path / request.raw_body.path).write_bytes(b"{}")
    assert read_back(tmp_path).integrity.status == "integrity_error"


def test_missing_terminal_and_path_escape(tmp_path, monkeypatch):
    episode = make_run(tmp_path, monkeypatch, terminal=False)
    assert episode.integrity.status == "unverified"
    data = episode.model_dump()
    data["artifact_manifest"][0]["path"] = "../escape"
    write_json(tmp_path / "episode.json", data)
    assert read_back(tmp_path).integrity.status == "integrity_error"


@pytest.mark.parametrize("field", ["status", "code", "latency", "usage", "step"])
def test_summary_and_terminal_tamper_are_integrity_errors(tmp_path, monkeypatch, field):
    episode = make_run(tmp_path, monkeypatch)
    data = episode.model_dump()
    if field == "status":
        data["status"] = "succeeded"
    elif field == "code":
        data["code"]["commit"] = "different"
    elif field == "latency":
        data["request_evidence"][0]["latency_seconds"] = 1
    elif field == "usage":
        data["request_evidence"][0]["usage"] = {"prompt_tokens": 0}
    else:
        data["request_evidence"][0]["step_id"] = 8
    write_json(tmp_path / "episode.json", data)
    assert read_back(tmp_path).integrity.status == "integrity_error"


def test_missing_artifact_and_incomplete_worker_are_unverified(tmp_path, monkeypatch):
    episode = make_run(tmp_path, monkeypatch)
    (tmp_path / episode.request_evidence[0].raw_body.path).unlink()
    assert read_back(tmp_path).integrity.status == "unverified"
    (tmp_path / "worker-result.json").write_text("{")
    assert publish_episode(tmp_path).integrity.status == "unverified"


def test_catalog_authority_matches_explicit_cli_configs():
    from web_agent_governance.evidence.store import catalog

    files = {
        "confirm-baseline": "smoke.json",
        "confirm-k-off": "smoke-k-off.json",
        "confirm-k-on": "smoke-k-on.json",
    }
    for preset in catalog().presets:
        config_path = ROOT / "configs" / files[preset.preset_id]
        config = SmokeConfig.model_validate_json(config_path.read_bytes())
        # CLI输入路径相对configs；冻结preset使用run内snapshot，其余内容相同。
        expected = (
            config.model_copy(
                update={
                    "knowledge": config.knowledge.model_copy(
                        update={"path": "knowledge-snapshot.json"}
                    )
                }
            )
            if config.knowledge.path
            else config
        )
        assert preset.config == expected
        if config.knowledge.path:
            assert load_knowledge(config_path.parent / config.knowledge.path) == preset.knowledge
        else:
            assert preset.knowledge is None
