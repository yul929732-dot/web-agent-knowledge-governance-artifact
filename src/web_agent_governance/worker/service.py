"""独立单实例worker，停止不能证明时保持running并拒绝claim。"""

import fcntl
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, cast

import psutil

from web_agent_governance.contracts import JobStatus, SmokeConfig
from web_agent_governance.evidence.export import publish_episode, read_back, utc_now
from web_agent_governance.evidence.publication import index_marker, publish, verify
from web_agent_governance.evidence.store import Store, StoreError, submission_hash
from web_agent_governance.runtime.supervisor import FLUSH_GRACE_CAP_SECONDS, execute
from web_agent_governance.worker.processes import (
    RecoveryBlocked,
    matching,
    stop_owned,
    validate_control,
)

# 收尾未验证 / 停止未确认的 run 明确排除出「已发布 Episode / 比较收据 /
# 正式分母」。落到 status='unknown' + integrity='unverified' + phase='terminal' 终态：
# claim() 只取 'queued'、recover() 只取 'running'，按有效状态取数的比较入口也不会
# 把它当有效 run 消费。这是  第 4 条「排除」的代码落点，不是注释。
FINALIZATION_UNVERIFIED_REASON = "finalization_unverified"
STOP_NOT_CONFIRMED_REASON = "stop_not_confirmed"
# 持续以封顶指数退避恢复，暂时故障解除后无需重启 worker。
MAX_RECOVERY_BACKOFF_SECONDS = 60.0


def _unverified_exclusion_reason(row: Any) -> str | None:
    """返回该 job 被排除出已发布 Episode / 正式分母的原因码，否则 None。
    F3 第 4 条「排除」的代码落点：claim() / recover() / 比较入口据此不把它当有效 run 消费。
    只有 integrity='unverified' 且带明确的排除原因码才认，避免误排除普通 run。"""
    if row["integrity"] != "unverified":
        return None
    reason = row["result_reason"]
    if reason in {FINALIZATION_UNVERIFIED_REASON, STOP_NOT_CONFIRMED_REASON}:
        return str(reason)
    return None


