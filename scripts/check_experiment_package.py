"""离线验收官方配置→实验冻结→计划分母→论文文件导出。"""

import argparse
from pathlib import Path

from experiment_template import make_protocol

from web_agent_governance.evidence.experiment import next_work, prepare_experiment
from web_agent_governance.evidence.experiment_report import build_report, export_report
from web_agent_governance.evidence.store import Store


def check(root):
    import json

    settings = json.loads(Path("configs/experiments/settings.example.json").read_bytes())
    settings["author"] = "offline-engineering-fixture"
    for scope in settings["state_capture"].values():
        scope["collector"] = "offline-engineering-fixture"
    protocol = make_protocol(settings)
    store = Store(root / "evidence")
    manifest = prepare_experiment(store, protocol, root / "package")
    assert manifest["ready"]
    assert len(manifest["flow_ids"]) == 12
    assert next_work(store, manifest["flow_ids"][0])["status"] == "ready"
    report = build_report(store, manifest["experiment_id"])
    assert len(report["slots"]) == 288
    assert all(row["planned"] == 96 for row in report["summaries"])
    # 分母恒等式：计划 = 已执行 + 未执行 + 各类异常，四类分开单列不许从分母消失。
    assert all(
        row["planned"]
        == row["outcomes"]["succeeded"]
        + row["outcomes"]["task_failed"]
        + row["outcomes"]["budget_exceeded"]
        + row["outcomes"]["infrastructure_error"]
        + row["outcomes"]["unavailable"]
        + row["outcomes"]["unexecuted"]
        for row in report["summaries"]
    )
    export_report(store, manifest["experiment_id"], root / "report")
    for filename in (
        "report.json",
        "slots.csv",
        "ledger.csv",
        "overall.md",
        "overall.tex",
        "mechanisms.md",
        "audit-summary.tex",
        "cumulative.svg",
        "cumulative.pdf",
    ):
        assert (root / "report" / filename).is_file(), filename
    print("Offline experiment package and report acceptance passed; 288 planned formal slots")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    check(parser.parse_args().output)
