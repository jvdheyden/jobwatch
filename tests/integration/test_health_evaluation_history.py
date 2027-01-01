"""Read and replay isolated observation stores, including legacy snapshots."""

import json
import os
import sys

import pytest

from health import evaluation, incidents, observations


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


def snapshot(root, day, status, *, live=False, retry=0, track="one", source_index=0, **fields):
    config = json.loads((root / "tracks" / track / "sources.json").read_text())
    source = config["sources"][source_index]
    when = f"2026-02-{day:02d}"
    payload = {
        "schema_version": 1, "track": track, "today": when, "mode": "discover",
        "generated_at": f"{when}T{12 + retry}:00:00Z", "sources": [{
            "source": source["name"], "source_id": source["id"], "source_url": source["url"],
            "discovery_mode": source["discovery_mode"], "status": status, "due_today": True,
            "cadence_group": source["cadence_group"],
            "enumerated_jobs": 0, "matched_jobs": 0, "candidates": [], **fields,
        }],
    }
    if status == "skipped":
        payload["sources"] = []
    run = f"{day + 100 * retry:032x}"
    if live:
        identity = observations.configured_sources(root, track)[source_index]
        payload["source_health"] = {
            "run_id": run, "sources": {
                source["id"]: {"duration_ms": 8, "config_fingerprint": identity["config_fingerprint"]},
            },
        }
    path = root / "artifacts/discovery" / track / f"{when}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))
    if live:
        marker = root / "before"
        marker.touch()
        os.utime(marker, (1, 1))
        observations.record(root, track, when, run, marker)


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
    assert incidents.read(store, "one") == []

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


@pytest.fixture
def invoke(store, repo_root, run_cmd, monkeypatch):
    monkeypatch.setenv("JOB_AGENT_ROOT", str(store))
    monkeypatch.setenv("JOB_AGENT_TODAY", "2026-02-02")

    def command(*args):
        return run_cmd(sys.executable, str(repo_root / "scripts/source_health.py"), *args)

    return command


def test_health_commands_validate_scope_and_only_rebuild_publishes_current(store, invoke):
    assert invoke("rebuild", "--track", "../one").returncode != 0
    assert invoke("replay", "--since", "2026-02-03").returncode != 0
    assert invoke("report", "--json").returncode != 0
    blank = invoke("report", "--track", "one", "--json")
    assert blank.returncode == 0, blank.stderr
    index = json.loads(blank.stdout)
    assert index["assessment_date"] is None
    assert index["sources"] == [{
        "source": "Board", "source_id": "board", "evidence_status": "missing", "last_checked": None, "incident": None,
    }]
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


