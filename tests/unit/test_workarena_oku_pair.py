"""研究purpose、旧边界及不夸大配对证据的必要回归，无远端请求。"""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from web_agent_governance.contracts import KnowledgeVersion, WorkArenaFixedConfig, parse_run_config
from web_agent_governance.evidence.export import (
    publish_episode,
    read_back,
    sha256_bytes,
    write_json,
)
from web_agent_governance.evidence.pair import PairSide, evaluate_pair

GOAL = 'Sort the "assets" list by the following fields:\n - Asset tag (descending)'
CONTENT = "Match the exact requested field to its visible label; do not substitute Class."


def oku():
    return KnowledgeVersion(
        oku_id="asset-sort-field-identity",
        version=1,
        purpose="workarena_oku_replay",
        content=CONTENT,
        content_sha256=sha256_bytes(CONTENT.encode()),
        scope_task="workarena.servicenow.sort-asset-list",
    )


def test_research_config_keeps_legacy_gate_and_hash():
    from web_agent_governance.contracts import fixed_config_sha256

    old = json.loads(Path("configs/workarena-sort.json").read_bytes())
    assert parse_run_config(old).model_dump(mode="json")["fixed_config"] == old["fixed_config"]
    assert fixed_config_sha256(WorkArenaFixedConfig()) == old["fixed_config_sha256"]
    case = WorkArenaFixedConfig(goal=GOAL, sort_fields=("asset_tag",))
    connectivity_check = old | {
        "fixed_config": case.model_dump(mode="json"),
        "fixed_config_sha256": fixed_config_sha256(case),
        "knowledge": {"enabled": False, "path": None},
    }
    connectivity_config = parse_run_config(connectivity_check)
    assert connectivity_config.purpose == "workarena_connectivity"
    assert connectivity_config.fixed_config == case
    assert connectivity_config.source_config_sha256 == old["source_config_sha256"]
    new = old | {
        "purpose": "workarena_oku_replay",
        "fixed_config": case.model_dump(mode="json"),
        "fixed_config_sha256": fixed_config_sha256(case),
        "knowledge": {"enabled": False, "path": "knowledge-snapshot.json"},
    }
    assert parse_run_config(new).purpose == "workarena_oku_replay"
    for change in (
        {"purpose": "workarena_connectivity"},
        {"fixed_config": old["fixed_config"]},
        {"knowledge": {"enabled": False}},
        {"fixed_config_sha256": "0" * 64},
    ):
        with pytest.raises(ValidationError):
            parse_run_config(new | change)
    with pytest.raises(ValidationError):
        WorkArenaFixedConfig(goal=GOAL)
    for change in ({"scope_task": "wkg.click-confirm"}, {"purpose": "engineering_smoke"}):
        with pytest.raises(ValidationError):
            KnowledgeVersion.model_validate(oku().model_dump() | change)


def test_real_v2_research_snapshot_readback_and_scope_tampering(tmp_path):
    from test_workarena_contracts import make_workarena_run

    from web_agent_governance.contracts import fixed_config_sha256

    root = tmp_path / "own"
    make_workarena_run(root)
    cfg = json.loads((root / "resolved_config.json").read_bytes())
    case = WorkArenaFixedConfig(goal=GOAL, sort_fields=("asset_tag",))
    cfg.update(
        purpose="workarena_oku_replay",
        fixed_config=case.model_dump(mode="json"),
        fixed_config_sha256=fixed_config_sha256(case),
        knowledge={"enabled": True, "path": "knowledge-snapshot.json"},
    )
    source = root / "frozen-sources/task.json"
    source.write_text(json.dumps([case.model_dump(mode="json")]))
    cfg["source_config_sha256"] = sha256_bytes(source.read_bytes())
    write_json(root / "resolved_config.json", cfg)
    compat = json.loads((root / "compatibility.json").read_bytes())
    compat["purpose"] = cfg["purpose"]
    write_json(root / "compatibility.json", compat)
    env = json.loads((root / "environment-evidence.json").read_bytes())
    env.update(
        fixed_config=cfg["fixed_config"],
        fixed_config_sha256=cfg["fixed_config_sha256"],
        source_config_sha256=cfg["source_config_sha256"],
    )
    env["source_files"]["task_config"]["sha256"] = cfg["source_config_sha256"]
    write_json(root / "environment-evidence.json", env)
    write_json(root / "knowledge-snapshot.json", oku().model_dump(mode="json"))
    episode = publish_episode(root)
    assert episode.purpose == "workarena_oku_replay" and episode.integrity.status == "valid"
    assert episode.knowledge_selection.injected and episode.knowledge_snapshot
    (root / "knowledge-snapshot.json").write_text("{}")
    assert read_back(root).integrity.status == "integrity_error"


def side(name="control", **changes):
    from web_agent_governance.contracts import Evaluation

    data = dict(
        run_id=name,
        episode_sha256="a" * 64,
        config_sha256="b" * 64,
        snapshot_sha256="c" * 64,
        configuration_sha256="d" * 64,
        code_sha256="e" * 64,
        agent_configuration_sha256="e" * 64,
        upstream_identity_sha256="f" * 64,
        resources_confirmed=True,
        setup_confirmed=True,
        initially_unsolved=True,
        integrity_valid=True,
        status="succeeded",
        evaluation=Evaluation(reward=1, terminated=True, truncated=False, steps=1),
        actual_requests=1,
        exposure_confirmed=True,
        normal_native_end=True,
        state_sha256="f" * 64,
        state_truncated=False,
        initial_sort=["asset_tag", "asc"],
        observed_model_ids=["claude-haiku-5-5"],
    )
    return PairSide(**(data | changes))


@pytest.mark.parametrize("failure", [None, "exposure", "state", "error", "missing"])
def test_matching_observations_never_become_causal_claim(monkeypatch, failure):
    from web_agent_governance.evidence import pair

    control = side()
    treatment = side("treatment")
    if failure == "exposure":
        treatment = side("treatment", exposure_confirmed=False)
    if failure == "state":
        treatment = side("treatment", state_truncated=True)
    if failure == "error":
        treatment = side("treatment", status="error", normal_native_end=False)
    monkeypatch.setattr(pair, "_side", lambda p, enabled: treatment if enabled else control)
    result = evaluate_pair(Path("control"), None if failure == "missing" else Path("treatment"))
    assert result.eligible_for_description is (failure is None)
    assert result.causal_effect == "unknown" and result.causal_isolation == "unverified"
    assert result.governance_state == ("RESIDUAL" if failure == "error" else "WATCH")
