"""任务局部初态/复位证据核验；共享实例的页面相同不等于业务状态已隔离。"""

import json
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, JsonValue, StringConstraints, model_validator

from web_agent_governance.contracts import (
    ArtifactRef,
    Contract,
    MiniWoBConfig,
    WorkArenaConfig,
    parse_run_config,
)
from web_agent_governance.evidence.export import controlled_path, sha256_bytes
from web_agent_governance.evidence.store import Store

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2048)]
Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class IsolationEvidence(Contract):
    """研究者审查任务相关状态范围；这里不接受一个裸 verified=true。"""

    protocol_id: Text
    scope: Text
    reviewer: Text
    reviewed_at: datetime
    normalization_notes: Text
    control_state: ArtifactRef
    treatment_state: ArtifactRef
    treatment_reset: ArtifactRef

    @model_validator(mode="after")
    def timestamp_has_timezone(self) -> "IsolationEvidence":
        if self.reviewed_at.utcoffset() is None:
            raise ValueError("Isolation review time requires a timezone")
        return self


class TaskState(Contract):
    """采集者按协议导出的初态；rows 是去除会话身份后实际任务相关记录。"""

    schema_version: Literal[1] = 1
    evidence_origin: Literal["instance_capture"]
    run_id: str
    protocol_id: Text
    scope: Text
    task_name: str
    seed: int
    fixed_config_sha256: Sha256
    captured_at: datetime
    collector: Text
    query_description: Text
    normalization_notes: Text
    tables: dict[str, list[dict[str, JsonValue]]] = Field(min_length=1)
    source_artifacts: list[ArtifactRef] = Field(min_length=1)

    @model_validator(mode="after")
    def timestamp_has_timezone(self) -> "TaskState":
        if self.captured_at.utcoffset() is None:
            raise ValueError("State capture time requires a timezone")
        return self


class TaskReset(Contract):
    schema_version: Literal[1] = 1
    protocol_id: Text
    scope: Text
    task_name: str
    seed: int
    status: Literal["completed"]
    completed_at: datetime
    operator: Text
    operation_description: Text
    restored_tables_sha256: Sha256
    source_artifacts: list[ArtifactRef] = Field(min_length=1)


# 仅覆盖已选择任务。附加有关联的表允许随协议提供；不要求整个实例快照。
_REQUIRED_TABLES = {
    "workarena.servicenow.sort-asset-list": {"alm_asset"},
    "workarena.servicenow.filter-incident-list": {"incident"},
    "workarena.servicenow.create-user": {"sys_user"},
    "workarena.servicenow.offboard-user": {"sys_user", "alm_hardware"},
    "miniwob.use-autocomplete-nodelay": {"miniwob_autocomplete_initial_state"},
    "miniwob.choose-list": {"miniwob_choose_list_initial_state"},
    "miniwob.enter-date": {"miniwob_enter_date_initial_state"},
    "miniwob.choose-date-nodelay": {"miniwob_choose_date_nodelay_initial_state"},
    "miniwob.click-checkboxes-soft": {"miniwob_click_checkboxes_soft_initial_state"},
    "miniwob.login-user-popup": {"miniwob_login_user_popup_initial_state"},
    "miniwob.read-table-2": {"miniwob_read_table_2_initial_state"},
    "miniwob.multi-orderings": {"miniwob_multi_orderings_initial_state"},
    "miniwob.search-engine": {"miniwob_search_engine_initial_state"},
    "miniwob.phone-book": {"miniwob_phone_book_initial_state"},
    "miniwob.buy-ticket": {"miniwob_buy_ticket_initial_state"},
}


def normalize_tables(
    tables: dict[str, list[dict[str, JsonValue]]], identity_keys: dict[str, str]
) -> dict[str, list[dict[str, JsonValue]]]:
    """用显式业务键替换本次新建记录ID，并同步替换表间引用；原响应独立保留。"""
    aliases: dict[str, str] = {}
    for table, key in identity_keys.items():
        identities = []
        for row in tables[table]:
            sys_id, business_key = row["sys_id"], row[key]
            if not isinstance(sys_id, str) or not isinstance(business_key, str) or not business_key:
                raise ValueError("State identity is missing its stable business key")
            aliases[sys_id] = f"{table}:{business_key}"
            identities.append(business_key)
        if len(identities) != len(set(identities)):
            raise ValueError("Declared business key is not unique in captured task scope")
    return {
        table: [
            {
                key: aliases.get(value, value) if isinstance(value, str) else value
                for key, value in row.items()
            }
            for row in rows
        ]
        for table, rows in tables.items()
    }


