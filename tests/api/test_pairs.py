"""真实派生结果查询与明确标记的合成损坏/原始记录回归；不连接模型或实例。"""

import concurrent.futures
import json
import os
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from web_agent_governance import cli
from web_agent_governance.api.app import create_app
from web_agent_governance.evidence.export import publish_episode, sha256_bytes, write_json
from web_agent_governance.evidence.pair_index import get_pair, import_pair
from web_agent_governance.evidence.publication import import_run
from web_agent_governance.evidence.store import SCHEMA_VERSION, Store, StoreError

RESULT = Path("docs/evidence/asset-sort-pair-result.json")
PROVENANCE = Path("docs/evidence/asset-sort-pair-provenance.json")


def client(store):
    return TestClient(create_app(store.root), base_url="http://localhost:8000")


def synthetic_inputs(root, *, result_changes=None, source_phase="synthetic-offline-test"):
    """修改后的记录仅用于工程回归，不是新的真实pair或研究证据。"""
    root.mkdir(parents=True, exist_ok=True)
    result = json.loads(RESULT.read_bytes()) | (result_changes or {})
    provenance = json.loads(PROVENANCE.read_bytes()) | {"source_phase": source_phase}
    paths = root / "result.json", root / "provenance.json"
    for path, data in zip(paths, (result, provenance), strict=True):
        path.write_text(json.dumps(data), encoding="utf-8")
    return paths


def test_genuine_pair_import_restart_and_api_preserve_research_boundaries(tmp_path):
    store = Store(tmp_path)
    pair_id = import_pair(store, RESULT, PROVENANCE)
    api = client(Store(tmp_path))
    response = api.get(f"/api/v1/pairs/{pair_id}")
    assert response.status_code == 200
    view = response.json()
    assert view["result"] == json.loads(RESULT.read_bytes())
    assert view["provenance"] == json.loads(PROVENANCE.read_bytes())
    assert view["comparison_type"] == "knowledge_on_off"
    assert view["result"]["governance_state"] == "WATCH"
    assert view["result"]["causal_effect"] == "unknown"
    assert view["result"]["cost_usd"] is None
    integrity = view["import_integrity"]
    assert integrity["result_sha256"] == sha256_bytes(RESULT.read_bytes())
    assert integrity["result_bytes"] == len(RESULT.read_bytes())
    assert integrity["provenance_sha256"] == sha256_bytes(PROVENANCE.read_bytes())
    for side in ("control", "treatment"):
        assert view["result"][side]["integrity_valid"] is True
        assert view[side]["state"] == "absent" and view[side]["episode_url"] is None
        assert view[side]["integrity"] == {"status": "unverified", "reasons": ["raw_not_imported"]}
    assert view["control"]["knowledge_enabled"] is False
    assert view["treatment"]["knowledge_enabled"] is True
    assert api.get("/api/v1/jobs").json()["items"] == []
    assert api.get("/api/v1/pairs").json() == {"items": [view], "next_cursor": None}
    assert str(tmp_path) not in response.text


def test_idempotent_canonical_identity_preserves_first_import_bytes(tmp_path):
    store = Store(tmp_path / "data")
    pair_id = import_pair(store, RESULT, PROVENANCE)
    before = get_pair(store, pair_id)
    reformatted = []
    for source in (RESULT, PROVENANCE):
        target = tmp_path / source.name
        target.write_text(json.dumps(json.loads(source.read_bytes()), sort_keys=True, indent=4))
        reformatted.append(target)
    assert import_pair(Store(store.root), *reformatted) == pair_id
    assert get_pair(store, pair_id) == before
    # 由测试明确重新格式化，避免把Windows checkout的CRLF差异当作固定事实。
    separate = Store(tmp_path / "reformatted-index")
    assert import_pair(separate, *reformatted) == pair_id
    reformatted_view = get_pair(separate, pair_id)
    assert reformatted_view.import_integrity.result_sha256 == sha256_bytes(
        reformatted[0].read_bytes()
    )
    assert (
        reformatted_view.import_integrity.result_sha256
        != reformatted_view.provenance.source_pair_sha256
    )
    changed = synthetic_inputs(tmp_path / "changed")
    assert import_pair(store, *changed) != pair_id
    with store.connect() as db:
        row = db.execute("SELECT * FROM pairs WHERE pair_id=?", (pair_id,)).fetchone()
        assert row["result_json"] == RESULT.read_bytes()
        assert row["provenance_json"] == PROVENANCE.read_bytes()