def test_maintenance_reads_resolve_same_employer_and_explain_mixed_evidence(
    store, invoke, repo_root, run_cmd, monkeypatch,
):
    path = store / "tracks/one/sources.json"
    config = json.loads(path.read_text())
    main, = config["sources"]
    main.update(id="enterprise careers", name="IBM")
    advisory = {**main, "id": "research", "name": "IBM Research", "url": "https://research.example.org/jobs"}
    unchecked = {**main, "id": "internships", "name": "IBM Internships", "url": "https://intern.example.org/jobs"}
    path.write_text(json.dumps({**config, "sources": [main, advisory, unchecked]}))
    other = store / "tracks/two/sources.json"
    other.parent.mkdir()
    other.write_text(json.dumps({**config, "track": "two", "sources": [main]}))

    def sample(usable, ambiguous, missing, failures):
        return {
            "enumerated_jobs": 15, "matched_jobs": 10, "candidates": [{}] * 10,
            "description_coverage": {
                "total": 10, "usable": usable, "ambiguous": ambiguous, "missing": missing,
                "truncated": 0, "failure_reasons": failures,
            },
        }

    for day in (1, 2, 3):
        snapshot(store, day, "partial", live=True, limitations=["Pagination stopped at page cap PRIVATE_TRACE"],
                 **sample(1, 0, 9, {"timeout": 9}))
        snapshot(store, day, "complete", live=True, source_index=1, retry=1, **sample(6, 4, 0, {}))
        snapshot(store, day, "failed", live=True, track="two")
    monkeypatch.setenv("JOB_AGENT_TODAY", "2026-02-03")
    assert invoke("rebuild", "--track", "one").returncode == 0
    assert invoke("rebuild", "--track", "two").returncode == 0

    # Exercise the actual CLI with a tripwire for out-of-scope access, even if a
    # read happens to leave the filesystem unchanged or its error is caught.
    audited_cli = """
import os
from pathlib import Path
import runpy
import sys

root = Path(os.environ["JOB_AGENT_ROOT"])
sys.argv = sys.argv[1:]
script = sys.argv[0]
sys.path.insert(0, str(Path(script).parent))
allowed = {"tracks/one/sources.json", "tracks/one/match_rules.json",
           "artifacts/source-health/current/one.json", "artifacts/source-health/incidents/one.json"}

def audit(event, args):
    if event not in {"open", "os.scandir", "os.listdir"} or not isinstance(args[0], (bytes, str)):
        return
    path = Path(os.fsdecode(args[0])).absolute()
    if not path.is_relative_to(root):
        return
    relative = str(path.relative_to(root))
    selected_history = path.relative_to(root).parts[:4] in {
        ("artifacts", "source-health", "observations", "one"),
        ("artifacts", "source-health", "reviews", "one"),
    }
    writes = event == "open" and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)
    if writes or (relative not in allowed and not selected_history):
        print(f"Unexpected health view access: {relative}", file=sys.stderr)
        raise AssertionError(relative)

sys.dont_write_bytecode = True
sys.addaudithook(audit)
runpy.run_path(script, run_name="__main__")
"""

    def read(*args):
        result = run_cmd(sys.executable, "-c", audited_cli, str(repo_root / "scripts/source_health.py"),
                         *args, "--track", "one")
        assert result.returncode == 0, result.stderr
        assert not result.stderr and "private" not in result.stdout.lower()
        return result.stdout

    before = {p: p.stat().st_mtime_ns for p in store.rglob("*")}
    index = json.loads(read("report", "--json"))
    assert index["track"] == "one" and index["today"] == index["assessment_date"] == "2026-02-03"
    rows = {row["source"]: row for row in index["sources"]}
    assert set(rows) == {"IBM", "IBM Research", "IBM Internships"}
    ibm = rows["IBM"]
    source_id = ibm["source_id"]
    assert source_id.startswith("opaque_") and ibm["evidence_status"] == "saved"
    episode = ibm["incident"]
    assert episode["id"] != source_id and episode["status"] == "attention_required"
    assert rows["IBM Research"]["incident"]["status"] == "monitoring"
    assert rows["IBM Internships"]["evidence_status"] == "missing" and not rows["IBM Internships"]["incident"]
    other_index = json.loads(invoke("report", "--json", "--track", "two").stdout)
    other_ibm, = other_index["sources"]
    assert other_ibm["source_id"] == source_id and other_ibm["incident"]["id"] != episode["id"]
    assert episode["id"] in read("report")
    assert episode["id"] in read("incidents")
    detail = read("inspect", "--source", source_id)
    assert "Enumeration **degraded**" in detail and "Descriptions **failing**" in detail
    assert "1/10 usable (0 ambiguous, 9 missing)" in detail
    assert "Observed reasons from description checks: timeout" in detail and "Inferred reasons for the incomplete search: pagination" in detail
    assert {p: p.stat().st_mtime_ns for p in store.rglob("*")} == before
    assert invoke("acknowledge", "--track", "two", "--incident", episode["id"]).returncode != 0
    assert json.loads(invoke("report", "--json", "--track", "two").stdout) == other_index

    monkeypatch.setenv("JOB_AGENT_TODAY", "2026-04-07")
    expired = json.loads(read("report", "--json"))["sources"][0]
    assert expired["evidence_status"] == "stale" and expired["last_checked"] == "2026-02-03"
    assert expired["incident"] is None

    path.write_text(path.read_text().replace("private term", "changed terms"))
    edited = json.loads(read("report", "--json"))["sources"][0]
    assert edited["evidence_status"] == "configuration_changed" and edited["incident"] is None


