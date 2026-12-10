"""固定自有偏好候选、私有审计与失败关闭边界；全部使用离线替身。"""

import json

import pytest
from test_workarena_resources import ID, SECRET, Transport, ledger_control
from test_workarena_resources import config as config

from web_agent_governance.evidence.export import public_artifact
from web_agent_governance.runtime import workarena

EMPTY = (200, {"result": []})
ABSENT = (404, {})


def pref(index=1, user=ID):
    return {"sys_id": f"{index:032x}", "user": user}


def rows(value):
    return (200, {"result": value})


def verify_empty():
    return [ABSENT, EMPTY, EMPTY] * 2


def execute(config, tmp_path, answers, **kwargs):
    ledger, control = ledger_control("own_user_recorded")
    transport = Transport(answers)
    audit = tmp_path / "private/cleanup-actions.json"
    result = workarena.cleanup_resources(
        config, ledger, control, transport, audit_path=audit, **kwargs
    )
    return result, transport, audit


def deletes(transport):
    return [call for call in transport.calls if call[0] == "DELETE"]


def test_two_owned_preferences_fixed_candidates_and_private_audit(config, tmp_path):
    first, second = pref(), pref(2)
    result, transport, audit = execute(
        config,
        tmp_path,
        [
            ABSENT,
            EMPTY,
            rows([first, second]),
            rows(first),
            EMPTY,
            (204, {}),
            rows(second),
            EMPTY,
            (204, {}),
        ]
        + verify_empty(),
    )
    assert result["status"] == "resource_cleanup_confirmed"
    assert len(deletes(transport)) == 2
    data = json.loads(audit.read_bytes())
    assert [a["state"] for a in data["actions"]] == ["deleted", "deleted"]
    assert len(data["actions"]) == 2
    assert all(len(a["record_sha256"]) == 64 for a in data["actions"])
    assert not public_artifact(audit)
    assert audit.stat().st_mode & 0o777 == 0o600
    assert SECRET not in audit.read_text() and ID not in audit.read_text()
    assert first["sys_id"] not in audit.read_text()
    query = transport.calls[2][2]["params"]
    assert query["sysparm_limit"] == "9" and query["sysparm_fields"] == "sys_id,user"
    assert query["sysparm_display_value"] == "false"
    assert all(0 < n <= 10 for call in transport.calls for n in call[2]["timeout"])


@pytest.mark.parametrize(
    "invalid",
    [
        [pref(user="b" * 32)],
        [pref(), pref()],
        [pref()] * 9,
        [pref(i) for i in range(1, 8)] + [{"sys_id": "invalid", "user": ID}],
        [{"sys_id": "1" * 32}],
        [{"sys_id": "1" * 32, "user": {"value": ID}}],
        [{"sys_id": "1" * 32, "user": ID, "extra": SECRET}],
        {},
        None,
    ],
)
def test_all_candidates_validated_before_first_delete(config, tmp_path, invalid):
    result, transport, audit = execute(config, tmp_path, [ABSENT, EMPTY, rows(invalid)])
    assert result["status"] == "remote_cleanup_unknown"
    assert not deletes(transport) and not audit.exists()
    assert SECRET not in json.dumps(result)


def test_roles_residual_refuses_before_preferences(config, tmp_path):
    result, transport, audit = execute(config, tmp_path, [ABSENT, rows([{"sys_id": ID}])])
    assert result["status"] == "remote_cleanup_unknown"
    assert len(transport.calls) == 2 and not deletes(transport) and not audit.exists()


@pytest.mark.parametrize("failure", [rows(pref(user="b" * 32)), RuntimeError(SECRET)])
def test_identity_change_or_recheck_failure_unknown(config, tmp_path, failure):
    result, transport, audit = execute(config, tmp_path, [ABSENT, EMPTY, rows([pref()]), failure])
    assert result["status"] == "remote_cleanup_unknown" and not deletes(transport)
    assert json.loads(audit.read_bytes())["actions"][0]["state"] == "failed"
    assert SECRET not in audit.read_text()


def test_disappeared_candidate_skips_without_replenishing(config, tmp_path):
    result, transport, audit = execute(
        config, tmp_path, [ABSENT, EMPTY, rows([pref()]), ABSENT] + verify_empty()
    )
    assert result["status"] == "resource_cleanup_confirmed" and not deletes(transport)
    assert json.loads(audit.read_bytes())["actions"][0]["state"] == "already_absent"


def test_eight_deletes_limit_and_late_ninth_never_deleted(config, tmp_path):
    candidates = [pref(i) for i in range(1, 9)]
    answers = [ABSENT, EMPTY, rows(candidates)]
    for candidate in candidates:
        answers += [rows(candidate), EMPTY, (204, {})]
    answers += [ABSENT, EMPTY, rows([pref(9)])]
    result, transport, audit = execute(config, tmp_path, answers)
    assert result["status"] == "remote_cleanup_unknown" and len(deletes(transport)) == 8
    assert len(json.loads(audit.read_bytes())["actions"]) == 8


def test_partial_delete_stops_without_retry(config, tmp_path):
    result, transport, audit = execute(
        config,
        tmp_path,
        [
            ABSENT,
            EMPTY,
            rows([pref(), pref(2)]),
            rows(pref()),
            EMPTY,
            (204, {}),
            rows(pref(2)),
            EMPTY,
            (500, {"error": SECRET}),
        ],
    )
    assert result["status"] == "remote_cleanup_unknown" and len(deletes(transport)) == 2
    assert [a["state"] for a in json.loads(audit.read_bytes())["actions"]] == ["deleted", "failed"]
    assert SECRET not in audit.read_text()


