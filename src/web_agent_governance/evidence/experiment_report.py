"""从计划任务与追加账本重算论文表格；输出固定种子的配对流区间。"""

import csv
import json
import random
from collections import defaultdict
from pathlib import Path
from typing import Any

from web_agent_governance.evidence.experiment import (
    ExperimentProtocol,
    canonical,
    digest,
    events,
)
from web_agent_governance.evidence.experiment_audit import StrategyPairReceipt, pair_stores
from web_agent_governance.evidence.flow import (
    _STRATEGIES,
    FlowCreate,
    _check_case_config,
    _child_store,
    _run_costs,
    flow_steps,
    get_flow,
)
from web_agent_governance.evidence.isolation import verify_isolation
from web_agent_governance.evidence.research import _assessment, _event_usage
from web_agent_governance.evidence.store import Store, StoreError


def measured(values: list[int | float | None]) -> dict[str, Any]:
    known = [v for v in values if v is not None]
    return {
        "value": sum(known) if len(known) == len(values) else None,
        "known_sum": sum(known),
        "missing": len(values) - len(known),
        "count": len(values),
    }


def paired_interval(
    groups: dict[str, list[float]], seed: int, samples: int = 10000
) -> list[float] | None:
    if not groups or any(not values for values in groups.values()):
        return None
    rng = random.Random(seed)
    draws = []
    for _ in range(samples):
        draws.append(
            sum(sum(rng.choices(v, k=len(v))) / len(v) for v in groups.values()) / len(groups)
        )
    draws.sort()
    return [draws[int(samples * 0.025)], draws[min(samples - 1, int(samples * 0.975))]]


def _formal_run_reasons(child: Store, plan: FlowCreate, case_id: str, run_id: str) -> list[str]:
    assessment, config, meta = _assessment(child, run_id)
    if config is None or meta is None or meta[1] is None:
        return ["formal_run_unavailable"]
    try:
        _check_case_config(plan, case_id, config)
    except StoreError:
        return ["formal_config_mismatch"]
    snapshot = meta[1]
    expected = (
        "full"
        if assessment.knowledge_enabled
        and snapshot.get("placement", "language") == "language"
        and snapshot.get("lifecycle", "active") == "active"
        else "absent"
    )
    reasons = []
    if assessment.exposure != expected:
        reasons.append("actual_request_exposure_unverified")
    if (
        assessment.evidence_integrity != "valid"
        or assessment.status not in {"succeeded", "task_failed"}
        or assessment.setup_completed is not True
    ):
        reasons.append("formal_outcome_not_eligible")
    return reasons


def _strategy_pair_reasons(
    store: Store,
    a: dict[str, Any],
    b: dict[str, Any],
    receipts: list[StrategyPairReceipt],
) -> list[str]:
    if not a["run_id"] or not b["run_id"]:
        return ["formal_run_missing"]
    bindings = {(a["strategy"], a["run_id"]), (b["strategy"], b["run_id"])}
    matching = [
        r
        for r in receipts
        if r.strategy_pair.flow_id == a["flow_id"]
        and {
            (r.strategy_pair.control_strategy, r.control_run_id),
            (r.strategy_pair.treatment_strategy, r.treatment_run_id),
        }
        == bindings
    ]
    if not matching:
        return ["strategy_pair_isolation_missing"]
    plan = get_flow(store, a["flow_id"]).plan
    left = _child_store(store, a["flow_id"], a["strategy"])
    right = _child_store(store, b["flow_id"], b["strategy"])
    reasons = _formal_run_reasons(left, plan, a["case_id"], a["run_id"])
    reasons += _formal_run_reasons(right, plan, b["case_id"], b["run_id"])
    aa, _, _ = _assessment(left, a["run_id"])
    bb, _, _ = _assessment(right, b["run_id"])
    if not aa.code_sha256 or aa.code_sha256 != bb.code_sha256:
        reasons.append("code_version_unverified")
    if (
        aa.model_name != bb.model_name
        or not aa.observed_model_ids
        or set(aa.observed_model_ids) != set(bb.observed_model_ids)
    ):
        reasons.append("public_model_identity_unverified")
    if reasons:
        return reasons
    for receipt in matching:
        if receipt.protocol_id != plan.protocol_id:
            continue
        control, treatment = pair_stores(
            store, receipt.strategy_pair, receipt.control_run_id, receipt.treatment_run_id
        )
        reasons = verify_isolation(
            control,
            receipt.control_run_id,
            receipt.treatment_run_id,
            receipt.protocol_id,
            receipt.isolation_evidence,
            treatment_store=treatment,
        )
        if not reasons:
            return []
    return reasons or ["strategy_pair_protocol_mismatch"]


