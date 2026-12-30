"""Listing recovery through the real HTTP helper, without live requests."""
import json
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from email.message import Message
from email.utils import format_datetime
from io import BytesIO
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse

import pytest

from discover import http
from discover.core import SourceConfig, discover_source
from update_source_state import complete_source_ids


MICROSOFT = SourceConfig(
    "Microsoft", "https://apply.careers.microsoft.com/careers", "eightfold_api",
    "2026-12-01", "every_3_runs", source_id="microsoft",
)
INFINEON = replace(MICROSOFT, source="Infineon", url="https://jobs.infineon.com/careers", discovery_mode="infineon_api")
GENERIC = replace(MICROSOFT, source="Generic", url="https://jobs.example.test/careers")
TERMS = ["cryptography", "post-quantum", "homomorphic encryption"]


def install_transport(monkeypatch, response_for):
    now = datetime(2026, 12, 26, 12, tzinfo=UTC)
    waits = []
    calls = []

    def urlopen(request, **kwargs):
        url = urlparse(request.full_url)
        if url.path.startswith("/careers/job/"):
            response = BytesIO(b"<h2>Responsibilities</h2><p>Design and test engineering systems.</p>")
            response.headers = Message()
            return response
        query = parse_qs(url.query)
        key = (query["query"][0], int(query["start"][0]))
        calls.append(key)
        result = response_for(key, calls.count(key))
        headers = Message()
        if result == 503:
            raise HTTPError(request.full_url, 503, "Service unavailable", headers, None)
        if isinstance(result, str):
            if result == "http-date":
                result = format_datetime(now + timedelta(seconds=sum(waits) + 3), usegmt=True)
            if result:
                headers["Retry-After"] = result
            raise HTTPError(request.full_url, 429, "Too Many Requests", headers, BytesIO(b'{"message":"Too Many Requests"}'))
        count, positions = result
        response = BytesIO(json.dumps({"data": {"count": count, "positions": positions}}).encode())
        response.headers = headers
        return response

    monkeypatch.setattr(http, "urlopen", urlopen)
    monkeypatch.setattr(http.time, "sleep", waits.append)
    monkeypatch.setattr(http.time, "monotonic", lambda: sum(waits))
    monkeypatch.setattr(http.time, "time", lambda: now.timestamp() + sum(waits))
    return calls, waits


def posting(job_id, title):
    return {"id": job_id, "name": title, "positionUrl": f"/careers/job/{job_id}", "locations": ["Redmond, WA"]}


def test_microsoft_defers_throttled_offsets_and_resumes_without_repeating_good_pages(monkeypatch):
    def response(key, attempt):
        match key:
            case ("cryptography", 0):
                return 2, [posting(71, "Cryptography Engineer")]
            case ("cryptography", 1):
                return "2" if attempt == 1 else (2, [posting(72, "Principal Cryptography Engineer")])
            case ("post-quantum", 0):
                return "http-date" if attempt == 1 else (1, [posting(73, "Post-quantum Engineer")])
            case ("homomorphic encryption", 0):
                return 0, []
        pytest.fail(f"Unexpected request {key}")

    calls, waits = install_transport(monkeypatch, response)
    coverage = discover_source(MICROSOFT, TERMS, 5)

    assert coverage.status == "complete"
    assert coverage.search_terms_tried == TERMS
    assert coverage.listing_pages_scanned == coverage.enumerated_jobs == 3
    assert coverage.limitations == []
    assert {(c.posting_id, c.title) for c in coverage.candidates} == {
        ("71", "Cryptography Engineer"),
        ("72", "Principal Cryptography Engineer"),
        ("73", "Post-quantum Engineer"),
    }
    assert calls == [("cryptography", 0), ("cryptography", 1), ("post-quantum", 0),
                     ("homomorphic encryption", 0), ("cryptography", 1), ("post-quantum", 0)]
    assert 2 in waits and 3 in waits
    assert complete_source_ids({"sources": [asdict(coverage)]}, {"microsoft"}) == {"microsoft"}


