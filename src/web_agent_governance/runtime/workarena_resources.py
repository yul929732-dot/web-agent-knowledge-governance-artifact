"""私有资源归属账本与历史恢复额度；不进入公开 Episode。"""

import json
import os
import secrets
import uuid
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from web_agent_governance.evidence.export import sha256_bytes, write_json

DEFAULT_ROOT = Path.home() / ".local/share/web-agent-knowledge-governance/workarena"
APPROVED_HOST: Final = "https://workarenapublic25.service-now.com"
OLD_RUN: Final = "79fd413774b646828cf2ade3e929437c"
PLAN_HASH: Final = "a67bf0f86be75803d055c4e81e169c95cf801df03729df7771d190a1d26a5e60"
APPROVAL_HASH: Final = "ad7b35cb61c0350ce48e2a4a7af4da5a2cc5a25452ea6fa5fac3a53a0b0ece8c"

HISTORICAL_MAPPING_HASH: Final = "5ee73cbbfc5defb71ecf4bccd9ccfa7f7767508a5731a135ad66c90a4353a0cc"


class WorkArenaError(RuntimeError):
    """只携带稳定安全 reason，不保存上游消息或原始响应。"""

    failure_origin: str = "unknown"
    http_status: int | None = None


class PrivateModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class LegacyLedger(PrivateModel):
    schema_version: Literal[1]
    run_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
    attempt_id: str
    nonce: str
    instance_host: Literal["https://workarenapublic25.service-now.com"]
    state: Literal["resource_cleanup_confirmed"]
    user_sysid: str = Field(pattern=r"^[0-9a-f]{32}$")

    @model_validator(mode="after")
    def valid_identity(self) -> "LegacyLedger":
        if (
            str(uuid.UUID(self.attempt_id)) != self.attempt_id
            or str(uuid.UUID(self.nonce)) != self.nonce
        ):
            raise ValueError("legacy_identity_invalid")
        return self


class ResourceLedger(PrivateModel):
    schema_version: Literal[2] = 2
    run_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
    attempt_id: str
    nonce: str | None
    instance_host: Literal["https://workarenapublic25.service-now.com"]
    state: Literal[
        "setup_intent",
        "create_attempted",
        "own_user_recorded",
        "resource_cleanup_confirmed",
        "no_resource_created",
    ]
    marker: str = Field(pattern=r"^wkg_[0-9a-f]{32}$")
    user_sysid: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    authentication_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    create_attempted: bool = False
    native_teardown_attempted: bool = False

    @model_validator(mode="after")
    def valid_state(self) -> "ResourceLedger":
        if self.state == "no_resource_created" and self.nonce is None:
            raise ValueError("resource_terminal_nonce_required")
        if self.state in {"setup_intent", "no_resource_created"}:
            if (
                self.create_attempted
                or self.user_sysid is not None
                or self.native_teardown_attempted
            ):
                raise ValueError("resource_state_invalid")
        elif self.state == "create_attempted":
            if (
                not self.create_attempted
                or self.user_sysid is not None
                or self.native_teardown_attempted
            ):
                raise ValueError("resource_state_invalid")
        elif not self.create_attempted or self.user_sysid is None:
            raise ValueError("resource_state_invalid")
        return self


def private_write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    temporary = path.with_name(path.name + ".tmp")
    # 先设置权限再写内容；同目录 replace 和目录 fsync 继承既有原子写契约。
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(descriptor, 0o600)
    os.close(descriptor)
    write_json(path, data)


def authentication_fingerprint(marker: str, username: str) -> str:
    # 仅存带随机 marker 的原批准身份指纹；不保存用户名或密码。
    return sha256_bytes(
        json.dumps([APPROVED_HOST, marker, username], separators=(",", ":")).encode()
    )


def new_ledger(
    run_id: str,
    attempt_id: str,
    nonce: str | None,
    authentication_name: str,
) -> ResourceLedger:
    marker = "wkg_" + secrets.token_hex(16)
    return ResourceLedger(
        run_id=run_id,
        attempt_id=attempt_id,
        nonce=nonce,
        instance_host=APPROVED_HOST,
        state="setup_intent",
        marker=marker,
        authentication_sha256=authentication_fingerprint(marker, authentication_name),
    )


