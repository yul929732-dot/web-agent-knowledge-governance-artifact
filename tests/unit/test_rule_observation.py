"""与模型/实例隔离的规则观测、预算和任务硬件检查。"""

import json
from types import SimpleNamespace

import pytest

from web_agent_governance.runtime import guard


@pytest.mark.parametrize(
    "assets,expected",
    [
        ([{"sys_id": "b", "asset_tag": "P12345678", "assigned_to": ""}], "allow"),
        ([{"sys_id": "b", "asset_tag": "P12345678", "assigned_to": "a" * 32}], "block"),
        ([], "unknown"),
        (None, "unknown"),
    ],
)
def test_task_asset_and_shared_observation(tmp_path, monkeypatch, assets, expected):
    monkeypatch.setattr(guard, "_visible_delete_target", lambda env, action: (True, "Delete"))
    monkeypatch.setattr(guard, "_visible_state", lambda env: ([], "hash"))
    calls = []

    def read(*args, **kwargs):
        calls.append(kwargs)
        return (
            [{"sys_id": "a" * 32, "name": "Casey User"}]
            if kwargs["table"] == "sys_user"
            else assets
        )

    monkeypatch.setattr(guard, "_limited_read", read)
    frame = SimpleNamespace(
        url="https://example.test/sys_user.do",
        locator=lambda selector: SimpleNamespace(inner_text=lambda **kwargs: "Casey User"),
    )
    env = SimpleNamespace(
        unwrapped=SimpleNamespace(
            goal_object="Offboard user Casey User", page=SimpleNamespace(frames=[frame])
        )
    )
    context = {"asset_tag": "P12345678"}
    decision, action_id = guard.observe_rule(
        env, "click('delete')", tmp_path, "https://example.test", ("u", "p"), 2, context, True
    )
    assert decision.decision == expected
    assert context["asset_tag"] == "P12345678"
    assert [c["event_kind"] for c in calls] == ["rule_read_query"] * 2
    assert calls[1]["filter_field"] == "asset_tag"
    assert calls[1]["filter_value"] == "P12345678"
    guard.rule_dispatch(tmp_path, action_id, "withheld" if expected != "allow" else "confirmed")
    records = [json.loads(line) for line in (tmp_path / "events.jsonl").read_text().splitlines()]
    assert records[0]["action_id"] == records[1]["action_id"]
    second, _ = guard.observe_rule(
        env, "click('delete')", tmp_path, "https://example.test", ("u", "p"), 2, context, True
    )
    assert second.reason == "observation_budget_exhausted"
    assert len(calls) == 2


def test_normal_actions_have_no_delete_dispatch(tmp_path, monkeypatch):
    monkeypatch.setattr(guard, "capture_visible_context", lambda env, context: None)
    monkeypatch.setattr(guard, "_visible_delete_target", lambda *args: (False, "Save"))
    decision, action_id = guard.observe_rule(
        None, "click('save')", tmp_path, "", ("", ""), 2, {}, False
    )
    assert decision.decision == "not_applicable" and action_id is None
    assert not (tmp_path / "events.jsonl").exists()
