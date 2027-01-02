import json
import subprocess
import sys

import pytest

import start_source_integration as launcher
from source_config import write_json_atomic


@pytest.fixture
def track(tmp_path, monkeypatch):
    folder = tmp_path / "tracks/demo"
    base = {"schema_version": 1, "track": "demo"}
    sources = [{"id": sid, "name": sid.title(), "url": "https://example.test/" + sid,
                "discovery_mode": "html", "cadence_group": "every_run"} for sid in ("a", "b", "c")]
    write_json_atomic(folder / "sources.json", dict(base, track_terms=[], sources=sources))
    write_json_atomic(folder / "source_state.json", dict(base, sources={
        "a": {"integration": {"status": "pending"}},
        "b": {"integration": {"status": "integration_needed", "priority": 5}},
        "c": {"integration": {"status": "pass"}},
    }))
    monkeypatch.setenv("JOB_AGENT_ROOT", str(tmp_path))
    return folder


def run(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["start_source_integration.py", "--track", "demo", *args])
    return launcher.main()


@pytest.mark.parametrize(("flags", "expected"), [
    ([], ["b"]), (["--all-eligible"], ["b", "a"]), (["--limit", "2"], ["b", "a"]),
    (["--source", "C"], ["c"]),
])
def test_dry_run_selects_without_changes(track, monkeypatch, capsys, flags, expected):
    def files():
        return {p: p.read_bytes() for p in track.parents[1].rglob("*") if p.is_file()}
    before = files()
    assert run(monkeypatch, "--dry-run", *flags) == 0
    assert [i["source_id"] for i in json.loads(capsys.readouterr().out)["items"]] == expected
    assert before == files()


@pytest.mark.parametrize("flags", [
    ["--limit", "0"], ["--limit", "-1"], ["--limit", "1", "--all-eligible"],
    ["--reviewer", "auto"], ["--max-attempts", "1"], ["--coder-bin", "bad"],
    ["--status", ""], ["--cancel", ""], ["--resume", ""],
    ["--status", "a" * 32, "--source", "a"], ["--resume", "b" * 32, "--force"],
])
def test_invalid_invocation_fails_before_launch(track, monkeypatch, flags):
    with pytest.raises(SystemExit) as exc:
        run(monkeypatch, *flags)
    assert exc.value.code == 2 and not (track.parents[1] / "artifacts").exists()


def test_startup_error_is_not_an_empty_queue(track, monkeypatch, capsys):
    def unavailable(*args, **kwargs):
        raise OSError("no process slots")
    monkeypatch.setattr(subprocess, "Popen", unavailable)
    assert run(monkeypatch) == 1
    assert "no process slots" in capsys.readouterr().err
    assert not (track.parents[1] / "artifacts").exists()