def load_ledger(path: Path) -> ResourceLedger:
    try:
        ledger = ResourceLedger.model_validate_json(path.read_bytes())
        if str(uuid.UUID(ledger.attempt_id)) != ledger.attempt_id:
            raise ValueError
        if ledger.nonce is not None and str(uuid.UUID(ledger.nonce)) != ledger.nonce:
            raise ValueError
        if ledger.state == "no_resource_created" and (
            ledger.create_attempted or ledger.user_sysid is not None
        ):
            raise ValueError
        if ledger.state in {"own_user_recorded", "resource_cleanup_confirmed"} and (
            not ledger.create_attempted or ledger.user_sysid is None
        ):
            raise ValueError
        return ledger
    except (OSError, ValueError):
        raise WorkArenaError("resource_ledger_invalid") from None


def save_ledger(path: Path, ledger: ResourceLedger) -> None:
    checked = ResourceLedger.model_validate(ledger.model_dump(mode="json"))
    private_write(path, checked.model_dump(mode="json"))


class Acceptance(PrivateModel):
    schema_version: Literal[1] = 1
    phase: Literal["acceptance-v1"] = "acceptance-v1"
    decision: Literal["accepted_unresolved"] = "accepted_unresolved"
    approved_by: str = "researcher"
    approval_sha256: Literal["ad7b35cb61c0350ce48e2a4a7af4da5a2cc5a25452ea6fa5fac3a53a0b0ece8c"] = (
        APPROVAL_HASH
    )
    plan_sha256: Literal["a67bf0f86be75803d055c4e81e169c95cf801df03729df7771d190a1d26a5e60"] = (
        PLAN_HASH
    )
    canonical_root: str
    instance_host: Literal["https://workarenapublic25.service-now.com"] = APPROVED_HOST
    unresolved_run_id: Literal["79fd413774b646828cf2ade3e929437c"] = OLD_RUN
    historical_file_sha256: dict[str, str]
    checks: Literal[2] = 2
    runs: Literal[1] = 1


class Reservation(PrivateModel):
    mode: Literal["check", "run"]
    run_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class Budget(PrivateModel):
    acceptance_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    check_used: int = Field(default=0, ge=0, le=2)
    run_used: int = Field(default=0, ge=0, le=1)
    failed: bool = False
    reservations: list[Reservation] = Field(default_factory=list, max_length=3)


def initialize_acceptance(approval_path: Path) -> Path:
    """root 在人类授权和离线 review 后显式调用；固定目录不可重建续额度。"""
    raw = approval_path.read_bytes()
    if sha256_bytes(raw) != APPROVAL_HASH:
        raise WorkArenaError("human_approval_mismatch")
    approval = json.loads(raw)
    root = DEFAULT_ROOT.absolute()
    if root.resolve() != root or any(p.is_symlink() for p in [root, *root.parents]):
        raise WorkArenaError("acceptance_canonical_path_required")
    if (
        approval.get("plan_sha256") != PLAN_HASH
        or approval.get("canonical_root") != str(root)
        or approval.get("instance_host") != APPROVED_HOST
        or approval.get("unresolved_run_id") != OLD_RUN
        or approval.get("budget")
        != {
            "configuration_gets": 2,
            "checks": 2,
            "runs": 1,
            "model_calls": 8,
        }
    ):
        raise WorkArenaError("human_approval_mismatch")
    manifest = Acceptance(
        canonical_root=str(root), historical_file_sha256=approval["historical_file_sha256"]
    )
    validate_historical(root, manifest)
    directory = root / "control/acceptance"
    try:
        directory.mkdir(mode=0o700)
    except FileExistsError:
        raise WorkArenaError("acceptance_already_initialized") from None
    path = directory / "acceptance.json"
    private_write(path, manifest.model_dump(mode="json"))
    private_write(
        directory / "budget.json",
        Budget(acceptance_sha256=sha256_bytes(path.read_bytes())).model_dump(mode="json"),
    )
    return path


