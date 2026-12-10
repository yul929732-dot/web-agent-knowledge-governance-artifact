"""只追踪已授权attempt的身份，PGID仅为候选而非杀进程授权。"""

import fcntl
import json
import os
import select
import signal
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import psutil
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from web_agent_governance.evidence.export import utc_now, write_json

NONCE_ENV = "WKG_RUN_ATTEMPT_ID"

# 账本保留最近条目数上限，避免无限累积叠加 PID 复用；每条都带时间戳。
LEDGER_MAX_ENTRIES = 512
# 停止等待窗口提成常量，便于离线兜底用例加速真调 stop_owned，不改变生产语义。
STOP_SIGTERM_WAIT_SECONDS = 2
STOP_SIGKILL_WAIT_SECONDS = 3
# C-6/B-4：停止确认事件三处（processes / supervisor / provenance）共用同一文件名、
# 同一 schema。写入全程持独立 .lock 文件锁：读回、去重、有界重写都在锁内完成，
# 交错写入不再丢事件；去重取「完整事件身份」（含 stage 等全部字段），不再是会丢
# 「同 reason 不同 stage」的 (run_id, reason)；按 STOP_EVENT_MAX_ENTRIES 有界。
STOP_CONFIRMATION_EVENTS = "stop-confirmation-events.jsonl"
EVENT_WRITE_FAILURES = "event-write-failures.jsonl"
STOP_EVENT_MAX_ENTRIES = 512
# B-11/ C-15：stop 事件显式受控字段白名单。只列结构化、不含环境内容 /
# raw request / 凭据的字段；birth 是身份机制必需的受控出生身份，其
# birth.create_time / birth.linux_boot_id / birth.linux_start_ticks /
# birth.linux_boot_time 显式列入。未列字段一律不落盘，防后续调用夹带环境内容。
STOP_EVENT_ALLOWED_FIELDS: frozenset[str] = frozenset(
    {
        "stage",
        "original_event",
        "pid",
        "fd",
        "birth",
        "birth.create_time",
        "birth.linux_boot_id",
        "birth.linux_start_ticks",
        "birth.linux_boot_time",
    }
)
# C-5：POLLNVAL 在部分平台由 select 提供，取不到时退回标准位值。
POLLNVAL_MASK: int = getattr(select, "POLLNVAL", 0x20)


class RecoveryBlocked(RuntimeError):
    pass