def test_reminder_saved_even_when_local_report_publication_fails(store, invoke):
    for day in (1, 2):
        snapshot(store, day, "failed", live=True)
    assert invoke("rebuild", "--track", "one").returncode == 0
    (row,) = json.loads(invoke("report", "--track", "one", "--json").stdout)["sources"]
    episode = row["incident"]["id"]
    page = store / "tracks/one/source_health.md"
    page.unlink()
    page.mkdir()

    action = invoke("snooze", "--track", "one", "--incident", episode, "--until", "2026-02-16")
    assert action.returncode != 0 and "preference saved" in action.stderr
    history = invoke("incidents", "--track", "one", "--all")
    assert history.returncode == 0 and f"Snoozed until 2026-02-16** · incident `{episode}`" in history.stdout


def test_controls_reject_episode_resolved_after_selection_and_leave_recurrence_alone(store, invoke, monkeypatch):
    for day in (1, 2):
        snapshot(store, day, "failed", live=True)
    assert invoke("rebuild", "--track", "one").returncode == 0
    (row,) = json.loads(invoke("report", "--track", "one", "--json").stdout)["sources"]
    episode = row["incident"]["id"]
    snapshot(store, 3, "complete", live=True)
    monkeypatch.setenv("JOB_AGENT_TODAY", "2026-02-03")
    assert invoke("rebuild", "--track", "one").returncode == 0
    assert "recovering" in invoke("incidents", "--track", "one").stdout.lower()

    # Publish recovery evidence before the command can acquire the track lock.
    # The saved report still shows the old episode as recovering.
    snapshot(store, 4, "complete", live=True)
    monkeypatch.setenv("JOB_AGENT_TODAY", "2026-02-04")
    target = ("--track", "one", "--incident", episode)
    assert invoke("acknowledge", *target).returncode != 0
    assert invoke("rebuild", "--track", "one").returncode == 0
    for day in (5, 6):
        snapshot(store, day, "failed", live=True)
    monkeypatch.setenv("JOB_AGENT_TODAY", "2026-02-06")
    assert invoke("rebuild", "--track", "one").returncode == 0
    assert invoke("snooze", *target, "--until", "2026-02-20").returncode != 0
    records = {record["id"]: record for record in incidents.read(store, "one")}
    assert records.pop(episode)["status"] == "resolved"
    (successor,) = records.values()
    assert successor["status"] == "attention_required" and successor["control"] is None


def test_incident_controls_affect_reminders_without_changing_the_search(store, invoke, monkeypatch):
    for day in (1, 2):
        snapshot(store, day, "failed", live=True)
    assert invoke("rebuild", "--track", "one").returncode == 0
    directory = store / "artifacts/source-health"
    path = directory / "current/one.json"
    report = store / "tracks/one/source_health.md"
    source = json.loads(path.read_text())["sources"][0]
    incident_id = source["incident"]["id"]
    target = ("--track", "one", "--incident", incident_id)

    def inputs():
        return {p: p.read_bytes() for p in store.rglob("*.json")
                if directory not in p.parents or "observations" in p.parts}

    original = inputs()
    before = {p: p.stat().st_mtime_ns for p in directory.rglob("*")}
    listing = invoke("incidents", "--track", "one")
    assert listing.returncode == 0 and incident_id in listing.stdout
    assert "private" not in listing.stdout and "Attention required" in listing.stdout
    assert before == {p: p.stat().st_mtime_ns for p in directory.rglob("*")}
    assert invoke("acknowledge", "--track", "other", "--incident", incident_id).returncode != 0
    assert invoke("acknowledge", "--track", "one", "--incident", "../wrong").returncode != 0
    for until in ("2026-02-02", "2026-02-30"):
        assert invoke("snooze", *target, "--until", until).returncode != 0

    assert invoke("acknowledge", *target).returncode == 0
    assert "Marked as seen" in report.read_text()
    assert invoke("rebuild", "--track", "one").returncode == 0
    acknowledged = json.loads(path.read_text())
    assert acknowledged["changes"] == []
    assert acknowledged["sources"][0]["incident"]["status"] == "acknowledged"
    assert acknowledged["sources"][0]["overall"] == "failing"
    assert invoke("resume", *target).returncode == 0
    assert json.loads(path.read_text())["sources"][0]["incident"]["status"] == "attention_required"
    assert invoke("snooze", *target, "--until", "2026-02-10").returncode == 0
    assert "2026-02-10" in report.read_text()
    assert inputs() == original

    for day in (3, 4):
        snapshot(store, day, "complete", live=True)
    monkeypatch.setenv("JOB_AGENT_TODAY", "2026-02-04")
    assert invoke("rebuild", "--track", "one").returncode == 0
    assert [c["kind"] for c in json.loads(path.read_text())["changes"]] == ["recovered"]
    assert incident_id not in invoke("incidents", "--track", "one").stdout
    history = invoke("incidents", "--track", "one", "--all")
    assert history.returncode == 0 and incident_id in history.stdout
    assert "resolved" in history.stdout.lower()
    assert invoke("acknowledge", *target).returncode != 0


