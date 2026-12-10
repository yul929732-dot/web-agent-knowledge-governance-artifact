"""SQLite短事务；文件冻结与发布均在事务外执行。"""

import re
import sqlite3
import stat
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from web_agent_governance.contracts import (
    CatalogView,
    JobCreate,
    JobIntegrity,
    JobPage,
    JobView,
    KnowledgeConfig,
    KnowledgeVersion,
    PresetView,
    SmokeConfig,
    WorkerHealth,
)
from web_agent_governance.evidence.export import sha256_bytes, utc_now, write_json

DEFAULT_ROOT = Path.home() / ".local/share/web-agent-knowledge-governance"
SCHEMA_VERSION = 7
# 002.sql 是裸 ALTER TABLE ... ADD COLUMN。迁移循环用它识别「加列」语句，
# 再按 PRAGMA table_info 判断列已存在则跳过，兼容 user_version 落后但表结构
# 已含当前列的旧库（不改 migrations 文件）。表名/列名来自受控 SQL 文件且限 \w+。
_ADD_COLUMN = re.compile(r"^\s*ALTER\s+TABLE\s+(\w+)\s+ADD\s+COLUMN\s+(\w+)", re.IGNORECASE)
# B-2/ 场景 B：003-006.sql 是裸 CREATE TABLE / CREATE INDEX。若 001-006 全表已
# 执行、仅 user_version 落后，重跑迁移会对已存在对象抛 "already exists"。按
# sqlite_master 跳过已存在的同名对象（不改 migrations 文件）；PRAGMA user_version
# 等其它语句照常执行，循环仍把库收敛到 SCHEMA_VERSION。对象名限 \w+。
_CREATE_OBJECT = re.compile(
    r"^\s*CREATE\s+(TABLE|INDEX)\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)", re.IGNORECASE
)
_REQUIRED_SCHEMA_COLUMNS = {
    "jobs": {
        "run_id",
        "attempt_id",
        "source",
        "status",
        "phase",
        "created_at",
        "started_at",
        "finished_at",
        "cancel_requested_at",
        "owner",
        "row_version",
        "idempotency_key",
        "payload_sha",
        "submission_sha",
        "config_sha",
        "run_dir",
        "result_status",
        "result_reason",
        "integrity",
        "publication_sha",
        "finalizing_status",
    },
    "workers": {"owner", "pid", "create_time", "heartbeat_at", "state", "allow_api", "reason"},
    "lifecycle": {"seq", "run_id", "time", "status", "phase", "reason"},
    "pairs": {
        "pair_id",
        "imported_at",
        "control_run_id",
        "treatment_run_id",
        "result_json",
        "provenance_json",
        "result_sha256",
        "provenance_sha256",
    },
    "knowledge_versions": {
        "oku_id",
        "version",
        "registered_at",
        "knowledge_json",
        "knowledge_sha256",
    },
    "knowledge_candidates": {
        "candidate_id",
        "oku_id",
        "source_version",
        "pair_id",
        "created_at",
        "proposal_json",
        "proposal_sha256",
    },
    "knowledge_decisions": {
        "sequence",
        "decision_id",
        "oku_id",
        "candidate_id",
        "action",
        "previous_version",
        "selected_version",
        "request_sha256",
        "decision_json",
        "decision_sha256",
    },
    "knowledge_active": {
        "oku_id",
        "version",
        "content_sha256",
        "revision",
        "decision_id",
    },
    "research_comparisons": {
        "sequence",
        "comparison_id",
        "created_at",
        "request_json",
        "request_sha256",
        "result_json",
        "result_sha256",
    },
    "candidate_validations": {
        "validation_id",
        "candidate_id",
        "created_at",
        "comparison_ids_json",
        "status",
        "receipt_json",
        "receipt_sha256",
    },
    "research_policy_decisions": {
        "policy_id",
        "created_at",
        "request_json",
        "request_sha256",
        "result_json",
        "result_sha256",
    },
    "policy_flows": {"flow_id", "created_at", "plan_json", "plan_sha256", "status"},
    "policy_flow_steps": {
        "flow_id",
        "strategy",
        "step_id",
        "step_type",
        "status",
        "request_json",
        "result_json",
        "result_sha256",
    },
}

