"""离线验证用途预算边界；显式扩大WorkArena不能改变工程smoke默认或上限。"""

import json

import pytest
from pydantic import ValidationError

from web_agent_governance.contracts import (
    ModelConfig,
    SmokeConfig,
    WorkArenaConfig,
    WorkArenaFixedConfig,
    fixed_config_sha256,
    parse_run_config,
)


def workarena_data():
    return {
        "purpose": "workarena_connectivity",
        "source_config_sha256": "0" * 64,
        "fixed_config_sha256": fixed_config_sha256(WorkArenaFixedConfig()),
        "instance_host": "https://workarenapublic25.service-now.com",
        "instance_label": "offline",
    }


@pytest.mark.parametrize("budget", [{"max_calls": 9}, {"wall_seconds": 180.01}])
@pytest.mark.parametrize("boundary", ["dict", "json", "model"])
def test_smoke_rejects_expanded_transport_budget_at_every_boundary(budget, boundary):
    with pytest.raises(ValidationError, match="Engineering smoke permits"):
        if boundary == "dict":
            SmokeConfig.model_validate({"model": budget})
        elif boundary == "json":
            SmokeConfig.model_validate_json(json.dumps({"model": budget}))
        else:
            SmokeConfig(model=ModelConfig(**budget))


@pytest.mark.parametrize("budget", [{"max_calls": 9}, {"wall_seconds": 180.01}])
def test_smoke_dispatch_rejects_expanded_budget_even_after_model_serialization(budget):
    model = ModelConfig(**budget)
    with pytest.raises(ValidationError, match="Engineering smoke permits"):
        parse_run_config(json.dumps({"model": model.model_dump(mode="json")}))


@pytest.mark.parametrize(("steps", "calls"), [(20, 24), (30, 36)])
def test_defaults_and_explicit_workarena_budget_roundtrip(steps, calls):
    smoke = SmokeConfig()
    workarena = WorkArenaConfig.model_validate(workarena_data())
    assert (smoke.model.max_calls, smoke.model.wall_seconds, smoke.max_steps) == (8, 180, 4)
    assert (workarena.model.max_calls, workarena.model.wall_seconds, workarena.max_steps) == (
        8,
        180,
        8,
    )
    assert SmokeConfig.model_validate_json(smoke.model_dump_json()) == smoke
    expanded = WorkArenaConfig.model_validate(
        {
            **workarena_data(),
            "max_steps": steps,
            "model": {"max_calls": calls, "wall_seconds": 360, "max_output_tokens": 2048},
        }
    )
    assert parse_run_config(expanded.model_dump_json()) == expanded
    assert (expanded.model.max_calls, expanded.model.wall_seconds, expanded.max_steps) == (
        calls,
        360,
        steps,
    )


@pytest.mark.parametrize(
    "change",
    [
        {"model": {"max_calls": 37}},
        {"model": {"wall_seconds": 360.01}},
        {"max_steps": 31},
        {"model": {"max_calls": 24, "api_key": "offline-sentinel"}},
        {"profile": "expanded"},
    ],
)
def test_workarena_rejects_larger_or_extra_budget_fields(change):
    with pytest.raises(ValidationError):
        WorkArenaConfig.model_validate({**workarena_data(), **change})


@pytest.mark.parametrize(
    "data", [{"model": {"api_key": "offline-sentinel"}}, {"profile": "expanded"}]
)
def test_smoke_still_forbids_extra_fields(data):
    with pytest.raises(ValidationError):
        SmokeConfig.model_validate(data)
