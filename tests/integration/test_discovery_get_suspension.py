"""Keep useful current observations when shared HTTP pacing suspends discovery."""

import json
import sys
from email.message import Message
from functools import partial
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest

import candidate_reviews
import update_source_state
from discover import http, runner
from discover.core import SourceConfig, discover_source
from discover.pacing import request_budget
from update_source_state import complete_source_ids


FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "sources"


def response(body):
    reply = BytesIO((json.dumps(body) if isinstance(body, dict) else body).encode())
    reply.headers = Message()
    return reply


def throttle(url):
    headers = Message()
    headers["Retry-After"] = "60"
    return HTTPError(url, 429, "Try later", headers, None)


def fixture_source(mode):
    fields = json.loads((FIXTURES / mode / "contract.json").read_text())["source"]
    return SourceConfig(fields["source"], fields["url"], mode, None, "every_month", source_id="board")


def assert_incomplete(coverage):
    assert coverage.status == "partial"
    assert complete_source_ids({"sources": [{"source_id": "board", "status": coverage.status}]}, {"board"}) == set()


@pytest.mark.parametrize(("mode", "workflow"), [
    ("smartrecruiters_api", "pages"),
    ("hackernews_jobs", "pages"),
    ("hackernews_whoishiring_api", "comments"),
    ("knds_jobboard", "pages"),
    ("enbw_phenom", "terms"),
    ("enbw_phenom", "pages"),
])
def test_later_get_suspension_keeps_accepted_matches(monkeypatch, mode, workflow):
    source = fixture_source(mode)
    listing = next((FIXTURES / mode).glob("response.*")).read_text()
    calls = []
    terms = ["security", "cryptography"] if (mode == "enbw_phenom" and workflow == "terms"
                                              or mode == "hackernews_whoishiring_api") else ["security"]

    def transport(request, **_):
        url = urlsplit(request.full_url)
        query = parse_qs(url.query)
        calls.append(url.path)
        if mode == "smartrecruiters_api":
            if query["offset"] == ["100"]:
                raise throttle(request.full_url)
            payload = json.loads(listing)
            payload["totalFound"] = 101
            payload["content"].extend({"id": str(i), "name": "Accountant"} for i in range(98))
            return response(payload)
        if mode == "hackernews_jobs":
            if query:
                raise throttle(request.full_url)
            return response(listing + '<a href="jobs?next=5" class="morelink" rel="next">More</a>')
        if mode == "hackernews_whoishiring_api":
            if url.path.endswith("/102.json"):
                raise throttle(request.full_url)
            return response(json.loads(listing)[request.full_url])
        if mode == "knds_jobboard":
            if not url.path.startswith("/content/search"):
                raise throttle(request.full_url)
            return response(listing)
        if query["keywords"] == ["cryptography"] or query.get("from", ["0"])[0] != "0":
            raise throttle(request.full_url)
        return response(listing.replace('"totalHits":1', '"totalHits":2') if workflow == "pages" else listing)

    monkeypatch.setattr(http, "urlopen", transport)
    coverage = discover_source(source, terms, 5)

    assert len(calls) == (5 if mode == "hackernews_whoishiring_api" else 2)
    assert_incomplete(coverage)
    title = {"hackernews_jobs": "Cipher (YC S24) is hiring a Security Engineer",
             "hackernews_whoishiring_api": "Cryptography Engineer"}.get(mode, "Security Engineer")
    assert [job.title for job in coverage.candidates] == [title]


@pytest.mark.parametrize(("mode", "search_term", "expected"), [
    ("bamboohr_api", "security", "Senior Engineer"),
    ("krisp_html", "security", "Senior Security Engineer"),
    ("personio_page", "berlin", "Senior Engineer"),
])
def test_suspended_match_critical_fetch_prevents_complete_coverage(monkeypatch, mode, search_term, expected):
    urls = {
        "bamboohr_api": "https://example.bamboohr.com/careers",
        "krisp_html": "https://krisp.ai/careers/",
        "personio_page": "https://example.jobs.personio.de/",
    }
    source = SourceConfig("Example", urls[mode], mode, None, "every_month", source_id="board")
    calls = []
    suspended = True

    def transport(request, **_):
        url = urlsplit(request.full_url)
        calls.append(url.path)
        if mode == "bamboohr_api":
            if url.path.endswith("/list"):
                return response({"result": [{"id": 42, "jobOpeningName": "Senior Engineer"}]})
            body = {"result": {"jobOpening": {"description": "Build security tools."}}}
        elif mode == "krisp_html":
            if url.path == "/careers/":
                return response('<a href="/jobs/senior-engineer/">Senior Engineer</a>')
            body = "<title>Senior Security Engineer | Krisp</title>"
        else:
            if url.path == "/":
                record = json.dumps({"jobs": [{"id": "42", "name": "Senior Engineer"}]})
                return response(f"<script>self.__next_f.push([1,{json.dumps(record)}])</script>")
            body = "<workzag-jobs><position><id>42</id><name>Senior Engineer</name><office>Berlin</office></position></workzag-jobs>"
        if suspended:
            raise throttle(request.full_url)
        return response(body)

    monkeypatch.setattr(http, "urlopen", transport)
    incomplete = discover_source(source, [search_term], 5)
    assert_incomplete(incomplete)
    assert incomplete.enumerated_jobs == 1
    assert incomplete.candidates == []
    assert len(calls) == 2

    calls.clear()
    suspended = False
    complete = discover_source(source, [search_term], 5)
    assert complete.status == "complete"
    assert [job.title for job in complete.candidates] == [expected]
    assert len(calls) == 2


