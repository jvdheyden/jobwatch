from __future__ import annotations

import json
from email.message import Message
from io import BytesIO

import pytest

import discover_jobs
from discover import http as discover_http
from discover import pacing
from discover.core import discover_source, enrich_candidate_descriptions


APPLE_DETAIL_URL = (
    "https://jobs.apple.com/en-us/details/200662871-0836/software-engineer-secure-enclave-core-os?team=SFTWR"
)


def test_discover_apple_jobs_extracts_search_result_details(monkeypatch, apple_source):
    html = """
    <a href="https://www.apple.com/careers/us">Careers at Apple</a>
    <section>
      <h2>
        <a href="/en-us/details/200662871-0836/software-engineer-secure-enclave-core-os?team=SFTWR">Software Engineer - Secure Enclave, Core OS</a>
      </h2>
      <p>Software and Services May 12, 2026</p>
      <p>Location Cupertino</p>
      <p>Actions</p>
      <a href="/en-us/details/200662871-0836/software-engineer-secure-enclave-core-os?team=SFTWR">See full role description</a>
      <p>Share Software Engineer - Secure Enclave, Core OS 200662871-0836</p>
      <p>Role Number: 200662871-0836</p>
      <p>Weekly Hours: 40 Hours</p>
      <p>Design Secure Enclave services and production cryptography for platform security.</p>
      <p>Submit Resume</p>
    </section>
    <section>
      <h2>
        <a href="/en-us/details/200663495-0321/corporate-security-partner?team=CORSV">Corporate Security Partner</a>
      </h2>
      <p>Corporate Functions May 12, 2026</p>
      <p>Location Cupertino</p>
      <p>Share Corporate Security Partner 200663495-0321</p>
      <p>Role Number: 200663495-0321</p>
      <p>Weekly Hours: 40 Hours</p>
      <p>Coordinate physical security partner programs.</p>
      <p>Submit Resume</p>
    </section>
    """

    monkeypatch.setattr(discover_http, "fetch_text", lambda url, timeout_seconds: html)

    coverage = discover_jobs.discover_apple_jobs(apple_source, ["cryptography", "security", "secure hardware"], 5)

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 2
    assert coverage.matched_jobs == 2
    by_title = {item.title: item for item in coverage.candidates}
    candidate = by_title["Software Engineer - Secure Enclave, Core OS"]
    assert candidate.title == "Software Engineer - Secure Enclave, Core OS"
    assert candidate.url == APPLE_DETAIL_URL
    assert candidate.location == "Cupertino"
    assert candidate.matched_terms == ["cryptography", "secure hardware", "security"]
    assert "Responsibilities: Design Secure Enclave services" in candidate.notes
    assert by_title["Corporate Security Partner"].matched_terms == ["security"]
    assert "Careers at Apple" not in {item.title for item in coverage.candidates}


@pytest.fixture
def apple_source():
    return discover_jobs.SourceConfig(
        source="Apple",
        url="https://jobs.apple.com/en-us/search?search=cryptography",
        discovery_mode="apple_jobs",
        last_checked=None,
        cadence_group="every_3_runs",
    )


@pytest.fixture
def apple_pages(apple_source, repo_root):
    fixture_dir = repo_root / "tests/fixtures/sources/apple_jobs"
    return {
        apple_source.url: (fixture_dir / "response.html").read_text(encoding="utf-8"),
        APPLE_DETAIL_URL: (fixture_dir / "detail.html").read_text(encoding="utf-8"),
    }


