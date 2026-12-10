import gzip
import json
import pickle
from pathlib import Path
from types import SimpleNamespace

from web_agent_governance.evidence.export import sha256_bytes
from web_agent_governance.runtime.steps import export_steps


def test_export_orders_steps_numerically_and_preserves_record_associations(tmp_path: Path) -> None:
    run = tmp_path / "run"
    upstream = run / "upstream"
    upstream.mkdir(parents=True)
    for step_id in (0, 1, 2, 9, 10, 11):
        step = SimpleNamespace(
            step=step_id,
            action=None if step_id == 11 else f"action-{step_id}",
            obs={"axtree_txt": f"observation-{step_id}"},
            reward=float(step_id),
            terminated=step_id == 11,
            truncated=False,
        )
        with gzip.open(upstream / f"step_{step_id}.pkl.gz", "wb") as handle:
            pickle.dump(step, handle)
        (upstream / f"screenshot_step_{step_id}.png").write_bytes(b"sample")

    output = run / "steps.jsonl"
    export_steps(run, output)
    views = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]

    assert [view["step_id"] for view in views] == [0, 1, 2, 9, 10, 11]
    for view in views:
        step_id = view["step_id"]
        assert view["observation"] == f"observation-{step_id}"
        assert view["action"] == (None if step_id == 11 else f"action-{step_id}")
        assert view["evaluation"]["reward"] == float(step_id)
        assert (
            view["screenshot_artifact_id"]
            == sha256_bytes(f"upstream/screenshot_step_{step_id}.png".encode())[:24]
        )
