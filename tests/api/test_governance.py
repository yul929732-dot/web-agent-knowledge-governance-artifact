"""治理接口离线工程验收；合成候选不作为WorkArena收益或Golden Case证据。"""

import concurrent.futures
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from web_agent_governance.api.app import create_app
from web_agent_governance.contracts import KnowledgeVersion
from web_agent_governance.diagnosis_contracts import KnowledgeIdentity
from web_agent_governance.evidence.export import sha256_bytes
from web_agent_governance.evidence.governance import (
    create_candidate,
    decide,
    get_candidate,
    get_version,
    read_active,
    register_version,
)
from web_agent_governance.evidence.governance_contracts import CandidateCreate, DecisionCreate
from web_agent_governance.evidence.pair_index import get_pair, import_pair
from web_agent_governance.evidence.store import SCHEMA_VERSION, Store, StoreError


def knowledge(content="Offline baseline.", *, version=1, oku_id="offline-confirm", research=False):
    return KnowledgeVersion(
        oku_id=oku_id,
        version=version,
        content=content,
        content_sha256=sha256_bytes(content.encode()),
        purpose="workarena_oku_replay" if research else "engineering_smoke",
        scope_task="workarena.servicenow.sort-asset-list" if research else "wkg.click-confirm",
    )


def proposal(source, content="Offline revised instruction.", pair_id=None):
    return CandidateCreate.model_validate(
        {
            "draft": {
                "source": KnowledgeIdentity.from_version(source).model_dump(),
                "scope_task": source.scope_task,
                "target_content": content,
                "target_content_sha256": sha256_bytes(content.encode()),
                "rationales": [
                    {
                        "sentence_index": 0,
                        "reason_code": "offline_engineering_fixture",
                        "rationale": "Synthetic instruction to verify storage mechanics only.",
                        "evidence": [{"side": "treatment", "request_call_id": 1}],
                    }
                ],
            },
            "pair_id": pair_id,
        }
    )


def decision(action, operation_id, revision, *, candidate=None, target=None):
    return DecisionCreate(
        operation_id=operation_id,
        action=action,
        actor="offline-human-fixture",
        reason="Explicit offline engineering acceptance decision.",
        expected_revision=revision,
        candidate_id=candidate,
        target_version=target,
        basis={
            "initialize": "baseline_selection",
            "activate": "engineering_only",
            "reject": "withhold",
            "rollback": "restore",
        }[action],
    )


def baseline(store, source=None):
    source = source or knowledge()
    register_version(store, source)
    decide(store, source.oku_id, decision("initialize", "init", 0, target=source.version))
    return source


def api(store):
    return TestClient(create_app(store.root), base_url="http://localhost:8000")


def post_decision(client, oku_id, request):
    return client.post(
        f"/api/v1/knowledge/{oku_id}/decisions", json=request.model_dump(mode="json")
    )


def counts(store):
    with store.connect() as db:
        return tuple(
            db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in (
                "knowledge_versions",
                "knowledge_candidates",
                "knowledge_decisions",
                "knowledge_active",
            )
        )