@pytest.mark.parametrize("char_budget", [1800, 260], ids=["full", "bounded"])
def test_apple_enrichment_prefers_primary_posting(monkeypatch, apple_source, apple_pages, char_budget):
    now = 0.0
    requests = []

    def clock():
        return now

    def advance(seconds):
        nonlocal now
        now += seconds

    def open_page(request, *, timeout, context):
        assert 0 < timeout <= 5 - now
        requests.append((request.get_method(), request.full_url))
        response = BytesIO(apple_pages[request.full_url].encode("utf-8"))
        response.headers = Message()
        return response

    monkeypatch.setattr(discover_http, "urlopen", open_page)
    monkeypatch.setattr(discover_http, "ssl_context", lambda: None)
    policy = pacing.RequestPolicy(wall=clock, monotonic=clock, sleep=advance)
    token = pacing.policy_context.set(policy)
    try:
        with pacing.request_budget(deadline=5, requests=2) as budget:
            coverage = discover_source(apple_source, ["cryptography"], 5)
            assert requests == [("GET", apple_source.url)]
            enrich_candidate_descriptions(coverage, 5, char_budget=char_budget)
            assert budget.requests == 0
    finally:
        pacing.policy_context.reset(token)

    assert requests == [("GET", apple_source.url), ("GET", APPLE_DETAIL_URL)]
    assert coverage.status == "complete"
    assert coverage.matched_jobs == coverage.enumerated_jobs == 1
    assert coverage.listing_pages_scanned == 1
    assert not coverage.limitations
    candidate, = coverage.candidates
    assert candidate.url == APPLE_DETAIL_URL
    assert candidate.matched_terms == ["cryptography"]
    assert "Role number: 200662871-0836" in candidate.notes
    assert candidate.description_source == "structured_data"
    assert candidate.description_failure_reason is None
    description = candidate.description
    assert len(description) <= char_budget
    duties = description.index("Maintain the “Pepper” device enrollment service &")
    minimum = description.index("Five years building platform services.")
    preferred = description.index("Experience reviewing firmware interfaces.")
    assert duties < minimum < preferred
    for unrelated in (
        "Apple Careers navigation", "Tracking artifact", "Localization dictionary", "Related listing", "Inert script decoy",
    ):
        assert unrelated not in description
    if char_budget == 1800:
        assert description.index("Our team supports platform services") > preferred
        assert "Montréal-based research teams" in description
        assert 'Build diagnostic tools for "offline" lab deployments' in description
        assert not candidate.description_truncated
    else:
        assert "Our team supports platform services" not in description
        assert candidate.description_truncated


def _encoded_hydration(posting):
    job_details = {
        "jobsData": posting,
        "relatedJobs": [{"jobNumber": "200662871-0836", "description": "Unrelated posting text."}],
    }
    payload = json.dumps({"loaderData": {"jobDetails": job_details}})
    return f"<script>window.__staticRouterHydrationData = JSON.parse({json.dumps(payload)});</script>"


@pytest.mark.parametrize("script", [
    "",
    '<script>window.__staticRouterHydrationData = JSON.parse("{broken json}");</script>',
    '<script>window.__staticRouterHydrationData = JSON.parse(loadPosting());</script>',
    _encoded_hydration({"jobNumber": "200662871-0321", "description": "Different office responsibilities."}),
    _encoded_hydration({"jobNumber": "200662871", "description": "Parent posting responsibilities."}),
    _encoded_hydration({"jobNumber": "200662871-0836", "description": {}, "jobSummary": "Summary-only posting."}),
    _encoded_hydration({"jobNumber": "200662871-0836", "description": "Broken text \ud800."}),
], ids=["absent", "malformed-json", "executable", "sibling-suffix", "missing-suffix", "no-role-sections", "bad-unicode"])
def test_apple_enrichment_falls_back_to_visible_detail(monkeypatch, apple_source, apple_pages, script):
    apple_pages[APPLE_DETAIL_URL] = "<main><p>Document device performance results.</p></main>" + script
    monkeypatch.setattr(discover_http, "fetch_text", lambda url, timeout: apple_pages[url])

    coverage = discover_source(apple_source, ["cryptography"], 5)
    enrich_candidate_descriptions(coverage, 5)

    candidate, = coverage.candidates
    assert candidate.description == "Document device performance results."
    assert candidate.description_source == "html"
    assert candidate.description_failure_reason is None
    assert not candidate.description_truncated
    assert coverage.status == "complete"
    assert not coverage.limitations


@pytest.mark.parametrize(("response", "reasons"), [
    (" \n", {"empty_response"}),
    # Older HTMLParser versions raise on this declaration. Newer ones ignore it.
    ("<![bogus]>", {"unknown", "extraction_failed"}),
    (TimeoutError("Apple detail unavailable"), {"timeout"}),
], ids=["empty", "unparseable", "timeout"])
def test_apple_enrichment_retains_candidate_on_unavailable_detail(monkeypatch, apple_source, apple_pages, response, reasons):
    def fetch(url, timeout):
        if url == APPLE_DETAIL_URL:
            if isinstance(response, Exception):
                raise response
            return response
        return apple_pages[url]

    monkeypatch.setattr(discover_http, "fetch_text", fetch)
    coverage = discover_source(apple_source, ["cryptography"], 5)
    enrich_candidate_descriptions(coverage, 5)

    candidate, = coverage.candidates
    assert candidate.url == APPLE_DETAIL_URL
    assert not candidate.description
    assert candidate.description_source == "unknown"
    assert candidate.description_failure_reason in reasons
    assert coverage.status == "complete"
    assert coverage.matched_jobs == 1
