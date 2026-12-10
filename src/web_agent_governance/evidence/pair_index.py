"""派生pair的不可变索引；历史来源声明与本机原始证据核验分开。"""

import json
import math
import re
import sqlite3
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote

from pydantic import Field

from web_agent_governance.contracts import Contract, Integrity
from web_agent_governance.evidence.export import sha256_bytes, utc_now
from web_agent_governance.evidence.pair import PairResult, PairSide
from web_agent_governance.evidence.publication import verify
from web_agent_governance.evidence.store import Store, StoreError

Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
MAX_IMPORT_BYTES = 1_048_576


class PairProvenance(Contract):
    """沿用已共享来源格式；其中source_*是历史声明，不是本机读回结果。"""

    kind: Literal["genuine_derived_pair_result_not_raw_episode"]
    source_phase: str = Field(min_length=1, max_length=256)
    execution_commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    source_pair_sha256: Sha256
    source_pair_bytes: int = Field(gt=0)
    source_integrity: str = Field(min_length=1, max_length=1024)
    raw_episodes_included: Literal[False]
    raw_transfer_status: str = Field(min_length=1, max_length=1024)
    causal_isolation: Literal["unverified"]
    causal_effect: Literal["unknown"]
    promotion: Literal["withheld"]
    validated_golden_cases: Literal[0]


class PairImportIntegrity(Contract):
    """仅证明索引保留了首次导入的字节，不证明原始Episode或因果有效。"""

    status: Literal["valid"] = "valid"
    result_sha256: Sha256
    result_bytes: int
    provenance_sha256: Sha256
    provenance_bytes: int


class PairRunEvidence(Contract):
    run_id: str
    knowledge_enabled: bool
    state: Literal["absent", "unverified", "verified", "integrity_error"]
    integrity: Integrity
    episode_url: str | None = None


class PairView(Contract):
    pair_id: str
    comparison_type: Literal["knowledge_on_off"] = "knowledge_on_off"
    imported_at: str
    result: PairResult
    provenance: PairProvenance
    import_integrity: PairImportIntegrity
    control: PairRunEvidence
    treatment: PairRunEvidence | None


class PairPage(Contract):
    items: list[PairView]
    next_cursor: str | None = None


def _identity(result: PairResult, provenance: PairProvenance) -> str:
    # 身份与路径、格式和导入时间无关；模型默认值也纳入版本化canonical表示。
    canonical = json.dumps(
        {
            "index_schema_version": 1,
            "comparison_type": "knowledge_on_off",
            "result": result.model_dump(mode="json"),
            "provenance": provenance.model_dump(mode="json"),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return "pair_" + sha256_bytes(canonical)


def _validate(result_raw: bytes, provenance_raw: bytes) -> tuple[PairResult, PairProvenance]:
    try:
        result = PairResult.model_validate_json(result_raw)
        provenance = PairProvenance.model_validate_json(provenance_raw)
        if result.treatment is not None and result.control.run_id == result.treatment.run_id:
            raise ValueError("Pair sides must differ")
        for side in (result.control, result.treatment):
            if side is not None:
                if (
                    side.evaluation is not None
                    and side.evaluation.reward is not None
                    and not math.isfinite(side.evaluation.reward)
                ):
                    raise ValueError("Evaluation reward must be finite")
                if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", side.run_id) or side.run_id in {
                    ".",
                    "..",
                }:
                    raise ValueError("Invalid run identity")
                for digest in (
                    side.episode_sha256,
                    side.config_sha256,
                    side.snapshot_sha256,
                    side.configuration_sha256,
                    side.code_sha256,
                    side.agent_configuration_sha256,
                    side.upstream_identity_sha256,
                    side.state_sha256,
                ):
                    if digest is not None and not re.fullmatch(r"[0-9a-f]{64}", digest):
                        raise ValueError("Invalid evidence digest")
        return result, provenance
    except ValueError:
        # 不把Pydantic输入或本机路径带入公开错误。
        raise StoreError(
            "invalid_pair", "Pair result or provenance does not match the contract", 422
        ) from None


def import_pair(store: Store, result_path: Path, provenance_path: Path) -> str:
    """显式离线导入派生结果；相同语义保留首次字节、hash及时间，不创建假run。"""
    try:
        with result_path.open("rb") as source:
            result_raw = source.read(MAX_IMPORT_BYTES + 1)
        with provenance_path.open("rb") as source:
            provenance_raw = source.read(MAX_IMPORT_BYTES + 1)
    except OSError:
        raise StoreError("pair_input_unavailable", "Cannot read pair input files", 400) from None
    if max(len(result_raw), len(provenance_raw)) > MAX_IMPORT_BYTES:
        raise StoreError("pair_input_too_large", "Each pair input must be at most 1 MiB", 422)
    result, provenance = _validate(result_raw, provenance_raw)
    pair_id = _identity(result, provenance)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "INSERT INTO pairs(pair_id,imported_at,control_run_id,treatment_run_id,"
            "result_json,provenance_json,result_sha256,provenance_sha256) "
            "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(pair_id) DO NOTHING",
            (
                pair_id,
                utc_now(),
                result.control.run_id,
                result.treatment.run_id if result.treatment else None,
                result_raw,
                provenance_raw,
                sha256_bytes(result_raw),
                sha256_bytes(provenance_raw),
            ),
        )
        db.commit()
    # 重复导入也检查保留下来的记录，不能静默认可损坏的旧行。
    get_pair(store, pair_id)
    return pair_id