MISSING = {"candidates": [{"description": ""}] * 5, "matched_jobs": 5, "enumerated_jobs": 5}


def live(store, day, status="failed", **fields):
    snapshot(store, day, status, live=True, **fields)
    return evaluation.refresh(store, "one", f"2026-02-{day:02d}")


def test_same_day_correction_replaces_a_muted_trigger_without_muting_the_new_dimension(store, invoke):
    # The first day contributes to both streaks. The next day's retry replaces
    # a discovery failure with a completed scan lacking descriptions.
    live(store, 1, **MISSING)
    initial = live(store, 2)["sources"][0]["incident"]
    target = ("--track", "one", "--incident", initial["id"])
    assert invoke("snooze", *target, "--until", "2026-02-10").returncode == 0
    assert not live(store, 2, retry=1)["changes"]
    saved, = incidents.read(store, "one")
    assert saved["checks"] == 1 and saved["id"] == initial["id"] and saved["status"] == "snoozed"
    corrected = live(store, 2, "complete", retry=2, **MISSING)
    change, = corrected["changes"]
    assert change["action_code"] == "missing_descriptions"
    other = corrected["sources"][0]["incident"]
    assert other["id"] != initial["id"] and other["status"] == "attention_required"
    records = {row["id"]: row for row in incidents.read(store, "one")}
    assert records[initial["id"]]["status"] == "superseded"
    assert records[other["id"]]["last_run_id"] == corrected["run_id"]
    assert "private" not in (store / "artifacts/source-health/incidents/one.json").read_text()
    assert invoke("resume", *target).returncode != 0


def test_additional_issue_rearms_acknowledgment_and_recovery_closes_even_while_muted(store):
    live(store, 1)
    incident = live(store, 2)["sources"][0]["incident"]["id"]
    incidents.act(store, "one", incident, "acknowledge", "2026-02-02")
    path = store / "artifacts/source-health/current/one.json"
    path.write_text("{")
    rebuilt = evaluation.refresh(store, "one", "2026-02-02")
    assert not rebuilt["changes"] and rebuilt["sources"][0]["incident"]["status"] == "acknowledged"
    live(store, 3, "partial", **MISSING)
    worse = live(store, 4, "partial", **MISSING)
    assert worse["changes"][0]["kind"] == "worsened"
    assert worse["sources"][0]["incident"]["status"] == "attention_required"
    record, = incidents.read(store, "one")
    assert record["id"] == incident and record["checks"] == 3
    assert record["issues"] == {"availability": "execution_failed", "descriptions": "missing_descriptions"}
    incidents.act(store, "one", incident, "snooze", "2026-02-04", until="2026-02-10")
    good = {**MISSING, "description_coverage": {
        "total": 5, "usable": 5, "ambiguous": 0, "missing": 0, "truncated": 0, "failure_reasons": {},
    }}
    assert not live(store, 5, "complete", **good)["changes"]
    recovered = live(store, 6, "complete", **good)
    assert recovered["changes"][0]["kind"] == "recovered"
    assert "incident" not in recovered["sources"][0]
    assert not live(store, 6, "complete", retry=1, **good)["changes"]
    live(store, 7)
    again = live(store, 8)
    closed, active = incidents.read(store, "one")
    assert closed["id"] == incident and closed["status"] == "resolved" and closed["resolved"] == "2026-02-06"
    assert active["id"] != incident and active["status"] == "attention_required"
    assert again["changes"][0]["kind"] == "new"


