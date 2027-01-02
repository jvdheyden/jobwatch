"""Background evidence and reporting receipts in a temporary installation."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
import smtplib
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from digest_email import render_digest_email
from digest_json import normalize_digest_payload
from health import evaluation, incidents
from integration_delivery import Delivery, publish_markdown
from send_digest_email import SMTPConfig, send_email_message
from send_digest_telegram import DigestTelegramError, TelegramConfig, render_telegram_messages, send_telegram_messages
from source_config import write_json_atomic
from test_source_maintenance import TODAY, read, site
from test_source_repair_queue import cli, queue, wait


TITLE = "Job site integration results"


def digest(day=TODAY):
    return {"schema_version": 1, "track": "example", "date": day, "runs": [
        {"kind": "initial", "generated_at": f"{day}T08:00:00Z", "executive_summary": "No new jobs."},
    ]}


def render(site, day=TODAY):
    path = site.folder / "digests" / f"{day}.md"
    publish_markdown(site.root, "example", day, normalize_digest_payload(digest(day)), path, "Jobs\n")
    return path.read_text()


def claim(site, channel="email", day=TODAY):
    return Delivery(site.root, "example", day, digest(day), channel, enabled=True)


@pytest.fixture
def scheduled(site, monkeypatch):
    (site.folder / "digests").mkdir(exist_ok=True)
    monkeypatch.setenv("JOBWATCH_RESULT_RUN_ID", "a" * 32)
    monkeypatch.setenv("JOBWATCH_RESULT_CHANNELS", "email telegram")
    return site


def test_cutoff_overlap_concurrent_claim_and_crash(scheduled, monkeypatch):
    site = scheduled
    queue(site, "good", "slow")
    wait(site, cli(site, "--source", "good")["batch_id"])
    wait(site, cli(site, "--source", "good", "--force")["batch_id"])
    entered, release = threading.Event(), threading.Event()

    def hold(path):
        if path == "/slow":
            entered.set()
            release.wait(20)

    site.on_request = hold
    try:
        launch = cli(site, "--source", "slow")
        assert entered.wait(10)
        with ThreadPoolExecutor(2) as pool:
            copies = list(pool.map(render, [site, site]))
        assert copies[0] == copies[1] and "1 passed basic checks" in copies[0]
    finally:
        release.set()
    wait(site, launch["batch_id"])
    # The batch that just finished cannot leak into a later channel of the same run.
    with ThreadPoolExecutor(2) as pool:
        deliveries = list(pool.map(claim, [site, site]))
    claimed, = [d for d in deliveries if d.lines]
    assert "1 passed basic checks" in claimed.lines[0]
    claimed.finish(sent=True)
    assert not claim(site).lines
    # Crash between dispatch and acknowledgment leaves only Telegram uncertain.
    script = """from integration_delivery import Delivery
import json, os, sys
from pathlib import Path
attempt = Delivery(Path(os.environ["JOB_AGENT_ROOT"]), "example", sys.argv[1],
                   json.loads(sys.argv[2]), "telegram", enabled=True)