def _local_evidence(store: Store, side: PairSide, enabled: bool) -> PairRunEvidence:
    def view(
        state: Literal["absent", "unverified", "verified", "integrity_error"],
        status: Literal["valid", "unverified", "integrity_error"],
        reason: str | None = None,
    ) -> PairRunEvidence:
        return PairRunEvidence(
            run_id=side.run_id,
            knowledge_enabled=enabled,
            state=state,
            integrity=Integrity(status=status, reasons=[reason] if reason else []),
            episode_url=(
                f"/api/v1/runs/{quote(side.run_id, safe='')}/episode"
                if state == "verified"
                else None
            ),
        )

    try:
        row = store.row(side.run_id)
    except StoreError as error:
        if error.status != 404:
            raise
        return view("absent", "unverified", "raw_not_imported")
    if not row["publication_sha"]:
        return view("unverified", "unverified", "publication_not_indexed")
    try:
        marker = verify(store, side.run_id, row=row)
        if (
            marker.episode_sha256 != side.episode_sha256
            or marker.config_sha256 != side.config_sha256
        ):
            return view("integrity_error", "integrity_error", "pair_run_hash_mismatch")
        if marker.integrity.status != "valid":
            return view("unverified", "unverified", "publication_not_verified")
    except (StoreError, ValueError, OSError):
        return view("integrity_error", "integrity_error", "local_evidence_invalid")
    return view("verified", "valid")


def _view(store: Store, row: sqlite3.Row) -> PairView:
    result_raw, provenance_raw = row["result_json"], row["provenance_json"]
    try:
        result, provenance = _validate(result_raw, provenance_raw)
        if (
            sha256_bytes(result_raw) != row["result_sha256"]
            or sha256_bytes(provenance_raw) != row["provenance_sha256"]
            or _identity(result, provenance) != row["pair_id"]
            or result.control.run_id != row["control_run_id"]
            or (result.treatment.run_id if result.treatment else None) != row["treatment_run_id"]
        ):
            raise ValueError("Pair index changed")
    except (StoreError, ValueError, TypeError):
        raise StoreError("integrity_error", "Stored pair failed integrity verification") from None
    return PairView(
        pair_id=row["pair_id"],
        imported_at=row["imported_at"],
        result=result,
        provenance=provenance,
        import_integrity=PairImportIntegrity(
            result_sha256=row["result_sha256"],
            result_bytes=len(result_raw),
            provenance_sha256=row["provenance_sha256"],
            provenance_bytes=len(provenance_raw),
        ),
        control=_local_evidence(store, result.control, False),
        treatment=_local_evidence(store, result.treatment, True) if result.treatment else None,
    )


def get_pair(store: Store, pair_id: str) -> PairView:
    with store.connect() as db:
        row = db.execute("SELECT * FROM pairs WHERE pair_id=?", (pair_id,)).fetchone()
    if row is None:
        raise StoreError("not_found", "Unknown pair", 404)
    return _view(store, row)


def pair_page(store: Store, limit: int, cursor: str | None, run_id: str | None) -> PairPage:
    if not 1 <= limit <= 50 or (
        cursor is not None and not re.fullmatch(r"pair_[0-9a-f]{64}", cursor)
    ):
        raise StoreError("invalid_request", "Invalid pair page limit or cursor", 422)
    with store.connect() as db:
        rows = db.execute(
            "SELECT * FROM pairs WHERE (? IS NULL OR pair_id>?) AND "
            "(? IS NULL OR control_run_id=? OR treatment_run_id=?) ORDER BY pair_id LIMIT ?",
            (cursor, cursor, run_id, run_id, run_id, limit + 1),
        ).fetchall()
    return PairPage(
        items=[_view(store, row) for row in rows[:limit]],
        next_cursor=rows[limit - 1]["pair_id"] if len(rows) > limit else None,
    )