def test_snooze_reminder_belongs_to_first_fresh_failure_and_later_worsening_still_surfaces(store):
    for day in (1, 2, 3):
        live(store, day, "partial", enumerated_jobs=7)
    active, = incidents.read(store, "one")
    incidents.act(store, "one", active["id"], "snooze", "2026-02-03", until="2026-02-05")
    live(store, 4, "partial")
    skipped = live(store, 5, "skipped")
    assert not skipped["changes"] and skipped["sources"][0]["incident"]["status"] == "snoozed"
    due = live(store, 6, "partial", enumerated_jobs=7)
    change, = due["changes"]
    assert change["kind"] == "reminder" and change["run_id"] == due["run_id"]
    assert evaluation.refresh(store, "one", "2026-02-06") == due
    assert not live(store, 6, "partial", enumerated_jobs=7, retry=1)["changes"]
    worse = live(store, 6, "partial", retry=2)
    assert worse["changes"][0]["kind"] == "worsened"
    assert not live(store, 7)["changes"]
    replay = evaluation.replay(store, "one", "2026-02-01", "2026-02-07")
    assert [row["kind"] for row in replay["changes"]] == ["new", "worsened"]


def test_snooze_survives_worsening_and_sparse_description_checks(store):
    for day in (1, 2, 3):
        live(store, day, "complete", **MISSING, description_coverage={
            "total": 5, "usable": 2, "ambiguous": 3, "missing": 0, "truncated": 0, "failure_reasons": {},
        })
    incident, = incidents.read(store, "one")
    incidents.act(store, "one", incident["id"], "snooze", "2026-02-03", until="2026-02-06")
    live(store, 4, "complete", **MISSING)
    assert not live(store, 5, "complete", **MISSING)["changes"]
    assert not live(store, 6, "complete")["changes"]
    reminded = live(store, 7, "complete", **MISSING)
    change, = reminded["changes"]
    assert change["kind"] == "reminder" and change["action_code"] == "missing_descriptions"
    assert reminded["sources"][0]["incident"]["id"] == incident["id"]


@pytest.mark.parametrize("removed", [True, False])
def test_config_edits_between_observations_cannot_resurrect_a_muted_episode(store, removed):
    live(store, 1)
    original = live(store, 2)["sources"][0]["incident"]
    incidents.act(store, "one", original["id"], "acknowledge", "2026-02-02")
    path = store / "tracks/one/sources.json"
    saved = path.read_text()
    config = json.loads(saved)
    if removed:
        config["sources"] = []
    else:
        config["track_terms"] = ["new"]
    path.write_text(json.dumps(config))
    edited = evaluation.refresh(store, "one", "2026-02-03")
    assert not edited["changes"]
    record, = incidents.read(store, "one")
    assert record["status"] == "superseded" and not record["resolved"]
    path.write_text(saved)
    assert "incident" not in evaluation.refresh(store, "one", "2026-02-03")["sources"][0]
    first = live(store, 4)
    assert first["sources"][0]["checks"] == 1 and not first["changes"]
    second = live(store, 5)
    assert second["changes"][0]["kind"] == "new"
    assert second["sources"][0]["incident"]["id"] != original["id"]


def test_stale_evidence_archives_without_claiming_recovery(store):
    live(store, 1)
    episode = live(store, 2)["sources"][0]["incident"]
    with pytest.raises(ValueError):
        incidents.act(store, "one", episode["id"], "acknowledge", "2026-04-06")
    stale = evaluation.refresh(store, "one", "2026-04-06")
    assert not stale["changes"] and stale["sources"][0]["stale"]
    assert "incident" not in stale["sources"][0]
    archived, = incidents.read(store, "one")
    assert archived["status"] == "superseded" and archived["resolved"] is None


def test_same_day_return_cannot_erase_the_checkpoint_that_closed_a_scope(store):
    live(store, 1)
    live(store, 2)
    snapshot(store, 3, "failed", live=True)
    path = store / "tracks/one/sources.json"
    original = path.read_text()
    path.write_text(original.replace("private term", "different"))
    evaluation.refresh(store, "one", "2026-02-03")
    archived, = incidents.read(store, "one")
    assert archived["last_checked"] == "2026-02-03" and archived["status"] == "superseded"
    path.write_text(original)
    restored = live(store, 3, "complete", retry=1)
    assert restored["sources"][0]["checks"] == 1
    assert evaluation.refresh(store, "one", "2026-02-03") == restored
    assert incidents.read(store, "one") == [archived]