def test_knds_supplemental_html_suspension_stays_partial_after_api_fallback(monkeypatch):
    source = fixture_source("knds_jobboard")
    calls = []

    def transport(request, **_):
        url = urlsplit(request.full_url)
        calls.append(url.path)
        if url.path.startswith("/content/search"):
            return response('<a href="/viewalljobs/content/search">All jobs</a>')
        if url.path.startswith("/viewalljobs/"):
            raise throttle(request.full_url)
        assert request.get_method() == "POST"
        return response({"value": [{"jobId": 100, "title": "Security Engineer"}]})

    monkeypatch.setattr(http, "urlopen", transport)
    coverage = discover_source(source, ["security"], 5)

    assert_incomplete(coverage)
    assert [job.title for job in coverage.candidates] == ["Security Engineer"]
    assert len(calls) == 3


def test_knds_supplemental_html_spacing_deadline_keeps_first_match(monkeypatch):
    source = fixture_source("knds_jobboard")
    listing = (FIXTURES / source.discovery_mode / "response.html").read_text()
    calls = []

    def transport(request, **_):
        calls.append(request.full_url)
        return response(listing)

    monkeypatch.setattr(http, "urlopen", transport)
    monkeypatch.setattr(http.time, "monotonic", lambda: 0.0)
    monkeypatch.setattr(http.time, "time", lambda: 1800000000.0)
    with request_budget(deadline=0.05):
        coverage = discover_source(source, ["security"], 5)

    assert_incomplete(coverage)
    assert [job.title for job in coverage.candidates] == ["Security Engineer"]
    assert calls == [source.url]


@pytest.mark.parametrize("mode", ["smartrecruiters_api", "hackernews_jobs", "enbw_phenom"])
def test_suspension_before_first_listing_still_reports_failure(monkeypatch, mode):
    calls = []

    def transport(request, **_):
        calls.append(request.full_url)
        raise throttle(request.full_url)

    monkeypatch.setattr(http, "urlopen", transport)
    coverage = discover_source(fixture_source(mode), ["security"], 5)

    assert coverage.status == "failed"
    assert coverage.candidates == []
    assert len(calls) == 1


@pytest.mark.parametrize("interruption", ["category-page", "category-count", "keyword-page"])
def test_bundeswehr_keeps_accepted_odata_rows_on_suspension(monkeypatch, interruption):
    source = fixture_source("bundeswehr_jobsuche")
    monkeypatch.setattr("discover.sources.bundeswehr.BUNDESWEHR_ODATA_PAGE_SIZE", 1)
    calls = []

    def transport(request, **_):
        url = urlsplit(request.full_url)
        assert "Stellensuche_Set" in url.path, "A later suspension must not replace OData with the HTML fallback"
        params = parse_qs(url.query)
        if "(Langu=" in url.path:
            return response({"d": {"PinstGuid": "IT", "JobDesc": "Maintain security services."}})
        condition = params["$filter"][0]
        current_keyword = "Keywords" in condition
        first_category = "eq '0021'" in condition
        offset = int(params.get("$skip", ["0"])[0])
        if url.path.endswith("/$count"):
            calls.append(("count", condition))
            if interruption == "category-count" and "eq '0026'" in condition:
                raise throttle(request.full_url)
            if current_keyword:
                return response("2" if interruption == "keyword-page" else "0")
            return response("2" if first_category and interruption == "category-page" else "1" if first_category else "0")
        calls.append(("page", offset))
        if offset == 1:
            raise throttle(request.full_url)
        guid = "KEYWORD" if current_keyword else "IT"
        title = "Security Developer" if current_keyword else "Security Engineer"
        return response({"d": {"results": [{"PinstGuid": guid, "Title": title, "SearchCategory": "0021"}]}})

    monkeypatch.setattr(http, "urlopen", transport)
    coverage = discover_source(source, ["security"], 5)

    assert_incomplete(coverage)
    expected = ["Security Engineer", "Security Developer"] if interruption == "keyword-page" else ["Security Engineer"]
    assert [candidate.title for candidate in coverage.candidates] == expected
    assert coverage.listing_pages_scanned == len(expected)
    assert calls[-1][0] == ("count" if interruption == "category-count" else "page")


