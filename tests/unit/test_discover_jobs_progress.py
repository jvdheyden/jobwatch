from __future__ import annotations

import json
import sys

import discover_jobs
from discover import http
from discover.runner import progress_reason


def test_main_progress_logs_to_stderr_without_changing_output(tmp_path, monkeypatch, capsys):
    source = discover_jobs.SourceConfig(
        source="Example Source",
        url="https://example.com/jobs",
        discovery_mode="html",
        last_checked=None,
        cadence_group="every_run",
        source_id="example_source",
    )
    coverage = discover_jobs.Coverage(
        source="Example Source",
        source_url="https://example.com/jobs",
        discovery_mode="html",
        cadence_group="every_run",
        last_checked=None,
        due_today=False,
        status="complete",
        listing_pages_scanned=1,
        search_terms_tried=["cryptography"],
        result_pages_scanned="local_filter=1",
        direct_job_pages_opened=0,
        enumerated_jobs=1,
        matched_jobs=1,
        source_id="example_source",
        candidates=[
            discover_jobs.Candidate(
                employer="Example Co",
                title="Cryptography Engineer",
                url="https://example.com/jobs/1",
                source_url="https://example.com/jobs",
            )
        ],
    )

    monkeypatch.setattr(discover_jobs, "load_track_config", lambda _track: ([source], ["cryptography"], {}))
    monkeypatch.setattr(discover_jobs, "discover_source", lambda *_args: coverage)
    monkeypatch.setattr(http, "fetch_text", lambda *_args: "<p>Build cryptography systems.</p>")

    output_path = tmp_path / "discovery.json"
    latest_output_path = tmp_path / "latest.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "discover_jobs.py",
            "--track",
            "demo",
            "--today",
            "2030-01-15",
            "--output",
            str(output_path),
            "--latest-output",
            str(latest_output_path),
            "--pretty",
            "--progress",
        ],
    )

    assert discover_jobs.main() == 0

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Discovering source 1/1: Example Source (mode=html)" in captured.err
    assert "Completed source 1/1: Example Source (status=complete, matched=1, candidates=1)" in captured.err

    payload = json.loads(output_path.read_text())
    latest_payload = json.loads(latest_output_path.read_text())
    assert payload == latest_payload
    assert payload["track"] == "demo"
    assert payload["mode"] == "discover"
    assert payload["sources"][0]["source_id"] == "example_source"
    assert payload["sources"][0]["source"] == "Example Source"
    assert payload["sources"][0]["matched_jobs"] == 1


def test_main_progress_names_the_reason_a_source_failed(tmp_path, monkeypatch, capsys):
    source = discover_jobs.SourceConfig(
        source="Harman (JBL)",
        url="https://jobsearch.harman.com/en_US/careers/SearchJobs",
        discovery_mode="avature_html",
        last_checked=None,
        cadence_group="every_run",
        source_id="harman",
    )
    error = (
        "URLError: <urlopen error [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: "
        "unable to get local issuer certificate (_ssl.c:1081)>"
    )

    def failing_discover(source, terms, _timeout):
        return discover_jobs.failed_coverage(source, terms, error)

    monkeypatch.setattr(discover_jobs, "load_track_config", lambda _track: ([source], ["product"], {}))
    monkeypatch.setattr(discover_jobs, "discover_source", failing_discover)
    monkeypatch.setattr(
        sys,
        "argv",
        ["discover_jobs.py", "--track", "demo", "--today", "2030-01-15", "--output", str(tmp_path / "d.json"), "--progress"],
    )

    assert discover_jobs.main() == 0

    err = capsys.readouterr().err
    assert (
        "Completed source 1/1: Harman (JBL) (status=failed, matched=0, candidates=0) reason=" + error
    ) in err


def test_progress_reason_is_single_line_and_bounded():
    coverage = discover_jobs.failed_coverage(
        discover_jobs.SourceConfig(
            source="Example",
            url="https://example.com/jobs",
            discovery_mode="html",
            last_checked=None,
            cadence_group="every_run",
        ),
        [],
        "HTTPError:\n" + "x" * 1000,
    )

    reason = progress_reason(coverage)

    assert reason.startswith(" reason=HTTPError: xxx")
    assert "\n" not in reason
    assert reason.endswith("...")
    assert len(reason) <= len(" reason=") + 240
