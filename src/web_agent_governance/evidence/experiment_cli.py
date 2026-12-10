"""实验CLI入口：所有生成/检查均为本地操作。"""

import argparse
import json
from pathlib import Path
from typing import Any

from web_agent_governance.contracts import Contract
from web_agent_governance.evidence.experiment import (
    ExperimentProtocol,
    check_protocol,
    next_work,
    prepare_experiment,
)
from web_agent_governance.evidence.experiment_audit import (
    AuditDocument,
    ResetRecordRequest,
    StrategyPair,
    import_audit,
    pair_stores,
    record_reset,
)
from web_agent_governance.evidence.isolation import IsolationEvidence, verify_isolation
from web_agent_governance.evidence.store import Store

COMMANDS = (
    "experiment-prepare",
    "experiment-check",
    "experiment-next",
    "state-check",
    "reset-record",
    "audit-import",
    "experiment-report",
)


class StateCheck(Contract):
    strategy_pair: StrategyPair | None = None
    control_run_id: str
    treatment_run_id: str
    protocol_id: str
    isolation_evidence: IsolationEvidence


def add_commands(actions: Any) -> None:
    for name in COMMANDS:
        command = actions.add_parser(name)
        command.add_argument("--data-root", type=Path, required=name != "experiment-check")
        if name in {"experiment-next"}:
            command.add_argument("--flow-id", required=True)
        elif name == "experiment-report":
            command.add_argument("--experiment-id", required=True)
        else:
            command.add_argument("--request", type=Path, required=True)
        if name in {"experiment-prepare", "experiment-report"}:
            command.add_argument("--output", type=Path, required=True)


def execute(args: argparse.Namespace) -> dict[str, Any]:
    name = args.research_action
    if name == "experiment-check":
        return check_protocol(ExperimentProtocol.model_validate_json(args.request.read_bytes()))
    store = Store(args.data_root)
    if name == "experiment-prepare":
        return prepare_experiment(
            store, ExperimentProtocol.model_validate_json(args.request.read_bytes()), args.output
        )
    if name == "experiment-next":
        return next_work(store, args.flow_id)
    if name == "experiment-report":
        from web_agent_governance.evidence.experiment_report import export_report

        return export_report(store, args.experiment_id, args.output)
    if name == "reset-record":
        return record_reset(
            store, ResetRecordRequest.model_validate_json(args.request.read_bytes())
        )
    if name == "audit-import":
        return import_audit(store, AuditDocument.model_validate_json(args.request.read_bytes()))
    checked = StateCheck.model_validate_json(args.request.read_bytes())
    control_store, target_store = pair_stores(
        store, checked.strategy_pair, checked.control_run_id, checked.treatment_run_id
    )
    reasons = verify_isolation(
        control_store,
        checked.control_run_id,
        checked.treatment_run_id,
        checked.protocol_id,
        checked.isolation_evidence,
        treatment_store=target_store,
    )
    return {"verified": not reasons, "reasons": reasons}


def run(args: argparse.Namespace) -> int:
    from web_agent_governance.evidence.store import StoreError

    try:
        result = execute(args)
    except (OSError, ValueError, StoreError, ImportError) as error:
        print(json.dumps({"status": "error", "message": str(error)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if result.get("ready") is False or result.get("verified") is False else 0