@pytest.mark.parametrize("stop", ["healthy", "cooldown", "deadline"])
def test_alphatheta_uses_the_careers_page_from_its_first_request(monkeypatch, stop):
    source = fixture_source("alphatheta_html")
    html = (FIXTURES / source.discovery_mode / "response.html").read_text()
    calls = []
    elapsed = 0.0

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    def transport(request, **_):
        calls.append(request.full_url)
        if len(calls) == 2 and stop == "cooldown":
            raise throttle(request.full_url)
        return response(html)

    monkeypatch.setattr(http, "urlopen", transport)
    monkeypatch.setattr(http.time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(http.time, "time", lambda: 1800000000 + elapsed)
    monkeypatch.setattr(http.time, "sleep", advance)
    with request_budget(deadline=0.05 if stop == "deadline" else 10):
        coverage = discover_source(source, ["security"], 5)

    assert coverage.status == "complete"
    assert [job.title for job in coverage.candidates] == ["Security Engineer"]
    assert calls == [source.url]


@pytest.mark.parametrize("stop", ["cooldown", "deadline"])
@pytest.mark.parametrize(("identity", "status", "paths"), [
    ("explicit", "complete", ["/job/42", "/job/43"]),
    ("ids-only", "complete", ["/job/42", "/job/43"]),
    ("mixed", "partial", ["/job/42"]),
    ("titles-only", "partial", []),
])
def test_personio_preserves_distinct_job_identities_when_xml_is_suspended(monkeypatch, stop, identity, status, paths):
    source = SourceConfig("Example", "https://example.jobs.personio.de/", "personio_page", None, "every_month",
                          source_id="board")
    jobs = [{"name": "Security Engineer", "office": "Berlin"}, {"name": "Security Analyst", "office": "Berlin"}]
    if identity in {"explicit", "ids-only"}:
        for number, job in enumerate(jobs, 42):
            job["id"] = str(number)
            if identity == "explicit":
                job["url"] = f"https://example.jobs.personio.de/job/{number}"
    elif identity == "mixed":
        jobs[0]["url"] = "https://example.jobs.personio.de/job/42"
    payload = json.dumps({"jobs": jobs})
    html = f"<script>self.__next_f.push([1,{json.dumps(payload)}])</script>"
    calls = []
    elapsed = 0.0

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    def transport(request, **_):
        path = urlsplit(request.full_url).path
        calls.append(path)
        if path == "/xml":
            raise throttle(request.full_url)
        return response(html)

    monkeypatch.setattr(http, "urlopen", transport)
    monkeypatch.setattr(http.time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(http.time, "time", lambda: 1800000000 + elapsed)
    monkeypatch.setattr(http.time, "sleep", advance)
    with request_budget(deadline=0.05 if stop == "deadline" else 10):
        coverage = discover_source(source, ["security"], 5)

    assert coverage.status == status
    assert [urlsplit(job.url).path for job in coverage.candidates] == paths
    assert coverage.enumerated_jobs == 2
    assert calls == (["/", "/xml"] if stop == "cooldown" else ["/"])
    if status == "partial":
        assert_incomplete(coverage)
        assert any("without a job URL" in limitation for limitation in coverage.limitations)


def monthly_board(tmp_path, monkeypatch, mode, transport, *, term="security", keep=None, url=None):
    """Run discovery and commit cadence in an isolated track, one day at a time."""
    track = tmp_path / "tracks" / "fixture"
    track.mkdir(parents=True)
    (track / "sources.json").write_text(json.dumps({
        "schema_version": 1, "track": "fixture", "track_terms": [term],
        "sources": [{"id": "board", "name": "Example", "url": url or fixture_source(mode).url,
                     "cadence_group": "every_month", "discovery_mode": mode}],
    }))
    if keep:
        (track / "match_rules.json").write_text(json.dumps({
            "schema_version": 1, "track": "fixture", "rules": [
                {"id": "sector", "source_ids": ["board"], "keep_if_any_text_term": [keep]},
            ],
        }))
    elapsed = 0.0
    calls = []

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    def dispatch(request, **_):
        calls.append(request.full_url)
        return transport(request.full_url)

    monkeypatch.setattr(http, "urlopen", dispatch)
    monkeypatch.setattr(http.time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(http.time, "time", lambda: 1800000000 + elapsed)
    monkeypatch.setattr(http.time, "sleep", advance)
    monkeypatch.setattr(update_source_state, "ROOT", tmp_path)
    output = tmp_path / "snapshot.json"

    def run(day, budget=20):
        advance(86400)
        calls.clear()
        today = f"2026-12-{day:02d}"
        assert runner.main(
            ["--track", "fixture", "--today", today, "--due-only", "--output", str(output),
             "--runtime-dir", str(tmp_path / "state"), "--discovery-budget-seconds", str(budget)],
            load_track_config_func=partial(runner.load_track_config, root=tmp_path),
            filter_coverage_func=partial(runner.filter_coverage_for_track, tracks_root=track.parent),
        ) == 0
        artifact = json.loads(output.read_text())
        assert artifact["http_requests"] == len(calls)
        monkeypatch.setattr(sys, "argv", ["update_source_state.py", "--track", "fixture",
                                          "--date", today, "--artifact", str(output)])
        assert update_source_state.main() == 0
        return artifact["sources"]

    return run, calls


@pytest.mark.parametrize("stop", ["cooldown", "deadline", "denial"])
@pytest.mark.parametrize(("keep", "retained"), [
    ("sustainability", []), ("platform", ["42"]), ("security", ["42", "43"]), (None, ["42", "43"]),
])
def test_suspended_feed_only_keeps_source_due_for_uncertain_rejections(tmp_path, monkeypatch, stop, keep, retained):
    jobs = [{"id": "42", "name": "Platform Security Engineer"}, {"id": "43", "name": "Security Analyst"}]
    for job in jobs:
        job.update(office="Berlin", url=f"https://example.jobs.personio.de/job/{job['id']}")
    payload = json.dumps({"jobs": jobs})
    feed = "<workzag-jobs>" + "".join(
        f"<position><id>{job['id']}</id><name>{job['name']}</name><office>Berlin</office>"
        "<jobDescriptions><jobDescription><name>Tasks</name><value>Build a sustainability platform.</value>"
        "</jobDescription></jobDescriptions></position>" for job in jobs
    ) + "</workzag-jobs>"
    interrupt = True

    def transport(url):
        path = urlsplit(url).path
        if path == "/":
            return response(f"<script>self.__next_f.push([1,{json.dumps(payload)}])</script>")
        if path == "/xml":
            if interrupt and stop == "cooldown":
                raise throttle(url)
            if interrupt and stop == "denial":
                raise HTTPError(url, 403, "Denied", Message(), None)
            return response(feed)
        return response("<p>Optional job description</p>")

    run, calls = monthly_board(tmp_path, monkeypatch, "personio_page", transport, keep=keep)
    first, = run(1, budget=0.05 if stop == "deadline" else 20)
    expected_paths = ["/"] if stop == "deadline" else ["/", "/xml"]
    if stop == "denial":  # Only the XML path was denied.
        expected_paths.extend(f"/job/{i}" for i in retained)
    assert [urlsplit(url).path for url in calls] == expected_paths
    assert first["matched_jobs"] == len(retained)
    assert [row["url"] for row in first["filter_rejections"]] == [job["url"] for job in jobs if job["id"] not in retained]
    review = candidate_reviews.project_source(first, {}, "criteria", "run")
    assert [job["posting_id"] for job in review["candidates"]] == retained
    assert first["status"] == ("partial" if len(retained) < 2 else "complete")
    interrupt = False
    if len(retained) < 2:
        recovered, = run(2)
        assert recovered["status"] == "complete"
        assert [job["url"] for job in recovered["candidates"]] == [job["url"] for job in jobs]
    assert run(3) == []
    assert calls == []


@pytest.mark.parametrize(("term", "keep"), [("munich", None), ("security", "munich")])
def test_xml_fallback_after_denied_listing_can_omit_secondary_locations(tmp_path, monkeypatch, term, keep):
    jobs = [{"id": "42", "name": "Security Engineer", "office": "Munich"},
            {"id": "43", "name": "Security Analyst", "locations": ["Berlin", "Munich"]}]
    payload = json.dumps({"jobs": jobs})
    denied = True

    def transport(url):
        if url.endswith("/xml"):
            return response("<workzag-jobs><position><id>42</id><name>Security Engineer</name><office>Munich</office>"
                            "</position><position><id>43</id><name>Security Analyst</name><office>Berlin</office>"
                            "</position></workzag-jobs>")
        if url.endswith("/"):
            if denied:
                raise HTTPError(url, 403, "Denied", Message(), None)
            return response(f"<script>self.__next_f.push([1,{json.dumps(payload)}])</script>")
        return response("<p>Job description</p>")

    run, calls = monthly_board(tmp_path, monkeypatch, "personio_page", transport, term=term, keep=keep)
    first, = run(1)
    assert [urlsplit(url).path for url in calls] == ["/", "/xml", "/job/42"]
    assert [job["posting_id"] for job in first["candidates"]] == ["42"]
    assert first["status"] == "partial"
    denied = False
    recovered, = run(2)
    assert recovered["status"] == "complete"
    assert [job["posting_id"] for job in recovered["candidates"]] == ["42", "43"]


@pytest.mark.parametrize(("mode", "term", "keep"), [
    ("lifeatspotify_api", "security", "creator platform"),
    ("ecb_avature_rss", "security", "frankfurt"),
    ("html", "specialist", "hardware"),
    ("secunet_jobboard", "security", "linux"),
])
def test_suspended_detail_needed_by_track_rule_recovers_next_day(tmp_path, monkeypatch, mode, term, keep):
    fixture = FIXTURES / mode
    expected = json.loads((fixture / "contract.json").read_text())["expected"][0]["url"]
    board = fixture_source(mode).url
    if mode == "lifeatspotify_api":
        payloads = json.loads((fixture / "response.json").read_text())
        api = "https://api.lifeatspotify.com/wp-json/animal/v1/job"
        listing, detail = payloads[f"{api}/search"], payloads[f"{api}/single/sec-eng"]
    elif mode == "html":
        board = "https://amododesign.com/careers/"
        expected = "https://amododesign.com/career/ai-specialist"
        listing = '<a href="/career/ai-specialist/">More info</a>'
        detail = '<h1>Field Specialist</h1><div class="career-body prose">Build AI hardware.</div>'
    else:
        listing = (fixture / "response.html").read_text()
        if mode == "ecb_avature_rss":
            detail = ('<p class="paragraph"><span data-map="item-title"><strong>Place of work</strong></span>'
                      '<span data-map="item-value">Frankfurt</span></p>')
        else:
            detail = ('<script type="application/ld+json">{"@type":"JobPosting","title":"Security Engineer",'
                      '"responsibilities":"Support Linux."}</script>')

    suspended = True

    def transport(url):
        if url == board or "/feed/" in url or url.endswith("/job/search"):
            return response(listing)
        if suspended:
            raise throttle(url)
        return response(detail)

    run, calls = monthly_board(tmp_path, monkeypatch, mode, transport, url=board, term=term, keep=keep)
    first, = run(1)
    assert len(calls) == 2
    assert first["candidates"] == []
    assert [row["url"] for row in first["filter_rejections"]] == [expected]
    assert first["status"] == "partial"
    suspended = False
    # secunet can still dispatch a detail on a different origin with <100 ms left.
    recovered, = run(2, budget=0.05 if mode == "secunet_jobboard" else 20)
    assert recovered["status"] == "complete"
    assert [job["url"] for job in recovered["candidates"]] == [expected]
    assert run(3) == []


def test_keyword_fallback_cannot_certify_a_suspended_phenom_board(tmp_path, monkeypatch):
    denied = True

    def transport(url):
        path = urlsplit(url).path
        query = parse_qs(urlsplit(url).query)
        if "/job/" in path:
            return response("<p>Maintain systems.</p>")
        if path == "/challenge":
            raise HTTPError(url, 403, "Denied", Message(), None)
        job = {"jobId": "42", "title": "Security Engineer"}
        if "from" in query:
            if denied:
                headers = Message()
                headers["Location"] = "/challenge"
                raise HTTPError(url, 302, "Redirect", headers, None)
            job = {"jobId": "43", "title": "Analyst", "ml_skills": ["security"]}
        # The fuzzy keyword search omits the second job.
        return response("phApp.ddo = " + json.dumps({"eagerLoadRefineSearch": {
            "totalHits": 1 if "keywords" in query else 2, "data": {"jobs": [job]},
        }}))

    run, calls = monthly_board(tmp_path, monkeypatch, "phenom_html", transport)
    first, = run(1)
    assert len(calls) == 5 and "keywords=security" in calls[3]
    assert [job["title"] for job in first["candidates"]] == ["Security Engineer"]
    assert first["status"] == "partial"
    denied = False
    recovered, = run(2)
    assert recovered["status"] == "complete"
    assert {job["title"] for job in recovered["candidates"]} == {"Security Engineer", "Analyst"}
    assert run(3) == []
