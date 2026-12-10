"""单一SQLite版本与决定所有者；所有写入短事务，历史候选和审计仅追加。"""

import json
import sqlite3
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from web_agent_governance.contracts import KnowledgeVersion
from web_agent_governance.diagnosis_contracts import KnowledgeIdentity
from web_agent_governance.evidence.export import sha256_bytes, utc_now
from web_agent_governance.evidence.governance_contracts import (
    ActivePointer,
    ActiveSelection,
    CandidateCreate,
    CandidatePage,
    CandidateView,
    DecisionCreate,
    DecisionPage,
    DecisionView,
    VersionPage,
    VersionView,
)
from web_agent_governance.evidence.pair_index import get_pair
from web_agent_governance.evidence.store import Store, StoreError


def _canonical(value: BaseModel) -> str:
    return json.dumps(
        value.model_dump(mode="json"), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def _candidate_target_metadata(
    source: KnowledgeVersion, proposal: CandidateCreate
) -> dict[str, Any]:
    placement = proposal.target_placement or source.placement
    guard_predicate = (
        proposal.target_guard_predicate
        if proposal.target_placement is not None
        else source.guard_predicate
    )
    return {
        "placement": placement,
        "lifecycle": proposal.target_lifecycle or source.lifecycle,
        "guard_predicate": guard_predicate,
    }


def _digest(value: str) -> str:
    return sha256_bytes(value.encode("utf-8"))


def _checked[T: BaseModel](model: type[T], payload: str, digest: str) -> T:
    try:
        if _digest(payload) != digest:
            raise ValueError
        return model.model_validate_json(payload)
    except (ValueError, TypeError):
        raise StoreError(
            "governance_integrity_error", "Governance record failed verification"
        ) from None


def _version(db: sqlite3.Connection, oku_id: str, version: int) -> VersionView:
    row = db.execute(
        "SELECT * FROM knowledge_versions WHERE oku_id=? AND version=?", (oku_id, version)
    ).fetchone()
    if row is None:
        raise StoreError("version_not_found", "Unknown immutable knowledge version", 404)
    knowledge = _checked(KnowledgeVersion, row["knowledge_json"], row["knowledge_sha256"])
    if knowledge.oku_id != oku_id or knowledge.version != version:
        raise StoreError("governance_integrity_error", "Version identity does not match its record")
    return VersionView(knowledge=knowledge, registered_at=row["registered_at"])


def _register(db: sqlite3.Connection, knowledge: KnowledgeVersion) -> VersionView:
    # model_copy可以绕开Pydantic构造校验，公共Python接口也重新校验边界。
    knowledge = KnowledgeVersion.model_validate_json(knowledge.model_dump_json())
    existing = db.execute(
        "SELECT version FROM knowledge_versions WHERE oku_id=? ORDER BY version",
        (knowledge.oku_id,),
    ).fetchall()
    if existing:
        first = _version(db, knowledge.oku_id, existing[0]["version"]).knowledge
        if (first.purpose, first.scope_task) != (knowledge.purpose, knowledge.scope_task):
            raise StoreError("knowledge_scope_conflict", "Knowledge identity has a different scope")
        if any(row["version"] == knowledge.version for row in existing):
            stored = _version(db, knowledge.oku_id, knowledge.version)
            if stored.knowledge != knowledge:
                raise StoreError(
                    "immutable_version_conflict", "A version identity cannot be overwritten"
                )
            return stored
    raw = _canonical(knowledge)
    db.execute(
        "INSERT INTO knowledge_versions VALUES(?,?,?,?,?)",
        (knowledge.oku_id, knowledge.version, utc_now(), raw, _digest(raw)),
    )
    return _version(db, knowledge.oku_id, knowledge.version)


def register_version(store: Store, knowledge: KnowledgeVersion) -> VersionView:
    """保存现有快照；不设置有效版本，不自动导入run或重写Episode。"""
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        result = _register(db, knowledge)
        db.commit()
        return result


def get_version(store: Store, oku_id: str, version: int) -> VersionView:
    with store.connect() as db:
        db.execute("BEGIN")
        return _version(db, oku_id, version)


def version_page(store: Store, oku_id: str, limit: int = 20, cursor: int = 0) -> VersionPage:
    with store.connect() as db:
        db.execute("BEGIN")
        rows = db.execute(
            "SELECT version FROM knowledge_versions WHERE oku_id=? AND version>? "
            "ORDER BY version LIMIT ?",
            (oku_id, cursor, limit + 1),
        ).fetchall()
        return VersionPage(
            items=[_version(db, oku_id, row["version"]) for row in rows[:limit]],
            next_cursor=rows[limit - 1]["version"] if len(rows) > limit else None,
        )


def _decision(db: sqlite3.Connection, row: sqlite3.Row) -> DecisionView:
    result = _checked(DecisionView, row["decision_json"], row["decision_sha256"])
    raw_decision = json.loads(row["decision_json"])
    raw_request_json = json.dumps(
        raw_decision.get("request"), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    if (
        result.decision_id != row["decision_id"]
        or result.request.operation_id != row["decision_id"]
        or result.oku_id != row["oku_id"]
        or result.request.candidate_id != row["candidate_id"]
        or result.request.action != row["action"]
        or result.previous_version != row["previous_version"]
        or result.selected_version != row["selected_version"]
        or _digest(raw_request_json) != row["request_sha256"]
    ):
        raise StoreError(
            "governance_integrity_error", "Decision identity does not match its record"
        )
    return result


def _validation_receipt(
    db: sqlite3.Connection,
    row: sqlite3.Row,
    candidate_id: str,
    proposal: CandidateCreate,
) -> Any:
    from web_agent_governance.evidence.research import CandidateValidationReceipt

    try:
        receipt = CandidateValidationReceipt.model_validate_json(row["receipt_json"])
        receipt_data = json.loads(row["receipt_json"])
        receipt_data.pop("validation_id")
        receipt_data.pop("schema_version")
        identity = _digest(json.dumps(receipt_data, sort_keys=True, separators=(",", ":")))
        if (
            _digest(row["receipt_json"]) != row["receipt_sha256"]
            or receipt.validation_id != row["validation_id"]
            or identity != receipt.validation_id.removeprefix("validation_")
            or receipt.candidate_id != candidate_id
            or row["candidate_id"] != candidate_id
            or receipt.candidate_sha256 != _digest(_canonical(proposal))
            or receipt.source_sha256 != proposal.draft.source.content_sha256
            or json.loads(row["comparison_ids_json"]) != receipt.comparison_ids
        ):
            raise ValueError
        for comparison_id, expected_hash in zip(
            receipt.comparison_ids, receipt.comparison_hashes, strict=True
        ):
            comparison_row = db.execute(
                "SELECT result_json,result_sha256 FROM research_comparisons WHERE comparison_id=?",
                (comparison_id,),
            ).fetchone()
            if (
                comparison_row is None
                or _digest(comparison_row["result_json"]) != (comparison_row["result_sha256"])
                or _digest(comparison_row["result_json"]) != expected_hash
            ):
                raise ValueError
            comparison = json.loads(comparison_row["result_json"])
            if receipt.status == "passed" and (
                comparison.get("request", {}).get("candidate_id") != candidate_id
                or comparison.get("status") != "passed"
                or comparison.get("causal_isolation") != "verified"
            ):
                raise ValueError
        if receipt.experiment_evidence:
            for key, table, id_column, raw_column, hash_column in (
                (
                    "support_comparisons",
                    "research_comparisons",
                    "comparison_id",
                    "result_json",
                    "result_sha256",
                ),
                ("audits", "research_audits", "audit_id", "document_json", "document_sha256"),
            ):
                references = receipt.experiment_evidence.get(key, {})
                if not isinstance(references, dict):
                    raise ValueError
                for reference, expected in references.items():
                    evidence = db.execute(
                        f"SELECT {raw_column},{hash_column} FROM {table} WHERE {id_column}=?",
                        (reference,),
                    ).fetchone()
                    if (
                        evidence is None
                        or _digest(evidence[raw_column]) != expected
                        or evidence[hash_column] != expected
                    ):
                        raise ValueError
        return receipt
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        raise StoreError(
            "research_integrity_error", "Candidate validation binding failed verification"
        ) from None


def _candidate(db: sqlite3.Connection, candidate_id: str) -> CandidateView:
    row = db.execute(
        "SELECT * FROM knowledge_candidates WHERE candidate_id=?", (candidate_id,)
    ).fetchone()
    if row is None:
        raise StoreError("candidate_not_found", "Unknown knowledge candidate", 404)
    proposal = _checked(CandidateCreate, row["proposal_json"], row["proposal_sha256"])
    if (
        "candidate_" + _digest(row["proposal_json"]) != candidate_id
        or proposal.draft.source.oku_id != row["oku_id"]
        or proposal.draft.source.version != row["source_version"]
        or proposal.pair_id != row["pair_id"]
    ):
        raise StoreError(
            "governance_integrity_error", "Candidate identity does not match its record"
        )
    source = _version(db, row["oku_id"], row["source_version"]).knowledge
    if KnowledgeIdentity.from_version(source) != proposal.draft.source:
        raise StoreError("governance_integrity_error", "Candidate source version does not match")
    decision_row = db.execute(
        "SELECT * FROM knowledge_decisions WHERE candidate_id=?", (candidate_id,)
    ).fetchone()
    decision = _decision(db, decision_row) if decision_row else None
    if decision is not None and (
        decision.oku_id != source.oku_id
        or decision.request.action not in {"activate", "retire", "reject"}
    ):
        raise StoreError("governance_integrity_error", "Candidate decision does not match")
    if decision is not None and decision.request.action in {"activate", "retire"}:
        try:
            assert decision.selected_version is not None
            target = _version(db, source.oku_id, decision.selected_version).knowledge
            if (
                target.content != proposal.draft.target_content
                or target.content_sha256 != proposal.draft.target_content_sha256
                or target.purpose != source.purpose
                or target.scope_task != source.scope_task
                or target.placement != _candidate_target_metadata(source, proposal)["placement"]
                or target.lifecycle != _candidate_target_metadata(source, proposal)["lifecycle"]
                or target.guard_predicate
                != _candidate_target_metadata(source, proposal)["guard_predicate"]
            ):
                raise ValueError
        except (StoreError, ValueError):
            raise StoreError(
                "governance_integrity_error", "Candidate target version failed verification"
            ) from None
    validation_row = db.execute(
        "SELECT * FROM candidate_validations WHERE candidate_id=? ORDER BY sequence DESC LIMIT 1",
        (candidate_id,),
    ).fetchone()
    validation_status: Literal["unvalidated", "passed", "failed", "insufficient_evidence"] = (
        "unvalidated"
    )
    validation_id = None
    if validation_row is not None:
        receipt = _validation_receipt(db, validation_row, candidate_id, proposal)
        validation_status = receipt.status
        validation_id = receipt.validation_id
    return CandidateView(
        candidate_id=candidate_id,
        created_at=row["created_at"],
        proposal=proposal,
        status=(
            "activated"
            if decision and decision.request.action == "activate"
            else "retired"
            if decision and decision.request.action == "retire"
            else "rejected"
            if decision
            else "pending"
        ),
        target_version=decision.selected_version
        if decision and decision.request.action in {"activate", "retire"}
        else None,
        decision_id=decision.decision_id if decision else None,
        evidence_status=(
            "pair_reference_only"
            if proposal.pair_id
            else "research_evidence"
            if proposal.research_evidence_ids or proposal.policy_id
            else "engineering_only"
        ),
        validation_status=validation_status,
        validation_id=validation_id,
    )


def create_candidate(store: Store, proposal: CandidateCreate) -> CandidateView:
    proposal = CandidateCreate.model_validate_json(proposal.model_dump_json())
    if proposal.policy_id is not None:
        from web_agent_governance.evidence.policy import get_policy

        policy_view, policy_request = get_policy(store, proposal.policy_id)
        policy = policy_view.decision
        if (
            policy.source is None
            or KnowledgeIdentity.from_version(
                get_version(store, policy.source.oku_id, policy.source.version).knowledge
            )
            != proposal.draft.source
            or policy_request.comparison_ids != proposal.research_evidence_ids
        ):
            raise StoreError(
                "policy_candidate_source_mismatch", "Candidate differs from its Policy source"
            )
        active = read_active(store, proposal.draft.source.oku_id)
        if active.knowledge.version != proposal.draft.source.version:
            raise StoreError("stale_policy_source", "Policy source is no longer active")
        source = active.knowledge
        metadata = _candidate_target_metadata(source, proposal)
        target_content = proposal.draft.target_content
        valid_action = {
            "REVISE": target_content != source.content
            and metadata["placement"] == source.placement
            and metadata["lifecycle"] == source.lifecycle
            and metadata["guard_predicate"] == source.guard_predicate,
            "GUARD": metadata["placement"] == "guard"
            and proposal.target_guard_predicate is not None
            and metadata["lifecycle"] == "active",
            "DELEGATE": target_content == source.content
            and metadata["placement"] == "unscaffolded"
            and metadata["lifecycle"] == "active",
            "RETIRE": target_content == source.content
            and metadata["placement"] == source.placement
            and metadata["lifecycle"] == "retired"
            and metadata["guard_predicate"] == source.guard_predicate,
        }.get(policy.recommendation, False)
        if not valid_action:
            raise StoreError(
                "policy_candidate_scope_mismatch", "Candidate does not implement its policy action"
            )
    if proposal.pair_id is not None:
        pair = get_pair(store, proposal.pair_id)
        if pair.result.purpose != proposal.draft.source.purpose:
            raise StoreError("pair_scope_mismatch", "Candidate and referenced pair purposes differ")
    if proposal.research_evidence_ids:
        with store.connect() as db:
            found = {
                row["comparison_id"]
                for row in db.execute(
                    "SELECT comparison_id FROM research_comparisons WHERE comparison_id IN ("
                    + ",".join("?" for _ in proposal.research_evidence_ids)
                    + ")",
                    tuple(proposal.research_evidence_ids),
                ).fetchall()
            }
        if found != set(proposal.research_evidence_ids):
            raise StoreError(
                "research_evidence_missing", "Candidate comparison evidence is unavailable"
            )
    raw = _canonical(proposal)
    candidate_id = "candidate_" + _digest(raw)
    source_id = proposal.draft.source
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        source = _version(db, source_id.oku_id, source_id.version).knowledge
        if KnowledgeIdentity.from_version(source) != source_id:
            raise StoreError(
                "source_version_mismatch", "Candidate source identity or hash is stale"
            )
        target_metadata = _candidate_target_metadata(source, proposal)
        if proposal.migrated_guidance is not None:
            guidance = proposal.migrated_guidance
            if (
                source.content.count(guidance) != 1
                or source.content.replace(guidance, "", 1).strip()
                != proposal.draft.target_content.strip()
            ):
                raise StoreError(
                    "guard_guidance_binding_mismatch",
                    "Guard candidate must remove exactly its identified source guidance",
                    422,
                )
        if source.purpose == "engineering_smoke" and (
            proposal.target_placement is not None
            or proposal.target_lifecycle is not None
            or proposal.target_guard_predicate is not None
        ):
            raise StoreError(
                "engineering_governance_mode_fixed",
                "Engineering knowledge keeps its original governance mode",
            )
        if (
            source.content == proposal.draft.target_content
            and target_metadata["placement"] == source.placement
            and target_metadata["lifecycle"] == source.lifecycle
            and target_metadata["guard_predicate"] == source.guard_predicate
        ):
            raise StoreError("unchanged_candidate", "Candidate must change source content", 422)
        db.execute(
            "INSERT INTO knowledge_candidates VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(candidate_id) DO NOTHING",
            (
                candidate_id,
                source.oku_id,
                source.version,
                proposal.pair_id,
                utc_now(),
                raw,
                _digest(raw),
            ),
        )
        result = _candidate(db, candidate_id)
        db.commit()
        return result


def get_candidate(store: Store, candidate_id: str) -> CandidateView:
    with store.connect() as db:
        db.execute("BEGIN")
        return _candidate(db, candidate_id)


def candidate_page(
    store: Store, oku_id: str | None = None, limit: int = 20, cursor: str | None = None
) -> CandidatePage:
    with store.connect() as db:
        db.execute("BEGIN")
        rows = db.execute(
            "SELECT candidate_id FROM knowledge_candidates "
            "WHERE (? IS NULL OR oku_id=?) AND candidate_id>? ORDER BY candidate_id LIMIT ?",
            (oku_id, oku_id, cursor or "", limit + 1),
        ).fetchall()
        return CandidatePage(
            items=[_candidate(db, row["candidate_id"]) for row in rows[:limit]],
            next_cursor=rows[limit - 1]["candidate_id"] if len(rows) > limit else None,
        )


def _active(db: sqlite3.Connection, oku_id: str) -> ActiveSelection | None:
    row = db.execute("SELECT * FROM knowledge_active WHERE oku_id=?", (oku_id,)).fetchone()
    latest = db.execute(
        "SELECT * FROM knowledge_decisions WHERE oku_id=? AND action!='reject' "
        "ORDER BY sequence DESC LIMIT 1",
        (oku_id,),
    ).fetchone()
    if row is None and latest is None:
        return None
    if row is None or latest is None or row["decision_id"] != latest["decision_id"]:
        raise StoreError("governance_integrity_error", "Active pointer and decision history differ")
    try:
        knowledge = _version(db, oku_id, row["version"]).knowledge
        selection = ActiveSelection(
            pointer=ActivePointer(**dict(row)), knowledge=knowledge, decision=_decision(db, latest)
        )
        if selection.decision.request.action in {"activate", "retire"}:
            assert selection.decision.request.candidate_id is not None
            candidate = _candidate(db, selection.decision.request.candidate_id)
            target_metadata = _candidate_target_metadata(
                _version(db, oku_id, candidate.proposal.draft.source.version).knowledge,
                candidate.proposal,
            )
            if (
                candidate.target_version != knowledge.version
                or candidate.proposal.draft.target_content != knowledge.content
                or candidate.proposal.draft.target_content_sha256 != knowledge.content_sha256
                or candidate.proposal.draft.source.oku_id != oku_id
                or knowledge.placement != target_metadata["placement"]
                or knowledge.lifecycle != target_metadata["lifecycle"]
                or knowledge.guard_predicate != target_metadata["guard_predicate"]
                or (selection.decision.request.action == "retire")
                != (knowledge.lifecycle == "retired")
            ):
                raise StoreError(
                    "governance_integrity_error", "Active candidate and version differ"
                )
            if knowledge.purpose != "engineering_smoke":
                validation_id = selection.decision.request.validation_id
                validation_row = db.execute(
                    "SELECT * FROM candidate_validations WHERE validation_id=?",
                    (validation_id,),
                ).fetchone()
                if validation_row is None:
                    raise StoreError(
                        "governance_integrity_error", "Research decision validation is invalid"
                    )
                receipt = _validation_receipt(
                    db, validation_row, candidate.candidate_id, candidate.proposal
                )
                if receipt.validation_id != validation_id or receipt.status != "passed":
                    raise StoreError(
                        "governance_integrity_error", "Research decision lacks passed validation"
                    )
        return selection
    except (ValidationError, StoreError):
        raise StoreError(
            "governance_integrity_error", "Active selection failed verification"
        ) from None


def read_active(store: Store, oku_id: str) -> ActiveSelection:
    """同一读事务返回pointer/version/decision；缺失或损坏时拒绝，供运行前冻结知识快照。"""
    with store.connect() as db:
        db.execute("BEGIN")
        selection = _active(db, oku_id)
        if selection is None:
            raise StoreError("active_not_found", "Knowledge has no active selection", 404)
        return selection


def decide(store: Store, oku_id: str, request: DecisionCreate) -> DecisionView:
    request = DecisionCreate.model_validate_json(request.model_dump_json())
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        prior = db.execute(
            "SELECT * FROM knowledge_decisions WHERE decision_id=?", (request.operation_id,)
        ).fetchone()
        if prior is not None:
            result = _decision(db, prior)
            if result.oku_id != oku_id or result.request != request:
                raise StoreError(
                    "operation_id_conflict", "Operation id was used with another request"
                )
            # 重试返回原始收据，不拿当前pointer伪装当时决定。
            return result
        active = _active(db, oku_id)
        revision = active.pointer.revision if active else 0
        previous = active.pointer.version if active else None
        if request.expected_revision != revision:
            raise StoreError(
                "stale_active_revision", "Active selection changed; refresh before deciding"
            )
        selected = previous
        candidate: CandidateView | None = None
        if request.candidate_id is not None:
            candidate = _candidate(db, request.candidate_id)
            if candidate.proposal.draft.source.oku_id != oku_id:
                raise StoreError(
                    "candidate_scope_mismatch", "Candidate belongs to another knowledge identity"
                )
            if candidate.status != "pending":
                raise StoreError(
                    "candidate_already_decided", "Candidate already has a human decision"
                )
        if request.action == "initialize":
            if active is not None:
                raise StoreError("active_already_initialized", "Baseline has already been selected")
            assert request.target_version is not None
            baseline = _version(db, oku_id, request.target_version).knowledge
            if baseline.lifecycle != "active":
                raise StoreError(
                    "retired_baseline_invalid", "A retired version cannot be initialized"
                )
            selected = request.target_version
        elif request.action in {"activate", "retire"}:
            assert candidate is not None
            draft = candidate.proposal.draft
            if active is None:
                raise StoreError(
                    "active_not_found", "Select the baseline before activating a candidate", 404
                )
            if KnowledgeIdentity.from_version(active.knowledge) != draft.source:
                raise StoreError("stale_candidate_source", "Candidate source is no longer active")
            target_metadata = _candidate_target_metadata(active.knowledge, candidate.proposal)
            expected_lifecycle = "retired" if request.action == "retire" else "active"
            if target_metadata["lifecycle"] != expected_lifecycle:
                raise StoreError(
                    "candidate_lifecycle_mismatch",
                    "Decision action does not match the candidate lifecycle",
                )
            if request.action == "retire" and active.knowledge.lifecycle != "active":
                raise StoreError("knowledge_already_retired", "Knowledge is already retired")
            if draft.source.purpose != "engineering_smoke":
                if request.basis != "research_validation" or request.validation_id is None:
                    raise StoreError(
                        "research_validation_required",
                        "Research activation requires a validated candidate receipt",
                    )
                validation_row = db.execute(
                    "SELECT * FROM candidate_validations WHERE validation_id=?",
                    (request.validation_id,),
                ).fetchone()
                if (
                    validation_row is None
                    or validation_row["candidate_id"] != candidate.candidate_id
                ):
                    raise StoreError(
                        "research_validation_required",
                        "Candidate validation receipt does not match this candidate",
                    )
                receipt = _validation_receipt(
                    db, validation_row, candidate.candidate_id, candidate.proposal
                )
                if receipt.status != "passed" or receipt.validation_id != request.validation_id:
                    raise StoreError(
                        "research_validation_required",
                        "Candidate validation criteria were not passed",
                    )
            elif request.basis != "engineering_only":
                raise StoreError("invalid_decision_basis", "Engineering candidate basis is invalid")
            selected = db.execute(
                "SELECT MAX(version)+1 FROM knowledge_versions WHERE oku_id=?", (oku_id,)
            ).fetchone()[0]
            _register(
                db,
                KnowledgeVersion(
                    oku_id=oku_id,
                    version=selected,
                    purpose=active.knowledge.purpose,
                    scope_task=active.knowledge.scope_task,
                    content=draft.target_content,
                    content_sha256=draft.target_content_sha256,
                    **target_metadata,
                ),
            )
        elif request.action == "rollback":
            assert request.target_version is not None
            if active is None:
                raise StoreError("active_not_found", "Knowledge has no active selection", 404)
            if request.target_version == previous:
                raise StoreError("already_active", "Rollback target is already active")
            rollback_version = _version(db, oku_id, request.target_version).knowledge
            if rollback_version.lifecycle != "active":
                raise StoreError("retired_rollback_invalid", "Rollback target must be active")
            historical = db.execute(
                "SELECT * FROM knowledge_decisions WHERE oku_id=? AND action!='reject' ORDER BY sequence",
                (oku_id,),
            ).fetchall()
            if not any(
                _decision(db, item).selected_version == request.target_version
                for item in historical
            ):
                raise StoreError(
                    "rollback_target_not_used", "Rollback requires a previously active version"
                )
            selected = request.target_version
        result = DecisionView(
            decision_id=request.operation_id,
            oku_id=oku_id,
            created_at=utc_now(),
            request=request,
            previous_version=previous,
            selected_version=selected,
            resulting_revision=revision if request.action == "reject" else revision + 1,
        )
        raw = _canonical(result)
        db.execute(
            "INSERT INTO knowledge_decisions(decision_id,oku_id,candidate_id,action,previous_version,"
            "selected_version,request_sha256,decision_json,decision_sha256) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                request.operation_id,
                oku_id,
                request.candidate_id,
                request.action,
                previous,
                selected,
                _digest(_canonical(request)),
                raw,
                _digest(raw),
            ),
        )
        if request.action != "reject":
            assert selected is not None
            version = _version(db, oku_id, selected).knowledge
            db.execute(
                "INSERT INTO knowledge_active VALUES(?,?,?,?,?) ON CONFLICT(oku_id) DO UPDATE SET "
                "version=excluded.version,content_sha256=excluded.content_sha256,"
                "revision=excluded.revision,decision_id=excluded.decision_id",
                (
                    oku_id,
                    selected,
                    version.content_sha256,
                    result.resulting_revision,
                    result.decision_id,
                ),
            )
            _active(db, oku_id)
        db.commit()
        return result


def decision_page(store: Store, oku_id: str, limit: int = 20, cursor: int = 0) -> DecisionPage:
    with store.connect() as db:
        db.execute("BEGIN")
        rows = db.execute(
            "SELECT * FROM knowledge_decisions WHERE oku_id=? AND sequence>? ORDER BY sequence LIMIT ?",
            (oku_id, cursor, limit + 1),
        ).fetchall()
        return DecisionPage(
            items=[_decision(db, row) for row in rows[:limit]],
            next_cursor=rows[limit - 1]["sequence"] if len(rows) > limit else None,
        )
