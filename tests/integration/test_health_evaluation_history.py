"""Read and replay isolated observation stores, including legacy snapshots."""

import json
import os
import sys

import pytest

from health import evaluation, observations


@pytest.fixture
def store(tmp_job_agent_root):
    root = tmp_job_agent_root
    folder = root / "tracks/one"
    folder.mkdir(parents=True)
    (folder / "sources.json").write_text(json.dumps({
        "schema_version": 1, "track": "one", "track_terms": ["private term"],
        "sources": [{
            "id": "board", "name": "Board", "url": "https://example.org/careers?token=private",
            "discovery_mode": "generic_html", "cadence_group": "every_run",
        }],
    }))
    (root / "artifacts/discovery/one").mkdir(parents=True)
    return root


def snapshot(root, day, status, *, live=False):
    when = f"2026-02-{day:02d}"
    payload = {
        "schema_version": 1, "track": "one", "today": when, "mode": "discover",
        "generated_at": f"{when}T12:00:00Z", "sources": [{
            "source": "Board", "source_id": "board", "source_url": "https://example.org/careers?token=private",
            "discovery_mode": "generic_html", "status": status, "due_today": True, "cadence_group": "every_run",
            "enumerated_jobs": 0, "matched_jobs": 0, "candidates": [],
        }],
    }
    run = f"{day:032x}"
    if live:
        identity, = observations.configured_sources(root, "one")
        payload["source_health"] = {
            "run_id": run, "sources": {"board": {"duration_ms": 8, "config_fingerprint": identity["config_fingerprint"]}},
        }
    path = root / "artifacts/discovery/one" / f"{when}.json"
    path.write_text(json.dumps(payload))
    if live:
        marker = root / "before"
        marker.touch()
        os.utime(marker, (1, 1))
        observations.record(root, "one", when, run, marker)


def test_refresh_is_repeatable_and_late_finalization_does_not_replace_newer_publication(store):
    path = store / "artifacts/source-health/current/one.json"
    initial = evaluation.refresh(store, "one", "2026-02-01")
    assert initial["sources"][0]["overall"] == "unknown"
    path.write_text(json.dumps({"track": "one", "date": "zzz"}))
    for day in (1, 2):
        snapshot(store, day, "failed", live=True)
    current = evaluation.refresh(store, "one", "2026-02-02")
    assert current["changes"][0]["kind"] == "new"
    assert current["changes"][0]["run_id"] == current["run_id"] == f"{2:032x}"
    assert "private" not in path.read_text()
    assert evaluation.refresh(store, "one", "2026-02-02") == current
    with pytest.raises(ValueError):
        evaluation.refresh(store, "one", "2026-02-01")
    assert json.loads(path.read_text()) == current
    evaluated = evaluation.refresh(store, "one", "2026-02-03")
    assert evaluated["run_id"] is None and not evaluated["changes"]
    with pytest.raises(ValueError):
        evaluation.refresh(store, "one", "2026-02-02")
    assert json.loads(path.read_text()) == evaluated


def test_replay_preserves_context_compares_thresholds_and_never_writes_to_the_store(store):
    for day in range(1, 7):
        snapshot(store, day, "failed" if day <= 3 else "complete")
    assert observations.backfill(store, "one")["imported"] == 6
    current = evaluation.refresh(store, "one", "2026-02-06")
    assert current["sources"][0]["action_code"] == "unverified_configuration"
    assert not current["changes"]

    def files():
        return {p: p.stat().st_mtime_ns for p in store.rglob("*")}

    before = files()
    replay = evaluation.replay(store, "one", "2026-02-02", "2026-02-05", compare=True)
    assert replay["summary"] == {
        "checks": 4, "unverified_checks": 4, "superseded_attempts": 0,
        "new": 1, "worsened": 0, "recovered": 1, "suppressed": 2,
    }
    opened, recovered = replay["changes"]
    assert not opened["configuration_verified"]
    assert opened["started"] == "2026-02-01" and opened["date"] == "2026-02-02"
    assert recovered["recovered_after_days"] == 3
    later, recovery = replay["comparison"]["changes"]
    assert later["detected_after_days"] == 2 and later["date"] == "2026-02-03"
    assert recovery["date"] == "2026-02-05"
    assert evaluation.replay(store, "one", "2026-02-03", "2026-02-04")["changes"] == []
    with pytest.raises(ValueError):
        evaluation.replay(store, "one", "2026-02-03", "2026-02-01")
    assert files() == before


def test_health_commands_validate_scope_and_only_rebuild_publishes_current(store, repo_root, run_cmd, monkeypatch):
    monkeypatch.setenv("JOB_AGENT_ROOT", str(store))
    monkeypatch.setenv("JOB_AGENT_TODAY", "2026-02-02")

    def invoke(*args):
        return run_cmd(sys.executable, str(repo_root / "scripts/source_health.py"), *args)

    assert invoke("rebuild", "--track", "../one").returncode != 0
    assert invoke("replay", "--since", "2026-02-03").returncode != 0
    for day in (1, 2):
        snapshot(store, day, "failed")
    result = invoke("backfill", "--track", "one")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["imported"] == 2
    result = invoke("replay", "--since", "2026-02-02", "--compare")
    assert result.returncode == 0, result.stderr
    replay = json.loads(result.stdout)["one"]
    assert replay["summary"]["new"] == 1
    assert replay["comparison"]["summary"]["new"] == 0
    path = store / "artifacts/source-health/current/one.json"
    assert not path.exists()
    result = invoke("rebuild", "--track", "one")
    assert result.returncode == 0, result.stderr
    current = json.loads(path.read_text())
    assert current["sources"][0]["overall"] == "unknown"
    assert current["changes"] == []
    report = store / "tracks/one/source_health.md"
    assert "Board" in report.read_text()
    assert (store / "artifacts/source-health/overview.md").is_file()
    assert json.loads((store / "artifacts/source-health/overview.json").read_text())
    for args in (("report", "--track", "one"), ("inspect", "--track", "one", "--source", "board")):
        result = invoke(*args)
        assert result.returncode == 0, result.stderr
        assert "Board" in result.stdout
        assert "private" not in result.stdout
    assert invoke("report", "--unhealthy").returncode == 0
    assert invoke("inspect", "--track", "one", "--source", "missing").returncode != 0
    assert invoke("report", "--track", "../one").returncode != 0
