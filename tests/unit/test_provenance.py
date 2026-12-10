"""包来源与旧记录兼容均用临时bytes，不修改真实历史。"""

import json
import subprocess

import pytest

from web_agent_governance.contracts import SmokeConfig
from web_agent_governance.evidence.export import publish_episode, read_back, write_json
from web_agent_governance.provenance import (
    bind_stopped_runner,
    execution_source,
    observe_package,
    provenance,
    runner_provenance,
)


def control(root):
    return dict(
        run_id=root.name,
        run_dir=str(root.resolve()),
        attempt_id="attempt",
        owner="owner",
        nonce="nonce",
        command=["python", "entry"],
        created_at="2026-10-07T00:00:00+00:00",
        gate="grant_intent",
        members=[],
        stopped=True,
    )


def test_package_bytes_not_cwd_git(tmp_path, monkeypatch):
    repository = tmp_path / "other"
    repository.mkdir()
    subprocess.run(["git", "init", str(repository)], check=True, capture_output=True)
    monkeypatch.chdir(repository)
    package = tmp_path / "site-packages" / "web_agent_governance"
    package.mkdir(parents=True)
    (package / "__init__.py").write_bytes(b"original\n")
    code, files = observe_package(package)
    assert code.commit is None and code.dirty is None
    assert files == {"__init__.py": __import__("hashlib").sha256(b"original\n").hexdigest()}
    (package / "__init__.py").write_bytes(b"changed\n")
    assert observe_package(package)[0].observed_package_sha256 != code.observed_package_sha256
    (package / "ignored.pyc").write_bytes(b"cache")
    (package / ".env").write_bytes(b"secret")
    assert set(observe_package(package)[1]) == {"__init__.py"}


def test_tracked_source_git_and_query_failure(tmp_path, monkeypatch):
    (tmp_path / "__init__.py").write_bytes(b"source\n")
    for args in (
        ["init"],
        ["add", "__init__.py"],
        [
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "user.name=Test",
            "commit",
            "-m",
            "fixture",
        ],
    ):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)
    code, _ = observe_package(tmp_path)
    assert code.commit is not None and code.dirty is False
    (tmp_path / "__init__.py").write_bytes(b"dirty\n")
    assert observe_package(tmp_path)[0].dirty is True

    def unavailable(*args, **kwargs):
        raise OSError("git unavailable")

    monkeypatch.setattr(subprocess, "run", unavailable)
    unknown, _ = observe_package(tmp_path)
    assert unknown.commit is None and unknown.dirty is None


def test_no_runner_unknown_and_bound_runner_observed(tmp_path):
    provenance(tmp_path)
    parent = json.loads((tmp_path / "compatibility.json").read_bytes())
    code, packages = execution_source(tmp_path, parent)
    assert code.provenance_status == "unknown" and code.dirty is None and packages == {}
    record = control(tmp_path)
    path = tmp_path.parent / (tmp_path.name + "-control.json")
    write_json(path, record)
    runner_provenance(tmp_path, path)
    with pytest.raises(ValueError, match="binding"):
        execution_source(tmp_path, parent)
    bind_stopped_runner(tmp_path, record)
    parent = json.loads((tmp_path / "compatibility.json").read_bytes())
    assert execution_source(tmp_path, parent)[0].provenance_status == "observed"
    runner = json.loads((tmp_path / "runner-provenance.json").read_bytes())
    runner["attempt_id"] = "foreign"
    write_json(tmp_path / "runner-provenance.json", runner)
    with pytest.raises(ValueError, match="binding"):
        execution_source(tmp_path, parent)


