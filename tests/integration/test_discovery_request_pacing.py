"""Exercise pacing through the discovery runner with deterministic HTTP transport."""

import json
from email.message import Message
from io import BytesIO
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest

from discover import http, runner
from discover.core import SourceConfig


@pytest.mark.parametrize(("mode", "host", "code"), [
    ("eightfold_api", "apply.careers.microsoft.com", 429),
    ("eightfold_api", "apply.careers.microsoft.com", 503),
    ("infineon_api", "jobs.example.test", 503),
    ("eightfold_api", "jobs.example.test", 429),
    ("workday_api", "example.wd1.myworkdayjobs.com", 429),
])
def test_runner_persists_cooldown_without_changing_later_search_order(tmp_path, monkeypatch, mode, host, code):
    source = SourceConfig("Example", f"https://{host}/careers", mode, None, "every_run")
    other = SourceConfig("Other", "https://other.example.test/board", "html", None, "every_run")
    terms = ["engineer", "developer", "designer"]
    elapsed = 0.0
    calls = []
    throttled = True
    workday = mode == "workday_api"

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    def transport(request, **_):
        url = urlsplit(request.full_url)
        headers = Message()
        if url.netloc != host:
            calls.append(url.path)
            body = '<a href="/jobs/9">Engineer</a>' if url.path == "/board" else '<p>Build tools.</p>'
        elif request.data or url.path.endswith("/search"):
            term = json.loads(request.data)["searchText"] if workday else parse_qs(url.query)["query"][0]
            calls.append(term)
            if term and throttled:
                headers["Retry-After"] = "360"
                raise HTTPError(request.full_url, code, "Try later", headers, None)
            if workday:
                rows = [] if term else [{"title": "Other", "externalPath": f"/job/{i}"} for i in range(20)]
                body = json.dumps({"total": 0 if term else 1000, "jobPostings": rows})
            else:
                body = '{"data":{"count":0,"positions":[]}}'
        else:
            pytest.fail(f"Unexpected request {request.full_url}")
        response = BytesIO(body.encode())
        response.headers = headers
        return response

    monkeypatch.setattr(http, "urlopen", transport)
    monkeypatch.setattr(http.time, "time", lambda: 1800000000 + elapsed)
    monkeypatch.setattr(http.time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(http.time, "sleep", advance)

    def run(track):
        output = tmp_path / f"{track}.json"
        assert runner.main(
            ["--track", track, "--today", "2026-12-30", "--runtime-dir", str(tmp_path / "state"),
             "--output", str(output)],
            load_track_config_func=lambda _: ([source, other], terms, {}),
            filter_coverage_func=lambda _, coverage: coverage,
        ) == 0
        artifact = json.loads(output.read_text())
        assert artifact["http_requests"] == len(calls)
        assert artifact["sources"][1]["candidates"][0]["url"] == "https://other.example.test/jobs/9"
        return artifact["sources"][0]

    probe = [""] if workday else []
    first = run("fixture-a")
    assert calls == [*probe, "engineer", "/board", "/jobs/9"]
    assert first["search_terms_tried"] == ["engineer"]
    assert first["status"] == "failed"
    assert any("terms skipped" in note and note.endswith("developer, designer") for note in first["limitations"])

    calls.clear()
    suspended = run("fixture-b")
    assert calls == ["/board", "/jobs/9"]
    assert suspended["search_terms_tried"] == []
    assert suspended["status"] == "failed"
    assert any("terms skipped" in note and note.endswith("engineer, developer, designer")
               for note in suspended["limitations"])

    advance(360)
    throttled = False
    calls.clear()
    recovered = run("fixture-a")
    assert calls == [*probe, *terms, "/board", "/jobs/9"]
    assert recovered["status"] == "complete"
    assert {path.name for path in (tmp_path / "state").iterdir()} == {"origins"}


@pytest.mark.parametrize("mode", ["--plan-only", "--list-sources", None])
def test_planning_and_standalone_do_not_create_origin_files(tmp_path, monkeypatch, mode):
    source = SourceConfig("Example", "https://example.test/board", "html", None, "every_run")
    calls = []

    def transport(request, **_):
        calls.append(request.full_url)
        response = BytesIO(b"<p>No current vacancies.</p>")
        response.headers = Message()
        return response

    monkeypatch.setattr(http, "urlopen", transport)
    args = ["--track", "fixture", "--output", str(tmp_path / "snapshot.json")]
    if mode:
        args += [mode, "--runtime-dir", str(tmp_path / "state")]
    assert runner.main(args, load_track_config_func=lambda _: ([source], ["engineer"], {})) == 0
    assert calls == ([] if mode else [source.url])
    assert not (tmp_path / "state").exists()


def test_discovery_deadline_bounds_enrichment_after_a_slow_listing(tmp_path, monkeypatch):
    source = SourceConfig("Example", "https://example.test/board", "html", None, "every_run")
    elapsed = 0.0
    calls = []

    def transport(request, *, timeout, context):
        nonlocal elapsed
        calls.append((request.full_url, timeout))
        elapsed += timeout
        response = BytesIO(b'<a href="/jobs/1">Engineer</a>')
        response.headers = Message()
        return response

    monkeypatch.setattr(http, "urlopen", transport)
    monkeypatch.setattr(http.time, "monotonic", lambda: elapsed)
    output = tmp_path / "snapshot.json"
    assert runner.main(
        ["--track", "fixture", "--output", str(output), "--discovery-budget-seconds", "5"],
        load_track_config_func=lambda _: ([source], ["engineer"], {}),
        filter_coverage_func=lambda _, coverage: coverage,
    ) == 0
    artifact = json.loads(output.read_text())
    assert calls == [(source.url, 4.5)]
    assert artifact["http_requests"] == 1
    assert artifact["sources"][0]["candidates"][0]["url"] == "https://example.test/jobs/1"