def test_version_candidate_reject_activate_rollback_restart_and_historical_files(tmp_path):
    store = Store(tmp_path / "data")
    client = api(store)
    source = knowledge()
    saved = client.post("/api/v1/knowledge/versions", json=source.model_dump()).json()
    assert saved["knowledge"] == source.model_dump()
    assert client.get(f"/api/v1/knowledge/{source.oku_id}/active").status_code == 404
    init = decision("initialize", "init", 0, target=1)
    assert post_decision(client, source.oku_id, init).status_code == 200
    original = read_active(store, source.oku_id)
    # 历史文件是明确标记的工程样例；不运行浏览器或调用模型。
    historical = tmp_path / "historical-engineering-fixture"
    historical.mkdir()
    for name, data in {
        "knowledge-snapshot.json": source.model_dump(),
        "resolved_config.json": {
            "purpose": "engineering_smoke",
            "knowledge": {"path": "knowledge-snapshot.json"},
        },
        "episode.json": {
            "fixture_only": True,
            "knowledge_snapshot": {
                "path": "knowledge-snapshot.json",
                "sha256": sha256_bytes(json.dumps(source.model_dump()).encode()),
            },
        },
    }.items():
        (historical / name).write_text(json.dumps(data), encoding="utf-8")
    frozen = {p.name: p.read_bytes() for p in historical.iterdir()}
    rejected = client.post("/api/v1/candidates", json=proposal(source).model_dump()).json()
    assert rejected["status"] == "pending" and rejected["target_version"] is None
    reject = decision("reject", "deny", 1, candidate=rejected["candidate_id"])
    assert post_decision(client, source.oku_id, reject).status_code == 200
    assert read_active(store, source.oku_id) == original
    assert (
        client.get(f"/api/v1/candidates/{rejected['candidate_id']}").json()["status"] == "rejected"
    )
    # 相同草稿重提返回原状态，不重开已否决候选。
    assert (
        client.post("/api/v1/candidates", json=proposal(source).model_dump()).json()["status"]
        == "rejected"
    )
    revised = proposal(source, "Different offline revision.")
    candidate = create_candidate(store, revised)
    activate = decision("activate", "enable", 1, candidate=candidate.candidate_id)
    receipt = post_decision(client, source.oku_id, activate).json()
    assert receipt["selected_version"] == 2 and receipt["resulting_revision"] == 2
    selected = read_active(Store(store.root), source.oku_id)
    assert selected.knowledge.content == revised.draft.target_content
    assert selected.pointer.version == 2 and selected.decision.decision_id == "enable"
    assert selected.pointer.content_sha256 == revised.draft.target_content_sha256
    assert get_candidate(store, candidate.candidate_id).proposal.draft.status == "draft_unvalidated"
    rollback = decision("rollback", "restore", 2, target=1)
    assert post_decision(client, source.oku_id, rollback).json()["resulting_revision"] == 3
    restored = read_active(store, source.oku_id)
    assert restored.knowledge == source and restored.pointer.revision == 3
    assert restored.decision.request.action == "rollback"
    assert get_version(store, source.oku_id, 2).knowledge == selected.knowledge
    assert frozen == {p.name: p.read_bytes() for p in historical.iterdir()}
    assert post_decision(client, source.oku_id, activate).json() == receipt
    assert read_active(store, source.oku_id) == restored
    assert counts(store) == (2, 2, 4, 1)
    history = client.get(f"/api/v1/knowledge/{source.oku_id}/decisions").json()["items"]
    assert [d["request"]["action"] for d in history] == [
        "initialize",
        "reject",
        "activate",
        "rollback",
    ]
    assert [d["selected_version"] for d in history] == [1, 1, 2, 1]
    assert get_version(store, source.oku_id, 1).model_dump() == saved


def test_version_immutability_scope_hash_and_idempotent_creation(tmp_path):
    store = Store(tmp_path)
    source = knowledge()
    saved = register_version(store, source)
    assert register_version(store, source) == saved
    client = api(store)
    conflict = client.post(
        "/api/v1/knowledge/versions", json=knowledge("Changed baseline.").model_dump()
    )
    assert conflict.status_code == 409 and conflict.json()["code"] == "immutable_version_conflict"
    scope = client.post(
        "/api/v1/knowledge/versions", json=knowledge(version=2, research=True).model_dump()
    )
    assert scope.json()["code"] == "knowledge_scope_conflict"
    invalid = source.model_dump() | {"content_sha256": "0" * 64}
    assert client.post("/api/v1/knowledge/versions", json=invalid).status_code == 422
    assert get_version(store, source.oku_id, 1) == saved
    assert counts(store) == (1, 0, 0, 0)


@pytest.mark.parametrize(
    "mutation,code",
    [
        ({"version": 99}, "version_not_found"),
        ({"content_sha256": "0" * 64}, "source_version_mismatch"),
    ],
)
def test_invalid_source_rejected_atomically(tmp_path, mutation, code):
    store = Store(tmp_path)
    source = baseline(store)
    request = proposal(source).model_dump()
    request["draft"]["source"].update(mutation)
    before = counts(store)
    response = api(store).post("/api/v1/candidates", json=request)
    assert response.json()["code"] == code
    assert counts(store) == before


def test_duplicate_operations_payload_conflicts_and_terminal_candidate(tmp_path):
    store = Store(tmp_path)
    source = baseline(store)
    candidate = create_candidate(store, proposal(source))
    request = decision("reject", "reject-once", 1, candidate=candidate.candidate_id)
    receipt = decide(store, source.oku_id, request)
    assert decide(store, source.oku_id, request) == receipt
    with pytest.raises(StoreError) as error:
        decide(store, source.oku_id, request.model_copy(update={"reason": "Different reason"}))
    assert error.value.code == "operation_id_conflict"
    with pytest.raises(StoreError) as error:
        decide(
            store,
            source.oku_id,
            decision("activate", "new-id", 1, candidate=candidate.candidate_id),
        )
    assert error.value.code == "candidate_already_decided"
    with pytest.raises(StoreError) as error:
        decide(store, "another-identity", request)
    assert error.value.code == "operation_id_conflict"
    assert counts(store) == (1, 1, 2, 1)


