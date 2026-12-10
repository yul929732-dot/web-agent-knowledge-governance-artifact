"""默认不调用付费 API；完整浏览器任务运行于独立进程。"""

import argparse
import importlib.metadata
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from web_agent_governance.contracts import (
    MiniWoBConfig,
    ModelConfig,
    SmokeConfig,
    WorkArenaConfig,
    WorkArenaFixedConfig,
    parse_run_config,
)
from web_agent_governance.evidence.export import publish_episode, write_json
from web_agent_governance.knowledge import load_knowledge
from web_agent_governance.provenance import provenance
from web_agent_governance.runtime.chat_completions import (
    ChatCompletionsModel,
    ModelCallError,
    model_route,
)


def new_run(kind: str) -> Path:
    path = Path.home() / ".local/share/web-agent-knowledge-governance" / kind / uuid.uuid4().hex
    path.mkdir(parents=True)
    return path


def main() -> int:
    parser = argparse.ArgumentParser(prog="wkg")
    commands = parser.add_subparsers(dest="command", required=True)
    probe = commands.add_parser("model-probe", help="一次最多128输出token的显式API探测")
    probe.add_argument("--allow-api", action="store_true")
    smoke = commands.add_parser("smoke", help="本地可复位 BrowserGym 工程任务")
    smoke.add_argument("--config", type=Path, default=Path("configs/smoke.json"))
    smoke.add_argument("--allow-api", action="store_true")
    miniwob_cmd = commands.add_parser("miniwob-run", help="受控 MiniWoB++ OKU 研究运行")
    miniwob_cmd.add_argument("--config", type=Path, required=True)
    miniwob_cmd.add_argument("--miniwob-dir", type=Path, required=True)
    miniwob_cmd.add_argument("--evidence-data-root", type=Path, required=True)
    miniwob_cmd.add_argument("--oku-id", required=True)
    miniwob_cmd.add_argument("--candidate-id")
    miniwob_cmd.add_argument("--data-root", type=Path)
    miniwob_cmd.add_argument("--allow-api", action="store_true")
    for command in ("workarena-check", "workarena-run", "workarena-config-probe"):
        workarena = commands.add_parser(command, help="固定 WorkArena case 的显式受控检查/运行")
        workarena.add_argument("--config", type=Path, default=Path("configs/workarena-sort.json"))
        workarena.add_argument("--allow-instance", action="store_true")
        workarena.add_argument("--allow-api", action="store_true")
        workarena.add_argument("--acceptance", type=Path)
        workarena.add_argument("--evidence-data-root", type=Path)
        workarena.add_argument("--oku-id")
        workarena.add_argument("--candidate-id")
        if command == "workarena-check":
            workarena.add_argument("--rounds", type=int, choices=(1, 2), default=2)
    cleanup_uncleaned = commands.add_parser(
        "workarena-cleanup-uncleaned",
        help="按 marker 清理 uncleaned-resources.jsonl 已登记的残留账号",
    )
    cleanup_uncleaned.add_argument(
        "--config", type=Path, default=Path("configs/workarena-sort.json")
    )
    cleanup_uncleaned.add_argument("--allow-instance", action="store_true")
    cleanup_uncleaned.add_argument("--data-root", type=Path)
    recover_run = commands.add_parser(
        "workarena-recover-run", help="按 run_id 显式停止并回收受控入口"
    )
    recover_run.add_argument("--run-id", required=True)
    audit_ledgers = commands.add_parser(
        "workarena-audit-ledgers",
        help="只读显式审计历史 setup 账本中未确认清理的 run",
    )
    audit_ledgers.add_argument("--data-root", type=Path)
    serve = commands.add_parser("serve", help="本机只读查询与受控排队API")
    serve.add_argument("--data-root", type=Path)
    serve.add_argument("--port", type=int, default=8000)
    worker = commands.add_parser("worker", help="独立单实例执行worker")
    worker.add_argument("--data-root", type=Path)
    worker.add_argument("--allow-api", action="store_true")
    worker.add_argument("--once", action="store_true")
    imported = commands.add_parser("import-run", help="组长显式导入本机历史JSON证据")
    imported.add_argument("run_dir", type=Path)
    imported.add_argument("--data-root", type=Path)
    imported.add_argument(
        "--trust-own-steps", action="store_true", help="只隔离转换可信白名单中的两个历史目录"
    )
    pair_import = commands.add_parser("import-pair", help="离线导入派生pair及来源，不启动任务")
    pair_import.add_argument("result", type=Path)
    pair_import.add_argument("--provenance", type=Path, required=True)
    pair_import.add_argument("--data-root", type=Path)
    diagnosis = commands.add_parser(
        "diagnose-pair", help="离线核验已登记配对并生成待人工校准的逐句诊断草稿"
    )
    diagnosis.add_argument("--pair-id", required=True)
    diagnosis.add_argument("--data-root", type=Path, required=True)
    diagnosis.add_argument("--annotation", type=Path, required=True)
    diagnosis.add_argument("--output", type=Path, required=True)
    schema = commands.add_parser("export-openapi", help="无key/runtime导出共享schema")
    schema.add_argument("--output", type=Path, required=True)
    verify_run = commands.add_parser(
        "verify-run", help="从外置原始产物真正重算单个run的发布完整性与manifest匹配"
    )
    verify_run.add_argument("--run-id", required=True)
    verify_run.add_argument("--data-root", type=Path)
    usage = commands.add_parser("export-usage", help="从既有Evidence库导出逐run用量与状态")
    usage.add_argument("--data-root", type=Path, required=True)
    usage.add_argument("--output", type=Path, required=True)
    research = commands.add_parser("research", help="离线比较、候选验证、Policy和策略流操作")
    research_actions = research.add_subparsers(dest="research_action", required=True)
    for action in ("compare", "validate", "policy", "flow-create", "flow-step"):
        research_command = research_actions.add_parser(action)
        research_command.add_argument("--data-root", type=Path, required=True)
        if action != "flow-step":
            research_command.add_argument("--request", type=Path, required=True)
    policy_candidate = research_actions.add_parser("policy-candidate")
    policy_candidate.add_argument("--data-root", type=Path, required=True)
    policy_candidate.add_argument("--policy-id", required=True)
    policy_candidate.add_argument("--request", type=Path, required=True)
    flow_run = research_actions.add_parser("flow-run", help="按显式attempt清单与剩余额度执行策略流")
    flow_run.add_argument("--data-root", type=Path, required=True)
    flow_run.add_argument("--flow-id", required=True)
    flow_run.add_argument("--request", type=Path, required=True)
    flow_run.add_argument("--allow-instance", action="store_true")
    flow_run.add_argument("--allow-api", action="store_true")
    flow_show = research_actions.add_parser("flow-show")
    flow_show.add_argument("--data-root", type=Path, required=True)
    flow_show.add_argument("--flow-id", required=True)
    flow_steps_command = research_actions.add_parser("flow-steps")
    flow_steps_command.add_argument("--data-root", type=Path, required=True)
    flow_steps_command.add_argument("--flow-id", required=True)
    flow_steps_command.add_argument(
        "--strategy", choices=("no_governance", "retirement_only", "full_policy")
    )
    from web_agent_governance.evidence.experiment_cli import COMMANDS, add_commands

    add_commands(research_actions)
    flow_step_command = research_actions.choices["flow-step"]
    flow_step_command.add_argument("--flow-id", required=True)
    flow_step_command.add_argument("--request", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "workarena-recover-run":
        import fcntl

        from web_agent_governance.runtime.workarena import DEFAULT_ROOT, RUN_ID
        from web_agent_governance.worker.processes import (
            RecoveryBlocked,
            stop_owned,
            validate_control,
        )

        if not RUN_ID.fullmatch(args.run_id):
            parser.error("Invalid run_id")
        path = DEFAULT_ROOT / "control" / f"{args.run_id}.json"
        try:
            with path.with_suffix(path.suffix + ".stop.lock").open("a") as writer:
                fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
                record = validate_control(json.loads(path.read_bytes()))
                if record["run_id"] != args.run_id or Path(record["run_dir"]).name != args.run_id:
                    raise RecoveryBlocked("control_identity_mismatch")
                print(
                    json.dumps(
                        {
                            "run_id": args.run_id,
                            "attempt_id": record["attempt_id"],
                            "stopped_before": record["stopped"],
                        }
                    )
                )
                stop_owned(record, path)
                print(json.dumps({"run_id": args.run_id, "stopped": record.get("stopped") is True}))
                return 0 if record.get("stopped") is True else 1
        except (OSError, ValueError, KeyError, RecoveryBlocked) as error:
            print(json.dumps({"run_id": args.run_id, "stopped": False, "reason": str(error)}))
            return 1
    if args.command == "workarena-audit-ledgers":
        from web_agent_governance.runtime.workarena import DEFAULT_ROOT
        from web_agent_governance.runtime.workarena_resources import audit_historical_ledgers

        audit_result = audit_historical_ledgers(args.data_root or DEFAULT_ROOT)
        print(json.dumps(audit_result, ensure_ascii=False))
        return 0
    if args.command == "workarena-cleanup-uncleaned":
        # 处置：显式授权后才允许对真实实例派发 DELETE，绝不静默清理。
        if not args.allow_instance:
            parser.error("Pass --allow-instance to authorize the fixed ServiceNow instance")
        from web_agent_governance.runtime.workarena import (
            DEFAULT_ROOT,
            WorkArenaError,
            cleanup_uncleaned_by_marker,
        )
        from web_agent_governance.runtime.workarena_resources import load_uncleaned_resources

        try:
            workarena_config = parse_run_config(args.config.read_bytes())
        except (OSError, ValueError):
            parser.error("Invalid frozen WorkArena config")
        if not isinstance(workarena_config, WorkArenaConfig):
            parser.error("WorkArena commands require a frozen WorkArena config")
        load_dotenv(Path.cwd() / ".env", override=False)
        root = args.data_root or DEFAULT_ROOT
        rows = load_uncleaned_resources(root)
        run_ids = sorted(
            {
                row["run_id"]
                for row in rows
                if isinstance(row.get("run_id"), str) and not row.get("disposed")
            }
        )
        results: list[dict[str, Any]] = []
        for run_id in run_ids:
            run_dir = root / "checks" / run_id
            if not run_dir.exists():
                run_dir = root / "runs" / run_id
            try:
                results.append(cleanup_uncleaned_by_marker(run_dir, workarena_config))
            except WorkArenaError as error:
                results.append({"run_id": run_id, "status": "blocked", "reason": str(error)})
        if not results:
            # 该 --data-root 下没有任何可处置登记时，绝不靠 all([])=True 静默
            # 报成功——登记被写到另一根时正是这种假成功（残留账号未清理却报完成）。
            # 有登记且全部已处置才允许完成；连登记账本都找不到时显式 not_found
            # 并置 unresolved，让本命令返回 1，绝不把「没找到」当成已清理。
            already_disposed = bool(rows) and all(row.get("disposed") is True for row in rows)
            results.append(
                {
                    "run_id": None,
                    "status": "already_disposed" if already_disposed else "not_found",
                    "not_found": 0 if already_disposed else 1,
                    "unresolved": 0 if already_disposed else 1,
                }
            )
        print(json.dumps({"status": "completed", "results": results}, ensure_ascii=False))
        return 0 if all(item.get("unresolved", 0) == 0 for item in results) else 1
    if args.command == "verify-run":
        # 展示路径(view)只读 DB 冻结 integrity；这里是显式重算入口，
        # 唯一一次真实 read_back 从外置原始产物重算，再核对 marker 与 manifest。
        from web_agent_governance.evidence.export import read_back, sha256_bytes, utc_now
        from web_agent_governance.evidence.publication import verify
        from web_agent_governance.evidence.store import (
            DEFAULT_ROOT,
            StoreError,
            open_existing_store,
        )

        try:
            store = open_existing_store(args.data_root or DEFAULT_ROOT)
            row = store.row(args.run_id)
            episode = read_back(Path(row["run_dir"]))
            marker = verify(store, args.run_id, episode=episode, row=row)
            marker_path = store.root / "published" / f"{args.run_id}.json"
            publication_sha = sha256_bytes(marker_path.read_bytes())
        except (OSError, ValueError, StoreError, sqlite3.Error) as error:
            print(json.dumps({"status": "error", "message": str(error)}, ensure_ascii=False))
            return 1
        print(
            json.dumps(
                {
                    "status": "verified",
                    "run_id": args.run_id,
                    # 冻结 integrity 所基于的已发布 manifest（marker）版本标识。
                    "publication_sha": publication_sha,
                    "frozen_integrity": marker.integrity.model_dump(),
                    "recomputed_integrity": episode.integrity.model_dump(),
                    "verified_at": utc_now(),
                },
                ensure_ascii=False,
            )
        )
        return 0
    if args.command == "research" and args.research_action in COMMANDS:
        from web_agent_governance.evidence.experiment_cli import run

        return run(args)
    if args.command in {
        "serve",
        "worker",
        "import-run",
        "import-pair",
        "diagnose-pair",
        "export-openapi",
        "export-usage",
        "research",
    }:
        try:
            from web_agent_governance.evidence.store import DEFAULT_ROOT, Store, StoreError

            if args.command == "export-openapi":
                from web_agent_governance.api.app import create_app

                args.output.parent.mkdir(parents=True, exist_ok=True)
                args.output.write_text(json.dumps(create_app().openapi(), indent=2) + "\n")
                return 0
            if args.command == "export-usage":
                from web_agent_governance.evidence.research import write_usage_export
                from web_agent_governance.evidence.store import open_existing_store

                store = open_existing_store(args.data_root)
                output, digest = write_usage_export(store, args.output)
                print(json.dumps({"status": "exported", "output": str(output), "sha256": digest}))
                return 0
            if args.command == "research":
                from web_agent_governance.evidence.store import open_existing_store

                store = open_existing_store(args.data_root)
                research_result: Any
                try:
                    if args.research_action == "compare":
                        from web_agent_governance.evidence.research import (
                            ComparisonCreate,
                            create_comparison,
                        )

                        research_result = create_comparison(
                            store, ComparisonCreate.model_validate_json(args.request.read_bytes())
                        )
                    elif args.research_action == "validate":
                        from web_agent_governance.evidence.research import (
                            CandidateValidationCreate,
                            validate_candidate,
                        )

                        research_result = validate_candidate(
                            store,
                            CandidateValidationCreate.model_validate_json(
                                args.request.read_bytes()
                            ),
                        )
                    elif args.research_action == "policy":
                        from web_agent_governance.evidence.policy import (
                            PolicyRequest,
                            evaluate_policy,
                        )

                        research_result = evaluate_policy(
                            store, PolicyRequest.model_validate_json(args.request.read_bytes())
                        )
                    elif args.research_action == "policy-candidate":
                        from web_agent_governance.evidence.policy import (
                            PolicyCandidateCreate,
                            create_policy_candidate,
                        )

                        research_result = create_policy_candidate(
                            store,
                            args.policy_id,
                            PolicyCandidateCreate.model_validate_json(args.request.read_bytes()),
                        )
                    elif args.research_action == "flow-create":
                        from web_agent_governance.evidence.flow import FlowCreate, create_flow

                        research_result = create_flow(
                            store, FlowCreate.model_validate_json(args.request.read_bytes())
                        )
                    elif args.research_action == "flow-step":
                        from web_agent_governance.evidence.flow import (
                            FlowStepRequest,
                            append_flow_step,
                        )

                        research_result = append_flow_step(
                            store,
                            args.flow_id,
                            FlowStepRequest.model_validate_json(args.request.read_bytes()),
                        )
                    elif args.research_action == "flow-run":
                        from web_agent_governance.evidence.flow_execution import (
                            FlowExecute,
                            execute_flow,
                        )

                        if args.allow_instance and args.allow_api:
                            load_dotenv(Path.cwd() / ".env", override=False)
                        research_result = execute_flow(
                            store,
                            args.flow_id,
                            FlowExecute.model_validate_json(args.request.read_bytes()),
                            allow_instance=args.allow_instance,
                            allow_api=args.allow_api,
                        )
                    elif args.research_action == "flow-show":
                        from web_agent_governance.evidence.flow import get_flow

                        research_result = get_flow(store, args.flow_id)
                    else:
                        from web_agent_governance.evidence.flow import flow_steps

                        research_result = flow_steps(store, args.flow_id, args.strategy)
                except (OSError, ValueError, StoreError) as error:
                    print(json.dumps({"status": "error", "message": str(error)}))
                    return 1
                if isinstance(research_result, list):
                    output_json = json.dumps(
                        [item.model_dump(mode="json") for item in research_result],
                        ensure_ascii=False,
                        indent=2,
                    )
                else:
                    output_json = research_result.model_dump_json(indent=2)
                print(output_json)
                return 0
            if args.command == "diagnose-pair":
                from web_agent_governance.knowledge_diagnosis import (
                    MAX_ANNOTATION_BYTES,
                    DiagnosisError,
                    build_diagnosis,
                    write_diagnosis,
                )

                try:
                    annotation_path = args.annotation.resolve(strict=True)
                    with annotation_path.open("rb") as annotation_file:
                        annotation_raw = annotation_file.read(MAX_ANNOTATION_BYTES + 1)
                except (OSError, RuntimeError, ValueError):
                    print(json.dumps({"status": "error", "code": "annotation_unavailable"}))
                    return 1
                try:
                    data_root = args.data_root.resolve(strict=True)
                    index_path = data_root / "index.sqlite3"
                    if (
                        not data_root.is_dir()
                        or index_path.is_symlink()
                        or not index_path.is_file()
                    ):
                        raise OSError("Existing evidence store is required")
                    store = Store(data_root)
                except (StoreError, OSError, sqlite3.Error):
                    print(json.dumps({"status": "error", "code": "data_store_unavailable"}))
                    return 1
                try:
                    built = build_diagnosis(store, args.pair_id, annotation_raw)
                    if any(
                        annotation_path.is_relative_to(run_dir.resolve())
                        for run_dir in built.raw_run_dirs
                    ):
                        raise DiagnosisError("annotation_inside_raw_run")
                    output_path, output_sha256 = write_diagnosis(built, args.output, store.root)
                except DiagnosisError as error:
                    print(json.dumps({"status": "error", "code": error.code}))
                    return 1
                print(
                    json.dumps(
                        {
                            "status": "succeeded",
                            "pair_id": built.diagnosis.pair_id,
                            "output": str(output_path),
                            "output_sha256": output_sha256,
                        }
                    )
                )
                return 0
            if args.command == "serve":
                import uvicorn

                from web_agent_governance.api.app import create_app

                uvicorn.run(
                    create_app(args.data_root or DEFAULT_ROOT, api_port=args.port),
                    host="127.0.0.1",
                    port=args.port,
                )
                return 0
            store = Store(args.data_root or DEFAULT_ROOT)
            if args.command == "import-pair":
                from web_agent_governance.evidence.pair_index import import_pair

                try:
                    pair_id = import_pair(store, args.result, args.provenance)
                except StoreError as error:
                    print(json.dumps({"code": error.code, "message": str(error)}))
                    return 1
                print(json.dumps({"pair_id": pair_id}))
            elif args.command == "import-run":
                from web_agent_governance.evidence.publication import import_run

                run_id = import_run(store, args.run_dir)
                if args.trust_own_steps:
                    subprocess.run(
                        [
                            sys.executable,
                            "-m",
                            "web_agent_governance.runtime.steps",
                            str(args.run_dir.resolve()),
                            str(store.root / "view-cache" / run_id),
                        ],
                        check=True,
                    )
                print(json.dumps({"run_id": run_id}))
            elif args.command == "worker":
                from web_agent_governance.worker.service import Worker

                if args.allow_api:
                    load_dotenv(Path.cwd() / ".env", override=False)
                    if not os.environ.get("DEEPSEEK_API_KEY"):
                        parser.error("DEEPSEEK_API_KEY is not configured")
                Worker(store, args.allow_api).serve(args.once)
            return 0
        except ImportError:
            parser.error(
                "Install server: uv sync --locked --extra runtime --extra server --no-editable"
            )
    if args.command in {"workarena-check", "workarena-run", "workarena-config-probe"}:
        if not args.allow_instance:
            parser.error("Pass --allow-instance to authorize the fixed ServiceNow instance")
        if args.command == "workarena-run" and not args.allow_api:
            parser.error("Pass --allow-api to explicitly enable model calls")
        try:
            workarena_config = parse_run_config(args.config.read_bytes())
        except (OSError, ValueError):
            parser.error("Invalid frozen WorkArena config")
        if not isinstance(workarena_config, WorkArenaConfig):
            parser.error("WorkArena commands require a frozen WorkArena config")
        has_evidence_root = args.evidence_data_root is not None
        has_oku_id = args.oku_id is not None
        has_candidate_id = args.candidate_id is not None
        if workarena_config.purpose == "workarena_oku_replay":
            if args.command == "workarena-run":
                if not has_evidence_root or not args.oku_id or not args.oku_id.strip():
                    parser.error("Research runs require --evidence-data-root and --oku-id")
                if args.acceptance is not None:
                    parser.error("Research runs do not accept a connectivity batch")
            elif args.command != "workarena-check":
                parser.error("Research configurations require workarena-check or workarena-run")
            elif has_evidence_root or has_oku_id or has_candidate_id or args.acceptance is not None:
                parser.error(
                    "Research checks do not accept evidence selection or connectivity batches"
                )
        elif has_evidence_root or has_oku_id or has_candidate_id:
            parser.error("Evidence selection arguments require workarena_oku_replay workarena-run")
        if has_candidate_id and not re.fullmatch(r"candidate_[0-9a-f]{64}", args.candidate_id):
            parser.error("--candidate-id must be a persisted candidate identity")
        elif (
            args.command == "workarena-run"
            and workarena_config.purpose == "workarena_connectivity"
            and isinstance(workarena_config.fixed_config, WorkArenaFixedConfig)
            and workarena_config.fixed_config.sort_fields == ("asset_tag",)
        ):
            parser.error("Asset-tag connectivity config is preflight-only")
        load_dotenv(Path.cwd() / ".env", override=False)
        key_env = model_route(workarena_config.model.model_name)[2]
        if args.command == "workarena-run" and not os.environ.get(key_env):
            parser.error(f"{key_env} is not configured")
        from web_agent_governance.runtime.workarena import (
            DEFAULT_ROOT,
            WorkArenaError,
            workarena_cli,
        )

        evidence_store = None
        if workarena_config.purpose == "workarena_oku_replay" and args.command == "workarena-run":
            from web_agent_governance.evidence.store import StoreError, open_existing_store

            try:
                assert args.evidence_data_root is not None
                evidence_store = open_existing_store(args.evidence_data_root)
            except (StoreError, OSError, sqlite3.Error):
                parser.error("The explicit Evidence data root is unavailable")

        try:
            return workarena_cli(
                workarena_config,
                {
                    "workarena-check": "check",
                    "workarena-run": "run",
                    "workarena-config-probe": "config-probe",
                }[args.command],
                DEFAULT_ROOT,
                rounds=args.rounds if args.command == "workarena-check" else 2,
                acceptance=args.acceptance,
                evidence_store=evidence_store,
                oku_id=args.oku_id,
                candidate_id=args.candidate_id,
            )
        except WorkArenaError as error:
            print(json.dumps({"status": "blocked", "reason": str(error)}))
            return 1
    if args.command == "miniwob-run":
        if not args.allow_api:
            parser.error("Pass --allow-api to explicitly enable model calls")
        try:
            miniwob_config = parse_run_config(args.config.read_bytes())
        except (OSError, ValueError):
            parser.error("Invalid frozen MiniWoB config")
        if not isinstance(miniwob_config, MiniWoBConfig):
            parser.error("miniwob-run requires a frozen MiniWoB config")
        if args.candidate_id and not re.fullmatch(r"candidate_[0-9a-f]{64}", args.candidate_id):
            parser.error("--candidate-id must be a persisted candidate identity")
        load_dotenv(Path.cwd() / ".env", override=False)
        key_env = model_route(miniwob_config.model.model_name)[2]
        if not os.environ.get(key_env):
            parser.error(f"{key_env} is not configured")
        from web_agent_governance.evidence.store import StoreError, open_existing_store
        from web_agent_governance.runtime.miniwob import DEFAULT_ROOT as MINIWOB_DEFAULT_ROOT
        from web_agent_governance.runtime.miniwob import MiniWoBError, miniwob_run

        try:
            evidence_store = open_existing_store(args.evidence_data_root)
        except (StoreError, OSError, sqlite3.Error):
            parser.error("The explicit Evidence data root is unavailable")
        try:
            run_dir, run_id = miniwob_run(
                miniwob_config,
                args.miniwob_dir,
                root=args.data_root or MINIWOB_DEFAULT_ROOT,
                evidence_store=evidence_store,
                oku_id=args.oku_id,
                candidate_id=args.candidate_id,
            )
        except (MiniWoBError, StoreError, ValueError) as error:
            print(json.dumps({"status": "blocked", "reason": str(error)}))
            return 1
        from web_agent_governance.evidence.export import read_back

        episode = read_back(run_dir)
        print(
            json.dumps(
                {
                    "status": episode.status,
                    "run_id": run_id,
                    "record": str(run_dir),
                    "integrity": episode.integrity.status,
                }
            )
        )
        return 0 if episode.status == "succeeded" else 1
    if not args.allow_api:
        parser.error("Pass --allow-api to explicitly enable model calls")
    smoke_config = None
    snapshot = None
    if args.command == "smoke":
        smoke_config = SmokeConfig.model_validate_json(args.config.read_bytes())
        if smoke_config.knowledge.path:
            snapshot = load_knowledge(args.config.resolve().parent / smoke_config.knowledge.path)
    load_dotenv(Path.cwd() / ".env", override=False)
    key_env = model_route(smoke_config.model.model_name if smoke_config else "deepseek-flash")[2]
    if not os.environ.get(key_env):
        parser.error(f"{key_env} is not configured")
    if args.command == "model-probe":
        run_dir = new_run("probes")
        config = ModelConfig(max_output_tokens=128, max_calls=1, wall_seconds=30)
        write_json(run_dir / "resolved_config.json", config.model_dump())
        provenance(run_dir)
        model = ChatCompletionsModel(config, run_dir / "events.jsonl")
        probe_expired = False

        def probe_timeout(signum: int, frame: object) -> None:
            nonlocal probe_expired
            probe_expired = True
            raise ModelCallError("Probe wall deadline exhausted")

        previous_alarm = signal.getsignal(signal.SIGALRM)
        signal.signal(signal.SIGALRM, probe_timeout)
        signal.setitimer(signal.ITIMER_REAL, config.wall_seconds)
        try:
            response = model([{"role": "user", "content": "Return exactly: WKG_OK"}])
            status = (
                "succeeded" if response["content"].strip() == "WKG_OK" else "unexpected_response"
            )
            write_json(run_dir / "episode.json", {"status": status, "cost_usd": None})
            print(json.dumps({"status": status, "record": str(run_dir)}))
            return 0 if status == "succeeded" else 1
        except ModelCallError as error:
            status = "budget_exceeded" if probe_expired else "error"
            write_json(
                run_dir / "episode.json", {"status": status, "error_type": type(error).__name__}
            )
            print(json.dumps({"status": status, "record": str(run_dir)}))
            return 1
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous_alarm)
            model.close()
    assert smoke_config is not None
    try:
        importlib.metadata.version("agentlab")
    except importlib.metadata.PackageNotFoundError:
        parser.error("Install runtime first: uv sync --locked --extra runtime --no-editable")
    run_dir = new_run("runs")
    write_json(run_dir / "resolved_config.json", smoke_config.model_dump())
    if snapshot is not None:
        # 版本snapshot独占创建，后续不覆写。
        with (run_dir / "knowledge-snapshot.json").open("x", encoding="utf-8") as handle:
            handle.write(snapshot.model_dump_json(indent=2) + "\n")
    provenance(run_dir)
    from web_agent_governance.runtime.supervisor import execute

    outcome = execute(
        run_dir,
        run_dir.parent.parent / "control" / f"{run_dir.name}.json",
        str(uuid.uuid4()),
        "cli",
        smoke_config.model.wall_seconds,
        # 与 worker/service.py 同口径，不传 None 退回默认 2s；只读取
        # request_timeout_seconds，不改 wall_seconds 配置值 / 冻结契约。
        flush_grace_seconds=min(30.0, float(smoke_config.model.request_timeout_seconds)),
    )
    status_override = (
        outcome.management_reason if not (run_dir / "worker-result.json").exists() else None
    )
    episode = publish_episode(run_dir, status_override)
    result = outcome.returncode
    print(
        json.dumps(
            {
                "status": episode.status,
                "management_reason": outcome.management_reason,
                "record": str(run_dir),
                "integrity": episode.integrity.status,
            }
        )
    )
    return result if outcome.management_reason is None else 1