# 001-006 每次迁移引入的表，与 evidence/migrations/001-006.sql 及
# SCHEMA_VERSION=6 一一对应。旧版本库只核对其已声明版本应有的表/列，
# 未迁移的部分由随后 Store(resolved) 的既有迁移循环补齐。
_SCHEMA_TABLES_BY_VERSION: dict[int, tuple[str, ...]] = {
    1: ("jobs", "workers", "lifecycle"),
    2: (),  # 002 只给 jobs 增加 finalizing_status 列，不建表
    3: ("pairs",),
    4: (
        "knowledge_versions",
        "knowledge_candidates",
        "knowledge_decisions",
        "knowledge_active",
    ),
    5: (
        "research_comparisons",
        "candidate_validations",
        "research_policy_decisions",
        "policy_flows",
        "policy_flow_steps",
    ),
    6: ("experiments", "research_audits", "experiment_slots", "experiment_candidates"),
    # 007 重建 knowledge_decisions/knowledge_active 以放开 retire 动作的 CHECK，
    # 不引入新表；此处登记空元组让 open_existing_store 的版本循环覆盖到 7。
    7: (),
}


class StoreError(Exception):
    def __init__(self, code: str, message: str, status: int = 409):
        super().__init__(message)
        self.code, self.status = code, status


def catalog() -> CatalogView:
    """固定运行preset的权威入口；根configs只作显式CLI输入，回归核对内容。"""
    content = "Use the current accessibility tree to find the Confirm button and click its current bid once. Do not reuse a bid from another page."
    knowledge = KnowledgeVersion(
        oku_id="confirm-button",
        version=1,
        content=content,
        content_sha256=sha256_bytes(content.encode()),
    )
    return CatalogView(
        presets=[
            PresetView(preset_id="confirm-baseline", config=SmokeConfig()),
            PresetView(
                preset_id="confirm-k-off",
                config=SmokeConfig(knowledge=KnowledgeConfig(path="knowledge-snapshot.json")),
                knowledge=knowledge,
            ),
            PresetView(
                preset_id="confirm-k-on",
                config=SmokeConfig(
                    knowledge=KnowledgeConfig(enabled=True, path="knowledge-snapshot.json")
                ),
                knowledge=knowledge,
            ),
        ]
    )


def submission_hash(run_dir: Path) -> str:
    names = ["resolved_config.json", "job_context.json"]
    if (run_dir / "knowledge-snapshot.json").exists():
        names.append("knowledge-snapshot.json")
    return sha256_bytes(
        b"".join(name.encode() + b"\0" + (run_dir / name).read_bytes() for name in names)
    )