def build_report(store: Store, experiment_id: str) -> dict[str, Any]:
    with store.connect() as db:
        experiment = db.execute(
            "SELECT * FROM experiments WHERE experiment_id=?", (experiment_id,)
        ).fetchone()
    if (
        experiment is None
        or digest(json.loads(experiment["protocol_json"])) != experiment["protocol_sha256"]
    ):
        raise StoreError("experiment_integrity", "Frozen experiment is unavailable or changed")
    protocol = ExperimentProtocol.model_validate_json(experiment["protocol_json"])
    slots: list[dict[str, Any]] = []
    ledger: list[dict[str, Any]] = []
    mechanisms: list[dict[str, Any]] = []
    audits: list[dict[str, Any]] = []
    lifecycle: list[dict[str, Any]] = []
    inputs: list[dict[str, Any]] = []
    reservations: list[dict[str, Any]] = []
    receipts: list[StrategyPairReceipt] = []
    for flow_id in json.loads(experiment["flow_ids_json"]):
        flow = get_flow(store, flow_id)
        for path in sorted((store.root / "flows" / flow_id / "pair-evidence").glob("*.json")):
            raw = json.loads(path.read_bytes())
            if digest(raw) != path.stem:
                raise StoreError("report_integrity", "Strategy pair evidence changed")
            receipt = StrategyPairReceipt.model_validate(raw)
            if receipt.strategy_pair.flow_id != flow_id:
                raise StoreError("report_integrity", "Strategy pair belongs to another flow")
            receipts.append(receipt)
            inputs.append({"strategy_pair_receipt": path.stem, "sha256": digest(raw)})
        inputs.append(
            {"flow_id": flow_id, "plan_sha256": digest(flow.plan.model_dump(mode="json"))}
        )
        for strategy in _STRATEGIES:
            child = _child_store(store, flow_id, strategy)
            steps = flow_steps(store, flow_id, strategy)
            first: dict[str, dict[str, Any]] = {}
            used = set()
            for step in steps:
                inputs.append(
                    {
                        "flow_id": flow_id,
                        "step_id": step.request.step_id,
                        "sha256": step.result_sha256,
                    }
                )
                request = step.request
                if request.step_type == "run" and request.run_id and request.run_id not in used:
                    used.add(request.run_id)
                    assessment, _, _ = _assessment(child, request.run_id)
                    run_dir = Path(child.row(request.run_id)["run_dir"])
                    prepared, responses, prompt, completion, run_total = _event_usage(
                        run_dir / "events.jsonl"
                    )
                    run_costs = _run_costs(run_dir)
                    row = dict(
                        flow_id=flow_id,
                        task_family=flow.plan.baseline.scope_task,
                        strategy=strategy,
                        case_id=request.case_id,
                        role=request.attempt_role,
                        run_id=request.run_id,
                        status=assessment.status,
                        success=assessment.outcome_success is True,
                        budget_qualified_success=assessment.budget_qualified_success,
                        prompt_tokens=prompt,
                        completion_tokens=completion,
                        total_tokens=run_total,
                        prepared_requests=prepared,
                        public_responses=responses,
                        elapsed_seconds=step.result.get(
                            "elapsed_seconds", run_costs["elapsed_seconds"]
                        ),
                        guard_read_queries=run_costs["guard_read_queries"],
                        state_read_queries=run_costs["state_read_queries"],
                        rule_read_queries=run_costs["rule_read_queries"],
                        sequence=step.sequence,
                        snapshot_sha256=assessment.knowledge_snapshot_sha256,
                    )
                    ledger.append(row)
                    if request.attempt_role == "formal":
                        first.setdefault(str(request.case_id), row)
                if request.activity:
                    activity = request.activity
                    ledger.append(
                        dict(
                            flow_id=flow_id,
                            strategy=strategy,
                            role=activity.kind,
                            stage=activity.stage,
                            sequence=step.sequence,
                            prompt_tokens=0,
                            completion_tokens=0,
                            total_tokens=0,
                            prepared_requests=0,
                            public_responses=0,
                            elapsed_seconds=activity.elapsed_seconds,
                            human_seconds=activity.elapsed_seconds
                            if activity.method == "human"
                            else 0,
                            state_read_queries=activity.state_read_queries,
                            guard_read_queries=0,
                            rule_read_queries=0,
                            author=activity.author_ref,
                            source_ref=activity.source_ref,
                        )
                    )
            # 已绑定而未完成登记的运行仍进入成本账本和未决状态。
            execution = store.root / "flows" / flow_id / "execution"
            from web_agent_governance.evidence.flow_execution import _reservation_usage

            reservations.append(
                dict(
                    flow_id=flow_id,
                    strategy=strategy,
                    charged_or_reserved=_reservation_usage(execution, strategy),
                )
            )
            for binding in sorted(execution.glob(f"{strategy}.*.run.json")):
                raw = json.loads(binding.read_bytes())
                run_dir = Path(raw["run_dir"])
                if run_dir.name in used:
                    continue
                ledger.append(
                    dict(
                        flow_id=flow_id,
                        strategy=strategy,
                        role="recovery_pending",
                        run_id=run_dir.name,
                        prompt_tokens=None,
                        completion_tokens=None,
                        total_tokens=None,
                        elapsed_seconds=None,
                        prepared_requests=None,
                        public_responses=None,
                    )
                )
            for case in sorted(
                (c for c in flow.plan.cases if c.phase == "formal"), key=lambda c: c.position
            ):
                outcome = first.get(case.case_id)
                skip = next(
                    (
                        e
                        for e in events(steps)
                        if e.kind == "skip_case" and e.case_id == case.case_id
                    ),
                    None,
                )
                slots.append(
                    dict(
                        flow_id=flow_id,
                        task_family=flow.plan.baseline.scope_task,
                        strategy=strategy,
                        case_id=case.case_id,
                        position=case.position - 4,
                        seed=case.config.seed,
                        status=outcome["status"] if outcome else "unexecuted",
                        success=bool(outcome and outcome["success"]),
                        budget_qualified_success=outcome["budget_qualified_success"]
                        if outcome
                        else None,
                        reason=skip.reason if skip else None,
                        run_id=outcome["run_id"] if outcome else None,
                    )
                )
            lifecycle.extend(
                dict(flow_id=flow_id, strategy=strategy, **e.model_dump(mode="json"))
                for e in events(steps)
            )
            with child.connect() as db:
                for record in db.execute("SELECT * FROM research_comparisons ORDER BY sequence"):
                    result = json.loads(record["result_json"])
                    if digest(result) != record["result_sha256"]:
                        raise StoreError("report_integrity", "Comparison changed")
                    mechanisms.append(dict(flow_id=flow_id, strategy=strategy, **result))
                    inputs.append(
                        {
                            "comparison_id": record["comparison_id"],
                            "sha256": record["result_sha256"],
                        }
                    )
                for record in db.execute("SELECT * FROM research_audits ORDER BY audit_id"):
                    result = json.loads(record["document_json"])
                    if digest(result) != record["document_sha256"]:
                        raise StoreError("report_integrity", "Audit changed")
                    audits.append(
                        dict(
                            flow_id=flow_id,
                            strategy=strategy,
                            audit_id=record["audit_id"],
                            **result,
                        )
                    )
                    inputs.append(
                        {"audit_id": record["audit_id"], "sha256": record["document_sha256"]}
                    )
    summaries = []
    for strategy in _STRATEGIES:
        selected = [s for s in slots if s["strategy"] == strategy]
        costs = [r for r in ledger if r["strategy"] == strategy and r.get("stage") != "development"]
        formal_costs = [r for r in costs if r["role"] == "formal"]
        families = sorted({s["task_family"] for s in selected})
        family_success = {
            f: sum(s["success"] for s in selected if s["task_family"] == f)
            / sum(s["task_family"] == f for s in selected)
            for f in families
        }
        total = measured([r["total_tokens"] for r in costs])
        successes = sum(s["success"] for s in selected)
        summaries.append(
            dict(
                strategy=strategy,
                planned=len(selected),
                successes=successes,
                budget_qualified_successes=sum(
                    s["budget_qualified_success"] is True for s in selected
                ),
                budget_qualification_unknown=sum(
                    s["run_id"] is not None and s["budget_qualified_success"] is None
                    for s in selected
                ),
                end_to_end_success=successes / len(selected),
                macro_success=sum(family_success.values()) / len(families),
                family_success=family_success,
                outcomes={
                    status: sum(s["status"] == status for s in selected)
                    for status in (
                        "succeeded",
                        "task_failed",
                        "budget_exceeded",
                        "infrastructure_error",
                        "unavailable",
                        "unexecuted",
                    )
                },
                formal_prompt_tokens=measured([r["prompt_tokens"] for r in formal_costs]),
                total_tokens=total,
                prompt_tokens=measured([r["prompt_tokens"] for r in costs]),
                completion_tokens=measured([r["completion_tokens"] for r in costs]),
                tokens_per_success=total["value"] / successes
                if successes and total["value"] is not None
                else None,
                human_minutes=sum(r.get("human_seconds", 0) for r in costs) / 60,
                serial_seconds=measured(
                    [r["elapsed_seconds"] for r in costs if not r.get("human_seconds")]
                ),
                queries={
                    k: measured([r.get(k) for r in costs])
                    for k in ("guard_read_queries", "state_read_queries", "rule_read_queries")
                },
                attempts_by_role={
                    role: sum(r["role"] == role for r in costs)
                    for role in sorted({r["role"] for r in costs})
                },
            )
        )
    # 恒等式：计划分母 = 已执行 + 未执行 + 各类异常，四类分开单列，
    # 不能指望报告「自然反映」；出现未登记 status 或分母漏项直接报错，不静默放行。
    for summary in summaries:
        outcomes = summary["outcomes"]
        executed = outcomes["succeeded"] + outcomes["task_failed"]
        anomalies = (
            outcomes["budget_exceeded"] + outcomes["infrastructure_error"] + outcomes["unavailable"]
        )
        if summary["planned"] != executed + anomalies + outcomes["unexecuted"]:
            raise StoreError(
                "experiment_denominator_mismatch",
                "Planned formal slots are not fully accounted for",
            )
    contrasts = []
    for base, target in (
        ("no_governance", "retirement_only"),
        ("no_governance", "full_policy"),
        ("retirement_only", "full_policy"),
    ):
        baseline = {(s["flow_id"], s["case_id"]): s for s in slots if s["strategy"] == base}
        pairs = [
            (baseline[(s["flow_id"], s["case_id"])], s) for s in slots if s["strategy"] == target
        ]
        verified_pairs = []
        gaps = []
        for a, b in pairs:
            reasons = _strategy_pair_reasons(store, a, b, receipts)
            if reasons:
                gaps.append(dict(flow_id=b["flow_id"], case_id=b["case_id"], reasons=reasons))
            else:
                verified_pairs.append((a, b))
        complete = len(verified_pairs) == len(pairs)
        grouped: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
        for a, b in verified_pairs:
            grouped[b["task_family"]][b["flow_id"]].append(
                float(b["success"]) - float(a["success"])
            )
        strata = {
            family: [sum(v) / len(v) for v in flows.values()] for family, flows in grouped.items()
        }
        bcost = next(s for s in summaries if s["strategy"] == base)["total_tokens"]["value"]
        tcost = next(s for s in summaries if s["strategy"] == target)["total_tokens"]["value"]
        contrasts.append(
            dict(
                control=base,
                treatment=target,
                pairs=len(pairs),
                causal_isolation="verified" if complete else "unverified",
                verified_pairs=len(verified_pairs),
                verification_gaps=gaps,
                verified_gains=sum(not a["success"] and b["success"] for a, b in verified_pairs),
                verified_regressions=sum(
                    a["success"] and not b["success"] for a, b in verified_pairs
                ),
                gains=sum(not a["success"] and b["success"] for a, b in pairs)
                if complete
                else None,
                regressions=sum(a["success"] and not b["success"] for a, b in pairs)
                if complete
                else None,
                descriptive_only=not complete,
                success_delta=sum(float(b["success"]) - float(a["success"]) for a, b in pairs)
                / len(pairs),
                confidence_interval=paired_interval(
                    strata, protocol.bootstrap_seed, protocol.bootstrap_samples
                )
                if complete
                else None,
                net_token_savings=bcost - tcost
                if bcost is not None and tcost is not None
                else None,
            )
        )
    return dict(
        schema_version=1,
        analysis_version="experiment-v2.2",
        experiment_id=experiment_id,
        protocol_sha256=experiment["protocol_sha256"],
        parameters={
            "bootstrap_samples": protocol.bootstrap_samples,
            "bootstrap_seed": protocol.bootstrap_seed,
        },
        summaries=summaries,
        contrasts=contrasts,
        slots=slots,
        ledger=ledger,
        mechanisms=mechanisms,
        audits=audits,
        lifecycle=lifecycle,
        reservations=reservations,
        inputs=inputs,
        input_sha256=digest(inputs),
    )


