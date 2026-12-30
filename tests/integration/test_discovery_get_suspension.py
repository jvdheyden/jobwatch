"""Keep useful current observations when shared HTTP pacing suspends discovery."""

import json
from email.message import Message
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest

from discover import http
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
