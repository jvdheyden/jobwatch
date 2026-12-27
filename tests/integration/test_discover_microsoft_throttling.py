"""Listing recovery through the real HTTP helper, without live requests."""
import json
from dataclasses import asdict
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
TERMS = ["cryptography", "post-quantum", "homomorphic encryption"]


def install_transport(monkeypatch, response_for):
    now = datetime(2026, 12, 26, 12, tzinfo=UTC)
    waits = []
    calls = []

    def urlopen(request, **kwargs):
        query = parse_qs(urlparse(request.full_url).query)
        key = (query["query"][0], int(query["start"][0]))
        calls.append(key)
        result = response_for(key, calls.count(key))
        headers = Message()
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
    assert sum(waits) < 30
    assert complete_source_ids({"sources": [asdict(coverage)]}, {"microsoft"}) == set()