def test_damaged_or_foreign_history_cannot_be_overwritten_by_refresh_or_controls(store):
    live(store, 1)
    incident = live(store, 2)["sources"][0]["incident"]["id"]
    incidents.act(store, "one", incident, "acknowledge", "2026-02-02")
    path = store / "artifacts/source-health/incidents/one.json"
    current = store / "artifacts/source-health/current/one.json"
    saved = current.read_bytes()
    payload = json.loads(path.read_text())
    row, = payload["incidents"]
    for damaged in (
        "{",
        json.dumps({**payload, "track": "another"}),
        json.dumps({**payload, "incidents": [{**row, "subscription_id": "f" * 64}]}),
        json.dumps({**payload, "incidents": [{**row, "control": None}]}),
        json.dumps({**payload, "incidents": [{**row, "status": "invalid"}]}),
    ):
        path.write_text(damaged)
        with pytest.raises(ValueError):
            evaluation.refresh(store, "one", "2026-02-03")
        with pytest.raises(ValueError):
            incidents.act(store, "one", incident, "snooze", "2026-02-03", until="2026-02-05")
        assert path.read_text() == damaged and current.read_bytes() == saved


def test_same_day_corrections_cannot_carry_a_snooze_through_a_shared_earlier_trigger(store):
    # Both gaps qualify on day 3. The first retry leaves only the description gap.
    live(store, 1, "partial", **MISSING)
    live(store, 2, "partial", enumerated_jobs=6)
    first = live(store, 3, "partial", **MISSING)
    detail = live(store, 3, "complete", retry=1, **MISSING)
    detail_id = detail["sources"][0]["incident"]["id"]
    assert detail_id == first["sources"][0]["incident"]["id"]
    incidents.act(store, "one", detail_id, "snooze", "2026-02-03", until="2026-02-10")
    listing = live(store, 3, "partial", retry=2, enumerated_jobs=6)
    incident = listing["sources"][0]["incident"]
    assert incident["id"] != detail_id and incident["status"] == "attention_required"
    assert listing["changes"][0]["action_code"] == "partial"
    assert not detail["changes"]  # The first attempt already announced the description failure.
    live(store, 4)
    assert live(store, 5)["changes"][0]["kind"] == "worsened"


def test_same_day_combined_result_keeps_the_current_incident_and_its_snooze(store):
    live(store, 1, "partial", **MISSING)
    live(store, 2, "partial", enumerated_jobs=6)
    listing = live(store, 3, "partial", enumerated_jobs=6)
    detail = live(store, 3, "complete", retry=1, **MISSING)
    detail_id = detail["sources"][0]["incident"]["id"]
    assert detail_id != listing["sources"][0]["incident"]["id"]
    incidents.act(store, "one", detail_id, "snooze", "2026-02-03", until="2026-02-10")
    combined = live(store, 3, "partial", retry=2, **MISSING)
    active = combined["sources"][0]["incident"]
    assert active["id"] == detail_id and active["status"] == "snoozed"
    assert not combined["changes"]


def test_correcting_an_eligible_attempt_does_not_restore_an_expired_snooze(store):
    live(store, 1)
    incident = live(store, 2)["sources"][0]["incident"]
    incidents.act(store, "one", incident["id"], "snooze", "2026-02-02", until="2026-02-03")
    assert live(store, 3)["changes"][0]["kind"] == "reminder"
    corrected = live(store, 3, "complete", retry=1)
    assert not corrected["changes"]
    failed = live(store, 4)
    assert failed["sources"][0]["incident"]["id"] == incident["id"]
    assert not failed["changes"]
    assert corrected["sources"][0]["incident"]["status"] == "recovering"


@pytest.mark.parametrize("intervening", [False, True])
def test_same_day_worsening_after_acknowledgment_names_the_added_problem_once(store, intervening):
    live(store, 1, "partial", **MISSING)
    live(store, 2, "partial", enumerated_jobs=6)
    detail = live(store, 3, "complete", **MISSING)
    incident_id = detail["sources"][0]["incident"]["id"]
    incidents.act(store, "one", incident_id, "acknowledge", "2026-02-03")
    if intervening:
        live(store, 3, "complete", retry=1)
    combined = live(store, 3, "partial", retry=2, **MISSING)
    assert combined["sources"][0]["incident"]["id"] == incident_id
    change, = combined["changes"]
    assert (change["kind"], change["action_code"]) == ("worsened", "partial")
    assert not live(store, 3, "partial", retry=3, **MISSING)["changes"]


