"""首个模型请求前采集批准范围的只读业务状态，证据外置，不改变历史run。"""

import json
from datetime import UTC, datetime
from pathlib import Path

import requests
from pydantic import JsonValue

from web_agent_governance.contracts import ArtifactRef, WorkArenaConfig
from web_agent_governance.evidence.export import append_event, sha256_bytes, write_json
from web_agent_governance.evidence.isolation import TaskState, merge_projection, normalize_tables

_TASK_TABLES = {
    "workarena.servicenow.sort-asset-list": {"alm_asset"},
    "workarena.servicenow.filter-incident-list": {"incident"},
    "workarena.servicenow.create-user": {"sys_user"},
    "workarena.servicenow.offboard-user": {"sys_user", "alm_hardware"},
}


def capture_research_state(
    run_dir: Path, config: WorkArenaConfig, host: str, auth: tuple[str, str]
) -> None:
    spec = config.state_capture
    if spec is None:
        return
    operation = json.loads((run_dir / "operation.json").read_bytes())
    if operation["mode"] != "run":
        return
    state_dir = Path(operation["research_state_root"]) / run_dir.name
    state_dir.mkdir(parents=True, exist_ok=False)
    if {query.table for query in spec.queries} != _TASK_TABLES[config.task_name]:
        raise ValueError("State queries must cover the selected task's declared business tables")
    tables: dict[str, list[dict[str, JsonValue]]] = {}
    sources = []
    calls = 0
    for query_number, query in enumerate(spec.queries, 1):
        rows: list[dict[str, JsonValue]] = []
        while True:
            limit = min(1000, query.max_rows + 1 - len(rows))
            append_event(
                run_dir / "events.jsonl",
                "research_state_read_query",
                table=query.table,
                fields=list(query.fields),
                offset=len(rows),
                limit=limit,
            )
            # 显式标注 value 为 str|int，满足 requests 的 params 协议；运行时行为不变。
            params: dict[str, str | int] = {
                "sysparm_query": query.query + "^ORDERBYsys_id",
                "sysparm_fields": ",".join(query.fields),
                "sysparm_limit": limit,
                "sysparm_offset": len(rows),
                "sysparm_display_value": "false",
                "sysparm_exclude_reference_link": "true",
            }
            response = requests.get(
                f"{host}/api/now/table/{query.table}",
                auth=auth,
                params=params,
                timeout=30,
                allow_redirects=False,
            )
            calls += 1
            append_event(
                run_dir / "events.jsonl",
                "research_state_read_response",
                table=query.table,
                status_code=response.status_code,
            )
            response.raise_for_status()
            records = response.json()["result"]
            if not isinstance(records, list):
                raise ValueError("State capture returned no record list")
            for record in records:
                if not isinstance(record, dict) or any(
                    field not in record for field in query.fields
                ):
                    raise ValueError("State capture lacks a requested business field")
                rows.append({field: record[field] for field in query.fields})
            if len(rows) > query.max_rows:
                raise ValueError("State capture scope exceeds its approved row bound")
            if len(records) < limit:
                break
        tables[query.table] = merge_projection(tables.get(query.table, []), rows)
        path = state_dir / f"{query.table}-{query_number}.json"
        write_json(path, {"query": query.model_dump(mode="json"), "records": rows})
        sources.append(ArtifactRef(path=path.name, sha256=sha256_bytes(path.read_bytes())))
    captured = datetime.now(UTC)
    state = TaskState(
        evidence_origin="instance_capture",
        run_id=run_dir.name,
        protocol_id=spec.protocol_id,
        scope=spec.scope,
        task_name=config.task_name,
        seed=config.seed,
        fixed_config_sha256=config.fixed_config_sha256,
        captured_at=captured,
        collector=spec.collector,
        query_description=f"{len(spec.queries)} frozen task-table queries; exact scope in source artifacts",
        normalization_notes=spec.normalization_notes,
        tables=normalize_tables(tables, spec.identity_keys),
        source_artifacts=sources,
    )
    write_json(state_dir / "state.json", state.model_dump(mode="json"))
    append_event(
        run_dir / "events.jsonl",
        "research_state_captured",
        queries=calls,
        state_sha256=sha256_bytes((state_dir / "state.json").read_bytes()),
        scope=spec.scope,
    )