def validate_historical(root: Path, manifest: Acceptance) -> None:
    digest = sha256_bytes(
        json.dumps(manifest.historical_file_sha256, sort_keys=True, separators=(",", ":")).encode()
    )
    if digest != HISTORICAL_MAPPING_HASH:
        raise WorkArenaError("historical_mapping_not_approved")
    # control/blocked.json 是旧事故批次的全局熔断标记，已不再作为每次 run
    # 准入，也不再列为验收最小键。历史冻结产物本身不移动、不删除，因此
    # HISTORICAL_MAPPING_HASH 与逐文件 sha 校验不受破坏；三层校验全部保留，
    # 绝不因降级准入而删掉校验本身。
    required = {
        "control/preflight.json",
        f"control/{OLD_RUN}.ledger.json",
        f"control/{OLD_RUN}.json",
        f"checks/{OLD_RUN}/cleanup-summary.json",
    }
    if not required.issubset(manifest.historical_file_sha256):
        raise WorkArenaError("historical_binding_missing")
    try:
        for relative, digest in manifest.historical_file_sha256.items():
            target = (root / relative).resolve()
            if Path(relative).is_absolute() or not target.is_relative_to(root):
                raise ValueError
            if sha256_bytes(target.read_bytes()) != digest:
                raise ValueError
    except (OSError, ValueError):
        raise WorkArenaError("historical_binding_changed") from None


def _canonical_uuid(value: Any) -> bool:
    """与 workarena.canonical_uuid 等价的本地实现：workarena.py 已导入本模块，
    反向导入会形成循环依赖，故审计侧就地校验。B-6：F4 把硬准入改写成只读审计时
    漏掉了 canonical_uuid(parsed.nonce)，补回以恢复原准入强度，绝不降低审计。"""
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def audit_historical_ledgers(root: Path, manifest: Acceptance | None = None) -> dict[str, Any]:
    """只读显式审计（）：列出历史 setup 账本中尚未 resource_cleanup_confirmed 的 run。

    F4 之前这段全量 glob 是每次 run 的硬准入，任一历史账本未确认就熔断整条链；
    现改为只读、不抛阻断、不写盘的显式审计入口，由 workarena-audit-ledgers
    子命令按需调用。返回扫描数与未确认清单，使被降级的对象仍可核验、
    不从所有集合消失；不改动任何账本，父库复位/隔离证据与 reset.json 不受影响。
    """
    unresolved: list[str] = []
    scanned = 0
    for ledger_file in sorted((root / "control").glob("*.ledger.json")):
        scanned += 1
        try:
            ledger = json.loads(ledger_file.read_bytes())
            if ledger.get("run_id") != ledger_file.name.removesuffix(".ledger.json"):
                unresolved.append(ledger_file.name)
                continue
            if manifest is not None and ledger_file.name == f"{OLD_RUN}.ledger.json":
                continue
            if ledger.get("schema_version") == 2:
                parsed = load_ledger(ledger_file)
                if parsed.state in {"no_resource_created", "resource_cleanup_confirmed"}:
                    source_control = json.loads(
                        ledger_file.with_name(parsed.run_id + ".json").read_bytes()
                    )
                    if (
                        source_control.get("stopped") is not True
                        or source_control.get("run_id") != parsed.run_id
                        or source_control.get("nonce") != parsed.nonce
                        or source_control.get("attempt_id") != parsed.attempt_id
                        or not _canonical_uuid(parsed.nonce)
                    ):
                        unresolved.append(ledger_file.name)
                        continue
                if parsed.state == "no_resource_created" and not parsed.create_attempted:
                    continue
            else:
                LegacyLedger.model_validate(ledger)
            if ledger.get("state") != "resource_cleanup_confirmed":
                unresolved.append(ledger_file.name)
        except (OSError, ValueError, WorkArenaError):
            unresolved.append(ledger_file.name)
    return {"scanned": scanned, "unresolved": unresolved}


