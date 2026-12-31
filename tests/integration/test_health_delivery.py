"""Delivery against a synthetic track and the real assessment and report formats."""

import json
import sys

import pytest

from digest_email import render_digest_email
from health import evaluation, notifications, observations, reports
from send_digest_telegram import render_telegram_messages


STAMP = "2026-03-04"
RUN = "4" * 32
DIGEST = {
    "schema_version": 1, "track": "demo", "date": STAMP,
    "runs": [{"kind": "initial", "generated_at": f"{STAMP}T12:00:00Z", "executive_summary": "No new jobs."}],
}
CURRENT = "artifacts/source-health/current/demo.json"
NAME = "München & [Careers] <test>"


def _write(root, relative, payload):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))
    return path


def _assess(root, histories, *, retry=False):
    _write(root, "tracks/demo/sources.json", {
        "schema_version": 1, "track": "demo", "track_terms": ["PRIVATE_TERM"],
        "sources": [
            {"id": f"board{i}", "name": name, "url": f"https://example.org/{i}?query=PRIVATE_URL",
             "cadence_group": "every_run", "discovery_mode": "html"}
            for i, name in enumerate(histories)
        ],
    })
    configured = observations.configured_sources(root, "demo")
    runs = []
    for day in range(1, 5):
        stamp = f"2026-03-0{day}"
        runs.append({
            "schema_version": 1, "track": "demo", "date": stamp, "generated_at": f"{stamp}T12:00:00Z",
            "run_id": str(day) * 32, "origin": "live",
            "sources": [
                {**source, "execution_status": histories[source["source"]][day - 1],
                 "enumerated_jobs": 2 if day < 3 and source["source"] == "Partial" else 0,
                 "matched_jobs": 0, "description_coverage": None, "reasons": []}
                for source in configured
            ],
        })
    if retry:
        runs.append({**runs[-1], "generated_at": f"{STAMP}T12:00:01Z", "run_id": "5" * 32})
    current = evaluation.assess("demo", configured, runs, STAMP)
    for change in current["changes"]:
        change.update(reason="PRIVATE_DIAGNOSTIC", action="PRIVATE_JOB_BODY")
    _write(root, CURRENT, current)
    return current


@pytest.fixture
def store(tmp_job_agent_root, monkeypatch):
    root = tmp_job_agent_root
    monkeypatch.setenv("JOB_AGENT_ROOT", str(root))
    monkeypatch.setenv("JOB_AGENT_TODAY", STAMP)
    monkeypatch.setenv("JOB_AGENT_JOURNAL_DATE", STAMP.replace("-", "_"))
    monkeypatch.setenv("JOBWATCH_HEALTH_RUN_ID", RUN)
    _write(root, f"artifacts/digests/demo/{STAMP}.json", DIGEST)
    _assess(root, {NAME: ["complete", "complete", "failed", "failed"]})
    return root


def _notices(root, run_id=RUN):
    return notifications.digest_notices(root, "demo", STAMP, run_id, DIGEST)


def test_changes_group_sources_prioritize_failures_and_suppress_same_day_rechecks(store):
    histories = {
        NAME: ["complete", "complete", "failed", "failed"],
        "Partial": ["partial"] * 4,
        "Back": ["failed", "failed", "complete", "complete"],
        "Unchanged": ["failed"] * 4,
    }
    current = _assess(store, histories)
    current["changes"].append(current["changes"][0])
    _write(store, CURRENT, current)
    lines = _notices(store)
    assert len(lines) == 3
    assert lines[0].startswith(f"{NAME} (new, failing)") and "Check access" in lines[0]
    assert lines[1].startswith("Partial (worsened, failing)") and "Verify board access" in lines[1]
    assert lines[2].startswith("Back (recovered)") and "Continue regular checks" in lines[2]
    assert "PRIVATE" not in str(lines) and "Unchanged" not in str(lines)
    assert _notices(store) == lines  # a delivery retry has the same output
    histories["Another"] = histories[NAME]
    _assess(store, histories)
    assert len(_notices(store)) == 4 and _notices(store)[-1].startswith("1 more")
    assert "Back" not in str(_notices(store))
    _assess(store, histories, retry=True)
    assert not _notices(store) and not _notices(store, "5" * 32)


def test_invalid_or_unrelated_evidence_cannot_add_a_notice(store):
    path = store / CURRENT
    original = path.read_text()
    assert _notices(store)
    assert not _notices(store, "") and not _notices(store, "6" * 32)
    for key, value in [("track", "another"), ("date", "2026-03-01")]:
        assert not notifications.digest_notices(store, "demo", STAMP, RUN, {**DIGEST, key: value})
    for field, update in (
        ("root", {"track": "another"}), ("root", {"date": "2026-03-01"}),
        ("root", {"schema_version": True}), ("root", {"changes": [None]}),
        ("changes", {"run_id": "8" * 32}), ("changes", {"action_code": "PRIVATE"}),
        ("changes", {"action_code": "missing_descriptions"}),
        ("changes", {"subscription_id": "a" * 64}), ("changes", {"configuration_verified": False}),
        ("sources", {"source": "Another track"}), ("sources", {"persistent": False}),
        ("sources", {"evidence": {}}),
    ):
        current = json.loads(original)
        (current if field == "root" else current[field][0]).update(update)
        path.write_text(json.dumps(current))
        assert not _notices(store), update
    path.unlink()
    assert not _notices(store)
    path.write_text('{"PRIVATE":')
    assert not _notices(store)
    path.write_text(original)
    config = store / "tracks/demo/sources.json"
    config.write_text(config.read_text().replace("PRIVATE_TERM", "new scope"))
    assert not _notices(store)