@pytest.mark.parametrize("write_failure", [1, 2])
def test_intent_failure_prevents_delete_result_failure_unknown(
    config, tmp_path, monkeypatch, write_failure
):
    original = workarena.private_write
    writes = 0

    def fail(path, data):
        nonlocal writes
        writes += 1
        if writes == write_failure:
            raise OSError(SECRET)
        original(path, data)

    monkeypatch.setattr(workarena, "private_write", fail)
    result, transport, audit = execute(
        config,
        tmp_path,
        [ABSENT, EMPTY, rows([pref()]), rows(pref()), EMPTY, (204, {})] + verify_empty(),
    )
    assert result["status"] == "remote_cleanup_unknown"
    assert len(deletes(transport)) == write_failure - 1
    assert SECRET not in json.dumps(result)
    if audit.exists():
        assert SECRET not in audit.read_text()


def test_direct_call_no_audit_allows_empty_but_refuses_new_delete(config):
    ledger, control = ledger_control("own_user_recorded")
    for candidates in ([], [pref()]):
        transport = Transport([ABSENT, EMPTY, rows(candidates)] + verify_empty())
        result = workarena.cleanup_resources(config, ledger, control, transport)
        expected = "remote_cleanup_unknown" if candidates else "resource_cleanup_confirmed"
        assert result["status"] == expected and not deletes(transport)


def test_existing_audit_cannot_reset_allowance(config, tmp_path):
    audit = tmp_path / "private/cleanup-actions.json"
    audit.parent.mkdir()
    audit.write_bytes(b"original")
    result, transport, _ = execute(config, tmp_path, [ABSENT, EMPTY, rows([pref()])])
    assert result["status"] == "remote_cleanup_unknown" and not deletes(transport)
    assert audit.read_bytes() == b"original"


def test_deadline_exhausted_never_requests_and_404_is_exact(monkeypatch):
    transport = Transport([])
    monkeypatch.setattr(workarena.time, "monotonic", lambda: 5)
    with pytest.raises(workarena.WorkArenaError, match="deadline"):
        workarena.bounded_request(
            workarena.APPROVED_HOST,
            ("u", SECRET),
            "GET",
            "sys_user",
            transport=transport,
            deadline=5,
        )
    assert not transport.calls
    for path in ("sys_user_preference", "sys_user_has_role/" + ID):
        with pytest.raises(workarena.WorkArenaError):
            workarena.bounded_request(
                workarena.APPROVED_HOST, ("u", SECRET), "GET", path, transport=Transport([ABSENT])
            )


def test_second_confirmation_failure_unknown(config, tmp_path):
    result, transport, _ = execute(
        config,
        tmp_path,
        [ABSENT, EMPTY, EMPTY] + verify_empty()[:3] + [ABSENT, EMPTY, RuntimeError(SECRET)],
    )
    assert result["status"] == "remote_cleanup_unknown" and not deletes(transport)


def test_role_appears_before_delete_refuses(config, tmp_path):
    result, transport, audit = execute(
        config,
        tmp_path,
        [ABSENT, EMPTY, rows([pref()]), rows(pref()), rows([{"sys_id": ID}])],
    )
    assert result["status"] == "remote_cleanup_unknown" and not deletes(transport)
    assert json.loads(audit.read_bytes())["actions"][0]["state"] == "failed"


def test_remaining_deadline_bounds_request_timeout(monkeypatch):
    monkeypatch.setattr(workarena.time, "monotonic", lambda: 5)
    transport = Transport([ABSENT])
    assert (
        workarena.bounded_request(
            workarena.APPROVED_HOST,
            ("u", SECRET),
            "GET",
            "sys_user_preference/" + ID,
            transport=transport,
            deadline=5.2,
        )
        is None
    )
    assert sum(transport.calls[0][2]["timeout"]) <= 0.200001


def test_cleanup_entry_passes_fixed_private_audit_path(config, tmp_path, monkeypatch):
    ledger, control = ledger_control("own_user_recorded")
    ledger_path, control_path = tmp_path / "source.json", tmp_path / "control.json"
    ledger_path.write_text(json.dumps(ledger))
    control_path.write_text(json.dumps(control))
    monkeypatch.setattr(
        workarena,
        "operation",
        lambda _: {
            "ledger_path": str(ledger_path),
            "source_control": str(control_path),
            "source_run_id": ledger["run_id"],
        },
    )
    received = []

    def cleanup(*args, **kwargs):
        received.append(kwargs)
        return {"status": "resource_cleanup_confirmed"}

    monkeypatch.setattr(workarena, "cleanup_resources", cleanup)
    assert workarena.cleanup_entry(tmp_path, config) == 0
    assert received == [
        {"ledger_path": ledger_path, "audit_path": tmp_path / "private/cleanup-actions.json"}
    ]


@pytest.mark.parametrize(
    "answers,confirmed",
    [
        ([ABSENT, EMPTY, EMPTY] + verify_empty(), True),
        ([ABSENT, EMPTY, rows([pref()])], False),
        ([ABSENT, EMPTY, RuntimeError("offline")], False),
    ],
)
def test_existing_audit_read_only_recheck(config, tmp_path, answers, confirmed):
    audit = tmp_path / "private/cleanup-actions.json"
    audit.parent.mkdir()
    audit.write_bytes(b"original")
    result, transport, _ = execute(config, tmp_path, answers)
    assert (result["status"] == "resource_cleanup_confirmed") is confirmed
    if not confirmed:
        assert (
            result["reason"] == "cleanup_audit_used_readback_unresolved_manual_disposition_required"
        )
    assert not deletes(transport)
    assert audit.read_bytes() == b"original"