@pytest.mark.parametrize(("retry_after", "expected_calls"), [
    ("", [("cryptography", 0), ("cryptography", 1), ("post-quantum", 0), ("homomorphic encryption", 0)]),
    ("90", [("cryptography", 0), ("cryptography", 1)]),
])
def test_microsoft_bounds_sustained_throttling_and_keeps_cadence_due(monkeypatch, retry_after, expected_calls):
    def response(key, attempt):
        if key == ("cryptography", 0):
            return 2, [posting(81, "Cryptography Research Engineer")]
        return retry_after

    calls, waits = install_transport(monkeypatch, response)
    coverage = discover_source(MICROSOFT, TERMS, 5)

    assert calls == expected_calls
    assert coverage.search_terms_tried == list(dict.fromkeys(term for term, _ in calls))
    assert coverage.status == "partial"
    assert [c.posting_id for c in coverage.candidates] == ["81"]
    assert coverage.listing_pages_scanned == 1
    assert any("offset 1: HTTP 429" in note for note in coverage.limitations)
    if retry_after == "90":
        assert any("terms skipped" in note and note.endswith("post-quantum, homomorphic encryption")
                   for note in coverage.limitations)
    assert sum(waits) < 30
    assert complete_source_ids({"sources": [asdict(coverage)]}, {"microsoft"}) == set()


@pytest.mark.parametrize("source", [MICROSOFT, INFINEON], ids=["microsoft", "infineon"])
def test_adapter_recovers_first_page_after_503(monkeypatch, source):
    attempt_times = []

    def result(key, attempt):
        attempt_times.append(sum(waits))
        return 503 if attempt == 1 else (1, [posting(91, "Security Engineer")])

    calls, waits = install_transport(monkeypatch, result)
    monkeypatch.setattr("discover.pacing.random.uniform", lambda *args: 1.0)
    coverage = discover_source(source, ["security engineer"], 5)

    assert calls == [("security engineer", 0)] * 2
    assert attempt_times == pytest.approx([0, 1.0 if source is MICROSOFT else 0.5])
    assert [job.posting_id for job in coverage.candidates] == ["91"]
    assert coverage.status == "complete"


@pytest.mark.parametrize("source", [MICROSOFT, INFINEON, GENERIC], ids=["microsoft", "infineon", "generic"])
def test_transient_retries_do_not_consume_the_listing_page_limit(monkeypatch, source):
    retry_offsets = {0, 30, 50}
    term = "security engineer"

    def result(key, attempt):
        _, start = key
        if start in retry_offsets and attempt == 1:
            return 503
        return 100, [posting(index, "Security Engineer" if index == 99 else "Architect")
                     for index in range(start, start + 10)]

    calls, _ = install_transport(monkeypatch, result)
    coverage = discover_source(source, [term], 5)

    assert calls == [(term, offset) for offset in range(0, 100, 10)
                     for _ in range(2 if offset in retry_offsets else 1)]
    assert coverage.listing_pages_scanned == 10
    assert [job.posting_id for job in coverage.candidates] == ["99"]
    assert coverage.status == "complete"


def test_infineon_recovers_each_throttled_term_before_starting_the_next(monkeypatch):
    terms = ["engineer", "designer", "analyst"]

    def result(key, attempt):
        term, offset = key
        assert offset == 0
        return "1" if attempt == 1 else (1, [posting(10 + terms.index(term), f"{term.title()} Vacancy")])

    calls, _ = install_transport(monkeypatch, result)
    coverage = discover_source(INFINEON, terms, 5)

    assert calls == [(term, 0) for term in terms for _ in range(2)]
    assert coverage.search_terms_tried == terms
    assert [job.posting_id for job in coverage.candidates] == ["10", "11", "12"]
    assert coverage.status == "complete"
