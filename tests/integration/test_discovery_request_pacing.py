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
    assert artifact["sources"][0]["status"] == "complete"
    assert artifact["sources"][0]["limitations"]


@pytest.mark.parametrize("mode", ["workable_api", "getro_api", "ultipro_api", "knds_jobboard", "notion_site"])
@pytest.mark.parametrize("stop", ["cooldown", "deadline"])
def test_runner_keeps_accepted_jobs_and_does_not_advance_cadence_after_pacing_stop(
    tmp_path, monkeypatch, mode, stop,
):
    import sys
    from functools import partial
    from pathlib import Path

    import update_source_state

    fixture = Path(__file__).resolve().parents[1] / "fixtures" / "sources" / mode / "contract.json"
    url = json.loads(fixture.read_text())["source"]["url"]
    track = tmp_path / "tracks" / "fixture"
    track.mkdir(parents=True)
    terms = ["engineer", "developer", "designer"]
    (track / "sources.json").write_text(json.dumps({
        "schema_version": 1,
        "track": "fixture",
        "track_terms": terms,
        "sources": [{"name": "Board", "id": "board", "url": url, "discovery_mode": mode,
                     "cadence_group": "every_month"}],
    }))
    output = tmp_path / "snapshot.json"
    elapsed = 0.0
    calls = []
    interrupt = True

    def reply(body):
        response = BytesIO((json.dumps(body) if isinstance(body, dict) else body).encode())
        response.headers = Message()
        return response

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    def transport(request, **_):
        parsed = urlsplit(request.full_url)
        if not request.data:
            if mode == "getro_api" and parsed.path == "/jobs":
                return reply('<script id="__NEXT_DATA__">{"props":{"pageProps":{"network":{"id":123}}}}</script>')
            return reply("<p>Build and test tools.</p>")
        payload = json.loads(request.data)
        if mode == "notion_site" and parsed.path.endswith("/loadPageChunk"):
            if payload["pageId"].startswith("0123"):
                return reply({"recordMap": {"block": {
                    f"view-{i}": {"value": {"type": "collection_view", "space_id": "space",
                                            "collection_id": f"collection-{i}", "view_ids": [f"view-{i}"]}}
                    for i in range(2)
                }}})
            return reply({"recordMap": {"block": {payload["pageId"]: {"value": {
                "type": "page", "content": ["text"]}}, "text": {"value": {
                "type": "text", "properties": {"title": [["Build and test tools."]]}}}}}})
        keys = {
            "workable_api": lambda: payload.get("token", "first"),
            "getro_api": lambda: payload["page"],
            "ultipro_api": lambda: payload["opportunitySearch"]["Skip"],
            "knds_jobboard": lambda: payload["search"][3:-3],
            "notion_site": lambda: payload["collection"]["id"],
        }
        key = keys[mode]()
        calls.append(key)
        if interrupt and stop == "cooldown" and len(calls) == 2:
            headers = Message()
            headers["Retry-After"] = "60"
            raise HTTPError(request.full_url, 429, "Try later", headers, None)
        if interrupt and stop == "deadline" and len(calls) == 1:
            advance(18 - elapsed)

        if mode == "workable_api":
            return reply({"total": 2, "nextPage": "second" if key == "first" else "", "results": [
                {"shortcode": "first" if key == "first" else "second",
                 "title": "Engineer" if key == "first" else "Developer"}
            ]})
        if mode in {"getro_api", "ultipro_api"}:
            start = key * 100 if mode == "getro_api" else key
            jobs = [(i, "Engineer" if i == 0 else "Developer" if i == 100 else "Treasurer")
                    for i in range(start, min(start + 100, 101))]
            if mode == "getro_api":
                return reply({"results": {"count": 101, "jobs": [
                    {"id": str(i), "title": title, "url": f"https://example.test/jobs/{i}"} for i, title in jobs
                ]}})
            return reply({"totalCount": 101, "opportunities": [{"Id": str(i), "Title": title} for i, title in jobs]})
        if mode == "knds_jobboard":
            return reply({"value": [{"jobId": 100 + terms.index(key), "title": key.title()}]})
        number = key.rsplit("-", 1)[-1]
        row = f"aaaaaaaa-0000-0000-0000-00000000000{number}"
        return reply({"result": {"reducerResults": {"collection_group_results": {"blockIds": [row]}}},
                      "recordMap": {"block": {row: {"value": {"properties": {
                          "title": [["Engineer" if number == "0" else "Developer"]]
                      }}}}}})

    monkeypatch.setattr(http, "urlopen", transport)
    monkeypatch.setattr(http.time, "time", lambda: 1800000000 + elapsed)
    monkeypatch.setattr(http.time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(http.time, "sleep", advance)

    def run(day):
        assert runner.main(
            ["--track", "fixture", "--today", day, "--due-only", "--runtime-dir", str(tmp_path / "state"),
             "--output", str(output), "--discovery-budget-seconds", "20"],
            load_track_config_func=partial(runner.load_track_config, root=tmp_path),
            filter_coverage_func=partial(runner.filter_coverage_for_track, tracks_root=tmp_path / "tracks"),
        ) == 0
        return json.loads(output.read_text())["sources"]

    partial_coverage, = run("2026-12-01")
    assert partial_coverage["status"] == "partial"
    assert [job["title"] for job in partial_coverage["candidates"]] == ["Engineer"]
    assert len(calls) == (2 if stop == "cooldown" else 1)

    monkeypatch.setattr(update_source_state, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["update_source_state.py", "--track", "fixture", "--date", "2026-12-01",
                                      "--artifact", str(output)])
    assert update_source_state.main() == 0

    advance(86400)
    interrupt = False
    calls.clear()
    complete, = run("2026-12-02")
    expected = {"Engineer", "Developer", "Designer"} if mode == "knds_jobboard" else {"Engineer", "Developer"}
    assert complete["status"] == "complete"
    assert {job["title"] for job in complete["candidates"]} == expected
    assert len(calls) == len(expected)