def test_concurrent_duplicate_decisions_and_stale_writers(tmp_path):
    store = Store(tmp_path)
    source = baseline(store)
    candidate = create_candidate(store, proposal(source))
    request = decision("activate", "same-operation", 1, candidate=candidate.candidate_id)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        receipts = list(
            pool.map(lambda _: decide(Store(tmp_path), source.oku_id, request), range(8))
        )
    assert all(item == receipts[0] for item in receipts)
    assert counts(store) == (2, 1, 2, 1)
    current = read_active(store, source.oku_id).knowledge
    candidates = [
        create_candidate(store, proposal(current, f"Concurrent offline revision {i}."))
        for i in range(2)
    ]

    def activate(index):
        try:
            return decide(
                Store(tmp_path),
                source.oku_id,
                decision(
                    "activate", f"concurrent-{index}", 2, candidate=candidates[index].candidate_id
                ),
            )
        except StoreError as error:
            return error.code

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(activate, range(2)))
    assert sum(isinstance(item, str) and item == "stale_active_revision" for item in results) == 1
    assert counts(store) == (3, 3, 3, 1)
    selected = read_active(store, source.oku_id)
    assert selected.pointer.revision == 3 and selected.knowledge.version == 3


def test_stale_candidate_and_unused_rollback_target_do_not_change_active(tmp_path):
    store = Store(tmp_path)
    source = baseline(store)
    first = create_candidate(store, proposal(source))
    stale = create_candidate(store, proposal(source, "Second candidate based on v1."))
    decide(store, source.oku_id, decision("activate", "enable", 1, candidate=first.candidate_id))
    before = read_active(store, source.oku_id)
    with pytest.raises(StoreError) as error:
        decide(
            store,
            source.oku_id,
            decision("activate", "stale-source", 2, candidate=stale.candidate_id),
        )
    assert error.value.code == "stale_candidate_source"
    register_version(store, knowledge("Registered but never selected.", version=3))
    for target, code in [
        (3, "rollback_target_not_used"),
        (2, "already_active"),
        (99, "version_not_found"),
    ]:
        with pytest.raises(StoreError) as error:
            decide(
                store, source.oku_id, decision("rollback", f"rollback-{target}", 2, target=target)
            )
        assert error.value.code == code
    assert read_active(store, source.oku_id) == before
    assert counts(store) == (3, 2, 2, 1)


def test_readers_observe_consistent_selection_during_rollbacks(tmp_path):
    store = Store(tmp_path)
    source = baseline(store)
    candidate = create_candidate(store, proposal(source))
    decide(
        store, source.oku_id, decision("activate", "enable", 1, candidate=candidate.candidate_id)
    )

    def writer():
        for index in range(12):
            decide(
                store,
                source.oku_id,
                decision(
                    "rollback", f"restore-{index}", index + 2, target=1 if index % 2 == 0 else 2
                ),
            )

    def reader():
        for _ in range(30):
            snapshot = read_active(Store(tmp_path), source.oku_id)
            assert snapshot.pointer.version == snapshot.knowledge.version
            assert snapshot.pointer.revision == snapshot.decision.resulting_revision
            assert snapshot.pointer.content_sha256 == snapshot.knowledge.content_sha256

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(writer), pool.submit(reader), pool.submit(reader)]
        for future in futures:
            future.result()
    assert read_active(store, source.oku_id).pointer.revision == 14


def test_failed_write_rolls_back_version_decision_and_pointer_together(tmp_path, monkeypatch):
    from web_agent_governance.evidence import governance

    store = Store(tmp_path)
    source = baseline(store)
    candidate = create_candidate(store, proposal(source))
    before = read_active(store, source.oku_id)
    original_active = governance._active
    calls = 0

    def fail_after_insertion(db, oku_id):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise StoreError("injected_write_failure", "Offline transaction failure fixture")
        return original_active(db, oku_id)

    monkeypatch.setattr(governance, "_active", fail_after_insertion)
    with pytest.raises(StoreError) as error:
        decide(
            store,
            source.oku_id,
            decision("activate", "enable", 1, candidate=candidate.candidate_id),
        )
    assert error.value.code == "injected_write_failure"
    monkeypatch.undo()
    assert counts(store) == (1, 1, 1, 1)
    assert read_active(store, source.oku_id) == before
    assert get_candidate(store, candidate.candidate_id).status == "pending"