class NonceAncestor(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    pid: int = Field(gt=0)
    linux_start_ticks: int = Field(gt=0)
    linux_boot_id: str = Field(min_length=1)


class ProcessIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    pid: int = Field(gt=0)
    pgid: int = Field(gt=0)
    create_time: float = Field(gt=0, allow_inf_nan=False)
    cmdline: list[str]
    linux_start_ticks: int | None = Field(default=None, gt=0)
    linux_boot_id: str | None = Field(default=None, min_length=1)
    linux_boot_time: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    nonce_ancestor: NonceAncestor | None = None

    @model_validator(mode="after")
    def complete_linux_identity(self) -> "ProcessIdentity":
        values = (self.linux_start_ticks, self.linux_boot_id, self.linux_boot_time)
        if any(value is not None for value in values) and any(value is None for value in values):
            raise ValueError(
                "Linux process identity requires boot ID, start ticks and capture epoch"
            )
        if self.nonce_ancestor is not None and self.linux_start_ticks is None:
            raise ValueError("Inherited nonce requires Linux kernel birth identity")
        return self


class ControlRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    run_id: str = Field(min_length=1)
    run_dir: str = Field(min_length=1)
    attempt_id: str = Field(min_length=1)
    owner: str = Field(min_length=1)
    nonce: str = Field(min_length=1)
    command: list[str] = Field(min_length=1)
    created_at: str
    gate: Literal["intent", "registered", "grant_intent"]
    members: list[ProcessIdentity]
    stopped: bool

    @field_validator("created_at")
    @classmethod
    def timestamp(cls, value: str) -> str:
        if datetime.fromisoformat(value).tzinfo is None:
            raise ValueError("control timestamp requires timezone")
        return value


def validate_control(value: Any) -> dict[str, Any]:
    try:
        return ControlRecord.model_validate(value).model_dump()
    except (ValidationError, ValueError, TypeError) as error:
        raise RecoveryBlocked("control_structure_invalid") from error


def _linux_birth(pid: int) -> tuple[str, int] | None:
    """内核启动标识和进程启动tick不受WSL/NTP墙钟校正影响。"""
    if not sys.platform.startswith("linux"):
        return None
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
        ticks = int(raw[raw.rfind(")") + 2 :].split()[19])
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        return boot_id, ticks
    except FileNotFoundError:
        raise psutil.NoSuchProcess(pid) from None


def _same_birth(process: psutil.Process, saved: dict[str, Any]) -> bool:
    if saved.get("linux_start_ticks") is None:
        return process.create_time() == saved["create_time"]
    if not sys.platform.startswith("linux"):
        return False
    # 保留记录内墙钟值的一致性检查，避免接受被单独篡改的create_time。
    expected = saved["linux_boot_time"] + saved["linux_start_ticks"] / os.sysconf("SC_CLK_TCK")
    return abs(expected - saved["create_time"]) < 0.000001 and _linux_birth(process.pid) == (
        saved["linux_boot_id"],
        saved["linux_start_ticks"],
    )


def _nonce_ancestor(process: psutil.Process, nonce: str) -> dict[str, Any] | None:
    """Chromium会清空子进程环境；仅接受仍存活、带nonce的真实祖先链。"""
    if not sys.platform.startswith("linux"):
        return None
    for ancestor in process.parents()[:32]:
        try:
            birth = _linux_birth(ancestor.pid)
            ancestor_nonce = ancestor.environ().get(NONCE_ENV)
        except (psutil.NoSuchProcess, psutil.AccessDenied, PermissionError):
            continue
        if ancestor_nonce == nonce and birth is not None:
            if _linux_birth(ancestor.pid) != birth:
                raise RecoveryBlocked(f"pid_reused:pid={ancestor.pid}")
            return dict(pid=ancestor.pid, linux_boot_id=birth[0], linux_start_ticks=birth[1])
    return None


def identity(process: psutil.Process, nonce: str) -> dict[str, Any]:
    created = process.create_time()
    birth = _linux_birth(process.pid)
    failure = "nonce_not_verified"
    for retry in range(10):
        current = psutil.Process(process.pid)
        if (birth is not None and _linux_birth(current.pid) != birth) or (
            birth is None and current.create_time() != created
        ):
            raise RecoveryBlocked(f"pid_reused:pid={process.pid}")
        if current.status() == psutil.STATUS_ZOMBIE:
            raise psutil.NoSuchProcess(process.pid)
        try:
            observed_nonce = current.environ().get(NONCE_ENV)
            ancestor = _nonce_ancestor(current, nonce) if observed_nonce is None else None
            verified = observed_nonce == nonce or ancestor is not None
            if verified:
                group = os.getpgid(process.pid)
                saved = dict(
                    pid=process.pid, create_time=created, pgid=group, cmdline=current.cmdline()
                )
                if birth is not None:
                    saved.update(
                        linux_boot_id=birth[0],
                        linux_start_ticks=birth[1],
                        linux_boot_time=created - birth[1] / os.sysconf("SC_CLK_TCK"),
                    )
                if ancestor is not None:
                    saved["nonce_ancestor"] = ancestor
                return saved
            failure = "nonce_not_verified"
        except ProcessLookupError:
            raise psutil.NoSuchProcess(process.pid) from None
        except (psutil.AccessDenied, PermissionError):
            failure = "identity_permission"
        # macOS exec/退出窗口会短暂丢失环境；仅后续明确nonce或退出才能解除疑点。
        if retry < 9:
            time.sleep(0.02)
    raise RecoveryBlocked(f"{failure}:pid={process.pid}")


def matching(saved: dict[str, Any], nonce: str) -> psutil.Process | None:
    try:
        ProcessIdentity.model_validate(saved)
    except ValidationError as error:
        raise RecoveryBlocked("process_identity_invalid") from error
    if saved["pid"] in {os.getpid(), *(p.pid for p in psutil.Process().parents())}:
        raise RecoveryBlocked("ancestor_not_owned")
    try:
        process = psutil.Process(saved["pid"])
        if not _same_birth(process, saved):
            raise RecoveryBlocked(f"pid_reused:pid={process.pid}")
        if process.status() == psutil.STATUS_ZOMBIE:
            return None
        current = identity(process, nonce)
        # 祖先可随 Chromium/Playwright 生命周期上移：Playwright 的 Node 中间进程先退出
        # 后，子进程最近的带 nonce 活祖先会变成更上层的 runner。归属由 identity() 实时
        # 保证（进程自身带 nonce，或真实父链上存在带 nonce 的活祖先）；不要求祖先 PID
        # 与登记时相同，否则正常退出会被误判成身份篡改（nonce_ancestor_changed）。
        # 找不到任何带 nonce 的活祖先时 identity() 已抛 nonce_not_verified，
        # 孤儿仍不能凭历史祖先记录取得授权。
        # Linux上的exec/Chromium进程改名保持同一内核启动身份与nonce归属。
        # 命令和PGID继续记录；旧格式及其他平台保留原严格匹配。
        if saved.get("linux_start_ticks") is None and (
            current["cmdline"] != saved["cmdline"] or current["pgid"] != saved["pgid"]
        ):
            raise RecoveryBlocked(f"identity_changed:pid={process.pid}")
        return process
    except psutil.NoSuchProcess:
        return None
    except (psutil.AccessDenied, PermissionError) as error:
        # macOS退出短窗口可能先失去environ、稍后才呈现zombie；持续权限拒绝仍阻断。
        for _ in range(5):
            time.sleep(0.02)
            try:
                current = psutil.Process(saved["pid"])
                if not _same_birth(current, saved):
                    raise RecoveryBlocked(f"pid_reused:pid={current.pid}")
                if current.status() == psutil.STATUS_ZOMBIE:
                    return None
            except psutil.NoSuchProcess:
                return None
        raise RecoveryBlocked(f"identity_permission:pid={saved['pid']}") from error


def _session_match(saved: dict[str, Any], nonce: str, fd: int) -> psutil.Process | None:
    # pidfd 是本次停止会话中已验证的能力，不能从控制文件恢复。
    poller = select.poll()
    poller.register(fd, select.POLLIN)
    if poller.poll(0):
        return None
    try:
        process = psutil.Process(saved["pid"])
        if not _same_birth(process, saved):
            raise RecoveryBlocked(f"pid_reused:pid={process.pid}")
        if process.status() == psutil.STATUS_ZOMBIE:
            return None
        observed = process.environ().get(NONCE_ENV)
        if observed is not None and observed != nonce:
            raise RecoveryBlocked(f"nonce_not_verified:pid={process.pid}")
        return process
    except psutil.NoSuchProcess:
        return None
    except (psutil.AccessDenied, PermissionError) as error:
        # 仅已绑定的 pidfd 明确显示退出时收敛；仍活动或未知时维持权限阻断。
        events = poller.poll(100)
        if any(
            mask & (select.POLLIN | select.POLLHUP)
            and not mask & (select.POLLERR | select.POLLNVAL)
            for _, mask in events
        ):
            return None
        raise RecoveryBlocked(f"identity_permission:pid={saved['pid']}") from error


def _open_session_handle(saved: dict[str, Any], nonce: str) -> int | None:
    if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        raise RecoveryBlocked("pidfd_unavailable")
    process = matching(saved, nonce)
    if process is None:
        return None
    try:
        fd = os.pidfd_open(process.pid)
    except ProcessLookupError:
        return None
    except OSError as error:
        raise RecoveryBlocked(f"pidfd_open_failed:pid={process.pid}") from error
    try:
        # 打开前后都验证活祖先及出生身份，避免 PID 在打开期间被复用。
        if matching(saved, nonce) is None or _session_match(saved, nonce, fd) is None:
            os.close(fd)
            return None
        return fd
    except BaseException:
        os.close(fd)
        raise


def sidecar_dir(control: Path, record: dict[str, Any]) -> Path:
    """侧车目录唯一基准（）：一律从 control 一致推导到
    <data-root>/research-state/<RUN_ID>/（docs/evidence.md:68）；不写 run_dir、
    不进 manifest、不改 read_back。control 位于 <data-root>/control/ 时取 data-root，
    其余布局退化为 control 所在目录。supervisor/provenance 共用本函数，
    避免三处各自推导造成基准不一。"""
    data_root = control.parent.parent if control.parent.name == "control" else control.parent
    return data_root / "research-state" / str(record.get("run_id") or "unknown")


def _append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")


def _write_jsonl(path: Path, payloads: list[dict[str, Any]]) -> None:
    """：按上限重写账本，保持文件有界，避免无限 append 叠加 PID 复用。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for payload in payloads:
            handle.write(json.dumps(payload, ensure_ascii=False) + "\n")


def _stop_event_identity(item: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    """B-4：完整事件身份键（排除只增的 time）。覆盖 event / reason / stage 及全部
    受控字段，故「同 reason 不同 stage」不再被误当重复丢掉；嵌套 dict 用
    sort_keys 规范化，保证键顺序无关。"""
    return tuple(
        sorted(
            (key, json.dumps(value, sort_keys=True, ensure_ascii=False))
            for key, value in item.items()
            if key != "time"
        )
    )


def _allowed_stop_event_fields(fields: dict[str, Any]) -> dict[str, Any]:
    """B-11：只保留白名单内的受控字段；birth 内部再按 birth.* 受控子键过滤。
    非白名单字段（环境内容 / raw request / 凭据等）一律不落盘。"""
    allowed: dict[str, Any] = {}
    for key, value in fields.items():
        if key not in STOP_EVENT_ALLOWED_FIELDS:
            continue
        if key == "birth":
            if not isinstance(value, dict):
                continue  # birth 必须是受控身份 dict，防夹带任意内容
            value = {
                sub: sub_value
                for sub, sub_value in value.items()
                if f"birth.{sub}" in STOP_EVENT_ALLOWED_FIELDS
            }
        allowed[key] = value
    return allowed


def append_stop_confirmation_event(
    sidecar: Path, record: dict[str, Any], event: str, *, reason: str, **fields: Any
) -> None:
    """C-6/B-4/B-11：processes / supervisor / provenance 三处共用的统一 schema 写入口。
    字段固定 time/event/run_id/attempt_id/reason(+白名单受控 fields)；**fields 先过
    显式白名单，防夹带环境内容。写入全程持独立 .lock 文件锁：读回现有事件、按完整
    事件身份去重、按 STOP_EVENT_MAX_ENTRIES 截断重写都在锁内完成，交错写入不再丢
    事件；去重键覆盖 stage 等全部字段，不再丢「同 reason 不同 stage」。主通道写失败
    降级到备用文件再试一次，仍失败才静默（N3：绝不抛异常打断收尾）。事件字段
    不含环境内容与凭据。"""
    payload: dict[str, Any] = dict(
        time=utc_now(),
        event=event,
        run_id=str(record.get("run_id") or "unknown"),
        attempt_id=record.get("attempt_id"),
        reason=reason,
    )
    payload.update(_allowed_stop_event_fields(fields))
    path = sidecar / STOP_CONFIRMATION_EVENTS
    lock_path = sidecar / (STOP_CONFIRMATION_EVENTS + ".lock")
    identity = _stop_event_identity(payload)
    try:
        sidecar.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+", encoding="utf-8") as lock_handle:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
            try:
                kept: list[dict[str, Any]] = []
                seen: set[tuple[tuple[str, str], ...]] = set()
                if path.exists():
                    try:
                        lines = path.read_text(encoding="utf-8").splitlines()
                        for line in lines[-STOP_EVENT_MAX_ENTRIES:]:
                            if not line.strip():
                                continue
                            try:
                                item = json.loads(line)
                            except ValueError:
                                continue
                            if isinstance(item, dict):
                                seen.add(_stop_event_identity(item))
                                kept.append(item)
                    except OSError:
                        kept = []
                if identity in seen:
                    return
                kept.append(payload)
                _write_jsonl(path, kept[-STOP_EVENT_MAX_ENTRIES:])
                return
            finally:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        failure = {**payload, "event": "event_write_failed", "original_event": event}
        _append_jsonl(sidecar / EVENT_WRITE_FAILURES, failure)
    except OSError:
        pass


def _best_effort_unknown_event(sidecar: Path, record: dict[str, Any], reason: str) -> None:
    """：unknown 单列报告，统一走公共事件入口（C-6），不抛异常打断收尾。"""
    append_stop_confirmation_event(sidecar, record, "stop_residual_unknown", reason=reason)


def _capture_birth_identity(pid: int) -> dict[str, Any] | None:
    """：登记账本 pid 时一并采集出生身份，供后续校验 PID 复用。
    返回可被 _same_birth 直接使用的结构；读不到返回 None（unknown 单列）。"""
    try:
        created = psutil.Process(pid).create_time()
    except (psutil.NoSuchProcess, psutil.AccessDenied, PermissionError, OSError, ValueError):
        return None
    saved: dict[str, Any] = {"create_time": created, "linux_start_ticks": None}
    if sys.platform.startswith("linux"):
        try:
            birth = _linux_birth(pid)
        except (psutil.NoSuchProcess, OSError, ValueError):
            birth = None
        if birth is not None:
            saved.update(
                linux_boot_id=birth[0],
                linux_start_ticks=birth[1],
                linux_boot_time=created - birth[1] / os.sysconf("SC_CLK_TCK"),
            )
    return saved


def _ledger_entries(path: Path) -> tuple[list[dict[str, Any]], bool, bool]:
    """/C-5/：读回账本最近 LEDGER_MAX_ENTRIES 条（带出生身份与时间戳）。
    返回 (entries, read_ok, absent)：读失败/损坏行 read_ok=False，调用方必须保守
    判 unknown + 有残留；absent=True 表示账本从未存在（不是读失败），调用方单列
    unknown 报告但不置 residual —— 确定没有任何候选登记，干净 run 仍可确认停止，
    绝不把「没有账本」写成硬失败（B1 诚信红线）。上限避免无限累积叠加 PID 复用。"""
    if not path.exists():
        return [], True, True
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return [], False, False
    entries: list[dict[str, Any]] = []
    for line in lines[-LEDGER_MAX_ENTRIES:]:
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError:
            return [], False, False
        if isinstance(item, dict) and isinstance(item.get("pid"), int):
            entries.append(item)
    return entries, True, False


def _record_candidate_failures(
    path: Path, record: dict[str, Any], failures: list[dict[str, Any]]
) -> None:
    """候选身份失败单列成可核验账本并汇总：事件流 + 去重账本写入 research-state/<RUN_ID>/。
    事件字段仅 pid/reason/stage/timestamp/run_id，不含环境内容与凭据；unknown 是单列报告，
    不是静默跳过，也不会因为只在事件流出现就从所有集合消失。
    B2/N7：账本条目额外带出生身份，去重键为 (pid, create_time)，让 PID 复用后的新身份
    能重新登记；按 LEDGER_MAX_ENTRIES 上限重写，文件有界、不无限累积。"""
    if not failures:
        return
    sidecar = sidecar_dir(path, record)
    events = sidecar / "process-identity-events.jsonl"
    ledger = sidecar / "unverified-processes.jsonl"
    entries, read_ok, _ = _ledger_entries(ledger)
    if not read_ok:
        # 账本读失败不静默放行，单列 unknown；以本次失败重建账本，
        # 不把「读不到」当成「无登记」而削弱兜底。
        _best_effort_unknown_event(sidecar, record, "ledger_read_unknown")
        entries = []
    known = {(entry["pid"], (entry.get("birth") or {}).get("create_time")) for entry in entries}
    new_entries: list[dict[str, Any]] = []
    for failure in failures:
        pid = failure["pid"]
        birth = _capture_birth_identity(pid)
        key = (pid, (birth or {}).get("create_time"))
        if key in known:
            continue
        payload: dict[str, Any] = {
            "timestamp": utc_now(),
            "run_id": str(record.get("run_id") or "unknown"),
            "pid": pid,
            "reason": failure["reason"],
            "stage": failure["stage"],
        }
        try:
            _append_jsonl(events, payload)
        except OSError:
            _best_effort_unknown_event(sidecar, record, f"candidate_event_write_failed:pid={pid}")
        new_entries.append({**payload, "birth": birth})
        known.add(key)
    if new_entries:
        try:
            _write_jsonl(ledger, (entries + new_entries)[-LEDGER_MAX_ENTRIES:])
        except OSError:
            _best_effort_unknown_event(sidecar, record, "ledger_write_unknown")


def _candidate_reason(error: BaseException | str) -> str:
    if isinstance(error, RecoveryBlocked):
        return str(error).split(":", 1)[0] or "identity_unverified"
    return str(error) or "identity_unverified"


def _skip_candidate(
    failures: list[dict[str, Any]],
    pid: int,
    error: BaseException | str,
    stage: str,
    known: dict[int, Any],
    live: dict[int, psutil.Process],
) -> None:
    """候选进程身份无法验证：记事件/账本、从 known/live 剔除、绝不抛给上层。"""
    known.pop(pid, None)
    live.pop(pid, None)
    failures.append({"pid": pid, "reason": _candidate_reason(error), "stage": stage})


def _ancestor_bound(process: psutil.Process, saved: dict[str, Any], nonce: str) -> bool:
    """：带 nonce_ancestor 的成员是 Linux 上经祖先链验证的孤儿句柄。停止确认
    阶段用它判断是否单列一条 ancestor_unknown —— 它只影响 unknown 事件文本，不参与
    residual 与 stopped 判定（_probe_identity 走到这里已是「仍存活」）。
    判定口径：此刻父链上仍存在带 nonce 的活祖先即算仍然绑定，该祖先允许与登记时
    不同（Playwright 的 Node 中间进程先退出会让最近祖先上移，属于正常生命周期）。
    读不到或父链上已无带 nonce 的活祖先返回 False（记 unknown）。非 Linux
    不产出该字段，无从也无需比对，交给出生身份判定。"""
    expected = saved.get("nonce_ancestor")
    if expected is None or not sys.platform.startswith("linux"):
        return True
    try:
        return _nonce_ancestor(process, nonce) is not None
    except (RecoveryBlocked, psutil.NoSuchProcess, psutil.AccessDenied, PermissionError):
        return False


def _probe_identity(pid: int, saved: dict[str, Any], nonce: str, unknown: list[str]) -> bool:
    """：返回 True 表示「不能确证该 pid 的本 run 身份已退出」。缺出生身份
    （C-5 读不到）先归 unknown 保守；再用出生身份排除 PID 复用（不匹配 => 旧
    进程确证退出，返回 False）、核对祖先链归属，最后读状态。status() 读不到或
    祖先链判定不了都记 unknown 并保守判有残留；只有 NoSuchProcess 或 zombie
    （且出生身份一致）才由调用方当作确证退出。"""
    if not isinstance(saved.get("create_time"), (int, float)):
        # C-5：缺 create_time 原本让 _same_birth 抛 KeyError 打断收尾；读不到一律
        # 归 unknown + 保守有残留，绝不把「读不到」当成「无残留」。
        unknown.append(f"birth_identity_unknown:pid={pid}")
        return True
    process = psutil.Process(pid)
    if not _same_birth(process, saved):
        return False
    if process.status() == psutil.STATUS_ZOMBIE:
        return False
    # 走到这里说明进程仍存活且出生身份一致 => 确有残留。_ancestor_bound 只用来
    # 决定要不要单列一条 ancestor_unknown，不参与 residual 判定。
    if not _ancestor_bound(process, saved, nonce):
        unknown.append(f"ancestor_unknown:pid={pid}")
    return True


def _run_start_epoch(record: dict[str, Any]) -> float | None:
    """：run 起点（control.created_at）转 epoch，供账本候选 create_time 比对。
    解析失败返回 None —— 没有可用起点就不能据此确证无血缘，保守计残留。"""
    try:
        return datetime.fromisoformat(str(record.get("created_at") or "")).timestamp()
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _ledger_candidate_lineage(
    pid: int,
    saved: dict[str, Any],
    unknown: list[str],
    *,
    member_pids: set[int],
    own_pids: set[int],
    controller_pid: int,
    run_start_epoch: float | None,
) -> bool:
    """：账本候选「身份可读且存活」后的血缘归属判定，全程不读 environ。
    返回 True = 「判定不了血缘 / 确属本 run 后代」=> 计残留、stop_owned 绝不写
    stopped=True；返回 False = 「确证与本 run 无血缘」=> 单列 unknown、不计残留，
    保 Z2 无关同 pgid 进程不把 run 永久卡死。

    信号仅用：已有的 nonce_ancestor、候选/父链与 members(含 leader) 的交集、
    psutil parents() pid 链与控制器进程树(own) 的关系、create_time 与 run 起点的
    关系；绝不依赖 environ 可读性，Linux 生产路径同样成立。"""
    # (a) 兼容分支：账本条目目前只写扁平出生身份（_capture_birth_identity），
    # 不含 nonce_ancestor，所以这条当前不可达；保留是为了万一将来账本写入
    # 祖先证据时按保守方向计残留。它只影响 residual，不构成任何发信号授权。
    if saved.get("nonce_ancestor") is not None:
        unknown.append(f"ledger_lineage_nonce_ancestor:pid={pid}")
        return True
    # (b) 候选自身就是已登记成员 => 本 run 权威句柄，绝不判无血缘。
    if pid in member_pids:
        unknown.append(f"ledger_lineage_member:pid={pid}")
        return True
    # (c) create_time 明确早于 run 起点 => 进程比 run 还老，确证无血缘。
    created = saved.get("create_time")
    if (
        run_start_epoch is not None
        and isinstance(created, (int, float))
        and created < run_start_epoch
    ):
        unknown.append(f"ledger_candidate_unknown:pid={pid}:older_than_run")
        return False
    # (d) 读 parents() pid 链（不读 environ）；读不到 => 判定不了，保守计残留。
    try:
        chain = [parent.pid for parent in psutil.Process(pid).parents()]
    except (
        psutil.NoSuchProcess,
        psutil.AccessDenied,
        PermissionError,
        OSError,
        ValueError,
    ):
        unknown.append(f"ledger_lineage_unknown:pid={pid}")
        return True
    # (e) 父链与 members/leader 有交集 => 本 run 后代，计残留。
    if any(ancestor in member_pids for ancestor in chain):
        unknown.append(f"ledger_lineage_descendant:pid={pid}")
        return True
    # (f) 父链里出现「既不在控制器进程树、也不是本 run 成员」的中间父进程 =>
    # 真孤儿换 pgid / 被中间层收养，判定不了血缘，保守计残留。
    if any(ancestor not in own_pids for ancestor in chain):
        unknown.append(f"ledger_lineage_unknown:pid={pid}")
        return True
    # (g) 父链完全落在控制器进程树内、且直接父就是控制器自己 => 该进程由控制器
    # 直接持有、非本 run 后代，确证无血缘（ 无关同 pgid 进程）；单列 unknown。
    if chain and chain[0] == controller_pid:
        unknown.append(f"ledger_candidate_unknown:pid={pid}")
        return False
    # (h) 其余（含父进程已退出、被 init 收养的 reparent 孤儿，直接父 != 控制器）：
    # 判定不了血缘，保守计残留。
    unknown.append(f"ledger_lineage_unknown:pid={pid}")
    return True


def _probe_ledger_candidate(
    pid: int,
    saved: dict[str, Any],
    unknown: list[str],
    *,
    member_pids: set[int],
    own_pids: set[int],
    controller_pid: int,
    run_start_epoch: float | None,
) -> bool:
    """/C-5/：账本条目（pgid 扫描 / 候选失败产物）先做「读不到」探测，
    存活且身份可读时再做血缘归属判定，返回是否需保守计残留。

    - 缺出生身份 / status() 读不到 / 权限结构异常 => 单列 unknown + 保守 True
      （B1 诚信红线：绝不把「读不到」当成「无残留」）。
    - 进程已退出、zombie、或出生身份不匹配（PID 复用）=> 确证旧进程退出，False。
    - 身份可读且存活 => 交给 _ledger_candidate_lineage 做不依赖 environ 的归属
      判定：确证与本 run 无血缘 => 单列 unknown + False（Z2 不回退）；判定不了
      血缘或父链与 members 有交集（本 run 后代，含真孤儿换 pgid）=> True，
      stop_owned 绝不写 stopped=True（Z5）。"""
    if not isinstance(saved.get("create_time"), (int, float)):
        unknown.append(f"birth_identity_unknown:pid={pid}")
        return True
    try:
        process = psutil.Process(pid)
        if not _same_birth(process, saved):
            return False  # PID 复用：该 pid 已不是账本记录时的进程，读得到
        status = process.status()  # 触发「读不到」探测，并确认是否 zombie
    except psutil.NoSuchProcess:
        return False  # 已退出，读得到
    except (
        psutil.AccessDenied,
        PermissionError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
    ):
        unknown.append(f"ledger_status_unknown:pid={pid}")
        return True  # 读不到，保守
    if status == psutil.STATUS_ZOMBIE:
        return False  # zombie 视作已退出，读得到
    # 身份可读且存活：血缘归属判定（），不依赖 environ。
    return _ledger_candidate_lineage(
        pid,
        saved,
        unknown,
        member_pids=member_pids,
        own_pids=own_pids,
        controller_pid=controller_pid,
        run_start_epoch=run_start_epoch,
    )


def _stop_confirmation_residual(
    record: dict[str, Any], session: dict[int, int], path: Path, *, ignore_pid: int | None = None
) -> bool:
    """停止确认独立兜底（/C-5/）：以「已验证身份」为权威句柄，
    账本候选存活时再做不依赖 environ 的血缘归属判定，绝不靠裸 pid 或
    「读不读得到」直接下结论。

    - record["members"]（启动登记时已验证的 create_time / linux_boot_id /
      linux_start_ticks / nonce_ancestor）逐条校验 PID 复用；出生身份不匹配说明
      该 pid 已属于别的进程，本 run 旧进程确证退出。
    - 身份未验证账本（pgid 扫描 / 候选失败产物）在「身份可读且存活」时先做
      血缘归属判定（Z5）：用 parents() pid 链与 members/leader 的交集、
      create_time 与 run 起点的关系、已有的 nonce_ancestor、控制器进程树归属，
      全程不读 environ。确证与本 run 无血缘 => 单列 unknown、不计残留（Z2 无关
      同 pgid 进程不把 run 永久卡死）；判定不了血缘或父链与 members 有交集
      （本 run 后代，含真孤儿换 pgid / reparent）=> residual=True、stop_owned
      绝不写 stopped=True。
    - 「读不到」一律保守：账本 status()/出生身份读不到、缺字段、账本读失败、
      POLLNVAL、权限异常都写结构化 unknown 事件并判有残留（返回 True，
      绝不写 stopped），B1 不回退、绝不把读不到当无残留（C-5）。
    - 账本文件不存在 = 确定没有任何候选登记，只单列 ledger_absent_unknown
      报告、不置 residual，干净 run 仍可确认停止（不把「没有账本」写成硬失败）。
    - pgid 扫描结果只作 unknown 单列，不决定 residual 的 True/False（B2）。
    """
    sidecar = sidecar_dir(path, record)
    nonce = str(record.get("nonce") or "")
    own = {os.getpid(), *(p.pid for p in psutil.Process().parents())}
    controller_pid = os.getpid()
    member_pids = {
        saved["pid"]
        for saved in record.get("members", [])
        if isinstance(saved, dict) and isinstance(saved.get("pid"), int)
    }
    run_start_epoch = _run_start_epoch(record)
    unknown: list[str] = []
    residual = False

    def consider(pid: int, saved: dict[str, Any]) -> None:
        """按已验证身份判定单个成员句柄；读不到一律 unknown + 保守有残留。"""
        nonlocal residual
        if pid in own or pid == ignore_pid:
            return
        try:
            if _probe_identity(pid, saved, nonce, unknown):
                residual = True  # 仍存活，或祖先归属读不到：确有残留 / 保守不误放行
        except psutil.NoSuchProcess:
            return  # 确证进程已退出
        except (
            psutil.AccessDenied,
            PermissionError,
            OSError,
            ValueError,
            KeyError,
            TypeError,
        ) as error:
            # C-5：缺字段/类型异常也归 unknown 保守，绝不抛穿打断收尾。
            unknown.append(f"stop_identity_unknown:pid={pid}:{type(error).__name__}")
            residual = True

    # (1) 启动登记成员：已验证的权威身份句柄。
    for saved in record.get("members", []):
        if not isinstance(saved, dict) or not isinstance(saved.get("pid"), int):
            unknown.append("member_structure_unknown")
            residual = True
            continue
        consider(saved["pid"], saved)

    # (2) 身份未验证账本：读失败 / 缺字段归 unknown 保守；存活且身份可读则做
    # 血缘归属判定。文件缺失只单列报告、不置 residual（干净 run 可确认停止）。
    ledger_path = sidecar / "unverified-processes.jsonl"
    entries, read_ok, absent = _ledger_entries(ledger_path)
    if absent:
        unknown.append("ledger_absent_unknown")
    if not read_ok:
        unknown.append("ledger_read_unknown")
        residual = True
    for entry in entries:
        birth = entry.get("birth")
        if not isinstance(birth, dict):
            unknown.append(f"ledger_birth_unknown:pid={entry['pid']}")
            residual = True
            continue
        if entry["pid"] in own:
            continue
        if _probe_ledger_candidate(
            entry["pid"],
            birth,
            unknown,
            member_pids=member_pids,
            own_pids=own,
            controller_pid=controller_pid,
            run_start_epoch=run_start_epoch,
        ):
            residual = True  # 读不到 / 判定不了血缘 / 本 run 后代 => 保守有残留

    # (3) pidfd 会话句柄：POLLIN 表示进程已退出；poll 空表示仍存活；
    # POLLNVAL（fd 无效「读不到」）与 poll 异常按 unknown 保守处理（C-5）。
    for pid, fd in session.items():
        if pid == ignore_pid:
            continue
        try:
            poller = select.poll()
            poller.register(fd, select.POLLIN)
            events = poller.poll(0)
            if any(mask & POLLNVAL_MASK for _, mask in events):
                unknown.append(f"pidfd_pollnval:fd={fd}")
                residual = True
            elif not events:
                residual = True  # fd 不可读：对应进程仍存活
        except (OSError, ValueError) as error:
            unknown.append(f"pidfd_unknown:fd={fd}:{type(error).__name__}")
            residual = True

    # (4) 进程组扫描：只作 unknown 单列，绝不直接决定 residual 的 True/False（）。
    groups = {
        saved.get("pgid")
        for saved in record.get("members", [])
        if isinstance(saved, dict) and isinstance(saved.get("pgid"), int)
    }
    if groups:
        try:
            for process in psutil.process_iter(["pid"]):
                try:
                    if process.pid in own or os.getpgid(process.pid) not in groups:
                        continue
                    unknown.append(f"pgid_scan_candidate:pid={process.pid}")
                except (
                    psutil.NoSuchProcess,
                    psutil.AccessDenied,
                    PermissionError,
                    ProcessLookupError,
                    OSError,
                ):
                    continue
        except (OSError, ValueError) as error:
            unknown.append(f"pgid_scan_unknown:{type(error).__name__}")

    for reason in dict.fromkeys(unknown):
        _best_effort_unknown_event(sidecar, record, reason)
    return residual


def track(
    record: dict[str, Any],
    path: Path,
    session: dict[int, int] | None = None,
    *,
    reparent_to: dict[str, Any] | None = None,
) -> list[psutil.Process]:
    validate_control(record)
    known = {item["pid"]: item for item in record["members"]}
    live: dict[int, psutil.Process] = {}
    failures: list[dict[str, Any]] = []
    for saved in list(known.values()):
        fd = session.get(saved["pid"]) if session is not None else None
        # 已登记成员的 matching() 失败保留阻断语义，不在此降级。
        # 祖先上移（Playwright 的 Node 中间进程先退出、或收养后父链变短）已由 matching()
        # 直接接受，不会再抛 nonce_ancestor_changed，因此这里不再保留「按新祖先重新绑定」
        # 的兜底分支——归属始终由 identity() 实时证明，不需要历史祖先记录。
        process = (
            _session_match(saved, record["nonce"], fd)
            if fd is not None
            else matching(saved, record["nonce"])
        )
        if process is not None:
            try:
                if fd is None:
                    # 记录里的 nonce_ancestor 只在这一支被刷新：同一个 pid 首次被 track
                    # 时若已有 pidfd，写回的永远是登记值，否则可能是后来上移后的值。
                    # 因此该字段既不能当「登记快照」读，也不能当最新血缘读；它不参与
                    # 授权（授权由 identity() 现场证明），只作审计线索。若将来要记
                    # 「祖先上移」事件，比较必须放在这个分支之外，否则永远看不到。
                    known[process.pid] = identity(process, record["nonce"])
                live[process.pid] = process
                for child in process.children(recursive=True):
                    try:
                        if (
                            reparent_to is not None
                            and session is not None
                            and child.pid in session
                            and _session_match(
                                known[child.pid], record["nonce"], session[child.pid]
                            )
                            is None
                        ):
                            # 暂停的 subreaper 尚未 wait；pidfd 确认退出的 zombie 不再执行。
                            continue
                        if session is None or child.pid not in session:
                            known[child.pid] = identity(child, record["nonce"])
                        live[child.pid] = child
                    except psutil.NoSuchProcess:
                        pass
                    except (RecoveryBlocked, psutil.AccessDenied, PermissionError) as error:
                        # 候选子进程身份无法验证：写事件/账本、不纳入 known/live、不抛上层。
                        _skip_candidate(failures, child.pid, error, "child_candidate", known, live)
            except psutil.NoSuchProcess:
                pass
    # Chrome可建立自己的session；登记过的PGID帮助在祖先死亡后发现未登记成员。
    groups = {item["pgid"] for item in known.values() if item.get("pgid") is not None}
    for process in psutil.process_iter(["pid"]):
        try:
            if os.getpgid(process.pid) in groups and process.pid not in known:
                known[process.pid] = identity(psutil.Process(process.pid), record["nonce"])
                live[process.pid] = process
        except (psutil.NoSuchProcess, ProcessLookupError):
            pass
        except (psutil.AccessDenied, PermissionError):
            # 权限不足无法读候选身份：单列 unknown，绝不升级成 RecoveryBlocked 杀 run。
            _skip_candidate(
                failures, process.pid, "candidate_permission", "pgid_candidate", known, live
            )
        except RecoveryBlocked as error:
            _skip_candidate(failures, process.pid, error, "pgid_candidate", known, live)
    _record_candidate_failures(path, record, failures)
    record["members"] = list(known.values())
    write_json(path, record)
    return list(live.values())


def _subreaper_enabled(record: dict[str, Any], path: Path) -> bool:
    if not sys.platform.startswith("linux") or not record.get("members"):
        return False
    try:
        marker = json.loads(path.with_name(path.name + ".subreaper.json").read_bytes())
        leader = record["members"][0]
        return (
            marker.get("enabled") is True
            and marker.get("pid") == leader["pid"]
            and marker.get("nonce") == record["nonce"]
            and marker.get("birth")
            == [leader.get("linux_boot_id"), leader.get("linux_start_ticks")]
        )
    except (OSError, ValueError, AttributeError, KeyError):
        return False


def _stop_subreaper(record: dict[str, Any], path: Path) -> None:
    """停止阶段保留收养入口，直至已发现的后代退出。"""
    leader = record["members"][0]
    leader_fd = _open_session_handle(leader, record["nonce"])
    if leader_fd is None:
        raise RecoveryBlocked("subreaper_entry_exited")
    session = {leader["pid"]: leader_fd}
    paused = False
    try:
        getattr(signal, "pidfd_send_signal")(leader_fd, signal.SIGSTOP)
        paused = True
        pause_deadline = time.monotonic() + 1
        while time.monotonic() < pause_deadline:
            process = _session_match(leader, record["nonce"], leader_fd)
            if process is None:
                raise RecoveryBlocked("subreaper_entry_exited")
            if process.status() == psutil.STATUS_STOPPED:
                break
            time.sleep(0.01)
        else:
            raise RecoveryBlocked("subreaper_pause_unconfirmed")

        for sig, duration in (
            (signal.SIGTERM, STOP_SIGTERM_WAIT_SECONDS),
            (signal.SIGKILL, STOP_SIGKILL_WAIT_SECONDS),
        ):
            deadline = time.monotonic() + duration
            signalled: set[int] = set()
            while time.monotonic() < deadline:
                members = track(record, path, session, reparent_to=leader)
                descendants = [item for item in members if item.pid != leader["pid"]]
                for process in reversed(descendants):
                    saved = next(item for item in record["members"] if item["pid"] == process.pid)
                    fd = session.get(process.pid)
                    if fd is None:
                        fd = _open_session_handle(saved, record["nonce"])
                        if fd is not None:
                            session[process.pid] = fd
                    if fd is not None and process.pid not in signalled:
                        if _session_match(saved, record["nonce"], fd) is not None:
                            try:
                                getattr(signal, "pidfd_send_signal")(fd, sig)
                            except ProcessLookupError:
                                pass
                        signalled.add(process.pid)
                if not descendants and not _stop_confirmation_residual(
                    record, session, path, ignore_pid=leader["pid"]
                ):
                    getattr(signal, "pidfd_send_signal")(leader_fd, signal.SIGKILL)
                    paused = False
                    # 保留本次 pidfd 直到入口和后代的停止确认完成。
                    while True:
                        remaining = track(record, path, session, reparent_to=leader)
                        if not remaining and not _stop_confirmation_residual(record, session, path):
                            record["stopped"] = True
                            write_json(path, record)
                            return
                        if time.monotonic() >= deadline:
                            break
                        time.sleep(0.05)
                    raise RecoveryBlocked("owned_members_survived_stop")
                time.sleep(0.05)
        raise RecoveryBlocked("owned_members_survived_stop")
    finally:
        if paused:
            try:
                getattr(signal, "pidfd_send_signal")(leader_fd, signal.SIGCONT)
            except ProcessLookupError:
                pass
        for fd in session.values():
            os.close(fd)


def stop_owned(record: dict[str, Any], path: Path) -> None:
    # 周期性 recover 会重复调用 stop_owned：已确认全停直接幂等短路，
    # 不重跑身份判定、不重复发信号。
    if record.get("stopped") is True:
        return
    if _subreaper_enabled(record, path):
        _stop_subreaper(record, path)
        return
    session: dict[int, int] = {}
    try:
        members = track(record, path, session)
        for sig in (signal.SIGTERM, signal.SIGKILL):
            # 必须在仍有可验证祖先时取得句柄，不能靠持久记录授权孤儿。
            for process in members:
                saved = next(i for i in record["members"] if i["pid"] == process.pid)
                if saved.get("nonce_ancestor") is not None and process.pid not in session:
                    fd = _open_session_handle(saved, record["nonce"])
                    if fd is not None:
                        session[process.pid] = fd
            for process in reversed(members):
                saved = next(i for i in record["members"] if i["pid"] == process.pid)
                fd = session.get(process.pid)
                checked = (
                    _session_match(saved, record["nonce"], fd)
                    if fd is not None
                    else matching(saved, record["nonce"])
                )
                if checked:
                    try:
                        if fd is not None:
                            getattr(signal, "pidfd_send_signal")(fd, sig)
                        else:
                            checked.send_signal(sig)
                    except (psutil.NoSuchProcess, ProcessLookupError):
                        pass
            wait_seconds = (
                STOP_SIGTERM_WAIT_SECONDS if sig == signal.SIGTERM else STOP_SIGKILL_WAIT_SECONDS
            )
            deadline = time.monotonic() + wait_seconds
            while time.monotonic() < deadline:
                # :326 等待循环每 50ms 仍调 track（同一函数，候选降级一并生效）。
                # 停止确认不得只依赖裁剪后的 known/live：加不依赖候选身份判定的
                # 独立兜底，任一权威信号显示仍有存活后代就绝不写 stopped=True。
                members = track(record, path, session)
                if not members and not _stop_confirmation_residual(record, session, path):
                    record["stopped"] = True
                    write_json(path, record)
                    return
                time.sleep(0.05)
        raise RecoveryBlocked("owned_members_survived_stop")
    finally:
        for fd in session.values():
            os.close(fd)