def test_equivalent_retry_stays_quiet_even_if_an_intervening_attempt_was_healthy(store):
    live(store, 1)
    original = live(store, 2)
    assert original["changes"][0]["kind"] == "new"
    assert not live(store, 2, "complete", retry=1)["changes"]
    repeated = live(store, 2, retry=2)
    assert not repeated["changes"]
    assert repeated["sources"][0]["incident"] == original["sources"][0]["incident"]


@pytest.mark.parametrize("first,remaining", [("listing", "detail"), ("detail", "listing")])
@pytest.mark.parametrize("snooze_combined", [True, False])
def test_snooze_follows_the_issues_seen_at_the_time_of_the_action(store, first, remaining, snooze_combined):
    live(store, 1, "partial", **MISSING)
    live(store, 2, "partial", enumerated_jobs=6)

    def retry(number, problem):
        if problem == "listing":
            return live(store, 3, "partial", enumerated_jobs=6, retry=number)
        return live(store, 3, "complete", retry=number, **MISSING)

    initial = retry(0, first)
    incident_id = initial["sources"][0]["incident"]["id"]

    def snooze():
        incidents.act(store, "one", incident_id, "snooze", "2026-02-03", until="2026-02-10")

    if not snooze_combined:
        snooze()
    live(store, 3, "partial", retry=1, **MISSING)
    if snooze_combined:
        snooze()
    corrected = retry(2, remaining)
    assert evaluation.refresh(store, "one", "2026-02-03") == corrected
    incident = corrected["sources"][0]["incident"]
    if snooze_combined:
        assert incident["id"] == incident_id
        assert incident["status"] == "snoozed" and not corrected["changes"]
    else:
        assert incident["status"] == "attention_required"
        change, = corrected["changes"]
        assert change["action_code"] == ("partial" if remaining == "listing" else "missing_descriptions")
        assert not retry(3, remaining)["changes"]
        # The old choice cannot revive when the first issue returns.
        both = live(store, 3, "partial", retry=4, **MISSING)
        assert both["sources"][0]["incident"]["status"] == "attention_required"


@pytest.mark.parametrize("action", [None, "acknowledge", "snooze"])
def test_new_issue_during_a_later_day_surfaces_even_if_a_stronger_one_was_reported(store, action):
    weak = {**MISSING, "description_coverage": {
        "total": 5, "usable": 2, "ambiguous": 3, "missing": 0, "truncated": 0, "failure_reasons": {},
    }}
    live(store, 1, "complete", **weak)
    live(store, 2, "partial", **weak)
    initial = live(store, 3, "partial", **MISSING)
    incident_id = initial["sources"][0]["incident"]["id"]
    if action == "snooze":
        incidents.act(store, "one", incident_id, action, "2026-02-03", until="2026-02-04")

    first = live(store, 4, "complete", **MISSING)
    change, = first["changes"]
    assert change["kind"] == ("reminder" if action == "snooze" else "worsened")
    assert change["action_code"] == "missing_descriptions"
    if action == "acknowledge":
        incidents.act(store, "one", incident_id, action, "2026-02-04")
    combined = live(store, 4, "partial", retry=1, **MISSING)
    assert combined["sources"][0]["incident"]["id"] == incident_id
    change, = combined["changes"]
    assert change["kind"] == "worsened" and change["action_code"] == "partial"
    assert change["started"] == "2026-02-02"
    assert change["run_id"] == combined["run_id"]
    assert evaluation.refresh(store, "one", "2026-02-04") == combined
    assert not live(store, 4, "partial", retry=2, **MISSING)["changes"]
    assert not live(store, 5, "partial", **MISSING)["changes"]


def test_recovery_retry_does_not_invent_new_escalations_for_carried_issues(store):
    live(store, 1)
    live(store, 2)
    live(store, 3, "complete")
    first = live(store, 4, "complete")
    assert first["changes"][0]["kind"] == "recovered"
    # The correction replaces today's success. Yesterday's issue still exists
    # but a fresh streak of failures has not reached the detection threshold.
    retry = live(store, 4, "partial", retry=1, enumerated_jobs=6)
    assert retry["sources"][0]["overall"] == "failing" and not retry["changes"]
    assert not live(store, 4, "complete", retry=2)["changes"]