def test_watch_pair_never_authorizes_research_activation(tmp_path):
    store = Store(tmp_path)
    pair_id = import_pair(
        store,
        Path("docs/evidence/asset-sort-pair-result.json"),
        Path("docs/evidence/asset-sort-pair-provenance.json"),
    )
    pair_before = get_pair(store, pair_id)
    # 仅为持久化测试创建合成知识，pair_reference_only不声称与真实raw匹配。
    source = baseline(store, knowledge(research=True))
    candidate = create_candidate(store, proposal(source, pair_id=pair_id))
    assert candidate.evidence_status == "pair_reference_only"
    assert candidate.validation_status == "unvalidated"
    response = post_decision(
        api(store),
        source.oku_id,
        decision("activate", "deny-watch", 1, candidate=candidate.candidate_id),
    )
    assert response.status_code == 409 and response.json()["code"] == "research_validation_required"
    assert read_active(store, source.oku_id).knowledge == source
    assert get_pair(store, pair_id) == pair_before
    assert get_candidate(store, candidate.candidate_id).status == "pending"
    decide(
        store,
        source.oku_id,
        decision("reject", "withhold-watch", 1, candidate=candidate.candidate_id),
    )
    assert get_candidate(store, candidate.candidate_id).status == "rejected"
    assert counts(store) == (1, 1, 2, 1)


def test_candidate_pair_and_cross_knowledge_references(tmp_path):
    store = Store(tmp_path)
    source = baseline(store)
    missing = proposal(source).model_dump() | {"pair_id": "pair_" + "0" * 64}
    assert api(store).post("/api/v1/candidates", json=missing).status_code == 404
    pair_id = import_pair(
        store,
        Path("docs/evidence/asset-sort-pair-result.json"),
        Path("docs/evidence/asset-sort-pair-provenance.json"),
    )
    with pytest.raises(StoreError) as error:
        create_candidate(store, proposal(source, pair_id=pair_id))
    assert error.value.code == "pair_scope_mismatch"
    other = knowledge(oku_id="other")
    register_version(store, other)
    candidate = create_candidate(store, proposal(other))
    with pytest.raises(StoreError) as error:
        decide(
            store, source.oku_id, decision("reject", "cross", 1, candidate=candidate.candidate_id)
        )
    assert error.value.code == "candidate_scope_mismatch"
    with pytest.raises(StoreError) as error:
        decide(
            store,
            source.oku_id,
            decision("reject", "missing", 1, candidate="candidate_" + "0" * 64),
        )
    assert error.value.code == "candidate_not_found"


@pytest.mark.parametrize(
    "damage", ["version", "candidate", "decision", "pointer_hash", "pointer_missing", "old_pointer"]
)
def test_corrupt_governance_fails_closed(tmp_path, damage):
    store = Store(tmp_path)
    source = baseline(store)
    candidate = create_candidate(store, proposal(source))
    decide(
        store, source.oku_id, decision("activate", "enable", 1, candidate=candidate.candidate_id)
    )
    with store.connect() as db:
        if damage == "version":
            db.execute("UPDATE knowledge_versions SET knowledge_json='{}' WHERE version=2")
        elif damage == "candidate":
            db.execute("UPDATE knowledge_candidates SET proposal_json='{}'")
        elif damage == "decision":
            db.execute(
                "UPDATE knowledge_decisions SET decision_json='{}' WHERE decision_id='enable'"
            )
        elif damage == "pointer_hash":
            db.execute("UPDATE knowledge_active SET content_sha256=?", ("0" * 64,))
        elif damage == "pointer_missing":
            db.execute("DELETE FROM knowledge_active")
        else:
            db.execute("UPDATE knowledge_active SET version=1,revision=1,decision_id='init'")
    response = api(store).get(
        f"/api/v1/candidates/{candidate.candidate_id}"
        if damage == "candidate"
        else f"/api/v1/knowledge/{source.oku_id}/active"
    )
    assert response.status_code == 409 and response.json()["code"] == "governance_integrity_error"
    assert str(tmp_path) not in response.text