def test_concurrent_duplicate_import_is_atomic(tmp_path):
    store = Store(tmp_path)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(lambda _: import_pair(Store(tmp_path), RESULT, PROVENANCE), range(8)))
    assert len(set(ids)) == 1
    with store.connect() as db:
        assert db.execute("SELECT count(*) FROM pairs").fetchone()[0] == 1


def test_list_pagination_and_either_side_filter(tmp_path):
    store = Store(tmp_path / "data")
    ids = [import_pair(store, RESULT, PROVENANCE)]
    for i in range(4):
        paths = synthetic_inputs(tmp_path / str(i), source_phase=f"synthetic-offline-{i}")
        ids.append(import_pair(store, *paths))
    api = client(store)
    seen, cursor = [], None
    while True:
        page = api.get(
            "/api/v1/pairs", params={"limit": 2, **({"cursor": cursor} if cursor else {})}
        ).json()
        seen.extend(item["pair_id"] for item in page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == sorted(ids)
    result = json.loads(RESULT.read_bytes())
    for side in ("control", "treatment"):
        page = api.get("/api/v1/pairs", params={"run_id": result[side]["run_id"]}).json()
        assert [item["pair_id"] for item in page["items"]] == sorted(ids)
    assert api.get("/api/v1/pairs", params={"run_id": "missing"}).json()["items"] == []
    assert api.get("/api/v1/pairs/unknown").status_code == 404
    for params in ({"limit": 0}, {"limit": 51}, {"cursor": "invalid"}, {"run_id": ""}):
        response = api.get("/api/v1/pairs", params=params)
        assert response.status_code == 422 and response.json()["code"] == "invalid_request"
    assert api.get("/api/v1/pairs", headers={"Host": "evil.example"}).status_code == 403


def test_partial_residual_pair_does_not_invent_treatment(tmp_path):
    store = Store(tmp_path / "data")
    paths = synthetic_inputs(
        tmp_path / "inputs",
        result_changes={
            "treatment": None,
            "eligible_for_description": False,
            "governance_state": "RESIDUAL",
            "reasons": ["treatment_not_started"],
        },
    )
    pair_id = import_pair(store, *paths)
    view = client(store).get(f"/api/v1/pairs/{pair_id}").json()
    assert view["result"] == json.loads(paths[0].read_bytes())
    assert view["treatment"] is None


@pytest.mark.parametrize(
    "corruption", ["extra", "provenance_extra", "same_run", "run_path", "hash", "json", "size"]
)
def test_invalid_import_rejected_without_partial_rows(tmp_path, corruption):
    store = Store(tmp_path / "data")
    paths = synthetic_inputs(tmp_path / "inputs")
    data = json.loads(paths[0].read_bytes())
    if corruption == "extra":
        data["promote"] = True
    elif corruption == "same_run":
        data["treatment"]["run_id"] = data["control"]["run_id"]
    elif corruption == "run_path":
        data["control"]["run_id"] = "../secret"
    elif corruption == "hash":
        data["control"]["episode_sha256"] = "bad"
    paths[0].write_text(json.dumps(data))
    if corruption == "json":
        paths[0].write_bytes(b"{broken")
    if corruption == "size":
        paths[0].write_bytes(b" " * 1_048_577)
    if corruption == "provenance_extra":
        data = json.loads(paths[1].read_bytes()) | {"promote": True}
        paths[1].write_text(json.dumps(data))
    with pytest.raises(StoreError) as error:
        import_pair(store, *paths)
    assert error.value.status == 422
    with store.connect() as db:
        assert db.execute("SELECT count(*) FROM pairs").fetchone()[0] == 0


def _reward_inputs(root: Path, reward_literal: str) -> tuple[Path, Path]:
    root.mkdir(parents=True, exist_ok=True)
    result = RESULT.read_bytes()
    marker = b'"reward": 1.0'
    assert result.count(marker) == 2
    result = result.replace(marker, f'"reward": {reward_literal}'.encode())
    result_path = root / "result.json"
    provenance_path = root / "provenance.json"
    result_path.write_bytes(result)
    provenance_path.write_bytes(PROVENANCE.read_bytes())
    return result_path, provenance_path


@pytest.mark.parametrize(
    ("reward_literal", "expected"),
    [("0.375", 0.375), ("-2.5", -2.5), ("null", None)],
)
def test_import_preserves_finite_and_null_rewards(
    tmp_path: Path, reward_literal: str, expected: float | None
):
    store = Store(tmp_path / "data")
    paths = _reward_inputs(tmp_path / "inputs", reward_literal)
    pair_id = import_pair(store, *paths)

    view = get_pair(store, pair_id)
    for side in (view.result.control, view.result.treatment):
        assert side is not None and side.evaluation is not None
        assert side.evaluation.reward == expected
    response = client(Store(store.root)).get(f"/api/v1/pairs/{pair_id}")
    assert response.status_code == 200
    assert response.json()["result"]["control"]["evaluation"]["reward"] == expected
    assert response.json()["result"]["treatment"]["evaluation"]["reward"] == expected


@pytest.mark.parametrize("reward_literal", ["1e309", "-1e309", "NaN", "Infinity", "-Infinity"])
def test_nonfinite_reward_is_rejected_without_new_or_replaced_pair(
    tmp_path: Path, reward_literal: str
):
    store = Store(tmp_path / "data")
    paths = _reward_inputs(tmp_path / "inputs", reward_literal)
    raw_result = paths[0].read_bytes()
    if reward_literal in {"1e309", "-1e309"}:
        assert f'"reward": {reward_literal}'.encode() in raw_result

    with pytest.raises(StoreError) as error:
        import_pair(store, *paths)
    assert error.value.code == "invalid_pair" and error.value.status == 422
    with store.connect() as db:
        assert db.execute("SELECT count(*) FROM pairs").fetchone()[0] == 0

    pair_id = import_pair(store, RESULT, PROVENANCE)
    before = get_pair(store, pair_id)
    with store.connect() as db:
        original = db.execute(
            "SELECT result_json,provenance_json,result_sha256,provenance_sha256 "
            "FROM pairs WHERE pair_id=?",
            (pair_id,),
        ).fetchone()

    with pytest.raises(StoreError) as error:
        import_pair(store, *paths)
    assert error.value.code == "invalid_pair" and error.value.status == 422
    assert get_pair(store, pair_id) == before
    with store.connect() as db:
        assert db.execute("SELECT count(*) FROM pairs").fetchone()[0] == 1
        after = db.execute(
            "SELECT result_json,provenance_json,result_sha256,provenance_sha256 "
            "FROM pairs WHERE pair_id=?",
            (pair_id,),
        ).fetchone()
    assert tuple(after) == tuple(original)


@pytest.mark.parametrize("column", ["result_json", "provenance_json", "control_run_id"])
def test_stored_corruption_fails_closed(tmp_path, column):
    store = Store(tmp_path)
    pair_id = import_pair(store, RESULT, PROVENANCE)
    with store.connect() as db:
        # 列名来自固定测试参数，不来自用户输入。
        db.execute(
            f"UPDATE pairs SET {column}=?", (b"{}" if column.endswith("json") else "changed",)
        )
    assert client(store).get(f"/api/v1/pairs/{pair_id}").json()["code"] == "integrity_error"
    with pytest.raises(StoreError, match="integrity"):
        import_pair(store, RESULT, PROVENANCE)


def test_cli_import_and_invalid_inputs_without_execution(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_dotenv", lambda *a, **kw: pytest.fail("must not load keys"))
    monkeypatch.setattr(
        "sys.argv",
        [
            "wkg",
            "import-pair",
            str(RESULT),
            "--provenance",
            str(PROVENANCE),
            "--data-root",
            str(tmp_path),
        ],
    )
    assert cli.main() == 0
    pair_id = json.loads(capsys.readouterr().out)["pair_id"]
    assert client(Store(tmp_path)).get(f"/api/v1/pairs/{pair_id}").status_code == 200
    monkeypatch.setattr(
        "sys.argv",
        [
            "wkg",
            "import-pair",
            "missing-private-path",
            "--provenance",
            str(PROVENANCE),
            "--data-root",
            str(tmp_path),
        ],
    )
    assert cli.main() == 1
    output = capsys.readouterr().out
    assert json.loads(output)["code"] == "pair_input_unavailable"
    assert "missing-private-path" not in output


def test_openapi_contract_is_read_only_and_does_not_create_database(tmp_path):
    root = tmp_path / "not-created"
    schema = create_app(root).openapi()
    assert not root.exists()
    for path in ("/api/v1/pairs", "/api/v1/pairs/{pair_id}"):
        assert set(schema["paths"][path]) == {"get"}
    assert {"PairView", "PairPage", "PairProvenance"} <= schema["components"]["schemas"].keys()


@pytest.mark.skipif(os.name == "nt", reason="Existing raw publication uses POSIX directory fsync")
@pytest.mark.parametrize(
    "damage", [None, "episode_hash", "config_hash", "marker", "raw", "unindexed", "unverified"]
)
def test_query_time_local_raw_verification_and_no_false_links(tmp_path, damage):
    # 合成工程Episode，与上面的真实pilot完全分开；不作研究有效性声明。
    root = tmp_path / "synthetic-control"
    root.mkdir()
    write_json(root / "resolved_config.json", {})
    cli.provenance(root)
    write_json(root / "worker-result.json", {"status": "succeeded"})
    episode = publish_episode(root)
    store = Store(tmp_path / "data")
    run_id = import_run(store, root)
    data = json.loads(RESULT.read_bytes())
    data["control"].update(
        run_id=run_id,
        episode_sha256="0" * 64
        if damage == "episode_hash"
        else sha256_bytes((root / "episode.json").read_bytes()),
        config_sha256="0" * 64 if damage == "config_hash" else episode.config_sha256,
    )
    paths = synthetic_inputs(tmp_path / "inputs", result_changes=data)
    pair_id = import_pair(store, *paths)
    assert get_pair(store, pair_id).control.state == (
        "integrity_error" if damage in {"episode_hash", "config_hash"} else "verified"
    )
    if damage == "marker":
        (store.root / "published" / f"{run_id}.json").unlink()
    elif damage == "raw":
        (root / "resolved_config.json").write_text("{} changed")
    elif damage == "unindexed":
        with store.connect() as db:
            db.execute("UPDATE jobs SET publication_sha=NULL")
    elif damage == "unverified":
        marker_path = store.root / "published" / f"{run_id}.json"
        marker = json.loads(marker_path.read_bytes())
        marker["integrity"] = {"status": "unverified", "reasons": ["synthetic-test"]}
        write_json(marker_path, marker)
        with store.connect() as db:
            db.execute(
                "UPDATE jobs SET publication_sha=?", (sha256_bytes(marker_path.read_bytes()),)
            )
    api = client(store)
    view = api.get(f"/api/v1/pairs/{pair_id}").json()["control"]
    if damage is None:
        assert view["state"] == "verified" and view["integrity"]["status"] == "valid"
        assert api.get(view["episode_url"]).json()["state"] == "published"
    else:
        assert view["episode_url"] is None
        assert view["state"] == (
            "unverified" if damage in {"unindexed", "unverified"} else "integrity_error"
        )
    assert api.get("/api/v1/pairs").json()["items"][0]["control"] == view


def test_schema_two_migration_preserves_existing_job(tmp_path):
    # 直接构造旧schema，不依赖新版Store先建表。
    with sqlite3.connect(tmp_path / "index.sqlite3") as db:
        for name in ("001.sql", "002.sql"):
            path = Path("src/web_agent_governance/evidence/migrations") / name
            db.executescript(path.read_text())
        db.execute(
            "INSERT INTO jobs(run_id,source,status,phase,created_at,run_dir) "
            "VALUES('old','imported','unknown','terminal','before','/external/old')"
        )
        before = db.execute("SELECT * FROM jobs").fetchone()
    store = Store(tmp_path)
    with store.connect() as db:
        assert tuple(db.execute("SELECT * FROM jobs").fetchone()) == before
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert db.execute("SELECT count(*) FROM pairs").fetchone()[0] == 0
    assert import_pair(store, RESULT, PROVENANCE)


def test_open_existing_store_accepts_older_schema(tmp_path):
    """兼容核对：只读前置校验允许打开低于 SCHEMA_VERSION 的既有库，由 Store 迁移补齐。

    001-006 的迁移链与 SCHEMA_VERSION=6 一一对应；这里构造 001+002 的 v2 库，
    确认不再因「精确版本不相等」被拒，且打开后确实迁移到当前版本、原 job 行不丢。
    """
    from web_agent_governance.evidence.store import open_existing_store

    with sqlite3.connect(tmp_path / "index.sqlite3") as db:
        for name in ("001.sql", "002.sql"):
            path = Path("src/web_agent_governance/evidence/migrations") / name
            db.executescript(path.read_text())
        db.execute(
            "INSERT INTO jobs(run_id,source,status,phase,created_at,run_dir) "
            "VALUES('old','imported','unknown','terminal','before','/external/old')"
        )
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
    store = open_existing_store(tmp_path)
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM pairs").fetchone()[0] == 0


@pytest.mark.parametrize("stale_version", [0, 1, 2])
def test_store_migrates_fully_built_schema_with_stale_version(tmp_path, stale_version):
    """B-2/ 场景 B：001-006 全表已建、仅 user_version 落后时，裸 CREATE TABLE/INDEX
    会抛 "table already exists"。迁移循环按 sqlite_master 跳过已存在对象，不改
    migrations 文件，仍把库收敛到 SCHEMA_VERSION，且历史 pair 行不丢。
    """
    migration_dir = Path("src/web_agent_governance/evidence/migrations")
    with sqlite3.connect(tmp_path / "index.sqlite3") as db:
        for index in range(1, 7):
            db.executescript((migration_dir / f"{index:03}.sql").read_text())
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
        db.execute(f"PRAGMA user_version={stale_version}")
    store = Store(tmp_path)
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"jobs", "pairs", "experiments", "policy_flows"} <= tables
        assert db.execute("SELECT pair_id FROM pairs").fetchone()[0] == "preexisting-pair"


def test_open_existing_store_fully_built_schema_with_stale_version(tmp_path):
    """B-2 真实入口： 只读前置校验通过后，由 Store 迁移把落后版本补齐到当前版本。"""
    from web_agent_governance.evidence.store import open_existing_store

    migration_dir = Path("src/web_agent_governance/evidence/migrations")
    with sqlite3.connect(tmp_path / "index.sqlite3") as db:
        for index in range(1, 7):
            db.executescript((migration_dir / f"{index:03}.sql").read_text())
        db.execute("PRAGMA user_version=1")
        db.execute(
            "INSERT INTO jobs(run_id,source,status,phase,created_at,run_dir) "
            "VALUES('old','imported','unknown','terminal','before','/external/old')"
        )
    store = open_existing_store(tmp_path)
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1


def test_open_existing_store_rejects_higher_schema(tmp_path):
    """：user_version 高于本 API 的库仍必须拒，避免只读打开未来格式。"""
    from web_agent_governance.evidence.store import open_existing_store

    with sqlite3.connect(tmp_path / "index.sqlite3") as db:
        for name in ("001.sql", "002.sql"):
            path = Path("src/web_agent_governance/evidence/migrations") / name
            db.executescript(path.read_text())
        db.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")
    with pytest.raises(StoreError) as caught:
        open_existing_store(tmp_path)
    assert caught.value.code == "data_store_unavailable"


def _legacy_store_with_all_columns(root, legacy_version):
    """构造 user_version=0/1 但 jobs 已含 002 才引入的列的旧库（ 场景）。

    只建 001 的三张表，人为提前加上 finalizing_status，并保留一条既有 job；
    003-006 的表此时尚未建立，交由 Store 的迁移循环补齐。
    """
    with sqlite3.connect(root / "index.sqlite3") as db:
        path = Path("src/web_agent_governance/evidence/migrations/001.sql")
        db.executescript(path.read_text())  # 001 末尾把 user_version 设为 1
        db.execute("ALTER TABLE jobs ADD COLUMN finalizing_status TEXT")
        db.execute(f"PRAGMA user_version={legacy_version}")
        db.execute(
            "INSERT INTO jobs(run_id,source,status,phase,created_at,run_dir) "
            "VALUES('old','imported','unknown','terminal','before','/external/old')"
        )


@pytest.mark.parametrize("legacy_version", [0, 1])
def test_open_existing_store_legacy_version_with_all_current_columns(tmp_path, legacy_version):
    """： 放开旧版本库后，user_version=0/1 且目标列已齐时，
    002.sql 的裸 ALTER 曾抛 duplicate column name: finalizing_status。
    修复后迁移循环按 PRAGMA table_info 跳过已存在的加列，不抛错、收敛到当前版本、不丢原行。
    """
    from web_agent_governance.evidence.store import open_existing_store

    _legacy_store_with_all_columns(tmp_path, legacy_version)
    store = open_existing_store(tmp_path)
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        columns = {row[1] for row in db.execute("PRAGMA table_info('jobs')").fetchall()}
        assert "finalizing_status" in columns
        assert db.execute("SELECT run_id FROM jobs").fetchone()[0] == "old"
        assert db.execute("SELECT count(*) FROM pairs").fetchone()[0] == 0


def test_store_migration_skips_existing_add_column(tmp_path):
    """直接覆盖 Store.__init__ 迁移循环：不经过 open_existing_store 的只读校验，
    同一个 version=0 且列已齐的库也必须幂等迁移，不再抛 OperationalError。
    """
    _legacy_store_with_all_columns(tmp_path, 0)
    store = Store(tmp_path)
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        columns = {row[1] for row in db.execute("PRAGMA table_info('jobs')").fetchall()}
        assert "finalizing_status" in columns