class Store:
    def __init__(self, root: Path = DEFAULT_ROOT):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise StoreError("schema_unsupported", "Database schema is newer than this API")
            for target in range(version + 1, SCHEMA_VERSION + 1):
                source = Path(__file__).parent / "migrations" / f"{target:03}.sql"
                for statement in source.read_text().split(";"):
                    statement = statement.strip()
                    if not statement:
                        continue
                    # 若该语句是「加列」且目标列已经存在（例如 user_version=0/1
                    # 但表结构已含 finalizing_status 的库），跳过它，避免裸 ALTER 抛
                    # duplicate column name；其余语句（含 PRAGMA user_version）照常
                    # 执行，循环最终仍把库收敛到 SCHEMA_VERSION。migrations 文件不改。
                    match = _ADD_COLUMN.match(statement)
                    if match:
                        columns = {
                            row[1]
                            for row in db.execute(
                                f"PRAGMA table_info('{match.group(1)}')"
                            ).fetchall()
                        }
                        if match.group(2) in columns:
                            continue
                    # B-2：全表已齐、仅 user_version 落后时，裸 CREATE TABLE/INDEX
                    # 会抛 "already exists"；按 sqlite_master 跳过已存在的同名对象。
                    created = _CREATE_OBJECT.match(statement)
                    if created:
                        exists = db.execute(
                            "SELECT 1 FROM sqlite_master WHERE type=? AND name=?",
                            (created.group(1).lower(), created.group(2)),
                        ).fetchone()
                        if exists:
                            continue
                    db.execute(statement)
            db.commit()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.root / "index.sqlite3", isolation_level=None, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            if db.execute("PRAGMA user_version").fetchone()[0] > SCHEMA_VERSION:
                raise StoreError("schema_unsupported", "Database schema is newer than this API")
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA busy_timeout=5000")
            db.execute("PRAGMA synchronous=FULL")
            yield db
        finally:
            db.close()

    def health(self) -> WorkerHealth:
        with self.connect() as db:
            row = db.execute("SELECT * FROM workers ORDER BY heartbeat_at DESC LIMIT 1").fetchone()
        if row is None:
            return WorkerHealth(state="absent")
        from datetime import UTC, datetime

        stale = (
            datetime.now(UTC) - datetime.fromisoformat(row["heartbeat_at"])
        ).total_seconds() > 8
        import psutil

        try:
            process = psutil.Process(row["pid"])
            stale = stale or process.create_time() != row["create_time"] or not process.is_running()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            stale = True
        return WorkerHealth(
            state="absent" if stale else row["state"],
            allow_api=bool(row["allow_api"]) and not stale,
            heartbeat_at=row["heartbeat_at"],
            reason=row["reason"],
        )

    def view(self, row: sqlite3.Row, worker: WorkerHealth | None = None) -> JobView:
        # 展示路径只读 DB 冻结的 integrity，不再触发 verify() 重读外置产物。
        # 取数路径（research compare / experiment-report / import / validate /
        # state-check）仍在各自入口强制真实 read_back + manifest 匹配，不受此改动影响；
        # 真正从外置原始产物重算由显式 verify-run CLI 负责。
        # C-11：finished_at 是发布链路把该 integrity 连同 marker 一起冻结落盘的时间，
        # 并非「重新校验」的时间。字段据此命名 integrity_frozen_at（冻结时间戳），
        # 名实相符；随 API 响应带出，避免只靠 UI 标注来源。真正从外置原始产物重算
        # 仍由显式 verify-run CLI 负责，不在这个展示值里冒充校验时间。
        publication_sha = row["publication_sha"]
        return JobView(
            **{
                name: row[name]
                for name in [
                    "run_id",
                    "attempt_id",
                    "source",
                    "status",
                    "phase",
                    "created_at",
                    "started_at",
                    "finished_at",
                    "cancel_requested_at",
                    "result_status",
                    "result_reason",
                ]
            },
            # B-9：把「冻结值、展示不重验」直接标注在 integrity 对象本身，不只靠
            # integrity_provenance / UI 文案；非 UI 消费方也不会把 status==valid
            # 误读为实时已核验。JobIntegrity.recomputed=False 对展示路径恒成立，
            # source 仅在有已发布 manifest 时标注来源。取数路径仍强制 read_back + verify，
            # 真正从外置原始产物重算由显式 verify-run CLI 负责，此处不恢复 verify()。
            integrity=JobIntegrity(
                status=row["integrity"],
                source="database_frozen" if publication_sha else None,
                recomputed=False,
            ),
            worker=self.health() if worker is None else worker,
            publication_sha=publication_sha,
            integrity_provenance="database_frozen" if publication_sha else "not_published",
            integrity_frozen_at=row["finished_at"],
        )

    def row(self, run_id: str) -> sqlite3.Row:
        with self.connect() as db:
            row = db.execute("SELECT * FROM jobs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            raise StoreError("not_found", "Unknown run", 404)
        return row

    def get(self, run_id: str) -> JobView:
        return self.view(self.row(run_id))

    def page(
        self, limit: int, cursor: str | None, source: str | None, status: str | None
    ) -> JobPage:
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM jobs WHERE (? IS NULL OR run_id>?) AND "
                "(? IS NULL OR source=?) AND (? IS NULL OR status=?) ORDER BY run_id LIMIT ?",
                (cursor, cursor, source, source, status, status, limit + 1),
            ).fetchall()
        health = self.health()
        return JobPage(
            items=[self.view(r, health) for r in rows[:limit]],
            next_cursor=rows[limit - 1]["run_id"] if len(rows) > limit else None,
        )

    def submit(self, request: JobCreate) -> JobView:
        payload = sha256_bytes(request.model_dump_json().encode())
        with self.connect() as db:
            old = db.execute(
                "SELECT * FROM jobs WHERE idempotency_key=?", (request.idempotency_key,)
            ).fetchone()
        if old:
            if old["payload_sha"] != payload:
                raise StoreError("idempotency_conflict", "Key already used for different request")
            return self.view(old)
        health = self.health()
        if not health.allow_api or health.state not in {"ready", "busy"}:
            raise StoreError("worker_unavailable", "Worker has not enabled model execution", 503)
        preset = next(p for p in catalog().presets if p.preset_id == request.preset_id)
        run_id, attempt = uuid.uuid4().hex, str(uuid.uuid4())
        run_dir = self.root / "runs" / run_id
        run_dir.mkdir(parents=True)
        write_json(run_dir / "resolved_config.json", preset.config.model_dump())
        if preset.knowledge:
            write_json(run_dir / "knowledge-snapshot.json", preset.knowledge.model_dump())
        config_sha = sha256_bytes((run_dir / "resolved_config.json").read_bytes())
        created = utc_now()
        write_json(
            run_dir / "job_context.json",
            dict(
                schema_version=1,
                run_id=run_id,
                attempt_id=attempt,
                config_sha256=config_sha,
                purpose="engineering_smoke",
                created_at=created,
            ),
        )
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute(
                "SELECT * FROM jobs WHERE idempotency_key=?", (request.idempotency_key,)
            ).fetchone()
            if old:
                db.rollback()
                if old["payload_sha"] != payload:
                    raise StoreError(
                        "idempotency_conflict", "Key already used for different request"
                    )
                return self.view(old, health)
            if db.execute("SELECT count(*) FROM jobs WHERE status='queued'").fetchone()[0] >= 5:
                db.rollback()
                raise StoreError("queue_full", "At most five queued jobs")
            db.execute(
                "INSERT INTO jobs(run_id,attempt_id,source,status,phase,created_at,idempotency_key,payload_sha,submission_sha,config_sha,run_dir) VALUES(?,?,'new','queued','queued',?,?,?,?,?,?)",
                (
                    run_id,
                    attempt,
                    created,
                    request.idempotency_key,
                    payload,
                    submission_hash(run_dir),
                    config_sha,
                    str(run_dir),
                ),
            )
            self.event(db, run_id, "queued", "queued")
            db.commit()
        return self.view(self.row(run_id), health)

    @staticmethod
    def event(
        db: sqlite3.Connection, run_id: str, status: str, phase: str, reason: str | None = None
    ) -> None:
        db.execute(
            "INSERT INTO lifecycle(run_id,time,status,phase,reason) VALUES(?,?,?,?,?)",
            (run_id, utc_now(), status, phase, reason),
        )

    def cancel(self, run_id: str) -> JobView:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM jobs WHERE run_id=?", (run_id,)).fetchone()
            if row is None:
                raise StoreError("not_found", "Unknown run", 404)
            if row["status"] not in {"queued", "running"} or row["phase"] == "finalizing":
                raise StoreError("finalization_locked", "Cancellation window closed")
            status, phase = (
                ("cancelled", "terminal")
                if row["status"] == "queued"
                else ("running", row["phase"])
            )
            db.execute(
                "UPDATE jobs SET status=?,phase=?,cancel_requested_at=?,finished_at=?,row_version=row_version+1 WHERE run_id=? AND row_version=?",
                (
                    status,
                    phase,
                    utc_now(),
                    utc_now() if status == "cancelled" else None,
                    run_id,
                    row["row_version"],
                ),
            )
            self.event(db, run_id, status, phase, "cancel_requested")
            db.commit()
        return self.get(run_id)

    def claim(self, owner: str) -> sqlite3.Row | None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM jobs WHERE status='queued' ORDER BY created_at LIMIT 1"
            ).fetchone()
            if row:
                db.execute(
                    "UPDATE jobs SET status='running',phase='executing',owner=?,started_at=?,row_version=row_version+1 WHERE run_id=? AND status='queued' AND owner IS NULL AND row_version=?",
                    (owner, utc_now(), row["run_id"], row["row_version"]),
                )
                self.event(db, row["run_id"], "running", "executing")
            db.commit()
        return self.row(row["run_id"]) if row else None