def test_activated_candidate_checks_historical_target_after_rollback(tmp_path):
    store = Store(tmp_path)
    source = baseline(store)
    candidate = create_candidate(store, proposal(source))
    decide(
        store, source.oku_id, decision("activate", "enable", 1, candidate=candidate.candidate_id)
    )
    decide(store, source.oku_id, decision("rollback", "restore", 2, target=1))
    with store.connect() as db:
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("DELETE FROM knowledge_versions WHERE version=2")
        db.execute("UPDATE knowledge_versions SET knowledge_json='{}' WHERE version=2")
    assert read_active(store, source.oku_id).knowledge == source
    response = api(store).get(f"/api/v1/candidates/{candidate.candidate_id}")
    assert response.status_code == 409 and response.json()["code"] == "governance_integrity_error"


def test_pagination_strict_public_boundaries_and_openapi(tmp_path):
    store = Store(tmp_path)
    source = baseline(store)
    for index in range(3):
        register_version(store, knowledge(f"Registered version {index + 2}.", version=index + 2))
        candidate = create_candidate(store, proposal(source, f"Offline candidate {index}."))
        decide(
            store,
            source.oku_id,
            decision("reject", f"reject-{index}", 1, candidate=candidate.candidate_id),
        )
    client = api(store)
    for path in (
        f"knowledge/{source.oku_id}/versions",
        f"knowledge/{source.oku_id}/decisions",
        "candidates",
    ):
        items = []
        cursor = None
        while True:
            params = {"limit": 1}
            if cursor is not None:
                params["cursor"] = cursor
            response = client.get(f"/api/v1/{path}", params=params)
            assert response.status_code == 200
            items += response.json()["items"]
            cursor = response.json()["next_cursor"]
            if cursor is None:
                break
        assert len(items) == (3 if path == "candidates" else 4)
    request = decision("rollback", "invalid", 1, target=1).model_dump()
    endpoint = f"/api/v1/knowledge/{source.oku_id}/decisions"
    for changes in (
        {"extra": "forbidden"},
        {"actor": " "},
        {"reason": " "},
        {"expected_revision": True},
        {"candidate_id": "candidate_" + "0" * 64},
        {"basis": "engineering_only"},
    ):
        assert client.post(endpoint, json=request | changes).status_code == 422
    assert (
        client.post(endpoint, json=request, headers={"Origin": "https://evil.example"}).status_code
        == 403
    )
    assert client.post(endpoint, content="{}").status_code == 415
    assert client.get("/api/v1/candidates?limit=51").status_code == 422
    assert client.get("/api/v1/candidates?cursor=invalid").status_code == 422
    root = tmp_path / "openapi-only"
    schema = create_app(root).openapi()
    assert not root.exists()
    assert {"ActiveSelection", "CandidateCreate-Input", "DecisionView"} <= schema["components"][
        "schemas"
    ].keys()


def test_schema_three_migration_retains_old_data(tmp_path):
    migration_dir = Path("src/web_agent_governance/evidence/migrations")
    with sqlite3.connect(tmp_path / "index.sqlite3") as db:
        for index in range(1, 4):
            db.executescript((migration_dir / f"{index:03}.sql").read_text())
        # 历史pair行必须原样保留，而非只检查空表结构。
        db.execute(
            "INSERT INTO pairs VALUES(?,?,?,?,?,?,?,?)",
            (
                "preexisting-pair",
                "2026-10-21",
                "old-control",
                "old-treatment",
                b"{}",
                b"{}",
                "a" * 64,
                "b" * 64,
            ),
        )
    store = Store(tmp_path)
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        old = db.execute("SELECT * FROM pairs").fetchone()
        assert old["pair_id"] == "preexisting-pair"
        assert old["result_json"] == b"{}" and old["control_run_id"] == "old-control"
    source = baseline(store)
    assert read_active(Store(tmp_path), source.oku_id).knowledge == source


# ---------------------------------------------------------------------------
# B-5 / C-4：治理流窗口未到是调度等待，不是硬失败
# ---------------------------------------------------------------------------


def test_policy_candidate_wait_contract_exposes_watch_semantics():
    """等待结论用固定枚举表达 WATCH / insufficient_evidence，明确未创建候选。"""
    from web_agent_governance.evidence.policy import PolicyCandidateWait

    assert PolicyCandidateWait().model_dump() == {
        "status": "waiting",
        "recommendation": "WATCH",
        "evidence_status": "insufficient_evidence",
        "reason_code": "candidate_window_not_reached",
        "candidate_id": None,
    }