def load_uncleaned_resources(root: Path) -> list[dict[str, Any]]:
    """处置读入口：只读汇总 research-state/<RUN_ID>/uncleaned-resources.jsonl
    里所有残留账号登记，供 workarena-cleanup-uncleaned 按 marker 逐条处置。

    每个 run 的侧车由 record_cleanup_unknown 写入；本函数不写盘、不改账本、
    不把 disposed 的行过滤掉（已处置标记也要能被审计读回）。损坏/不可读的
    行跳过但绝不抛阻断——读不到不等于已处置，仍由显式处置结果另行单列。
    """
    rows: list[dict[str, Any]] = []
    for ledger_file in sorted((root / "research-state").glob("*/uncleaned-resources.jsonl")):
        try:
            lines = ledger_file.read_text().splitlines()
        except OSError:
            continue
        for line in lines:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
    return rows


def load_acceptance(root: Path, path: Path) -> tuple[Acceptance, Budget]:
    canonical = DEFAULT_ROOT.absolute() / "control/acceptance/acceptance.json"
    if (
        root.absolute() != DEFAULT_ROOT.absolute()
        or path.absolute() != canonical
        or path.resolve() != canonical
        or any(p.is_symlink() for p in [path, *path.parents])
    ):
        raise WorkArenaError("acceptance_canonical_path_required")
    try:
        manifest = Acceptance.model_validate_json(path.read_bytes())
        budget = Budget.model_validate_json((path.parent / "budget.json").read_bytes())
        if manifest.canonical_root != str(root.resolve()) or budget.acceptance_sha256 != (
            sha256_bytes(path.read_bytes())
        ):
            raise ValueError
        expected_checks = sum(r.mode == "check" for r in budget.reservations)
        expected_runs = sum(r.mode == "run" for r in budget.reservations)
        if (expected_checks, expected_runs) != (budget.check_used, budget.run_used):
            raise ValueError
        # 每个预扣都绑定已存在的独占 reservation；缺失/重建计数不能恢复额度。
        reservations = list(path.parent.glob("reservation-*.json"))
        if len(reservations) != len(budget.reservations):
            raise ValueError
        for reservation in budget.reservations:
            if json.loads(
                (path.parent / f"reservation-{reservation.run_id}.json").read_bytes()
            ) != reservation.model_dump(mode="json"):
                raise ValueError
    except (OSError, ValueError, KeyError):
        raise WorkArenaError("acceptance_or_budget_invalid") from None
    validate_historical(root, manifest)
    return manifest, budget


def reserve_episode(root: Path, path: Path, mode: str, run_id: str) -> None:
    """必须在固定实例锁内逐 episode 调用；失败/中断不退款。"""
    _, budget = load_acceptance(root, path)
    if budget.failed:
        raise WorkArenaError("batch_failed")
    if mode == "check":
        if budget.check_used >= 2 or budget.run_used:
            raise WorkArenaError("check_budget_exhausted")
        budget.check_used += 1
    elif mode == "run":
        if budget.check_used != 2 or budget.run_used:
            raise WorkArenaError("run_budget_or_checks_invalid")
        proof = json.loads((path.parent / "preflight.json").read_bytes())
        if proof.get("status") != "consistent" or proof.get("checks") != [
            str(root / "checks" / r.run_id) for r in budget.reservations if r.mode == "check"
        ]:
            raise WorkArenaError("matching_batch_checks_required")
        budget.run_used += 1
    else:
        raise WorkArenaError("mode_invalid")
    reservation = Reservation.model_validate({"mode": mode, "run_id": run_id})
    reservation_path = path.parent / f"reservation-{run_id}.json"
    with reservation_path.open("x"):
        pass
    private_write(reservation_path, reservation.model_dump(mode="json"))
    budget.reservations.append(reservation)
    private_write(path.parent / "budget.json", budget.model_dump(mode="json"))


def fail_batch(path: Path) -> None:
    budget = Budget.model_validate_json((path.parent / "budget.json").read_bytes())
    budget.failed = True
    private_write(path.parent / "budget.json", budget.model_dump(mode="json"))