def export_report(store: Store, experiment_id: str, output: Path) -> dict[str, object]:
    report = build_report(store, experiment_id)
    output.mkdir(parents=True, exist_ok=True)
    (output / "report.json").write_text(canonical(report) + "\n", encoding="utf-8")
    for name in ("slots", "ledger", "summaries", "contrasts", "mechanisms", "audits", "lifecycle"):
        rows = report[name]
        fields = sorted({k for row in rows for k in row})
        with (output / f"{name}.csv").open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            writer.writerows(
                {k: canonical(v) if isinstance(v, (dict, list)) else v for k, v in row.items()}
                for row in rows
            )
    header = "| Strategy | Task success / Planned | Budget qualified success | Budget unknown | SR | Total tokens | Human minutes |\n|---|---:|---:|---:|---:|---:|---:|\n"
    lines = []
    latex = [
        r"\begin{tabular}{lrrrrrr}",
        r"Strategy & Success & Planned & Budget success & Budget unknown & SR & Tokens \\ ",
    ]
    for row in report["summaries"]:
        tokens = row["total_tokens"]["value"]
        lines.append(
            f"| {row['strategy']} | {row['successes']}/{row['planned']} | {row['budget_qualified_successes']} | {row['budget_qualification_unknown']} | {row['end_to_end_success']:.3f} | {tokens if tokens is not None else 'NA'} | {row['human_minutes']:.1f} |"
        )
        latex.append(
            f"{row['strategy']}".replace("_", r"\_")
            + f" & {row['successes']} & {row['planned']} & {row['budget_qualified_successes']} & {row['budget_qualification_unknown']} & {row['end_to_end_success']:.3f} & {tokens if tokens is not None else 'NA'}"
            + r" \\"
        )
    latex.append(r"\end{tabular}")
    (output / "overall.md").write_text(header + "\n".join(lines) + "\n", encoding="utf-8")
    (output / "overall.tex").write_text("\n".join(latex) + "\n", encoding="utf-8")
    # 完成率表为全计划描述统计，配对结论另表显示核验覆盖与缺口。
    contrast_lines = [
        "| Control | Treatment | Verified / Planned | Interpretation | Difference | 95% CI |",
        "|---|---|---:|---|---:|---|",
    ]
    for contrast in report["contrasts"]:
        interpretation = (
            "verified full-plan pairs"
            if not contrast["descriptive_only"]
            else "descriptive only; isolation incomplete"
        )
        contrast_lines.append(
            f"| {contrast['control']} | {contrast['treatment']} | "
            f"{contrast['verified_pairs']}/{contrast['pairs']} | {interpretation} | "
            f"{contrast['success_delta']:.3f} | {contrast['confidence_interval']} |"
        )
    (output / "contrasts.md").write_text("\n".join(contrast_lines) + "\n", encoding="utf-8")
    (output / "overall.md").write_text(
        (output / "overall.md").read_text(encoding="utf-8")
        + "\nFull-plan descriptive outcomes; see contrasts.md for isolation coverage.\n",
        encoding="utf-8",
    )
    with (output / "overall.tex").open("a", encoding="utf-8") as stream:
        stream.write(
            "\n% Full-plan descriptive outcomes; isolation coverage is in contrasts.csv.\n"
        )
    for name, rows in (
        (
            "mechanisms",
            [
                dict(
                    strategy=r["strategy"],
                    type=r["request"]["comparison_type"],
                    pairs=r["eligible_pair_count"],
                    delta=r["mean_success_delta"],
                    regression=r["regression_rate"],
                    validation=r["status"],
                )
                for r in report["mechanisms"]
            ],
        ),
        (
            "audit-summary",
            [
                dict(strategy=r["strategy"], audit_id=r["audit_id"], **r["counts"])
                for r in report["audits"]
            ],
        ),
    ):
        columns = list(rows[0]) if rows else ["status"]
        content = "| " + " | ".join(columns) + " |\n|" + "|".join("---" for _ in columns) + "|\n"
        for item in rows:
            content += "| " + " | ".join(str(item.get(k, "NA")) for k in columns) + " |\n"
        if not rows:
            content += "| Awaiting evidence |\n"
        (output / f"{name}.md").write_text(content, encoding="utf-8")
        tex = [
            "\\begin{tabular}{" + "l" * len(columns) + "}",
            " & ".join(columns).replace("_", r"\_") + r" \\",
        ]
        tex.extend(
            " & ".join(str(item.get(k, "NA")) for k in columns).replace("_", r"\_") + r" \\"
            for item in rows
        )
        tex.append(r"\end{tabular}")
        (output / f"{name}.tex").write_text("\n".join(tex) + "\n", encoding="utf-8")
    _plots(report, output)
    return {
        "output": str(output),
        "report_sha256": digest(report),
        "formal_slots": len(report["slots"]),
    }