def open_existing_store(root: Path) -> Store:
    """只打开调用方明确指定的既有Evidence库，不替缺失路径创建Registry。"""
    try:
        if root.is_symlink():
            raise OSError("Evidence root must not be a symlink")
        resolved = root.resolve(strict=True)
        if not stat.S_ISDIR(resolved.stat(follow_symlinks=False).st_mode):
            raise OSError("Evidence root must be a directory")
        index_path = resolved / "index.sqlite3"
        if index_path.is_symlink() or not stat.S_ISREG(
            index_path.stat(follow_symlinks=False).st_mode
        ):
            raise OSError("Evidence index must be a regular file")
        # C-7/ 口径统一：本函数是「只读前置校验」，不是「只读打开一个只读句柄」。
        # 这里的只读连接(mode=ro)只负责核对：该库确为治理证据库、user_version 不高于
        # 本 API、按已声明版本应有的表/列齐全；它不写库，也不代表返回的句柄只读。
        # 校验通过后 return Store(resolved) 用可写连接执行 __init__ 的迁移循环，把低于
        # SCHEMA_VERSION 的库补齐到当前版本（含写 PRAGMA user_version）；该循环对已存在
        # 的列幂等跳过（），兼容 user_version 落后但列已齐的旧库。两者职责分离，
        # 不在只读连接上伪造写入。
        # 判据仍是「文件为空 / 缺表缺列」：只拒 user_version 高于本 API 的库，
        # 以及按已声明版本核对缺失的表/列，避免空 SQLite 或无关库被当成新 Registry 迁移。
        db = sqlite3.connect(index_path.as_uri() + "?mode=ro", uri=True)
        try:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise OSError("Evidence schema version is newer than this API")
            tables = {
                row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            # 001 的三张核心表是「治理证据库」的最低身份判据；更高版本再累加各自引入的表。
            required_tables = set(_SCHEMA_TABLES_BY_VERSION[1])
            for target in range(2, version + 1):
                required_tables.update(_SCHEMA_TABLES_BY_VERSION[target])
            if not required_tables.issubset(tables):
                raise OSError("Evidence schema is incomplete")
            for table, required_columns in _REQUIRED_SCHEMA_COLUMNS.items():
                if table not in tables:
                    # 旧版本尚未引入该表，交由 Store 迁移补齐，不在此要求。
                    continue
                columns = {row[1] for row in db.execute(f"PRAGMA table_info('{table}')").fetchall()}
                expected = set(required_columns)
                if table == "jobs" and version < 2:
                    expected.discard("finalizing_status")
                if not expected.issubset(columns):
                    raise OSError("Evidence schema is incomplete")
        finally:
            db.close()
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        raise StoreError("data_store_unavailable", "Existing Evidence store is required") from None
    return Store(resolved)