def test_candidate_window_gate_translates_wait_to_watch(monkeypatch, tmp_path):
    """窗口未到（None, True）翻译成 WATCH 等待结论，不抛异常。"""
    from web_agent_governance.evidence import experiment
    from web_agent_governance.evidence.policy import (
        PolicyCandidateWait,
        candidate_window_gate,
    )

    store = Store(tmp_path / "data")
    monkeypatch.setattr(experiment, "candidate_window_state", lambda store: (None, True))
    window, waiting = candidate_window_gate(store)
    assert window is None
    assert isinstance(waiting, PolicyCandidateWait)
    assert waiting.recommendation == "WATCH"
    assert waiting.evidence_status == "insufficient_evidence"
    assert waiting.candidate_id is None


def test_candidate_window_gate_no_wait_for_plain_store_or_open_window(monkeypatch, tmp_path):
    """普通研究库无窗口、窗口已开放两种情形都不等待，保持历史行为。"""
    from web_agent_governance.evidence import experiment
    from web_agent_governance.evidence.policy import candidate_window_gate

    store = Store(tmp_path / "data")
    monkeypatch.setattr(experiment, "candidate_window_state", lambda store: (None, False))
    assert candidate_window_gate(store) == (None, None)
    monkeypatch.setattr(experiment, "candidate_window_state", lambda store: (2, True))
    assert candidate_window_gate(store) == (2, None)


def test_create_policy_candidate_window_not_reached_returns_watch(monkeypatch, tmp_path):
    """C-4/B-5：窗口未到时 create_policy_candidate 正常返回 WATCH 结论，
    不抛 StoreError、不创建无窗口绑定的无效候选（相对 HEAD 无新增硬阻断）。
    """
    from types import SimpleNamespace

    from web_agent_governance.diagnosis_contracts import KnowledgeIdentity
    from web_agent_governance.evidence import governance
    from web_agent_governance.evidence import policy as policy_module
    from web_agent_governance.evidence.policy import (
        PolicyCandidateCreate,
        PolicyCandidateWait,
        create_policy_candidate,
    )

    store = Store(tmp_path / "data")
    content = "Frozen offline baseline."
    source = knowledge(content, oku_id="offline-window", research=True)
    identity = KnowledgeIdentity.from_version(source)
    policy_view = SimpleNamespace(
        decision=SimpleNamespace(recommendation="REVISE", source=identity)
    )
    policy_input = SimpleNamespace(run_ids=["run-1"], comparison_ids=[])
    fact = SimpleNamespace(episode_sha256="a" * 64, evidence_integrity="valid", status="succeeded")
    monkeypatch.setattr(policy_module, "get_policy", lambda *a: (policy_view, policy_input))
    monkeypatch.setattr(policy_module, "get_version", lambda *a: SimpleNamespace(knowledge=source))
    monkeypatch.setattr(governance, "read_active", lambda *a: SimpleNamespace(knowledge=source))
    monkeypatch.setattr(policy_module, "_assessment", lambda *a: (fact, None, None))
    monkeypatch.setattr(
        policy_module, "candidate_window_gate", lambda store: (None, PolicyCandidateWait())
    )

    def must_not_create(*args, **kwargs):
        raise AssertionError("窗口未到不得创建候选")

    monkeypatch.setattr(policy_module, "create_candidate", must_not_create)
    request = PolicyCandidateCreate(
        generation_method="bounded_template",
        rationale="Offline window gate fixture.",
        target_content="Revised offline instruction.",
    )
    result = create_policy_candidate(store, "policy_" + "a" * 64, request)
    assert isinstance(result, PolicyCandidateWait)
    assert result.recommendation == "WATCH" and result.candidate_id is None


def test_save_policy_candidate_window_wait_returns_202(tmp_path, monkeypatch):
    """B-5：API 把等待结论转成 202 正常响应，不再是 409 硬失败。"""
    from web_agent_governance.api import app as app_module
    from web_agent_governance.evidence.policy import PolicyCandidateWait

    monkeypatch.setattr(
        app_module,
        "create_policy_candidate",
        lambda store, policy_id, request: PolicyCandidateWait(),
    )
    client = api(Store(tmp_path / "data"))
    response = client.post(
        f"/api/v1/research/policy/policy_{'a' * 64}/candidates",
        json={
            "generation_method": "bounded_template",
            "rationale": "Offline window wait fixture.",
        },
    )
    assert response.status_code == 202, response.text
    payload = response.json()
    assert payload["status"] == "waiting"
    assert payload["recommendation"] == "WATCH"
    assert payload["evidence_status"] == "insufficient_evidence"
    assert payload["reason_code"] == "candidate_window_not_reached"
    assert payload["candidate_id"] is None