class Worker:
    def __init__(self, store: Store, allow_api: bool = False):
        self.store = store
        self.allow_api = allow_api
        self.owner = str(uuid.uuid4())
        self.state = "recovering"
        self.reason: str | None = None

    def heartbeat(self, state: str | None = None, reason: str | None = None) -> None:
        if state:
            self.state = state
        self.reason = reason
        with self.store.connect() as db:
            db.execute(
                "INSERT INTO workers(owner,pid,create_time,heartbeat_at,state,allow_api,reason) VALUES(?,?,?,?,?,?,?) ON CONFLICT(owner) DO UPDATE SET heartbeat_at=excluded.heartbeat_at,state=excluded.state,reason=excluded.reason",
                (
                    self.owner,
                    os.getpid(),
                    psutil.Process().create_time(),
                    utc_now(),
                    self.state,
                    int(self.allow_api),
                    self.reason,
                ),
            )

    def _exclude_unverified_run(self, run_id: str, reason: str) -> bool:
        """/C-13：把收尾未验证的 run 收敛到不被 SELECT status='running' 捞起的
        终态，只写一次结构化事件。CAS 命中返回 True；已终态不重复写事件。
        C-13：收敛只按 run_id + status='running' 判定，不绑定 owner —— owner 变更
        （另一 worker 接管）而 status 仍 running 时旧写法 count=0 会永久卡住。
        这是「排除出已发布 Episode / 正式分母」的落地点：status='unknown' +
        integrity='unverified' 携带排除信号，claim() 与按有效状态取数的比较入口
        都不会把它当有效 run 消费。"""
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            count = db.execute(
                "UPDATE jobs SET status='unknown',phase='terminal',integrity='unverified',result_reason=?,finished_at=?,row_version=row_version+1 WHERE run_id=? AND status='running'",
                (reason, utc_now(), run_id),
            ).rowcount
            if count == 1:
                self.store.event(db, run_id, "unknown", "terminal", f"{reason}_excluded")
            db.commit()
        return count == 1

    def stopping(self, run_id: str, reason: str) -> None:
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM jobs WHERE run_id=?", (run_id,)).fetchone()
            if (
                row["status"] != "running"
                or row["owner"] != self.owner
                or row["phase"] != "executing"
            ):
                raise StoreError("stale_owner", "Stopping owner or phase changed")
            count = db.execute(
                "UPDATE jobs SET phase='stopping',result_reason=?,row_version=row_version+1 WHERE run_id=? AND status='running' AND phase='executing' AND owner=? AND attempt_id=? AND row_version=? AND cancel_requested_at IS ?",
                (
                    reason,
                    run_id,
                    self.owner,
                    row["attempt_id"],
                    row["row_version"],
                    row["cancel_requested_at"],
                ),
            ).rowcount
            if count != 1:
                raise StoreError("stale_owner", "Stopping CAS failed")
            self.store.event(db, run_id, "running", "stopping", reason)
            db.commit()

    def finalizing(
        self, run_id: str, owner: str, chosen: JobStatus, reason: str | None
    ) -> JobStatus:
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM jobs WHERE run_id=?", (run_id,)).fetchone()
            if row["status"] != "running" or row["owner"] != owner or row["phase"] == "finalizing":
                raise StoreError("stale_owner", "Finalization owner or phase changed")
            if row["cancel_requested_at"] and chosen != "interrupted":
                chosen, reason = "cancelled", "cancel_requested"
            count = db.execute(
                "UPDATE jobs SET phase='finalizing',finalizing_status=?,result_reason=?,row_version=row_version+1 WHERE run_id=? AND status=? AND phase=? AND owner=? AND attempt_id=? AND row_version=? AND cancel_requested_at IS ?",
                (
                    chosen,
                    reason,
                    run_id,
                    row["status"],
                    row["phase"],
                    owner,
                    row["attempt_id"],
                    row["row_version"],
                    row["cancel_requested_at"],
                ),
            ).rowcount
            if count != 1:
                raise StoreError("stale_owner", "Finalization CAS failed")
            self.store.event(db, run_id, "running", "finalizing", reason)
            db.commit()
        return chosen

    def recover(self) -> bool:
        with self.store.connect() as db:
            rows = db.execute("SELECT * FROM jobs WHERE status='running'").fetchall()
        # 逐条处理 running rows：单行失败只标该 job，其余行仍要继续处理，
        # 不再因第一行失败就退出整批（ 周期性重跑的前提）。
        failed = False
        first_reason: str | None = None
        for row in rows:
            run_id = row["run_id"]
            exclusion = _unverified_exclusion_reason(row)
            if exclusion is not None and exclusion != STOP_NOT_CONFIRMED_REASON:
                # 显式识别收尾 unverified 标记，跳过发布链
                # （publish_episode / publish / index_marker），只写一次事件后转终态。
                # 转终态后不再被 SELECT status='running' 捞起，杜绝无限捞起 + 重复发布。
                self._exclude_unverified_run(run_id, exclusion)
                continue
            path = self.store.root / "control" / f"{row['attempt_id']}.json"
            try:
                record = validate_control(json.loads(path.read_bytes()))
                if (
                    record["run_id"] != run_id
                    or record["attempt_id"] != row["attempt_id"]
                    or record["owner"] != row["owner"]
                    or record["run_dir"] != row["run_dir"]
                ):
                    raise RecoveryBlocked("control_identity_mismatch")
                # 没有leader登记的启动窗口只能证明没有授权，未知入口仍保守阻止调度。
                if not record.get("members"):
                    raise RecoveryBlocked("launch_identity_not_registered")
                live_leader = matching(record["members"][0], record["nonce"])
                if (
                    record["gate"] == "grant_intent"
                    and live_leader is None
                    and not record.get("stopped")
                ):
                    raise RecoveryBlocked("descendant_discovery_not_proven")
                stop_owned(record, path)
                if exclusion is not None:
                    self._exclude_unverified_run(run_id, exclusion)
                    continue
                from web_agent_governance.provenance import bind_stopped_runner

                bind_stopped_runner(
                    Path(row["run_dir"]), record, self.store.root / "research-state" / run_id
                )
                marker_path = self.store.root / "published" / f"{run_id}.json"
                if marker_path.exists():
                    # marker 已存在说明 Episode 已发布，不重跑 publish_episode
                    # 重写冻结产物；只做一次真实 read_back，把 Episode 透传给
                    # verify / index_marker，避免两次重复读回。marker 存在性幂等不变。
                    episode = read_back(Path(row["run_dir"]))
                    verify(self.store, run_id, episode=episode)
                    index_marker(self.store, run_id, row["owner"], episode=episode)
                else:
                    if row["phase"] != "finalizing":
                        self.finalizing(run_id, row["owner"], "interrupted", "worker_lost")
                    else:
                        with self.store.connect() as db:
                            db.execute(
                                "UPDATE jobs SET finalizing_status='interrupted',result_reason='worker_lost',row_version=row_version+1 WHERE run_id=? AND status='running' AND phase='finalizing' AND owner=? AND attempt_id=? AND row_version=? AND cancel_requested_at IS ?",
                                (
                                    run_id,
                                    row["owner"],
                                    row["attempt_id"],
                                    row["row_version"],
                                    row["cancel_requested_at"],
                                ),
                            )
                    root = Path(row["run_dir"])
                    if not (root / "compatibility.json").exists():
                        from web_agent_governance.provenance import provenance

                        provenance(root)
                    episode = publish_episode(root)
                    publish(
                        self.store,
                        run_id,
                        row["owner"],
                        "interrupted",
                        "worker_lost",
                        True,
                        episode=episode,
                    )
                    index_marker(self.store, run_id, row["owner"], episode=episode)
            except (RecoveryBlocked, StoreError, ValueError, KeyError, OSError) as error:
                reason = (
                    str(error)
                    if isinstance(error, (RecoveryBlocked, StoreError))
                    else type(error).__name__
                )
                with self.store.connect() as db:
                    last = db.execute(
                        "SELECT phase,reason FROM lifecycle WHERE run_id=? ORDER BY rowid DESC LIMIT 1",
                        (run_id,),
                    ).fetchone()
                    if (
                        row["phase"] != "recovery_pending"
                        or last is None
                        or last["phase"] != "recovery_pending"
                        or last["reason"] != reason
                        or (exclusion is None and row["result_reason"] != reason)
                    ):
                        db.execute(
                            "UPDATE jobs SET phase='recovery_pending',result_reason=?,row_version=row_version+1 WHERE run_id=? AND status='running'",
                            (exclusion or reason, run_id),
                        )
                        self.store.event(db, run_id, "running", "recovery_pending", reason)
                failed = True
                if first_reason is None:
                    first_reason = reason
                continue
        if failed:
            self.heartbeat("needs_recovery", first_reason)
            return False
        self.heartbeat("ready")
        return True

    def run_one(self) -> bool:
        if self.state != "ready" or not self.allow_api:
            return False
        row = self.store.claim(self.owner)
        if not row:
            return False
        run_id, root = row["run_id"], Path(row["run_dir"])
        # 排除落点：带 unverified 排除标记的 run 绝不能被 claim() / 比较入口当有效
        # run 消费（ 第 4 条，落成代码）。claim 只取 'queued'，此分支是显式防御。
        if _unverified_exclusion_reason(row) is not None:
            self._exclude_unverified_run(run_id, str(row["result_reason"]))
            return False
        self.heartbeat("busy")
        frozen_validated = False
        try:
            try:
                if submission_hash(root) != row["submission_sha"]:
                    raise StoreError("integrity_error", "Frozen submission changed")
                config = SmokeConfig.model_validate_json(
                    (root / "resolved_config.json").read_bytes()
                )
            except (OSError, ValueError):
                raise StoreError(
                    "integrity_error", "Frozen submission missing or invalid"
                ) from None
            frozen_validated = True
            from web_agent_governance.provenance import provenance

            provenance(root)
            last_heartbeat = time.monotonic()

            def tick() -> bool:
                nonlocal last_heartbeat
                if time.monotonic() - last_heartbeat >= 2:
                    self.heartbeat()
                    last_heartbeat = time.monotonic()
                return self.store.row(run_id)["cancel_requested_at"] is not None

            # 取不到 request_timeout_seconds 就用 FLUSH_GRACE_CAP_SECONDS 常量，
            # 只读取不修改任何配置值 / 冻结契约。
            request_timeout = getattr(
                config.model, "request_timeout_seconds", FLUSH_GRACE_CAP_SECONDS
            )
            grace = min(FLUSH_GRACE_CAP_SECONDS, float(request_timeout))
            outcome = execute(
                root,
                self.store.root / "control" / f"{row['attempt_id']}.json",
                row["attempt_id"],
                self.owner,
                config.model.wall_seconds,
                tick,
                on_stopping=lambda reason: self.stopping(run_id, reason),
                flush_grace_seconds=grace,
            )
            result: dict[str, Any] = {}
            if (root / "worker-result.json").exists():
                result = json.loads((root / "worker-result.json").read_bytes())
            chosen = cast(JobStatus, outcome.management_reason or result.get("status", "error"))
            chosen = self.finalizing(run_id, self.owner, chosen, outcome.management_reason)
            if not outcome.stopped:
                from web_agent_governance.evidence.export import write_json

                write_json(
                    root / "management-result.json",
                    {"reason": outcome.management_reason, "process_stopped": False},
                )
                # 停止未确认不得照常发布 Episode。写结构化事件单列，并把 job
                # 收敛到排除出已发布 Episode / 正式分母的终态，绝不进 publish 链。
                with self.store.connect() as db:
                    db.execute(
                        "UPDATE jobs SET phase='recovery_pending',integrity='unverified',result_reason=?,row_version=row_version+1 WHERE run_id=? AND status='running'",
                        (STOP_NOT_CONFIRMED_REASON, run_id),
                    )
                    self.store.event(
                        db, run_id, "running", "recovery_pending", STOP_NOT_CONFIRMED_REASON
                    )
                self.heartbeat("needs_recovery", STOP_NOT_CONFIRMED_REASON)
                return True
            # 已有真实任务评估保留；仅缺失worker-result时管理终止写入Episode。
            override = (
                None
                if result
                else (chosen if chosen in {"cancelled", "budget_exceeded"} else "error")
            )
            episode = publish_episode(root, override)
            publish(
                self.store, run_id, self.owner, chosen, outcome.management_reason, episode=episode
            )
            index_marker(self.store, run_id, self.owner, episode=episode)
            assert episode.run_id == run_id
        except RecoveryBlocked as error:
            with self.store.connect() as db:
                db.execute(
                    "UPDATE jobs SET phase='recovery_pending',result_reason=?,row_version=row_version+1 WHERE run_id=? AND owner=? AND status='running'",
                    (str(error), run_id, self.owner),
                )
            self.heartbeat("needs_recovery", str(error))
            return False
        except StoreError as error:
            if error.code != "integrity_error":
                # 非完整性的 StoreError 按类型分流：不再抛穿 serve() 杀死 worker，
                # 记结构化 error 事件并把本 job 标成可恢复，交给  的周期性 recover 接手。
                reason = f"store_error:{error.code}"
                with self.store.connect() as db:
                    db.execute(
                        "UPDATE jobs SET phase='recovery_pending',result_reason=?,row_version=row_version+1 WHERE run_id=? AND owner=? AND status='running'",
                        (reason, run_id, self.owner),
                    )
                    self.store.event(db, run_id, "running", "worker_error", reason)
                self.heartbeat("needs_recovery", reason)
                return False
            if not frozen_validated:
                # 冻结提交本身无效是真错误：维持 status='error' + integrity_error 语义。
                reason = "frozen_submission_invalid"
                with self.store.connect() as db:
                    db.execute(
                        "UPDATE jobs SET status='error',phase='terminal',integrity='integrity_error',finished_at=?,result_reason=?,row_version=row_version+1 WHERE run_id=? AND owner=? AND status='running'",
                        (utc_now(), reason, run_id, self.owner),
                    )
                    self.store.event(db, run_id, "error", "terminal", reason)
            else:
                # 收尾校验失败而证据已落盘，绝不把已产出证据的 run 改成
                # error；保留原 status='running'，只写 integrity='unverified' +
                # result_reason + phase='finalizing'，作为 publication 完整性缺口
                # 单列进报告。该标记由 recover() 用 _unverified_exclusion_reason
                # 显式识别（跳过发布链、只写一次事件后转终态），杜绝被
                # SELECT status='running' 无限捞起或当有效 run 重新发布；排除出
                # 已发布 Episode / 正式分母由 _exclude_unverified_run 落成代码。
                reason = FINALIZATION_UNVERIFIED_REASON
                with self.store.connect() as db:
                    db.execute(
                        "UPDATE jobs SET integrity='unverified',result_reason=?,phase='finalizing',row_version=row_version+1 WHERE run_id=? AND owner=? AND status='running'",
                        (reason, run_id, self.owner),
                    )
                    self.store.event(db, run_id, "running", "finalization_unverified", reason)
        self.heartbeat("ready")
        return True

    def serve(self, once: bool = False, recovery_backoff_seconds: float = 5.0) -> None:
        control = self.store.root / "control"
        control.mkdir(parents=True, exist_ok=True)
        with (control / "worker.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise StoreError(
                    "worker_locked", "Another worker holds the data-root lock"
                ) from None
            self.heartbeat()
            recovered = self.recover()
            last_recovery = time.monotonic()
            backoff = recovery_backoff_seconds
            try:
                while True:
                    if recovered and self.state == "ready":
                        self.run_one()
                    # 保留有界退避并持续恢复；已有保守阻断不放宽。
                    if (
                        self.state == "needs_recovery"
                        and time.monotonic() - last_recovery >= backoff
                    ):
                        recovered = self.recover()
                        last_recovery = time.monotonic()
                        if recovered:
                            self.heartbeat("ready")
                            backoff = recovery_backoff_seconds
                        else:
                            backoff = min(backoff * 2, MAX_RECOVERY_BACKOFF_SECONDS)
                    self.heartbeat(reason=self.reason)
                    if once:
                        return
                    time.sleep(1)
            finally:
                self.heartbeat(
                    "stopped" if self.state != "needs_recovery" else "needs_recovery", self.reason
                )
