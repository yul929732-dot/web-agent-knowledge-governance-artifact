"""API/SQLite与发布证据边界，不需要key或runtime。"""

import concurrent.futures
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from web_agent_governance.api.app import create_app
from web_agent_governance.contracts import JobCreate
from web_agent_governance.evidence.export import publish_episode, write_json
from web_agent_governance.evidence.publication import import_run, index_marker, publish
from web_agent_governance.evidence.store import SCHEMA_VERSION, Store, StoreError, catalog
from web_agent_governance.worker.service import Worker


def ready(store):
    worker = Worker(store, True)
    worker.heartbeat("ready")
    return worker


def request(key="one", preset="confirm-k-on"):
    return JobCreate(preset_id=preset, idempotency_key=key, allow_model_calls=True)


def result(root):
    from web_agent_governance.cli import provenance

    provenance(root)
    write_json(
        root / "worker-result.json",
        dict(
            status="succeeded", evaluation=dict(reward=1, terminated=True, truncated=False, steps=1)
        ),
    )
    return publish_episode(root)


def test_schema_no_key_and_local_boundary(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    app = create_app(tmp_path)
    assert "JobCreate" in app.openapi()["components"]["schemas"]
    client = TestClient(app, base_url="http://localhost:8000")
    assert client.get("/api/v1/catalog").status_code == 200
    assert client.get("/api/v1/health").json()["worker"]["state"] == "absent"
    assert client.post("/api/v1/jobs", json=request().model_dump()).status_code == 503
    assert client.get("/api/v1/jobs", headers={"Host": "evil.example"}).status_code == 403
    assert (
        client.post(
            "/api/v1/jobs", json=request().model_dump(), headers={"Origin": "https://evil.example"}
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/v1/jobs", json=request().model_dump(), headers={"Origin": "http://localhost:9000"}
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/v1/jobs",
            json=request().model_dump(),
            headers={"Origin": "https://localhost:8000"},
        ).status_code
        == 403
    )
    assert client.post("/api/v1/jobs", content="{}").status_code == 415
    assert (
        client.post("/api/v1/jobs", json={**request().model_dump(), "key": "not-public"}).json()[
            "code"
        ]
        == "invalid_request"
    )


def test_concurrent_idempotency_queue_and_frozen_snapshot(tmp_path, monkeypatch):
    store = Store(tmp_path)
    ready(store)
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        jobs = list(pool.map(lambda _: store.submit(request()), range(6)))
    assert len({j.run_id for j in jobs}) == 1
    assert len({j.attempt_id for j in jobs}) == 1
    with pytest.raises(StoreError, match="different request"):
        store.submit(request(preset="confirm-k-off"))
    monkeypatch.setattr(
        "web_agent_governance.evidence.store.catalog",
        lambda: (_ for _ in ()).throw(AssertionError("retry must not read catalog")),
    )
    assert store.submit(request()).run_id == jobs[0].run_id
    monkeypatch.undo()
    for i in range(4):
        store.submit(request(str(i)))
    with pytest.raises(StoreError, match="five"):
        store.submit(request("full"))
    root = Path(store.row(jobs[0].run_id)["run_dir"])
    assert (
        json.loads((root / "knowledge-snapshot.json").read_text())["content_sha256"]
        == catalog().presets[2].knowledge.content_sha256
    )


def test_cancel_claim_and_finalization_order(tmp_path):
    store = Store(tmp_path)
    worker = ready(store)
    a = store.submit(request())
    store.cancel(a.run_id)
    assert store.claim(worker.owner) is None
    b = store.submit(request("two"))
    row = store.claim(worker.owner)
    store.cancel(b.run_id)
    chosen = worker.finalizing(b.run_id, worker.owner, "succeeded", None)
    assert chosen == "cancelled"
    with pytest.raises(StoreError):
        store.cancel(b.run_id)
    with pytest.raises(StoreError):
        worker.finalizing(b.run_id, "old-owner", "succeeded", None)
    result(Path(row["run_dir"]))
    publish(store, b.run_id, worker.owner, chosen)
    index_marker(store, b.run_id, worker.owner)
    assert store.get(b.run_id).status == "cancelled"
    assert store.get(b.run_id).result_status == "succeeded"


def test_publication_window_corruption_and_streams(tmp_path):
    store = Store(tmp_path)
    worker = ready(store)
    job = store.submit(request())
    row = store.claim(worker.owner)
    root = Path(row["run_dir"])
    (root / "events.jsonl").write_bytes(b'{"event":"note"}\n')
    result(root)
    worker.finalizing(job.run_id, worker.owner, "succeeded", None)
    publish(store, job.run_id, worker.owner, "succeeded")
    # marker已存在但DB未索引，重启只补状态，不能运行第二次。
    # 使用已停止的受控身份，由独立恢复测试覆盖实际process。
    index_marker(store, job.run_id, worker.owner)
    client = TestClient(create_app(tmp_path), base_url="http://localhost:8000")
    assert client.get(f"/api/v1/runs/{job.run_id}/episode").json()["state"] == "published"
    page = client.get(f"/api/v1/runs/{job.run_id}/events").json()
    assert page["next_cursor"] is None
    marker = tmp_path / "published" / f"{job.run_id}.json"
    marker.write_text(marker.read_text() + " ")
    assert client.get(f"/api/v1/runs/{job.run_id}/episode").json()["state"] == "integrity_error"
    assert client.get(f"/api/v1/runs/{job.run_id}/artifacts/unknown").status_code == 409
    corrupted_job = client.get(f"/api/v1/jobs/{job.run_id}").json()
    # view 只展示 DB 冻结的 integrity，不再隐式重验 marker；
    # 上面 episode 取数路径仍强制 verify 并报 integrity_error，这里只核对冻结值与来源，
    # marker 损坏改由显式 verify 检出（不是放宽，是重算入口的同步迁移）。
    assert corrupted_job["integrity"]["status"] == "valid"
    assert corrupted_job["integrity_provenance"] == "database_frozen"
    # B-9：冻结值、展示不重验的标注直接落在 integrity 对象本身，非 UI 消费方
    # 也不会把 status==valid 误读为实时已核验（不恢复 view() 里的 verify）。
    assert corrupted_job["integrity"]["source"] == "database_frozen"
    assert corrupted_job["integrity"]["recomputed"] is False
    assert corrupted_job["result_status"] == "succeeded"
    from web_agent_governance.evidence.publication import verify

    with pytest.raises(StoreError, match="hash differs"):
        verify(store, job.run_id)


def test_stream_partial_reset_and_oversize(tmp_path):
    store = Store(tmp_path)
    ready(store)
    job = store.submit(request())
    root = Path(store.row(job.run_id)["run_dir"])
    path = root / "events.jsonl"
    path.write_bytes(b'{"event":"complete"}\n{"event":')
    client = TestClient(create_app(tmp_path), base_url="http://localhost:8000")
    url = f"/api/v1/runs/{job.run_id}/events"
    page = client.get(url).json()
    assert len(page["items"]) == 1 and page["partial"] is True
    assert page["next_cursor"] is None
    path.write_bytes(b"{}\n" * 51)
    page = client.get(url).json()
    assert page["next_cursor"] is not None
    path.write_bytes(b' {"event":"changed!"}\n{"event":')
    assert (
        client.get(url, params={"cursor": page["next_cursor"]}).json()["code"] == "reset_required"
    )
    path.write_bytes(b'{"event":"' + b"x" * 262145 + b'"}\n')
    assert client.get(url).json()["code"] == "event_too_large"


def test_import_valid_and_malformed_v1_not_legacy(tmp_path):
    source = tmp_path / "raw" / "history"
    source.mkdir(parents=True)
    write_json(source / "resolved_config.json", catalog().presets[0].config.model_dump())
    result(source)
    before = {p.name: p.read_bytes() for p in source.iterdir() if p.is_file()}
    store = Store(tmp_path / "data")
    assert import_run(store, source) == "history"
    assert import_run(store, source) == "history"
    assert before == {p.name: p.read_bytes() for p in source.iterdir() if p.is_file()}
    source.joinpath("episode.json").write_text('{"schema_version":1}')
    client = TestClient(create_app(store.root), base_url="http://localhost:8000")
    assert client.get("/api/v1/runs/history/episode").json()["state"] == "integrity_error"


def test_frozen_management_status_and_import_marker_repair(tmp_path):
    store = Store(tmp_path / "index")
    worker = ready(store)
    job = store.submit(request())
    row = store.claim(worker.owner)
    result(Path(row["run_dir"]))
    worker.finalizing(job.run_id, worker.owner, "succeeded", None)
    with pytest.raises(StoreError, match="frozen"):
        publish(store, job.run_id, worker.owner, "cancelled")
    marker = publish(store, job.run_id, worker.owner, "succeeded")
    marker_path = store.root / "published" / f"{job.run_id}.json"
    write_json(marker_path, marker.model_copy(update={"job_status": "error"}).model_dump())
    with pytest.raises(StoreError, match="mismatch"):
        index_marker(store, job.run_id, worker.owner)
    assert store.get(job.run_id).phase == "finalizing"
    source = tmp_path / "history"
    source.mkdir()
    write_json(source / "resolved_config.json", catalog().presets[0].config.model_dump())
    result(source)
    import_run(store, source)
    path = store.root / "published/history.json"
    path.unlink()
    with store.connect() as db:
        db.execute("UPDATE jobs SET publication_sha=NULL WHERE run_id='history'")
    assert import_run(store, source) == "history"
    assert path.exists()
    assert store.get("history").integrity.status == "valid"
    path.unlink()
    # view 只读 DB 冻结值；marker 文件缺失改由显式 verify 检出，
    # 展示路径不再隐式重验（取数路径的强制 read_back 不受影响）。
    from web_agent_governance.evidence.publication import verify

    assert store.get("history").integrity.status == "valid"
    with pytest.raises(OSError):
        verify(store, "history")
    assert store.get("history").result_status == "succeeded"


@pytest.mark.parametrize(
    "case",
    [
        "queued_cancel",
        "frozen_rejected",
        "running",
        "valid_unpublished",
        "damaged_unpublished",
        "invalid_unpublished",
        "marker_missing_episode",
    ],
)
def test_terminal_without_episode_and_damage_priority(tmp_path, case):
    store = Store(tmp_path)
    worker = ready(store)
    job = store.submit(request())
    root = Path(store.row(job.run_id)["run_dir"])
    if case == "queued_cancel":
        store.cancel(job.run_id)
    elif case == "frozen_rejected":
        root.joinpath("resolved_config.json").write_text("{}")
        assert worker.run_one()
    else:
        store.claim(worker.owner)
        if case in {"valid_unpublished", "damaged_unpublished"}:
            result(root)
        if case == "damaged_unpublished":
            root.joinpath("resolved_config.json").write_text("{}")
        if case == "invalid_unpublished":
            root.joinpath("episode.json").write_text("[]")
        if case == "marker_missing_episode":
            write_json(tmp_path / "published" / f"{job.run_id}.json", {"invalid": True})
        if case != "running":
            with store.connect() as db:
                db.execute(
                    "UPDATE jobs SET status='error',phase='terminal' WHERE run_id=?", (job.run_id,)
                )
    client = TestClient(create_app(tmp_path), base_url="http://localhost:8000")
    response = client.get(f"/api/v1/runs/{job.run_id}/episode")
    if case == "running":
        assert response.status_code == 202 and response.json()["state"] == "pending"
        assert response.json()["retry_after"] == 2
    elif case in {
        "frozen_rejected",
        "damaged_unpublished",
        "invalid_unpublished",
        "marker_missing_episode",
    }:
        assert response.status_code == 200 and response.json()["state"] == "integrity_error"
        assert response.json()["retry_after"] is None
        if case == "frozen_rejected":
            assert response.json()["integrity"]["reasons"] == ["frozen_submission_invalid"]
        else:
            assert "frozen_submission_invalid" not in response.json()["integrity"]["reasons"]
    else:
        assert (
            response.status_code == 200 and response.json()["state"] == "terminal_without_episode"
        )
        assert response.json()["episode"] is None and response.json()["retry_after"] is None
        assert response.json()["terminal_reason"] == (
            "cancelled_before_start" if case == "queued_cancel" else "no_trusted_publication"
        )
        for stream in ("steps", "events"):
            assert not client.get(f"/api/v1/runs/{job.run_id}/{stream}").json()["partial"]


def test_malformed_runner_sidecar_returns_integrity_error_not_500(tmp_path):
    from web_agent_governance.provenance import bind_stopped_runner, provenance, runner_provenance

    store = Store(tmp_path)
    ready(store)
    job = store.submit(request())
    row = store.row(job.run_id)
    root = Path(row["run_dir"])
    provenance(root)
    record = dict(
        run_id=job.run_id,
        run_dir=str(root),
        attempt_id=job.attempt_id,
        owner="fixture",
        nonce="fixture",
        command=["python"],
        created_at="2026-10-07T00:00:00+00:00",
        gate="grant_intent",
        members=[],
        stopped=True,
    )
    path = tmp_path / "control" / f"{job.attempt_id}.json"
    write_json(path, record)
    runner_provenance(root, path)
    bind_stopped_runner(root, record)
    write_json(root / "worker-result.json", {"status": "succeeded"})
    publish_episode(root)
    sidecar = root / "runner-provenance.json"
    data = json.loads(sidecar.read_bytes())
    data["package_files"] = []
    write_json(sidecar, data)
    with store.connect() as db:
        db.execute("UPDATE jobs SET status='error',phase='terminal' WHERE run_id=?", (job.run_id,))
    client = TestClient(create_app(tmp_path), base_url="http://localhost:8000")
    response = client.get(f"/api/v1/runs/{job.run_id}/episode")
    assert response.status_code == 200 and response.json()["state"] == "integrity_error"


def test_post_execution_integrity_error_does_not_claim_unstarted(tmp_path, monkeypatch):
    from web_agent_governance.runtime.supervisor import ExecutionOutcome

    store = Store(tmp_path)
    worker = ready(store)
    job = store.submit(request())
    reached_execution = []

    def completed(*args, **kwargs):
        reached_execution.append(True)
        return ExecutionOutcome(0, True, None)

    def rejected_publication(*args, **kwargs):
        raise StoreError("integrity_error", "Post-execution publication rejected")

    monkeypatch.setattr("web_agent_governance.worker.service.execute", completed)
    monkeypatch.setattr("web_agent_governance.worker.service.publish_episode", rejected_publication)
    assert worker.run_one() and reached_execution == [True]
    # 收尾校验失败但证据已落盘时保留原 status，只写 unverified +
    # finalization_unverified 与可恢复 phase，作为 publication 完整性缺口单列，
    # 不再把已产出证据的 run 谎称为 integrity_error / error。
    view = store.get(job.run_id)
    assert view.result_reason == "finalization_unverified"
    assert view.integrity.status == "unverified"
    assert view.status == "running"
    client = TestClient(create_app(tmp_path), base_url="http://localhost:8000")
    response = client.get(f"/api/v1/runs/{job.run_id}/episode")
    # 证据尚未发布：如实保持 pending（202），不伪造已发布、也不谎称完整性确证失败。
    assert response.status_code == 202 and response.json()["state"] == "pending"
    assert response.json()["integrity"]["status"] == "unverified"
    assert response.json()["integrity"]["reasons"] == []
    assert response.json()["terminal_reason"] is None


def test_openapi_no_database_and_one_startup_initialization(tmp_path, monkeypatch):
    calls = []
    original = Store.__init__

    def counted(self, *args, **kwargs):
        calls.append(True)
        original(self, *args, **kwargs)

    monkeypatch.setattr(Store, "__init__", counted)
    root = tmp_path / "not-created"
    app = create_app(root)
    app.openapi()
    assert calls == [] and not root.exists()
    with TestClient(app, base_url="http://localhost:8000") as client:
        assert calls == [True]
        for path in ("health", "jobs", "catalog", "jobs"):
            assert client.get(f"/api/v1/{path}").status_code == 200
    assert calls == [True]


def test_initialized_api_still_rejects_future_database_schema(tmp_path):
    import sqlite3

    app = create_app(tmp_path)
    with TestClient(app, base_url="http://localhost:8000") as client:
        assert client.get("/api/v1/health").status_code == 200
        with sqlite3.connect(tmp_path / "index.sqlite3") as db:
            db.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")
        response = client.get("/api/v1/jobs")
        assert response.status_code == 409 and response.json()["code"] == "schema_unsupported"
    with pytest.raises(StoreError, match="newer"):
        Store(tmp_path)


def test_page_health_and_submission_health_only_once_per_request(tmp_path, monkeypatch):
    store = Store(tmp_path)
    ready(store)
    for key in ("one", "two", "three"):
        store.submit(request(key))
    calls = []
    original = Store.health

    def counted(self):
        calls.append(True)
        return original(self)

    monkeypatch.setattr(Store, "health", counted)
    client = TestClient(create_app(tmp_path), base_url="http://localhost:8000")
    assert len(client.get("/api/v1/jobs").json()["items"]) == 3
    assert len(calls) == 1
    response = client.post("/api/v1/jobs", json=request("four").model_dump())
    assert response.status_code == 202 and len(calls) == 2
    assert client.get("/api/v1/jobs").status_code == 200 and len(calls) == 3


def test_evidence_verifies_once_per_request_and_rechecks_tamper(tmp_path, monkeypatch):
    from web_agent_governance.api import app as api_module
    from web_agent_governance.evidence import publication

    source = tmp_path / "history"
    source.mkdir()
    write_json(source / "resolved_config.json", catalog().presets[0].config.model_dump())
    result(source)
    store = Store(tmp_path / "data")
    import_run(store, source)
    calls = {"read_back": 0, "verify": 0}
    original_read = publication.read_back
    original_verify = publication.verify

    def counted_read(*args, **kwargs):
        calls["read_back"] += 1
        return original_read(*args, **kwargs)

    def counted_verify(*args, **kwargs):
        calls["verify"] += 1
        return original_verify(*args, **kwargs)

    monkeypatch.setattr(api_module, "read_back", counted_read)
    monkeypatch.setattr(publication, "read_back", counted_read)
    monkeypatch.setattr(publication, "verify", counted_verify)
    client = TestClient(create_app(store.root), base_url="http://localhost:8000")
    for index, path in enumerate(("episode", "events", "steps"), 1):
        response = client.get(f"/api/v1/runs/history/{path}")
        assert response.status_code == 200
        assert calls == {"read_back": index, "verify": index}
        if path == "episode":
            # B-9：取数路径是真实 read_back + verify 的核验值，不冒充冻结展示值。
            assert "source" not in response.json()["integrity"]
            assert "recomputed" not in response.json()["integrity"]
    # view() 只展示 DB 冻结的 integrity，列表/详情不再触发 verify/read_back；
    # 只有取数路径（episode/events/steps）才做真实 read_back + manifest 匹配。
    # 断言用「取数路径完成后的计数」表达语义，不硬编码旧的数字。
    after_take = dict(calls)
    assert client.get("/api/v1/jobs").status_code == 200
    assert calls == after_take
    job_response = client.get("/api/v1/jobs/history")
    assert job_response.status_code == 200 and calls == after_take
    # API 响应带 provenance / 所基于的 manifest 版本 / 冻结时间戳，不只靠 UI 标注。
    job_view = job_response.json()
    assert job_view["publication_sha"]
    assert job_view["integrity_provenance"] == "database_frozen"
    assert job_view["integrity_frozen_at"]
    # B-9：冻结值、展示不重验的标注在 integrity 对象本身（不只靠 provenance / UI）。
    assert job_view["integrity"]["source"] == "database_frozen"
    assert job_view["integrity"]["recomputed"] is False
    source.joinpath("resolved_config.json").write_text("{}")
    response = client.get("/api/v1/runs/history/episode")
    assert response.json()["state"] == "integrity_error"
    assert calls == {
        "read_back": after_take["read_back"] + 1,
        "verify": after_take["verify"] + 1,
    }


def test_internal_artifact_actual_manifest_ids_rejected(tmp_path, monkeypatch):
    import httpx

    from web_agent_governance.contracts import KnowledgeSelection
    from web_agent_governance.evidence.export import sha256_bytes
    from web_agent_governance.provenance import bind_stopped_runner, provenance, runner_provenance
    from web_agent_governance.runtime.deepseek import DeepSeekChatModel

    source = tmp_path / "history"
    source.mkdir()
    preset = catalog().presets[1]
    assert preset.knowledge is not None
    write_json(source / "resolved_config.json", preset.config.model_dump())
    write_json(source / "knowledge-snapshot.json", preset.knowledge.model_dump())
    provenance(source)
    record = dict(
        run_id=source.name,
        run_dir=str(source),
        attempt_id="attempt",
        owner="fixture",
        nonce="fixture",
        command=["python"],
        created_at="2026-10-08T00:00:00+00:00",
        gate="grant_intent",
        members=[],
        stopped=True,
    )
    control = tmp_path / "control.json"
    write_json(control, record)
    runner_provenance(source, control)
    bind_stopped_runner(source, record)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "offline-placeholder")
    model = DeepSeekChatModel(
        preset.config.model,
        source / "events.jsonl",
        httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json={
                    "id": "fixture",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "fixture",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "ok"},
                            "finish_reason": "stop",
                        }
                    ],
                },
            )
        ),
    )
    model.knowledge = preset.knowledge
    model.selection = KnowledgeSelection(available=True)
    try:
        model([{"role": "user", "content": "fixture"}])
    finally:
        model.close()
    write_json(source / "worker-result.json", {"status": "succeeded"})
    (source / "worker.log").write_bytes(b"internal log")
    (source / "trace.pkl").write_bytes(b"internal pickle bytes only; never load")
    (source / "observation.png").write_bytes(b"\x89PNG\r\n\x1a\nfixture")
    episode = publish_episode(source)
    assert episode.integrity.status == "valid"
    store = Store(tmp_path / "data")
    import_run(store, source)
    client = TestClient(create_app(store.root), base_url="http://localhost:8000")
    manifest = {ref.path: ref for ref in episode.artifact_manifest}
    for name in (
        "compatibility.json",
        "runner-provenance.json",
        "worker-result.json",
        "worker.log",
        "trace.pkl",
        "events.jsonl",
        "finalization.json",
    ):
        assert name in manifest
        artifact_id = sha256_bytes(name.encode())[:24]
        response = client.get(f"/api/v1/runs/history/artifacts/{artifact_id}")
        assert response.status_code == 404 and str(source) not in response.text
    for name in (
        "resolved_config.json",
        "knowledge-snapshot.json",
        "requests/call-1.json",
        "observation.png",
    ):
        assert name in manifest
        artifact_id = sha256_bytes(name.encode())[:24]
        response = client.get(f"/api/v1/runs/history/artifacts/{artifact_id}")
        assert response.status_code == 200 and response.content == (source / name).read_bytes()
    for url in ("/api/v1/jobs", "/api/v1/jobs/history", "/api/v1/runs/history/episode"):
        response = client.get(url)
        assert response.status_code == 200 and str(source) not in response.text
