"""run目录外的可恢复完成标记；存在不等于成功或完整性有效。"""

import json
import sqlite3
from pathlib import Path
from typing import cast

from web_agent_governance.contracts import Episode, Integrity, JobStatus, PublicationV1
from web_agent_governance.evidence.export import read_back, sha256_bytes, utc_now, write_json
from web_agent_governance.evidence.store import Store, StoreError


def publish(
    store: Store,
    run_id: str,
    owner: str | None,
    status: JobStatus,
    reason: str | None = None,
    force_unverified: bool = False,
    *,
    episode: Episode | None = None,
) -> PublicationV1:
    row = store.row(run_id)
    root = Path(row["run_dir"])
    # 收尾链复用 publish_episode 已算出的 Episode，避免重复 read_back；
    # 未透传时仍从外置原始产物真实读回，取数路径的强制 read_back 不放宽。
    episode = read_back(root) if episode is None else episode
    integrity = episode.integrity
    if force_unverified and integrity.status == "valid":
        integrity = Integrity(status="unverified", reasons=[reason or "worker_lost"])
    if row["phase"] == "finalizing" and row["finalizing_status"] != status:
        raise StoreError(
            "finalization_conflict", "Publication differs from frozen management status"
        )
    marker_path = store.root / "published" / f"{run_id}.json"
    if marker_path.exists():
        # 发布链先写 marker(:45) 再 verify(:90)：marker 已落盘即为此前已完成
        # （或半完成）发布的幂等锚点。周期性 recover 重跑时直接复用冻结的 marker，
        # 绝不重写 completed_at / episode_sha256，否则 publication_sha 会漂移、
        # Episode 会被二次发布。verify 复用本次 read_back 结果且不跳过原始 hash 核对。
        return verify(store, run_id, episode=episode, row=row)
    marker = PublicationV1(
        kind="import" if row["source"] == "imported" else "execution",
        run_id=run_id,
        attempt_id=row["attempt_id"],
        owner=owner,
        config_sha256=row["config_sha"],
        episode_sha256=sha256_bytes((root / "episode.json").read_bytes()),
        artifact_manifest=episode.artifact_manifest,
        job_status=status,
        episode_status=episode.status,
        integrity=integrity,
        completed_at=utc_now(),
        result_reason=reason,
    )
    write_json(marker_path, marker.model_dump())
    return marker


def verify(
    store: Store,
    run_id: str,
    *,
    episode: Episode | None = None,
    row: sqlite3.Row | None = None,
) -> PublicationV1:
    """同请求可复用刚read_back的结果；每次仍核对marker及Episode原始hash。"""
    row = store.row(run_id) if row is None else row
    path = store.root / "published" / f"{run_id}.json"
    raw = path.read_bytes()
    if row["publication_sha"] and sha256_bytes(raw) != row["publication_sha"]:
        raise StoreError("integrity_error", "Publication hash differs from database")
    marker = PublicationV1.model_validate_json(raw)
    root = Path(row["run_dir"])
    episode = read_back(root) if episode is None else episode
    if (
        row["run_id"] != run_id
        or episode.run_id != run_id
        or marker.run_id != run_id
        or marker.attempt_id != row["attempt_id"]
        or marker.owner != row["owner"]
        or marker.config_sha256 != row["config_sha"]
        or (row["phase"] == "finalizing" and marker.job_status != row["finalizing_status"])
        or (
            row["phase"] == "terminal"
            and (
                marker.job_status != row["status"] or marker.episode_status != row["result_status"]
            )
        )
        or sha256_bytes((root / "episode.json").read_bytes()) != marker.episode_sha256
        or episode.artifact_manifest != marker.artifact_manifest
        or episode.status != marker.episode_status
        # 完整性只拒两种确证冲突：episode 本身 integrity_error，或 marker 声明 valid
        # 而 episode 却非 valid。unverified 是可接受的降级态（publish 本身就会把
        # valid 主动降成 unverified），不在此拒绝，避免把「未知」误判为「invalid」。
        or episode.integrity.status == "integrity_error"
        or (marker.integrity.status == "valid" and episode.integrity.status != "valid")
    ):
        raise StoreError("integrity_error", "Publication identity or evidence mismatch")
    return marker


