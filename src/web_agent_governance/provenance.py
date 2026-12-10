"""观测当前加载的自有包bytes；磁盘身份不等于操作系统执行证明。"""

import hashlib
import importlib.metadata
import json
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from web_agent_governance.contracts import CodeVersion

SCHEMA = "observed-package-v1"


class RunnerProvenance(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    provenance_schema: Literal["observed-package-v1"]
    run_id: str = Field(min_length=1)
    attempt_id: str = Field(min_length=1)
    owner: str = Field(min_length=1)
    nonce: str = Field(min_length=1)
    code: CodeVersion
    package_files: dict[str, str]
    packages: dict[str, str | None]

    @field_validator("code", mode="before")
    @classmethod
    def observed_code(cls, value: Any) -> CodeVersion:
        code = CodeVersion.model_validate(value, strict=True)
        if code.provenance_status != "observed" or not re.fullmatch(
            r"[0-9a-f]{64}", code.observed_package_sha256 or ""
        ):
            raise ValueError("runner_code_invalid")
        return code

    @field_validator("package_files")
    @classmethod
    def package_manifest(cls, value: dict[str, str]) -> dict[str, str]:
        if not value:
            raise ValueError("runner_package_files_empty")
        for name, digest in value.items():
            path = PurePosixPath(name)
            if (
                path.is_absolute()
                or name != path.as_posix()
                or ".." in path.parts
                or "\\" in name
                or "\0" in name
                or "__pycache__" in path.parts
                or path.suffix not in {".py", ".sql"}
                or not re.fullmatch(r"[0-9a-f]{64}", digest)
            ):
                raise ValueError("runner_package_files_invalid")
        return value

    @field_validator("packages")
    @classmethod
    def package_names(cls, value: dict[str, str | None]) -> dict[str, str | None]:
        if any(not re.fullmatch(r"[a-zA-Z0-9_.-]+", name) for name in value):
            raise ValueError("runner_packages_invalid")
        return value


def observe_package(package_root: Path | None = None) -> tuple[CodeVersion, dict[str, str]]:
    root = (package_root or Path(__file__).parent).resolve()
    files = {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file() and p.suffix in {".py", ".sql"} and "__pycache__" not in p.parts
    }
    digest = hashlib.sha256(b"wkg-package-sha256-v1\0")
    for path, file_hash in sorted(files.items()):
        digest.update(path.encode("utf-8") + b"\0" + file_hash.encode("ascii") + b"\n")
    commit = None
    dirty = None
    # 仅所有观测文件均为tracked source时关联Git，wheel不借用上级仓库。
    try:
        tracked = subprocess.run(
            ["git", "ls-files", "--error-unmatch", "--", *files],
            cwd=root,
            capture_output=True,
            check=True,
        )
        if tracked.stdout and files:
            head = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True
            )
            status = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=root,
                capture_output=True,
                text=True,
                check=True,
            )
            commit, dirty = head.stdout.strip(), bool(status.stdout.strip())
    except (OSError, subprocess.CalledProcessError):
        pass
    try:
        version = importlib.metadata.version("web-agent-knowledge-governance")
    except importlib.metadata.PackageNotFoundError:
        version = None
    return CodeVersion(
        commit=commit,
        dirty=dirty,
        package_version=version,
        observed_package_sha256=digest.hexdigest(),
        provenance_status="observed",
    ), files


