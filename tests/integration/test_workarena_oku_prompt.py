"""锁定GenericAgent实际提示与裁剪后请求的研究OKU off/on，无付费调用。"""

import json
import os
from copy import deepcopy

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("WKG_TEST_RUNTIME") != "1", reason="Runtime opt in")


def test_workarena_scope_uses_same_native_agent_and_actual_exposure(tmp_path, monkeypatch):
    from test_tracing_agent import build, observation

    from web_agent_governance import knowledge
    from web_agent_governance.contracts import KnowledgeVersion
    from web_agent_governance.evidence.export import sha256_bytes

    text = "Match the requested sorting field to its exact visible column label."
    version = KnowledgeVersion(
        oku_id="asset-sort-field-identity",
        version=1,
        purpose="workarena_oku_replay",
        scope_task="workarena.servicenow.sort-asset-list",
        content=text,
        content_sha256=sha256_bytes(text.encode()),
    )
    monkeypatch.setattr(knowledge, "load_knowledge", lambda path: version)
    for enabled in (False, True):
        agent, model, captured, args = build(
            tmp_path / str(enabled),
            monkeypatch,
            True,
            ["<action>click('5')</action>"],
            selected=enabled,
        )
        obs = observation()
        obs["goal_object"] = [
            {"type": "text", "text": 'Sort the "assets" list by Asset tag descending.'}
        ]
        try:
            assert agent.get_action(deepcopy(obs))[0] == "click('5')"
            prepared = [
                json.loads(line)
                for line in model.events_path.read_text().splitlines()
                if json.loads(line)["event"] == "http_request_prepared"
            ]
            assert len(prepared) == 1 and captured
            exposure = prepared[0]["exposure"]
            assert exposure["prepared_presence"] == ("full" if enabled else "absent")
            assert exposure["exposed"] is enabled
            assert args.snapshot == version.model_dump()
        finally:
            model.close()