def index_marker(
    store: Store, run_id: str, owner: str | None, *, episode: Episode | None = None
) -> None:
    path = store.root / "published" / f"{run_id}.json"
    # marker 存在性幂等：索引已完成（terminal 且 publication_sha 与当前 marker 一致）
    # 时，周期性 recover 重入直接返回，不重复 CAS 与 lifecycle 事件；
    # marker 存在而索引未完成的半完成态仍走 verify + 索引，由 recover 如实接手，
    # 不把未完成的收尾掩盖成冻结快照。
    with store.connect() as db:
        indexed = db.execute(
            "SELECT phase,owner,publication_sha FROM jobs WHERE run_id=?", (run_id,)
        ).fetchone()
    if (
        indexed is not None
        and indexed["phase"] == "terminal"
        and indexed["owner"] == owner
        and indexed["publication_sha"]
        and path.exists()
        and indexed["publication_sha"] == sha256_bytes(path.read_bytes())
    ):
        return
    marker = verify(store, run_id, episode=episode)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM jobs WHERE run_id=?", (run_id,)).fetchone()
        if row["owner"] != owner or row["attempt_id"] != marker.attempt_id:
            raise StoreError("stale_owner", "Attempt owner changed")
        if row["phase"] == "terminal":
            db.commit()
            return
        if row["phase"] != "finalizing":
            raise StoreError("phase_conflict", "Finalizing phase required")
        count = db.execute(
            "UPDATE jobs SET status=?,phase='terminal',finished_at=?,result_status=?,result_reason=?,integrity=?,publication_sha=?,row_version=row_version+1 WHERE run_id=? AND status=? AND phase=? AND owner IS ? AND attempt_id IS ? AND row_version=? AND cancel_requested_at IS ?",
            (
                marker.job_status,
                marker.completed_at,
                marker.episode_status,
                marker.result_reason,
                marker.integrity.status,
                sha256_bytes(path.read_bytes()),
                run_id,
                row["status"],
                row["phase"],
                owner,
                marker.attempt_id,
                row["row_version"],
                row["cancel_requested_at"],
            ),
        ).rowcount
        if count != 1:
            raise StoreError("stale_owner", "Finalization CAS failed")
        store.event(db, run_id, marker.job_status, "terminal", marker.result_reason)
        db.commit()


def import_run(store: Store, root: Path) -> str:
    root = root.resolve()
    raw = (root / "episode.json").read_bytes()
    data = json.loads(raw)
    status: JobStatus
    run_id = root.name
    # import_run 起首已真实 read_back，后续 verify/publish 复用同一 Episode，
    # 不再各自重读外置原始产物；legacy 分支无 Episode 时保持原有回读语义。
    episode: Episode | None = None
    try:
        episode = read_back(root)
        # 导入沿用逻辑ID，仍保持原目录basename的单路径分量安全边界。
        if (
            episode.run_id in {"", ".", ".."}
            or Path(episode.run_id).name != episode.run_id
            or "\\" in episode.run_id
            or "\0" in episode.run_id
        ):
            raise StoreError("invalid_run_id", "Episode run ID is not a safe path component")
        run_id = episode.run_id
        status, integrity = episode.status, episode.integrity.status
        config_sha = episode.config_sha256
    except ValueError:
        if not isinstance(data, dict) or "schema_version" in data:
            raise StoreError("integrity_error", "Declared episode schema is invalid") from None
        status, integrity, config_sha = data.get("status", "unknown"), "unverified", None
        if status not in {"succeeded", "task_failed", "error", "budget_exceeded", "cancelled"}:
            status = "unknown"
    if integrity == "integrity_error":
        raise StoreError("integrity_error", "Episode evidence failed validation")
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        old = db.execute("SELECT * FROM jobs WHERE run_id=?", (run_id,)).fetchone()
        digest = sha256_bytes(raw)
        if old:
            if old["payload_sha"] != digest:
                raise StoreError("import_conflict", "Run ID has different evidence")
            db.commit()
        else:
            db.execute(
                "INSERT INTO jobs(run_id,source,status,phase,created_at,finished_at,run_dir,payload_sha,config_sha,result_status,integrity) VALUES(?,'imported',?,'terminal',?,?,?,?,?,?,?)",
                (
                    run_id,
                    status,
                    data.get("started_at", utc_now()),
                    data.get("finished_at", utc_now()),
                    str(root),
                    digest,
                    config_sha,
                    None if status == "unknown" else status,
                    integrity,
                ),
            )
            store.event(db, run_id, status, "terminal", "historical_import")
            db.commit()
    if integrity == "valid":
        marker_path = store.root / "published" / f"{run_id}.json"
        if marker_path.exists():
            verify(store, run_id, episode=episode)
        else:
            publish(store, run_id, None, cast(JobStatus, status), episode=episode)
        path = store.root / "published" / f"{run_id}.json"
        with store.connect() as db:
            db.execute(
                "UPDATE jobs SET publication_sha=? WHERE run_id=?",
                (sha256_bytes(path.read_bytes()), run_id),
            )
    return run_id