def test_new_unknown_and_legacy_file_integrity_separate(tmp_path):
    write_json(tmp_path / "resolved_config.json", SmokeConfig().model_dump())
    write_json(tmp_path / "worker-result.json", {"status": "succeeded"})
    provenance(tmp_path)
    episode = publish_episode(tmp_path)
    assert episode.integrity.status == "valid" and episode.code.provenance_status == "unknown"
    write_json(
        tmp_path / "compatibility.json",
        {"time": "2026-10-05T00:00:00Z", "commit": "old", "dirty": True, "packages": {}},
    )
    episode = publish_episode(tmp_path)
    old = json.loads((tmp_path / "episode.json").read_bytes())
    for key in ("package_version", "observed_package_sha256", "provenance_status"):
        old["code"].pop(key)
    write_json(tmp_path / "episode.json", old)
    raw = (tmp_path / "episode.json").read_bytes()
    checked = read_back(tmp_path)
    assert (
        checked.integrity.status == "valid"
        and checked.code.provenance_status == "legacy_unverified"
    )
    assert (tmp_path / "episode.json").read_bytes() == raw
    parent = json.loads((tmp_path / "compatibility.json").read_bytes())
    parent["provenance_schema"] = "future-format"
    with pytest.raises(ValueError, match="unsupported"):
        execution_source(tmp_path, parent)


def bound_run(root):
    write_json(root / "resolved_config.json", SmokeConfig().model_dump())
    write_json(root / "worker-result.json", {"status": "succeeded"})
    provenance(root)
    record = control(root)
    path = root.parent / (root.name + "-control.json")
    write_json(path, record)
    runner_provenance(root, path)
    bind_stopped_runner(root, record)
    return json.loads((root / "compatibility.json").read_bytes())


@pytest.mark.parametrize(
    "field,value",
    [
        ("package_files", []),
        ("package_files", {}),
        ("package_files", {"../escape.py": "a" * 64}),
        ("package_files", {"/absolute.py": "a" * 64}),
        ("package_files", {"module.py": "not-sha256"}),
        ("package_files", {"module.py": "非ascii"}),
        ("package_files", {"module.py": 123}),
        ("package_files", {"module.py": "a" * 64}),
        ("package_files", {"cache.pyc": "a" * 64}),
        ("package_files", {"nested\\module.py": "a" * 64}),
        ("code", []),
        ("code", {"commit": None, "dirty": "false"}),
        ("packages", []),
        ("packages", {"httpx": 1}),
        ("packages", {"bad name": None}),
        ("run_id", "foreign"),
        ("provenance_schema", "future"),
    ],
)
def test_runner_wrong_json_shape_and_fields_are_integrity_errors(tmp_path, field, value):
    parent = bound_run(tmp_path)
    assert publish_episode(tmp_path).integrity.status == "valid"
    path = tmp_path / "runner-provenance.json"
    runner = json.loads(path.read_bytes())
    runner[field] = value
    write_json(path, runner)
    with pytest.raises(ValueError):
        execution_source(tmp_path, parent)
    assert read_back(tmp_path).integrity.status == "integrity_error"


def test_declared_runner_missing_not_unknown(tmp_path):
    parent = bound_run(tmp_path)
    assert publish_episode(tmp_path).code.provenance_status == "observed"
    (tmp_path / "runner-provenance.json").unlink()
    with pytest.raises(ValueError, match="runner_provenance_missing"):
        execution_source(tmp_path, parent)
    assert read_back(tmp_path).integrity.status == "integrity_error"


def test_runner_not_sealed_before_stopped(tmp_path):
    provenance(tmp_path)
    record = {**control(tmp_path), "stopped": False}
    sidecar = tmp_path / "research-state" / tmp_path.name
    # 预期行为变更：停止未确认不再抛 ValueError，而是不写 runner_binding、
    # 在侧车单列 stop_unconfirmed 事件，让清理保持保守 unknown。
    bind_stopped_runner(tmp_path, record, sidecar)
    assert "runner_binding" not in json.loads((tmp_path / "compatibility.json").read_bytes())
    assert "stop_unconfirmed" in (sidecar / "stop-confirmation-events.jsonl").read_text()