os._exit(23 if attempt.lines else 1)
"""
    assert subprocess.run([sys.executable, "-c", script, TODAY, json.dumps(digest())],
                          cwd=site.installation / "scripts").returncode == 23
    monkeypatch.setenv("JOBWATCH_RESULT_RUN_ID", "b" * 32)
    assert "2 passed basic checks" in render(site)
    for channel in ("telegram", "email"):
        delivery = claim(site, channel)
        assert "1 passed basic checks" in delivery.lines[0]
        delivery.finish(sent=True)
    assert render(site).count(TITLE) == 1
    assert TITLE not in render(site, "2026-02-05")
    assert not claim(site, "telegram", "2026-02-05").lines


def test_invalid_context_no_backlog_and_skipped_requested_channel(scheduled, monkeypatch):
    site = scheduled
    queue(site, "good")
    batch = cli(site, "--source", "good")["batch_id"]
    wait(site, batch)
    monkeypatch.setenv("JOBWATCH_RESULT_CHANNELS", "email")
    monkeypatch.delenv("JOBWATCH_RESULT_RUN_ID")
    assert render(site) == "Jobs\n"
    monkeypatch.setenv("JOBWATCH_RESULT_RUN_ID", "c" * 32)
    assert TITLE in render(site)
    assert not claim(site, "telegram").lines
    altered = digest()
    altered["runs"][0]["executive_summary"] = "Another digest"
    for payload, enabled in ((altered, True), (digest(), False)):
        assert not Delivery(site.root, "example", TODAY, payload, "email", enabled=enabled).lines
    monkeypatch.setenv("JOBWATCH_RESULT_RUN_ID", "d" * 32)
    monkeypatch.setenv("JOBWATCH_RESULT_CHANNELS", "telegram email")
    day = "2026-02-05"
    assert TITLE not in render(site, day)
    assert not claim(site, "telegram", day).lines and claim(site, "email", day).lines
    path = site.runs / "reporting.json"
    path.write_text("PRIVATE malformed state")
    assert render(site, day) == "Jobs\n" and not claim(site, "email", day).lines
    assert path.read_text() == "PRIVATE malformed state"


def test_explicit_rerender_preserves_daily_results_without_collecting_more(scheduled):
    site = scheduled
    queue(site, "good", "later")
    wait(site, cli(site, "--source", "good")["batch_id"])
    assert TITLE in render(site)
    wait(site, cli(site, "--source", "later")["batch_id"])
    source = site.root / "artifacts/digests/example" / f"{TODAY}.json"
    write_json_atomic(source, digest())
    canonical = site.folder / "digests" / f"{TODAY}.md"
    preview = site.root / "preview.md"
    command = [sys.executable, str(site.installation / "scripts/render_digest.py"),
               "--track", "example", "--date", TODAY]
    for args in (["--input", str(source)], ["--output", str(canonical)], ["--latest-output", str(site.root / "copy.json")]):
        subprocess.run([*command, *args], check=True)
        assert "1 passed basic checks" in canonical.read_text()
    subprocess.run([*command, "--output", str(preview)], check=True)
    assert TITLE not in preview.read_text()
    assert "2 passed basic checks" in render(site)


def test_rejection_selective_retry_and_ambiguous_multipart(scheduled, monkeypatch):
    site = scheduled
    queue(site, "good")
    wait(site, cli(site, "--source", "good")["batch_id"])
    assert TITLE in render(site)
    config = SMTPConfig("fake", 25, "from", ("one", "two"), (), None, None, "none")

    class SMTP:
        def __init__(self, *args):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def send_message(self, *args, **kwargs):
            if reject_all:
                raise smtplib.SMTPRecipientsRefused({})
            return {"two": (550, "refused")}

    monkeypatch.setattr(smtplib, "SMTP", SMTP)
    for reject_all in (True, False):
        delivery = claim(site)
        assert delivery.lines
        with pytest.raises(smtplib.SMTPException):
            send_email_message(config, object(), delivery=delivery)
    assert not claim(site).lines

    replies = iter([True, False])
    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def read(self):
            return json.dumps({"ok": next(replies)}).encode()

    monkeypatch.setattr("send_digest_telegram.request.urlopen", lambda *a, **k: Response())
    delivery = claim(site, "telegram")
    assert delivery.lines
    with pytest.raises(DigestTelegramError):
        send_telegram_messages(TelegramConfig("https://example.invalid", "fake", "test"),
                               ["first", "second"], delivery=delivery)
    assert not claim(site, "telegram").lines


def test_read_only_lookup_unavailable_evidence_and_foreground(scheduled):
    site = scheduled
    assert cli(site, "--results")["status"] == "empty"
    cli(site, "--results", "bad", code=2)
    assert cli(site, "--results", "a" * 32)["status"] == "unavailable"
    queue(site, "good", "later")
    cli(site, "--source", "good", foreground=True)
    assert cli(site, "--results")["status"] == "empty" and TITLE not in render(site)
    batch = cli(site, "--source", "later")["batch_id"]
    row, = wait(site, batch)["items"]
    folder = site.runs / "batches" / batch
    original = (folder / "progress.json").read_bytes()
    path = site.runs / row["run_id"] / "summary.json"
    saved = path.read_bytes()
    path.write_text('{"status":"PRIVATE"}')
    assert cli(site, "--results")["counts"] == {"unavailable": 1}
    path.write_bytes(saved)
    config = read(site.config)
    config["sources"].pop()
    write_json_atomic(site.config, config)
    assert cli(site, "--results")["counts"] == {"unavailable": 1}
    (folder / "progress.json").write_text("PRIVATE invalid")
    assert render(site) == "Jobs\n"
    (folder / "progress.json").write_bytes(original)
    assert "unavailable" in render(site) and "PRIVATE" not in render(site)


def test_health_and_approval_expiry_keep_historical_result_private(scheduled, monkeypatch):
    site = scheduled
    name = "München & [Careers] <test>"
    config = read(site.config)
    config["sources"][0]["name"] = name
    write_json_atomic(site.config, config)
    batch = cli(site, "--source", "board")["batch_id"]
    wait(site, batch)
    report = cli(site, "--results")
    assert report["items"][0]["decision"] == "review"
    site.record(4, "complete")
    current = evaluation.refresh(site.root, "example", TODAY)
    monkeypatch.setenv("JOBWATCH_HEALTH_RUN_ID", current["run_id"])
    assert cli(site, "--results")["items"][0]["decision"] == "changed"
    before, calls = site.state_files(), list(site.requests)
    markdown = render(site)
    assert r"München &amp; \[Careers\] &lt;test&gt;" in markdown
    lines = claim(site).lines
    email = render_digest_email(digest(), integration_results=lines)
    assert name in email.body and "München &amp; [Careers] &lt;test&gt;" in email.html_body
    assert email.subject == render_digest_email(digest()).subject
    parts = render_telegram_messages(email.subject, email.body, limit=185)
    assert len(parts) > 1 and all(len(p) <= 185 for p in parts)
    assert sum(TITLE in part for part in parts) == 1
    for marker in ("noise", "http://", batch, "systems", "Json", "approval", "logs/"):
        assert marker not in markdown + email.body + email.html_body
    after = site.state_files()
    del after[Path(f"tracks/example/digests/{TODAY}.md")]
    assert after == before and list(site.requests) == calls


def test_health_muting_and_recovery_do_not_repeat_named_findings(scheduled, monkeypatch):
    site = scheduled
    batch = cli(site, "--source", "board")["batch_id"]
    wait(site, batch)
    for day in (3, 4):
        site.record(day, "failed")
    current = evaluation.refresh(site.root, "example", TODAY)
    episode = current["sources"][0]["incident"]["id"]
    monkeypatch.setenv("JOBWATCH_HEALTH_RUN_ID", current["run_id"])
    assert "Sample Jobs" not in render(site) and "suggested settings" in render(site)
    incidents.act(site.root, "example", episode, "snooze", TODAY, until="2026-02-20")
    assert "Sample Jobs" not in render(site)
    for day in (5, 6):
        site.record(day, "complete")
    current = evaluation.refresh(site.root, "example", "2026-02-06")
    assert current["sources"][0]["last_recovered"] == "2026-02-06"
    monkeypatch.setenv("JOBWATCH_HEALTH_RUN_ID", current["run_id"])
    assert TITLE not in render(site, "2026-02-06")
    retry = claim(site, day="2026-02-06")
    assert retry.lines and "Sample Jobs" not in str(retry.lines)