def runtime_versions() -> dict[str, str | None]:
    packages: dict[str, str | None] = {}
    for package in [
        "agentlab",
        "browsergym",
        "browsergym-core",
        "browsergym-miniwob",
        "browsergym-workarena",
        "openai",
        "httpx",
        "playwright",
    ]:
        try:
            packages[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            packages[package] = None
    return packages


def provenance(
    run_dir: Path,
    purpose: Literal[
        "engineering_smoke", "workarena_connectivity", "workarena_oku_replay", "miniwob_oku_replay"
    ] = "engineering_smoke",
) -> None:
    from web_agent_governance.evidence.export import utc_now, write_json

    code, files = observe_package()
    write_json(
        run_dir / "compatibility.json",
        {
            "provenance_schema": SCHEMA,
            "time": utc_now(),
            "python": sys.version,
            "packages": runtime_versions(),
            "code": code.model_dump(),
            "package_files": files,
            "purpose": purpose,
            "sdk_max_retries": 0,
            "request_observation": "prepared body plus public SDK response; no auth headers",
            "cost_usd": None,
            "upstream_token_cost_metrics_valid": False,
            "model_alias_is_frozen_version": False,
        },
    )


def runner_provenance(run_dir: Path, control_path: Path) -> None:
    from web_agent_governance.evidence.export import write_json
    from web_agent_governance.worker.processes import validate_control

    record = validate_control(json.loads(control_path.read_bytes()))
    if record["run_dir"] != str(run_dir.resolve()) or record["gate"] != "grant_intent":
        raise ValueError("runner_control_mismatch")
    code, files = observe_package()
    write_json(
        run_dir / "runner-provenance.json",
        {
            "provenance_schema": SCHEMA,
            **{key: record[key] for key in ("run_id", "attempt_id", "owner", "nonce")},
            "code": code.model_dump(),
            "package_files": files,
            "packages": runtime_versions(),
        },
    )


def _emit_stop_event(sidecar: Path, event: str, record: dict[str, Any], **fields: Any) -> None:
    """/C-6：停止链路事件尽力写，统一走 processes 的公共 schema 入口
    （去重 + 有界 + 写失败降级），绝不抛新异常打断收尾。"""
    from web_agent_governance.worker.processes import append_stop_confirmation_event

    reason = str(fields.pop("reason", event))
    append_stop_confirmation_event(sidecar, record, event, reason=reason, **fields)


def bind_stopped_runner(run_dir: Path, record: dict[str, Any], sidecar: Path | None = None) -> None:
    from web_agent_governance.evidence.export import write_json
    from web_agent_governance.worker.processes import sidecar_dir as resolve_sidecar_dir

    if not record["stopped"]:
        # 停止未确认：绝不伪造 True、不写 runner_binding，让清理保持保守 unknown。
        # 写 stop_unconfirmed 结构化事件到 research-state/<RUN_ID>/（不写 run_dir、
        # 不进 manifest、不改 read_back）；不再抛 ValueError 导致 worker 直接崩。
        if sidecar is None:
            # 复用 processes.sidecar_dir 的唯一基准，不再用 run_dir 另推一套目录。
            control_like = (
                run_dir.parent.parent / "control" / f"{record.get('attempt_id', '')}.json"
            )
            sidecar = resolve_sidecar_dir(control_like, record)
        _emit_stop_event(sidecar, "stop_unconfirmed", record, reason="runner_stop_not_confirmed")
        return
    if not (run_dir / "runner-provenance.json").exists():
        return
    parent = json.loads((run_dir / "compatibility.json").read_bytes())
    if parent.get("provenance_schema") == SCHEMA:
        binding = {key: record[key] for key in ("run_id", "attempt_id", "owner", "nonce")}
        if parent.get("runner_binding") == binding:
            return
        if "runner_binding" in parent:
            raise ValueError("runner_binding_changed")
        parent["runner_binding"] = binding
        write_json(run_dir / "compatibility.json", parent)


def execution_source(
    run_dir: Path, parent: dict[str, Any], *, expected_run_id: str | None = None
) -> tuple[CodeVersion, dict[str, str | None]]:
    if not isinstance(parent, dict):
        raise ValueError("parent_provenance_invalid")
    schema = parent.get("provenance_schema")
    if schema is None:
        return CodeVersion(commit=parent.get("commit"), dirty=parent["dirty"]), parent["packages"]
    if schema != SCHEMA:
        raise ValueError("unsupported_provenance_schema")
    path = run_dir / "runner-provenance.json"
    if not path.exists():
        if "runner_binding" in parent:
            raise ValueError("runner_provenance_missing")
        return CodeVersion(commit=None, dirty=None, provenance_status="unknown"), {}
    runner = RunnerProvenance.model_validate_json(path.read_bytes()).model_dump()
    if (
        runner["provenance_schema"] != SCHEMA
        or parent.get("runner_binding")
        != {key: runner[key] for key in ("run_id", "attempt_id", "owner", "nonce")}
        or runner["run_id"] != (run_dir.name if expected_run_id is None else expected_run_id)
    ):
        raise ValueError("runner_provenance_binding")
    code = CodeVersion.model_validate(runner["code"])
    digest = hashlib.sha256(b"wkg-package-sha256-v1\0")
    for path, file_hash in sorted(runner["package_files"].items()):
        digest.update(path.encode("utf-8") + b"\0" + file_hash.encode("ascii") + b"\n")
    if code.provenance_status != "observed" or code.observed_package_sha256 != digest.hexdigest():
        raise ValueError("runner_provenance_fingerprint")
    return code, runner["packages"]
