"""新runner自有StepInfo转JSON；历史转换仅独立进程和显式可信白名单。"""

import gzip
import pickle
import sys
from pathlib import Path

from web_agent_governance.contracts import Evaluation, StepView
from web_agent_governance.evidence.export import read_back, sha256_bytes, write_json

TRUSTED_HISTORICAL_RUN_IDS: frozenset[str] = frozenset(
    {"0d59f04edf9b408db50dece54a1d1162", "ffe8ba0a284a481bba5d677d07e22b08"}
)


def export_steps(run_dir: Path, output: Path) -> None:
    views: list[StepView] = []
    for step_path in sorted((run_dir / "upstream").rglob("step_*.pkl.gz")):
        with gzip.open(step_path, "rb") as handle:
            step = pickle.load(handle)
        screenshot = step_path.with_name(f"screenshot_step_{step.step}.png")
        views.append(
            StepView(
                step_id=step.step,
                action=step.action,
                observation=step.obs.get("axtree_txt") if step.obs else None,
                evaluation=Evaluation(
                    reward=step.reward, terminated=step.terminated, truncated=step.truncated
                ),
                screenshot_artifact_id=sha256_bytes(str(screenshot.relative_to(run_dir)).encode())[
                    :24
                ]
                if screenshot.exists()
                else None,
            )
        )
    # 上游文件名未补零，必须按记录中的真实步骤号排序。
    views.sort(key=lambda view: view.step_id)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(".tmp")
    temporary.write_text("".join(view.model_dump_json() + "\n" for view in views), encoding="utf-8")
    temporary.replace(output)


def convert_trusted(run_dir: Path, cache: Path) -> None:
    expected = Path.home() / ".local/share/web-agent-knowledge-governance/runs" / run_dir.name
    if run_dir.resolve() != expected or run_dir.name not in TRUSTED_HISTORICAL_RUN_IDS:
        raise ValueError(
            "Historical pickle source is not in the explicitly trusted historical allowlist"
        )
    episode = read_back(run_dir)
    if episode.integrity.status != "valid":
        raise ValueError("Historical evidence is not valid")
    export_steps(run_dir, cache / "steps.jsonl")
    write_json(
        cache / "metadata.json",
        dict(
            source_episode_sha256=sha256_bytes((run_dir / "episode.json").read_bytes()),
            steps_sha256=sha256_bytes((cache / "steps.jsonl").read_bytes()),
            purpose="trusted_local_p0b_view",
        ),
    )


if __name__ == "__main__":
    convert_trusted(Path(sys.argv[1]), Path(sys.argv[2]))