def test_copied_runner_run_keeps_logical_identity_and_raw_bytes(tmp_path):
    import shutil

    from web_agent_governance.evidence.publication import import_run, verify
    from web_agent_governance.evidence.store import Store

    original = tmp_path / "original-run-id"
    original.mkdir()
    bound_run(original)
    episode = publish_episode(original)
    before = {p.relative_to(original): p.read_bytes() for p in original.rglob("*") if p.is_file()}
    copied = tmp_path / "renamed-source-directory"
    shutil.copytree(original, copied)
    checked = read_back(copied)
    assert checked.run_id == episode.run_id and checked.integrity.status == "valid"
    # 生产者仍要求新Episode的目录身份，不将任意重封存当作只读导入。
    with pytest.raises(ValueError, match="runner_provenance_binding"):
        publish_episode(copied)
    assert before == {
        p.relative_to(copied): p.read_bytes() for p in copied.rglob("*") if p.is_file()
    }
    store = Store(tmp_path / "data")
    assert import_run(store, copied) == episode.run_id
    assert store.get(episode.run_id).integrity.status == "valid"
    assert verify(store, episode.run_id).integrity.status == "valid"
    assert before == {
        p.relative_to(original): p.read_bytes() for p in original.rglob("*") if p.is_file()
    }
    assert before == {
        p.relative_to(copied): p.read_bytes() for p in copied.rglob("*") if p.is_file()
    }
    tampered = json.loads((copied / "episode.json").read_bytes())
    tampered["run_id"] = "different-episode-id"
    write_json(copied / "episode.json", tampered)
    assert read_back(copied).integrity.status == "integrity_error"


def test_import_logical_run_id_cannot_escape_marker_directory(tmp_path):
    from web_agent_governance.evidence.publication import import_run
    from web_agent_governance.evidence.store import Store, StoreError

    source = tmp_path / "safe-source"
    source.mkdir()
    write_json(source / "resolved_config.json", SmokeConfig().model_dump())
    write_json(source / "worker-result.json", {"status": "succeeded"})
    provenance(source)
    publish_episode(source)
    raw = json.loads((source / "episode.json").read_bytes())
    raw["run_id"] = "../../unsafe-logical-id"
    write_json(source / "episode.json", raw)
    with pytest.raises(StoreError, match="safe path component"):
        import_run(Store(tmp_path / "data"), source)
    assert not (tmp_path / "unsafe-logical-id.json").exists()


def test_stop_unconfirmed_event_uses_unified_schema(tmp_path):
    """C-6/B-4：bind_stopped_runner 未确认分支写出的事件采用三处统一 schema，
    重复调用按「完整事件身份」去重（不再是会丢 stage 信息的 (run_id, reason)），
    不累积重复条目。"""
    provenance(tmp_path)
    record = {**control(tmp_path), "stopped": False}
    sidecar = tmp_path / "research-state" / tmp_path.name
    for _ in range(10):
        bind_stopped_runner(tmp_path, record, sidecar)
    lines = [
        json.loads(line)
        for line in (sidecar / "stop-confirmation-events.jsonl").read_text().splitlines()
        if line.strip()
    ]
    assert len(lines) == 1
    assert lines[0]["event"] == "stop_unconfirmed"
    assert lines[0]["reason"] == "runner_stop_not_confirmed"
    assert set(lines[0]) == {"time", "event", "run_id", "attempt_id", "reason"}


def test_stop_unconfirmed_event_field_allowlist(tmp_path):
    """B-11：provenance 的 _emit_stop_event 透传的 fields 同样过显式白名单，
    夹带的环境内容 / 凭据不落盘；同 reason 不同 stage 的事件不因去重丢失。"""
    from web_agent_governance.provenance import _emit_stop_event

    provenance(tmp_path)
    record = {**control(tmp_path), "stopped": False}
    sidecar = tmp_path / "research-state" / tmp_path.name
    bind_stopped_runner(tmp_path, record, sidecar)
    _emit_stop_event(
        sidecar,
        "stop_unconfirmed",
        record,
        reason="runner_stop_not_confirmed",
        stage="flush_grace",
        environ={"SECRET": "no-leak"},
    )
    lines = [
        json.loads(line)
        for line in (sidecar / "stop-confirmation-events.jsonl").read_text().splitlines()
        if line.strip()
    ]
    assert any(line.get("stage") == "flush_grace" for line in lines)
    assert all("environ" not in line and "no-leak" not in json.dumps(line) for line in lines)