def state_digest(tables: dict[str, list[dict[str, JsonValue]]]) -> str:
    """行次序不构成业务差异；字段和值仍须精确匹配。"""
    normalized = {
        table: sorted(rows, key=lambda row: json.dumps(row, sort_keys=True, ensure_ascii=False))
        for table, rows in tables.items()
    }
    return sha256_bytes(
        json.dumps(normalized, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    )


def merge_projection(
    existing: list[dict[str, JsonValue]], incoming: list[dict[str, JsonValue]]
) -> list[dict[str, JsonValue]]:
    """多个投影通过sys_id合并；重复记录的重叠字段必须相同。"""
    if not existing:
        return incoming
    rows: dict[str, dict[str, JsonValue]] = {}
    for row in existing + incoming:
        identity = row.get("sys_id")
        if not isinstance(identity, str) or not identity:
            raise ValueError("Repeated table projections require sys_id")
        prior = rows.setdefault(identity, {})
        if any(key in prior and prior[key] != value for key, value in row.items()):
            raise ValueError("Conflicting state projections")
        prior.update(row)
    return [rows[key] for key in sorted(rows)]


def _read(run_dir: Path, ref: ArtifactRef) -> bytes:
    raw = controlled_path(run_dir, ref.path).read_bytes()
    if sha256_bytes(raw) != ref.sha256:
        raise ValueError("State evidence artifact hash mismatch")
    return raw


def _first_request_time(run_dir: Path) -> datetime:
    for line in (run_dir / "events.jsonl").read_bytes().splitlines():
        event = json.loads(line)
        if event.get("event") == "http_request_prepared":
            return datetime.fromisoformat(event["time"])
    raise ValueError("No actual request boundary available")


def verify_isolation(
    store: Store,
    control_run_id: str,
    treatment_run_id: str,
    protocol_id: str,
    evidence: IsolationEvidence | None,
    *,
    treatment_store: Store | None = None,
) -> list[str]:
    """返回局部证据缺口；事实核验与研究者对覆盖范围的审查分别保留。"""
    if evidence is None:
        return ["task_scoped_reset_evidence_missing"]
    if evidence.protocol_id != protocol_id:
        return ["isolation_protocol_mismatch"]
    target_store = treatment_store or store
    try:
        control_run_dir = Path(store.row(control_run_id)["run_dir"])
        treatment_run_dir = Path(target_store.row(treatment_run_id)["run_dir"])
        control_dir = store.root / "research-state" / control_run_id
        treatment_dir = target_store.root / "research-state" / treatment_run_id
        sides = []
        for run_id, run_dir, raw_run_dir, ref in (
            (control_run_id, control_dir, control_run_dir, evidence.control_state),
            (treatment_run_id, treatment_dir, treatment_run_dir, evidence.treatment_state),
        ):
            state = TaskState.model_validate_json(_read(run_dir, ref))
            config = parse_run_config((raw_run_dir / "resolved_config.json").read_bytes())
            if not isinstance(config, (WorkArenaConfig, MiniWoBConfig)):
                raise ValueError("WorkArena or MiniWoB configuration required")
            if (
                state.run_id != run_id
                or state.protocol_id != protocol_id
                or state.scope != evidence.scope
                or state.normalization_notes != evidence.normalization_notes
                or state.task_name != config.task_name
                or state.seed != config.seed
                or state.fixed_config_sha256 != config.fixed_config_sha256
                or not _REQUIRED_TABLES[config.task_name].issubset(state.tables)
                or not state.captured_at <= _first_request_time(raw_run_dir)
                or state.captured_at > evidence.reviewed_at
            ):
                raise ValueError("State evidence differs from run or reviewed scope")
            if isinstance(config, WorkArenaConfig):
                if config.state_capture is None:
                    raise ValueError("Run did not declare its state capture protocol")
                spec = config.state_capture
                if (
                    state.protocol_id != spec.protocol_id
                    or state.scope != spec.scope
                    or state.normalization_notes != spec.normalization_notes
                ):
                    raise ValueError("State capture differs from frozen research protocol")
                recorded_tables: dict[str, list[dict[str, JsonValue]]] = {}
                remaining_queries = [query.model_dump(mode="json") for query in spec.queries]
                for source_ref in state.source_artifacts:
                    raw_source = json.loads(_read(run_dir, source_ref))
                    table = raw_source["query"]["table"]
                    if raw_source["query"] not in remaining_queries:
                        raise ValueError("State capture query differs from approved scope")
                    remaining_queries.remove(raw_source["query"])
                    recorded_tables[table] = merge_projection(
                        recorded_tables.get(table, []), raw_source["records"]
                    )
                if remaining_queries:
                    raise ValueError("State capture is missing approved queries")
                if normalize_tables(recorded_tables, spec.identity_keys) != state.tables:
                    raise ValueError("State tables differ from the original projected response")
            else:
                if (
                    config.state_capture_protocol_id is not None
                    and state.protocol_id != config.state_capture_protocol_id
                ):
                    raise ValueError("State capture differs from frozen research protocol")
                recorded_tables = {}
                for source_ref in state.source_artifacts:
                    raw_source = json.loads(_read(run_dir, source_ref))
                    table = raw_source.get("table")
                    records = raw_source.get("records")
                    if not isinstance(table, str) or not isinstance(records, list):
                        raise ValueError("MiniWoB state source artifact format invalid")
                    recorded_tables[table] = records
                if recorded_tables != state.tables:
                    raise ValueError("State tables differ from the original projected state")
            sides.append(state)
        control, treatment = sides
        reset = TaskReset.model_validate_json(_read(treatment_dir, evidence.treatment_reset))
        if (
            reset.protocol_id != protocol_id
            or reset.scope != evidence.scope
            or reset.task_name != treatment.task_name
            or reset.seed != treatment.seed
            or reset.completed_at.utcoffset() is None
            or not control.captured_at <= reset.completed_at <= treatment.captured_at
            or state_digest(control.tables) != state_digest(treatment.tables)
            or reset.restored_tables_sha256 != state_digest(treatment.tables)
        ):
            return ["task_state_or_reset_mismatch"]
        # 复位必须发生在control结束后，不能拿任务初始化前的同一文件充当两侧复位。
        control_episode = json.loads((control_run_dir / "episode.json").read_bytes())
        if reset.completed_at < datetime.fromisoformat(control_episode["finished_at"]):
            return ["reset_precedes_control_completion"]
        for source_ref in reset.source_artifacts:
            _read(treatment_dir, source_ref)
    except (OSError, ValueError, KeyError, TypeError, StopIteration):
        return ["task_scoped_reset_evidence_invalid"]
    return []