def test_renderers_escape_notices_and_preserve_the_validated_digest(store, repo_root, run_cmd):
    notices = _notices(store)
    email = render_digest_email(DIGEST, health_notices=notices)
    assert email.subject == render_digest_email(DIGEST).subject
    assert NAME in email.body
    assert "München &amp; [Careers] &lt;test&gt;" in email.html_body
    assert "<test>" not in email.html_body
    messages = render_telegram_messages(email.subject, email.body, limit=180)
    assert len(messages) > 1 and all(len(message) <= 180 for message in messages)
    assert sum(NAME in message for message in messages) == 1

    digest = store / f"artifacts/digests/demo/{STAMP}.json"
    markdown = store / f"tracks/demo/digests/{STAMP}.md"
    for script in ("render_digest", "send_digest_email", "send_digest_telegram"):
        args = [sys.executable, str(repo_root / f"scripts/{script}.py"), "--track", "demo", "--date", STAMP]
        if script != "render_digest":
            args.append("--dry-run")
        result = run_cmd(*args)
        assert result.returncode == 0, result.stderr
        if script == "render_digest":
            assert r"München &amp; \[Careers\] &lt;test&gt;" in markdown.read_text()
            assert digest.with_name("latest.json").read_bytes() == digest.read_bytes()
        else:
            assert NAME in result.stdout
        assert "PRIVATE" not in result.stdout + result.stderr + markdown.read_text()
        custom = run_cmd(*args, "--input", str(digest))
        assert custom.returncode == 0, custom.stderr
        assert "Source health changes" not in custom.stdout + markdown.read_text()

        current = (store / CURRENT).read_text()
        (store / CURRENT).write_text("PRIVATE malformed evidence")
        fallback = run_cmd(*args)
        assert fallback.returncode == 0, fallback.stderr
        output = fallback.stdout + fallback.stderr + markdown.read_text()
        assert "No new jobs." in output and "PRIVATE" not in output and "Source health changes" not in output
        (store / CURRENT).write_text(current)
    assert json.loads(digest.read_text()) == DIGEST


def test_logseq_sync_requires_current_track_page_and_keeps_health_failures_local(
    store, tmp_graph_dir, repo_root, run_cmd, monkeypatch,
):
    track = store / "tracks/demo"
    (track / "digests").mkdir()
    (track / f"digests/{STAMP}.md").write_text("Digest")
    (track / "ranked_overview.md").write_text("Ranked")
    reports.render(store, json.loads((store / CURRENT).read_text()))
    saved = track / "source_health.md"
    page = tmp_graph_dir / "pages/Demo Source Health.md"

    def sync():
        result = run_cmd("bash", str(repo_root / "scripts/sync_to_logseq.sh"), "--track", "demo")
        assert result.returncode == 0 and "PRIVATE" not in result.stderr

    sync()
    assert not page.exists()
    monkeypatch.setenv("LOGSEQ_GRAPH_DIR", str(tmp_graph_dir))
    monkeypatch.delenv("JOBWATCH_HEALTH_RUN_ID")
    sync()
    assert not page.exists()
    monkeypatch.setenv("JOBWATCH_HEALTH_RUN_ID", RUN)
    saved.unlink()
    sync()
    assert not page.exists()
    reports.render(store, json.loads((store / CURRENT).read_text()))
    page.write_text("Personal notes")
    sync()
    assert page.read_text() == "Personal notes"
    page.unlink()
    sync()
    original = page.read_bytes()
    assert original.startswith(saved.read_bytes()) and b"PRIVATE" not in original
    recovered = _assess(store, {NAME: ["failed", "failed", "complete", "complete"]})
    reports.render(store, recovered)
    sync()
    assert page.read_bytes() != original and page.read_bytes().startswith(saved.read_bytes())
    edited = page.read_bytes().replace(b"Source health", b"Personal notes", 1)
    page.write_bytes(edited)
    sync()
    assert page.read_bytes() == edited
    page.unlink()
    saved.write_text("PRIVATE stale subscriber report")
    sync()
    assert not page.exists()
    reports.render(store, json.loads((store / CURRENT).read_text()))
    page.mkdir()
    (track / f"digests/{STAMP}.md").write_text("Updated")
    sync()
    assert not list(page.iterdir())
    assert (tmp_graph_dir / f"pages/Demo Job Digest {STAMP}.md").read_text() == "Updated"
    assert (tmp_graph_dir / "pages/Demo Ranked Overview.md").read_text() == "Ranked"
    assert (tmp_graph_dir / "journals/2026_03_04.md").read_text() == f"- New [[Demo Job Digest {STAMP}]]\n"