def _plots(report: dict[str, Any], output: Path) -> None:
    import matplotlib

    matplotlib.use("Agg")
    from matplotlib import pyplot as plt

    figure, axes = plt.subplots(1, 2, figsize=(10, 3.5))
    for strategy in _STRATEGIES:
        slots = [s for s in report["slots"] if s["strategy"] == strategy]
        costs = [
            r
            for r in report["ledger"]
            if r["strategy"] == strategy and r.get("stage") != "development"
        ]
        x = list(range(9))
        successes = [sum(s["success"] for s in slots if s["position"] <= n) for n in x]
        token_curve = []
        for n in x:
            selected: list[int | float | None] = []
            for flow_id in {s["flow_id"] for s in slots}:
                positions = {s["case_id"]: s["position"] for s in slots if s["flow_id"] == flow_id}
                rows = [r for r in costs if r["flow_id"] == flow_id]
                following = [
                    r["sequence"]
                    for r in rows
                    if r["role"] == "formal" and positions.get(r.get("case_id"), 99) > n
                ]
                cutoff = min(following) if following else float("inf")
                selected.extend(
                    r.get("total_tokens") for r in rows if r.get("sequence", float("inf")) < cutoff
                )
            value = measured(selected)["value"]
            token_curve.append(value if value is not None else float("nan"))
        axes[0].plot(x, successes, marker="o", label=strategy)
        axes[1].plot(x, token_curve, marker="o", label=strategy)
    for axis in axes:
        axis.axvline(4, color="gray", linestyle="--", linewidth=0.8)
        axis.set_xlabel("Formal task position within each flow")
        axis.legend(fontsize=7)
    axes[0].set_ylabel("Cumulative successes (all flows)")
    axes[1].set_ylabel("Cumulative all-role tokens")
    figure.tight_layout()
    for extension in ("svg", "pdf"):
        figure.savefig(output / f"cumulative.{extension}")
    plt.close(figure)
