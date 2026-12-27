from __future__ import annotations

import json
import time
from urllib.parse import parse_qs, urlparse

import pytest

from discover import helpers, http, runner
from discover.constants import JD_DESCRIPTION_CHAR_BUDGET
from discover.core import SourceConfig, discover_source, enrich_candidate_descriptions
from discover.sources.phenom import (
    PHENOM_MAX_BOARD_PAGES,
    PHENOM_MAX_PAGES_PER_TERM,
    PHENOM_SCAN_SECONDS,
    build_phenom_job_url,
    build_phenom_search_url,
    discover_phenom_html,
    extract_phenom_search_payload,
)
from discover.track_filters import filter_coverage_for_track
from source_quality import description_status
from update_source_state import complete_source_ids


SCOPED_SOURCE_URL = "https://careers.bcg.com/global/en/search-results?keywords=BCG%20X"


def _source(url: str = SCOPED_SOURCE_URL) -> SourceConfig:
    return SourceConfig(
        source="BCG X",
        url=url,
        discovery_mode="phenom_html",
        last_checked=None,
        cadence_group="every_run",
    )


def _job(job_id: str, title: str, teaser: str, **extra: object) -> dict[str, object]:
    return {
        "jobId": job_id,
        "reqId": job_id,
        "jobSeqNo": f"BCG1US{job_id}EXTERNALENGLOBAL",
        "title": title,
        "location": "London, United Kingdom",
        "category": "Product Management",
        "descriptionTeaser": teaser,
        "ml_skills": [],
        **extra,
    }


def _search_page(jobs: list[dict[str, object]], *, hits: int | None = None, total: int | None = None) -> str:
    payload = {
        "eagerLoadRefineSearch": {
            "hits": len(jobs) if hits is None else hits,
            "totalHits": len(jobs) if total is None else total,
            "data": {"jobs": jobs},
        }
    }
    return f"<html><body><script>phApp.ddo = {json.dumps(payload)};</script></body></html>"


def _detail_page(description: str) -> str:
    payload = {"jobDetail": {"data": {"job": {"description": description}}}}
    return f"<html><body><nav>Careers home</nav><script>phApp.ddo = {json.dumps(payload)};</script></body></html>"


def _query(url: str) -> dict[str, list[str]]:
    return parse_qs(urlparse(url).query)


class FakeBoard:
    """Serve search pages the way a Phenom tenant does, recording each request."""

    def __init__(self, monkeypatch, listing, searches=None, *, page_limit=500):
        self.listing = listing
        self.searches = searches or {}
        self.page_limit = page_limit
        self.requests: list[tuple[str, int]] = []
        self.sizes: list[str | None] = []
        self.details: list[str] = []
        monkeypatch.setattr(http, "fetch_text", self.fetch)

    def fetch(self, url: str, timeout_seconds: int) -> str:
        if "/job/" in url:
            self.details.append(url)
            return _detail_page("<p>Detail.</p>")
        query = _query(url)
        keywords = query.get("keywords", [""])[0]
        offset = int(query.get("from", ["0"])[0])
        self.requests.append((keywords, offset))
        self.sizes.append(query.get("size", [None])[0])
        jobs = self.searches.get(keywords, []) if keywords else self.listing
        if callable(jobs):
            return jobs(offset, sum(request == (keywords, offset) for request in self.requests))
        size = min(int(query.get("size", ["10"])[0]), self.page_limit)
        return _search_page(jobs[offset : offset + size], total=len(jobs))

    def scan(self, *terms: str, url: str = SCOPED_SOURCE_URL):
        return discover_source(_source(url), list(terms), 5)

    def keyword_searches(self) -> set[str]:
        return {keywords for keywords, _ in self.requests if keywords}


def _other(index: int) -> dict[str, object]:
    return _job(str(1000 + index), f"Consultant {index}", "Advise clients.")


LEAD = _job("7", "Product Lead", "Own the roadmap at BCG X.")


def _titles(coverage) -> list[str]:
    return [candidate.title for candidate in coverage.candidates]


def test_phenom_html_lists_board_once_scopes_locally_and_enriches(monkeypatch):
    product_builder = _job(
        "58305",
        "(Senior) AI Factory Product Builder, London - BCG X",
        "Seeking an AI Factory Product Builder to design AI-enabled products.",
    )
    security_engineer = _job(
        "57948",
        "Global IT Director - Principal Security Engineer",
        "Lead enterprise-wide IAM capabilities.",
        category="Technology and Engineering",
    )
    us_product_builder = _job(
        "57679",
        "(Senior) AI Factory Product Builder, United States - BCG X",
        "Build AI tools for consulting teams.",
        location="Boston, Massachusetts, United States of America",
    )
    fetched_urls: list[str] = []

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        assert timeout_seconds == 5
        fetched_urls.append(url)
        if "/job/58305/" in url:
            return _detail_page("<p>Design and deploy <b>AI-enabled</b> products.</p>")
        if "/job/57679/" in url:
            return "<html><body><h1>Product Builder</h1><p>Detail page without an embedded payload.</p></body></html>"
        if "from" not in _query(url):
            return _search_page([product_builder, security_engineer], total=3)
        return _search_page([us_product_builder], total=3)

    monkeypatch.setattr(http, "fetch_text", fake_fetch_text)

    coverage = discover_phenom_html(_source(SCOPED_SOURCE_URL + "&locale=en"), ["product builder", "security"], 5)

    assert coverage.status == "complete"
    assert coverage.listing_pages_scanned == 2
    assert coverage.result_pages_scanned == "whole board=2p/3of3"
    assert coverage.enumerated_jobs == 3
    assert coverage.matched_jobs == 2
    assert coverage.direct_job_pages_opened == 2
    assert [_query(url) for url in fetched_urls if "/search-results" in url] == [
        {"locale": ["en"], "size": ["500"]},
        {"locale": ["en"], "size": ["500"], "from": ["2"]},
    ]

    by_url = {candidate.url: candidate for candidate in coverage.candidates}
    london = by_url["https://careers.bcg.com/global/en/job/58305/senior-ai-factory-product-builder-london-bcg-x"]
    assert london.employer == "BCG X"
    assert london.location == "London, United Kingdom"
    assert london.matched_terms == ["product builder"]
    assert london.description == "Design and deploy AI-enabled products."
    assert london.description_truncated is False
    boston = by_url["https://careers.bcg.com/global/en/job/57679/senior-ai-factory-product-builder-united-states-bcg-x"]
    assert boston.location == "Boston, Massachusetts, United States of America"
    assert boston.description == "Product Builder Detail page without an embedded payload."
    assert not any("/job/57948/" in url for url in by_url)


def test_phenom_html_finds_jobs_deep_in_a_board_and_ones_keyword_search_omits(monkeypatch):
    """Per-term searches stopped after 50 fuzzily ranked jobs; BCG also omits some in-scope jobs."""
    listing = [_other(index) for index in range(966)]
    listing[850] = LEAD
    board = FakeBoard(monkeypatch, listing, {"BCG X product lead": [_other(index) for index in range(853)]})

    coverage = board.scan("product lead", "head of product", "founder")

    assert coverage.status == "complete"
    assert coverage.limitations == []
    assert coverage.enumerated_jobs == 966
    assert _titles(coverage) == ["Product Lead"]
    assert board.requests == [("", 0), ("", 500)]


def test_phenom_html_without_url_keywords_matches_every_term_locally(monkeypatch):
    board = FakeBoard(monkeypatch, [_job("57948", "Principal Security Engineer", "Lead IAM."), _other(1)])

    coverage = board.scan("security", "privacy", url="https://careers.example.com/en/search-results?locale=en_US")

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 2
    candidate = coverage.candidates[0]
    assert candidate.url == "https://careers.example.com/en/job/57948/principal-security-engineer"
    assert candidate.matched_terms == ["security"]


def test_phenom_html_searches_terms_when_board_ignores_page_size(monkeypatch):
    # Philips and Snowflake keep serving 10 jobs per page whatever `size` says.
    listing = [_other(index) for index in range(711)]
    board = FakeBoard(
        monkeypatch, listing, {"BCG X product lead": [_other(1), LEAD], "BCG X founder": [_other(2)]}, page_limit=10
    )

    coverage = board.scan("product lead", "founder")

    assert coverage.status == "complete"
    assert _titles(coverage) == ["Product Lead"]
    assert board.requests == [("", 0), ("BCG X product lead", 0), ("BCG X founder", 0)]
    assert coverage.result_pages_scanned == (
        "whole board (capped)=1p/10of711, BCG X product lead=1p/2of2, BCG X founder=1p/1of1"
    )


def test_phenom_html_reads_a_small_board_that_ignores_page_size(monkeypatch):
    board = FakeBoard(monkeypatch, [*(_other(index) for index in range(24)), LEAD], page_limit=10)

    coverage = board.scan("product lead")

    assert coverage.status == "complete"
    assert _titles(coverage) == ["Product Lead"]
    assert board.requests == [("", 0), ("", 10), ("", 20)]


def test_phenom_html_page_caps_bound_every_scan(monkeypatch):
    def endless(offset: int, attempt: int) -> str:
        # Every page is new and there is never a total, so nothing else ends the scan.
        return _search_page([_other(offset + index) for index in range(10)], total=0)

    board = FakeBoard(monkeypatch, endless, {"BCG X product lead": endless, "BCG X founder": endless})

    coverage = board.scan("product lead", "founder")

    assert coverage.status == "partial"
    assert len(board.requests) == PHENOM_MAX_BOARD_PAGES + 2 * PHENOM_MAX_PAGES_PER_TERM
    assert coverage.limitations == [
        f"Phenom page cap of {PHENOM_MAX_PAGES_PER_TERM} pages per term reached for 2 of 2 searches"
    ]


@pytest.mark.parametrize(
    ("first_listing", "second_listing", "status", "found"),
    [
        # Ranking shifts between pages: the first reading repeats one job and skips the lead.
        ([[_other(1), _other(2)], [_other(2), _other(3)]], [[_other(1), LEAD], [_other(2), _other(3)]], "complete", True),
        ([[_other(1), _other(2)], [_other(2), _other(3)]], [[_other(1), _other(2)], [_other(2), _other(3)]], "partial", False),
        # Rows that cannot be identified or matched must not count as jobs.
        ([[_other(1), {}], [_other(2), _other(3)]], [[_other(1), LEAD], [_other(2), _other(3)]], "complete", True),
        ([[_other(1), None], [_other(2), _other(3)]], [[_other(1), LEAD], [_other(2), _other(3)]], "complete", True),
        ([[_other(1), {"title": "Product Lead"}], [_other(2), _other(3)]], [[_other(1), {}], [_other(2), _other(3)]], "partial", False),
        ([[_other(1), {"jobId": "7"}], [_other(2), _other(3)]], [[_other(1), LEAD], [_other(2), _other(3)]], "complete", True),
        # Even when the total leaves the unusable row out, that row may hide a match.
        ([[_other(1), _other(2)], [_other(3), _other(4), {}]], [[_other(1), _other(2)], [_other(3), LEAD]], "complete", True),
        # A page can be empty once and fine on the second reading.
        ([[_other(1), _other(2)], []], [[_other(1), _other(2)], [LEAD, _other(3)]], "complete", True),
        # A board that ignores `from` repeats its first page.
        ([[_other(1), _other(2)], [_other(1), _other(2)]], [[_other(1), _other(2)], [_other(1), _other(2)]], "partial", False),
    ],
    ids=["shift", "shift-stays", "empty-row", "null-row", "no-id-stays", "no-title", "uncounted-row", "empty-page", "repeated-page"],
)
def test_phenom_html_rereads_incomplete_board(monkeypatch, first_listing, second_listing, status, found):
    def listing(offset: int, attempt: int) -> str:
        pages = first_listing if attempt == 1 else second_listing
        return _search_page(pages[offset // 2] if offset // 2 < len(pages) else [], total=4)

    # The term search is short as well, so only a complete board can report complete.
    board = FakeBoard(monkeypatch, listing, {"BCG X product lead": lambda offset, attempt: _search_page([], total=4)})

    coverage = board.scan("product lead")

    assert coverage.status == status
    assert ("Product Lead" in _titles(coverage)) is found
    assert bool(board.keyword_searches()) is (status == "partial")
    assert len(board.requests) <= 7


@pytest.mark.parametrize(
    "bad_page",
    [
        _search_page([_other(3)], total=None).replace('"totalHits": 1', '"other": 1'),
        _search_page([_other(3)]).replace('"totalHits": 1', '"totalHits": "many"'),
        _search_page([_other(3)], total=0),
        _search_page([_other(3), _other(4)], total=1),
        _search_page([]).replace('"totalHits": 0', '"other": 0'),
        _search_page([]).replace('"hits": 0', '"status": 500, "hits": 0'),
        '<script>phApp.ddo = {"eagerLoadRefineSearch": bad};</script>',
        '<script>phApp.ddo = {"eagerLoadRefineSearch": {"totalHits": 0, "data": {"jobs": "none"}}};</script>',
        "<html><body>No embedded search payload here.</body></html>",
    ],
    ids=["no-total", "text-total", "zero-total", "low-total", "empty-no-total", "error-status", "bad-json", "bad-rows", "no-payload"],
)
@pytest.mark.parametrize("terms_recover", [True, False])
def test_phenom_html_untrustworthy_board_page_never_proves_coverage(monkeypatch, bad_page, terms_recover):
    def always_bad(offset: int, attempt: int) -> str:
        return bad_page

    board = FakeBoard(
        monkeypatch, always_bad, {"BCG X product lead": [LEAD, _other(1)] if terms_recover else always_bad}
    )

    coverage = board.scan("product lead")

    assert coverage.status == ("complete" if terms_recover else "partial")
    assert _titles(coverage) == (["Product Lead"] if terms_recover else [])
    assert board.keyword_searches() == {"BCG X product lead"}


@pytest.mark.parametrize("broken", [OSError("reset"), "phApp.ddo = {bad};"], ids=["fetch-error", "bad-json"])
def test_phenom_html_keeps_board_jobs_when_a_later_page_and_the_terms_fail(monkeypatch, broken):
    def fail(offset: int, attempt: int) -> str:
        if isinstance(broken, Exception):
            raise broken
        return broken

    board = FakeBoard(
        monkeypatch,
        lambda offset, attempt: fail(offset, attempt) if offset else _search_page([LEAD, _other(1)], total=4),
        {"BCG X product lead": fail},
    )

    coverage = board.scan("product lead")

    assert coverage.status == "partial"
    assert _titles(coverage) == ["Product Lead"]


def test_phenom_html_searches_with_default_page_size_when_board_rejects_the_large_one(monkeypatch):
    def reject(offset: int, attempt: int) -> str:
        raise OSError("HTTP 400")

    board = FakeBoard(monkeypatch, reject, {"BCG X product lead": [LEAD]})

    coverage = board.scan("product lead")

    assert coverage.status == "complete"
    assert _titles(coverage) == ["Product Lead"]
    assert board.sizes == ["500", None]


def test_phenom_html_later_total_wins_when_board_grows_or_omits_it(monkeypatch):
    totals = {0: 3, 2: 4, 3: 0}
    rows = {0: [_other(1), _other(2)], 2: [_other(3)], 3: [LEAD]}
    board = FakeBoard(monkeypatch, lambda offset, attempt: _search_page(rows[offset], total=totals[offset]))

    coverage = board.scan("product lead")

    assert coverage.status == "complete"
    assert _titles(coverage) == ["Product Lead"]
    assert board.requests == [("", 0), ("", 2), ("", 3)]


def test_phenom_html_searches_terms_when_the_board_lists_nothing(monkeypatch):
    board = FakeBoard(monkeypatch, [], {"BCG X product lead": [LEAD]})

    coverage = board.scan("product lead")

    assert coverage.status == "complete"
    assert _titles(coverage) == ["Product Lead"]


def test_phenom_html_matches_every_occurrence_of_a_repeated_job(monkeypatch):
    """Only the later occurrence names the scope and the second term."""
    first = _job("7", "Product Lead", "Own the roadmap.")
    later = _job("7", "Product Lead", "Own the roadmap for BCG X security.")
    board = FakeBoard(monkeypatch, lambda offset, attempt: _search_page([first, later, _other(1)], total=2))

    coverage = board.scan("product lead", "security")

    assert coverage.status == "complete"
    assert [candidate.matched_terms for candidate in coverage.candidates] == [["product lead", "security"]]
    assert len(board.details) == 1


def test_phenom_html_counts_postings_that_share_a_job_id(monkeypatch):
    jobs = [{**LEAD, "jobSeqNo": f"7-{language}"} for language in ("en", "de")]
    board = FakeBoard(monkeypatch, jobs)

    coverage = board.scan("product lead")

    assert coverage.status == "complete"
    assert board.requests == [("", 0)]
    assert _titles(coverage) == ["Product Lead"]


def test_phenom_html_prefers_the_titled_row_of_a_job(monkeypatch):
    untitled = {**LEAD, "title": ""}
    board = FakeBoard(
        monkeypatch, lambda offset, attempt: _search_page([untitled if attempt == 1 else LEAD], total=1)
    )

    coverage = board.scan("roadmap")

    assert coverage.status == "complete"
    assert _titles(coverage) == ["Product Lead"]


def _run_with_track_rule(monkeypatch, tmp_path, keep: str, *terms: str, url: str) -> dict:
    """Run discovery for a track that keeps only candidates mentioning ``keep``."""
    track = tmp_path / "tracks" / "demo"
    track.mkdir(parents=True)
    rule = {
        "id": "keep",
        "source_names": ["BCG X"],
        "keep_if_any_text_term": [keep],
        "limitation": "Track rule removed {removed}",
    }
    (track / "match_rules.json").write_text(json.dumps({"schema_version": 1, "track": "demo", "rules": [rule]}))
    source = _source(url)
    source.source_id = "bcg-x"
    output = tmp_path / "artifact.json"
    runner.main(
        ["--track", "demo", "--today", "2026-12-27", "--output", str(output)],
        load_track_config_func=lambda track: ([source], list(terms), {}),
        filter_coverage_func=lambda track, coverage: filter_coverage_for_track(track, coverage, tmp_path / "tracks"),
    )
    return json.loads(output.read_text())


UNSCOPED_SOURCE_URL = "https://careers.bcg.com/global/en/search-results"


def test_phenom_html_untitled_row_adds_its_evidence_to_the_titled_job(monkeypatch, tmp_path):
    """Only the untitled row says security, and the track keeps only security jobs."""
    readings = {1: _job("7", "", "Security services"), 2: _job("7", "Engineer", "")}
    board = FakeBoard(monkeypatch, lambda offset, attempt: _search_page([readings[attempt]], total=1))

    artifact = _run_with_track_rule(
        monkeypatch, tmp_path, "security", "security", "engineer", url=UNSCOPED_SOURCE_URL
    )

    candidates = artifact["sources"][0]["candidates"]
    assert [(candidate["title"], candidate["matched_terms"]) for candidate in candidates] == [
        ("Engineer", ["engineer", "security"])
    ]
    assert board.details == ["https://careers.bcg.com/global/en/job/7/engineer"]
    assert complete_source_ids(artifact, {"bcg-x"}) == {"bcg-x"}


@pytest.mark.parametrize(
    "rows",
    [
        [_job("7", "", "Security services"), _job("7", "Consultant", "")],
        [_job("7", "Consultant", ""), _job("7", "", "Security services")],
        # The rows share only the sequence number, or name the job id under another key.
        [{"jobSeqNo": "S7", "title": "", "descriptionTeaser": "Security services"}, {"jobSeqNo": "S7", "jobId": "7", "title": "Consultant"}],
        [{"jobSeqNo": "S7", "jobId": "7", "title": "Consultant"}, {"jobSeqNo": "S7", "title": None, "descriptionTeaser": "Security services"}],
        [{"jobSeqNo": "S7", "reqId": "R7", "descriptionTeaser": "Security services"}, {"jobSeqNo": "S7", "jobId": "7", "title": "Consultant"}],
        [{"reqId": "7", "title": False, "descriptionTeaser": "Security services"}, {"jobSeqNo": "S7", "jobId": 7, "title": "Consultant"}],
    ],
    ids=["untitled-first", "titled-first", "sequence-first", "sequence-later", "other-id", "no-sequence"],
)
def test_phenom_html_title_and_match_can_come_from_different_rows(monkeypatch, rows):
    board = FakeBoard(monkeypatch, lambda offset, attempt: _search_page([rows[attempt - 1]], total=1))
    if rows[0].get("title"):
        # A titled first row completes the board, so show both rows at once.
        board.listing = lambda offset, attempt: _search_page(rows, total=1)

    coverage = board.scan("security", url=UNSCOPED_SOURCE_URL)

    assert [(candidate.title, candidate.posting_id) for candidate in coverage.candidates] == [("Consultant", "7")]
    assert board.details == ["https://careers.bcg.com/global/en/job/7/consultant"]
    assert coverage.enumerated_jobs == 1


@pytest.mark.parametrize("first_title", ["", "Consultant"], ids=["untitled", "same-title"])
def test_phenom_html_scope_and_term_can_come_from_different_rows(monkeypatch, first_title):
    rows = [_job("7", first_title, "Join BCG X."), _job("7", "Consultant", "Security services")]
    board = FakeBoard(monkeypatch, lambda offset, attempt: _search_page([*rows, _other(1)], total=3))
    board.searches = {"BCG X security": [rows[1]]}

    coverage = board.scan("security")

    assert _titles(coverage) == ["Consultant"]
    assert "'BCG X security'" in coverage.candidates[0].notes


def test_phenom_html_evidence_of_a_term_search_completes_a_board_row(monkeypatch):
    board = FakeBoard(
        monkeypatch,
        lambda offset, attempt: _search_page([_job("7", "", "Security at BCG X."), _other(1)], total=3),
        {"BCG X security": [_job("7", "Consultant", ""), _other(1)]},
    )

    coverage = board.scan("security")

    assert _titles(coverage) == ["Consultant"]
    assert coverage.status == "complete"
    assert len(board.details) == 1


def test_phenom_html_term_search_may_name_the_job_id_that_the_board_left_out(monkeypatch):
    board = FakeBoard(
        monkeypatch,
        lambda offset, attempt: _search_page([{"reqId": "R7", "title": "Security Lead"}, _other(1)], total=3),
        {"security": [{"jobSeqNo": "S7", "jobId": "7", "reqId": "R7", "title": "Security Lead"}]},
    )

    coverage = board.scan("security", url=UNSCOPED_SOURCE_URL)

    assert coverage.status == "complete"
    assert board.details == ["https://careers.bcg.com/global/en/job/7/security-lead"]


def test_phenom_html_keeps_different_openings_that_share_a_job_id(monkeypatch):
    jobs = [
        {**_job("7", "Security Engineer", ""), "jobSeqNo": "S1"},
        {**_job("7", "Security Analyst", ""), "jobSeqNo": "S2"},
        {**_job("7", "Cook", ""), "jobSeqNo": "S3"},
    ]
    board = FakeBoard(monkeypatch, jobs)

    coverage = board.scan("security", url=UNSCOPED_SOURCE_URL)

    assert _titles(coverage) == ["Security Engineer", "Security Analyst"]


@pytest.mark.parametrize(
    ("scope", "terms", "london", "munich", "keep"),
    [
        ("?keywords=Germany", ["security"], ("Security Engineer", ""), ("Security Engineer", ""), "munich"),
        ("", ["munich"], ("Security Engineer", ""), ("Security Engineer", ""), "germany"),
        ("", ["security"], ("Engineer", ""), ("Engineer", "Security services"), "germany"),
    ],
    ids=["scope", "location-term", "teaser"],
)
@pytest.mark.parametrize("swapped", [False, True])
def test_phenom_html_location_comes_from_the_opening_that_matched(
    monkeypatch, tmp_path, scope, terms, london, munich, keep, swapped
):
    """One job id covers two openings, and only the one in Munich matches."""
    rows = [
        _job("7", *london, jobSeqNo="S1", location="London, United Kingdom"),
        _job("7", *munich, jobSeqNo="S2", location="Munich, Germany"),
    ]
    FakeBoard(monkeypatch, rows[::-1] if swapped else rows)

    artifact = _run_with_track_rule(monkeypatch, tmp_path, keep, *terms, url=UNSCOPED_SOURCE_URL + scope)

    assert [candidate["location"] for candidate in artifact["sources"][0]["candidates"]] == ["Munich, Germany"]


@pytest.mark.parametrize(
    ("rows", "links"),
    [
        # Rows of different jobs that wrongly share a sequence number keep their own ids.
        ([("X", None, f"R{n}") for n in (1, 2, 3)], ["R1", "R2", "R3"]),
        ([("X", "1", "R1"), ("X", False, "R2"), ("X", "3", "R3")], ["1", "R2", "3"]),
        ([("X", "1", None), ("X", "2", None), ("X", None, "R3")], ["1", "2", "R3"]),
        # Rows of one posting use the job id that any of them has.
        ([("S7", "7", "R7"), ("S7", False, "R7"), (None, False, "R7"), ("S7", None, None)], ["7"] * 4),
        ([("S7", None, "R7"), ("S7", None, None)], ["R7", "R7"]),
        ([("S7", None, None), ("S7", None, "R7"), (None, "7", "R7")], ["7"] * 3),
        # Another posting with the same requisition id or sequence number does not lend its job id.
        ([("S0", False, "R"), ("S1", "1", "R")], ["R", "1"]),
        ([("X", "1", "R1"), ("X", False, "R2")], ["1", "R2"]),
        ([("S0", None, "R"), ("S1", "1", "R"), (None, "1", "R")], ["R", "1", "1"]),
        ([("S0", None, "R"), (None, None, "R"), ("S1", "1", "R")], ["R", "R", "1"]),
        ([("S0", None, "R"), ("S1", None, "R"), (None, "1", "R")], ["R", "R", "1"]),
        # A row without a sequence number can still name the job id when no other posting has it.
        ([("S7", False, "R"), (None, "7", "R"), ("S8", "8", "R")], ["7", "7", "8"]),
        ([(None, None, "R7"), ("S7", None, "R7"), (None, "7", "R7")], ["7"] * 3),
        ([("en", "7", "R7"), ("de", "7", "R7"), (None, None, "R7")], ["7"] * 3),
        ([("X", None, "R1"), ("X", None, "R2"), ("X", None, None)], ["R1", "R2", "X"]),
    ],
    ids=[
        "shared-sequence",
        "shared-sequence-bad-id",
        "shared-sequence-no-requisition",
        "one-posting",
        "no-job-id",
        "linked-over-two-rows",
        "shared-requisition",
        "one-usable-id-in-shared-sequence",
        "other-posting-without-its-sequence",
        "row-of-either-posting",
        "job-id-of-either-posting",
        "job-id-without-its-sequence",
        "only-requisition-of-one-posting",
        "only-requisition-of-one-job-id",
        "sequence-shared-by-requisitions",
    ],
)
def test_phenom_html_rows_only_borrow_the_id_of_their_own_posting(monkeypatch, rows, links):
    board = FakeBoard(
        monkeypatch,
        [
            {"jobSeqNo": sequence, "jobId": job_id, "reqId": requisition_id, "title": f"Security {index}"}
            for index, (sequence, job_id, requisition_id) in enumerate(rows)
        ],
    )

    board.scan("security", url=UNSCOPED_SOURCE_URL)

    assert [url.split("/job/")[1] for url in board.details] == [
        f"{link}/security-{index}" for index, link in enumerate(links)
    ]


def test_phenom_html_shared_requisition_id_does_not_split_a_job_from_its_evidence(monkeypatch, tmp_path):
    """Two openings share a requisition id, and the first reading misses the title and job id of one."""
    cook = _job("8", "Cook", "", reqId="R")
    readings = {
        1: [_job("7", "", "Security services", jobId=False, reqId="R"), cook],
        2: [_job("7", "Engineer", "", reqId="R"), cook],
    }
    board = FakeBoard(monkeypatch, lambda offset, attempt: _search_page(readings[attempt], total=2))

    artifact = _run_with_track_rule(
        monkeypatch, tmp_path, "security", "security", "engineer", url=UNSCOPED_SOURCE_URL
    )

    assert [candidate["title"] for candidate in artifact["sources"][0]["candidates"]] == ["Engineer"]
    assert board.details == ["https://careers.bcg.com/global/en/job/7/engineer"]


def test_phenom_html_matched_row_without_an_id_has_no_link_to_offer(monkeypatch):
    listing = lambda offset, attempt: _search_page([{"title": "Security Lead"}, _other(1)], total=2)
    board = FakeBoard(monkeypatch, listing, {"security": listing})

    coverage = board.scan("security", url=UNSCOPED_SOURCE_URL)

    assert coverage.status == "partial"
    assert coverage.candidates == []


@pytest.mark.parametrize("bad_id", [False, True, 0, -1, 7.5, ["x", "y"], {"id": "x"}, None, " "])
def test_phenom_html_unusable_job_id_leaves_the_link_to_the_requisition_id(monkeypatch, bad_id):
    board = FakeBoard(monkeypatch, [_job("7", "Security Engineer", "", jobId=bad_id)])

    coverage = board.scan("security", url=UNSCOPED_SOURCE_URL)

    assert coverage.status == "complete"
    assert [candidate.posting_id for candidate in coverage.candidates] == ["7"]
    assert board.details == ["https://careers.bcg.com/global/en/job/7/security-engineer"]


def test_phenom_html_numeric_job_id_is_usable(monkeypatch):
    board = FakeBoard(monkeypatch, [_job("x", "Security Engineer", "", jobId=57948)])

    board.scan("security", url=UNSCOPED_SOURCE_URL)

    assert board.details == ["https://careers.bcg.com/global/en/job/57948/security-engineer"]


@pytest.mark.parametrize("bad_title", [False, True, 123, ["Engineer"], {"en": "Engineer"}, None, " "])
def test_phenom_html_unusable_title_is_read_again(monkeypatch, bad_title):
    readings = {1: _job("7", bad_title, ""), 2: _job("7", "Security Engineer", "")}
    board = FakeBoard(monkeypatch, lambda offset, attempt: _search_page([readings[attempt]], total=1))

    coverage = board.scan("security", url=UNSCOPED_SOURCE_URL)

    assert board.requests == [("", 0), ("", 0)]
    assert coverage.status == "complete"
    assert _titles(coverage) == ["Security Engineer"]


def test_phenom_html_lasting_unusable_title_is_partial(monkeypatch):
    listing = lambda offset, attempt: _search_page([_job("7", False, "")], total=1)
    board = FakeBoard(monkeypatch, listing, {"security": listing})

    assert board.scan("security", url=UNSCOPED_SOURCE_URL).status == "partial"


@pytest.mark.parametrize("bad_sequence", [False, 0, ["S1"]])
def test_phenom_html_unusable_sequence_number_is_not_an_extra_job(monkeypatch, bad_sequence):
    repeated = _job("1001", "Consultant 1", "", jobSeqNo=bad_sequence)
    readings = {1: [_other(1), repeated], 2: [_other(1), _job("7", "Security Engineer", "")]}
    board = FakeBoard(monkeypatch, lambda offset, attempt: _search_page(readings[attempt], total=2))

    coverage = board.scan("security", url=UNSCOPED_SOURCE_URL)

    assert coverage.status == "complete"
    assert _titles(coverage) == ["Security Engineer"]


@pytest.mark.parametrize("bad_location", [True, False, 5, " "])
def test_phenom_html_unusable_location_field_does_not_hide_the_other_one(monkeypatch, bad_location):
    FakeBoard(monkeypatch, [_job("7", "Engineer", "", cityStateCountry=bad_location, location="Berlin, Germany")])

    coverage = discover_source(_source(UNSCOPED_SOURCE_URL), ["berlin"], 5)

    assert [candidate.location for candidate in coverage.candidates] == ["Berlin, Germany"]


def test_phenom_html_repeated_jobs_in_a_term_search_do_not_count_twice(monkeypatch):
    """Cisco repeats jobs across pages, which leaves others out of the listing."""
    pages = {0: [_other(1), _other(2)], 2: [_other(2), _other(3)]}
    short = lambda offset, attempt: _search_page(pages.get(offset, []), total=4)
    board = FakeBoard(monkeypatch, short, {"BCG X product lead": short, "BCG X founder": [_other(5)]})

    coverage = board.scan("product lead", "founder")

    assert coverage.status == "partial"
    assert coverage.limitations == [
        "Phenom search returned fewer distinct, identified jobs than its reported total for 1 of 2 searches"
    ]


def test_phenom_html_total_disproved_once_stays_untrusted(monkeypatch):
    """The board claims 3 jobs, serves 4, and hides the lead behind an early empty page."""
    pages = {0: [_other(1), _other(2)], 2: [_other(3), _other(4)]}
    board = FakeBoard(
        monkeypatch,
        lambda offset, attempt: _search_page(pages.get(offset, []), total=3),
        {"BCG X product lead": [LEAD]},
    )

    coverage = board.scan("product lead")

    assert _titles(coverage) == ["Product Lead"]
    assert coverage.result_pages_scanned.startswith("whole board (untotalled)=")


@pytest.mark.parametrize("claimed_total", [0, 2])
def test_phenom_html_searches_with_default_page_size_when_board_answers_the_large_one_empty(monkeypatch, claimed_total):
    def refuse_large_pages(url: str, timeout_seconds: int) -> str:
        if "/job/" in url:
            return _detail_page("<p>Detail.</p>")
        if "size" in _query(url):
            return _search_page([], total=claimed_total)
        return _search_page([LEAD, _other(1)])

    monkeypatch.setattr(http, "fetch_text", refuse_large_pages)

    coverage = discover_source(_source(), ["product lead"], 5)

    assert coverage.status == "complete"
    assert _titles(coverage) == ["Product Lead"]


def test_phenom_html_keeps_large_pages_for_terms_when_only_a_later_board_page_failed(monkeypatch):
    def board_page(offset: int, attempt: int) -> str:
        if offset:
            raise OSError("reset")
        return _search_page([_other(index) for index in range(500)], total=700)

    results = [*(_other(index) for index in range(300)), LEAD]
    board = FakeBoard(monkeypatch, board_page, {"BCG X product lead": results})

    coverage = board.scan("product lead")

    assert coverage.status == "complete"
    assert _titles(coverage) == ["Product Lead"]


@pytest.mark.parametrize(("search_omits_known_match", "status"), [(True, "partial"), (False, "complete")])
def test_phenom_html_term_search_that_omits_a_known_match_is_partial(monkeypatch, search_omits_known_match, status):
    """The short board shows one lead; a search without it may omit others as well."""
    results = [_other(3)] if search_omits_known_match else [LEAD, _other(3)]
    board = FakeBoard(
        monkeypatch,
        lambda offset, attempt: _search_page([LEAD, _other(1), _other(1)], total=3),
        {"BCG X product lead": results},
    )

    coverage = board.scan("product lead")

    assert coverage.status == status
    assert _titles(coverage) == ["Product Lead"]
    assert coverage.limitations == (
        ["Phenom term searches left out 1 matched roles the board listing showed"] if search_omits_known_match else []
    )


def test_phenom_html_notes_name_the_evidence_for_track_match_rules(monkeypatch):
    FakeBoard(monkeypatch, [_job("7", "Venture Builder", "Act as head of product at BCG X.")])

    coverage = discover_source(_source(), ["head of product", "founder"], 5)

    assert "'BCG X head of product'" in coverage.candidates[0].notes
    assert "founder" not in coverage.candidates[0].notes


def test_phenom_html_row_without_sequence_number_is_not_an_extra_job(monkeypatch):
    repeated = {key: value for key, value in _other(1).items() if key != "jobSeqNo"}
    board = FakeBoard(
        monkeypatch,
        lambda offset, attempt: _search_page([_other(1), repeated, _other(2)], total=3),
        {"BCG X product lead": [LEAD]},
    )

    coverage = board.scan("product lead")

    assert _titles(coverage) == ["Product Lead"]
    assert coverage.result_pages_scanned.startswith("whole board (incomplete)=2p/2of3")
    assert coverage.enumerated_jobs == 3


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ({"jobId": "1"}, {"jobSeqNo": "S1"}),
        ({"reqId": "R1"}, {"jobSeqNo": "S1"}),
        ({"reqId": "R1"}, {"jobId": "1"}),
        ({"reqId": "R1"}, {"jobSeqNo": "S1", "jobId": "1"}),
        ({"jobId": "1"}, {"jobSeqNo": "S1", "reqId": "R1"}),
        ({"jobSeqNo": False, "jobId": False, "reqId": "R1"}, {"jobSeqNo": "S1", "jobId": "1", "reqId": "R1"}),
        ({"jobId": False, "reqId": "R1"}, {"jobId": "1", "reqId": "R1"}),
    ],
)
@pytest.mark.parametrize("swapped", [False, True])
def test_phenom_html_rows_that_may_be_one_job_do_not_count_as_two(monkeypatch, first, second, swapped):
    """The board has two jobs, but both rows can be the same one, so the lead may still be missing."""
    rows = [{**first, "title": "Consultant"}, {**second, "title": "Consultant"}]
    listing = lambda offset, attempt: _search_page(rows[::-1] if swapped else rows, total=2)
    board = FakeBoard(monkeypatch, listing, {"BCG X product lead": [LEAD]})

    assert _titles(board.scan("product lead")) == ["Product Lead"]


@pytest.mark.parametrize("keys", [("jobSeqNo",), ("jobId",), ("reqId",), ("jobId", "reqId")])
def test_phenom_html_board_that_never_sends_some_ids_can_be_complete(monkeypatch, keys):
    jobs = [{key: job[key] for key in (*keys, "title", "descriptionTeaser")} for job in (LEAD, _other(1), _other(2))]
    board = FakeBoard(monkeypatch, jobs)

    coverage = board.scan("product lead")

    assert coverage.status == "complete"
    assert board.requests == [("", 0)]
    assert _titles(coverage) == ["Product Lead"]


def test_phenom_html_rows_that_lack_different_ids_are_still_counted(monkeypatch):
    rows = [{"jobSeqNo": "S0", "reqId": "R0"}, {"jobId": "1", "reqId": "R1"}, {"jobSeqNo": "S2", "jobId": "2", "reqId": "R2"}]
    board = FakeBoard(monkeypatch, [{**row, "title": f"Consultant {index}"} for index, row in enumerate(rows)])

    assert board.scan("product lead").status == "complete"
    assert board.requests == [("", 0)]


def test_phenom_html_rows_of_two_jobs_never_count_as_three(monkeypatch):
    """Both jobs have the sequence number X, and one shows its requisition id R0 and job id 0 in separate rows."""
    rows = [{"reqId": "R0"}, {"jobId": "1", "reqId": "R1"}, {"jobSeqNo": "X", "reqId": "R1"}, {"jobSeqNo": "X", "jobId": "0"}]
    listing = lambda offset, attempt: _search_page([{**row, "title": "Consultant"} for row in rows], total=3)
    board = FakeBoard(monkeypatch, listing, {"BCG X product lead": [LEAD]})

    assert _titles(board.scan("product lead")) == ["Product Lead"]


@pytest.mark.parametrize(
    "second_page",
    [[{"title": "Consultant"}, {"title": "Cook"}], [_other(1), _other(2)]],
    ids=["no-ids", "titles-now-usable"],
)
def test_phenom_html_page_that_only_looks_repeated_does_not_hide_the_next_one(monkeypatch, second_page):
    pages = {0: [{**_other(1), "title": None}, {**_other(2), "title": None}], 2: second_page, 4: [LEAD, _other(3)]}
    listing = lambda offset, attempt: _search_page(pages.get(offset, []), total=6)
    board = FakeBoard(monkeypatch, listing, {"BCG X product lead": lambda offset, attempt: _search_page([], total=6)})

    coverage = board.scan("product lead")

    assert _titles(coverage) == ["Product Lead"]
    assert coverage.status == "partial"


def test_phenom_html_page_without_a_usable_title_does_not_hide_the_next_one(monkeypatch):
    pages = {0: [{**_other(1), "title": False}, {**_other(2), "title": None}], 2: [LEAD, _other(3)]}
    listing = lambda offset, attempt: _search_page(pages.get(offset, []), total=4)
    board = FakeBoard(monkeypatch, listing, {"BCG X product lead": lambda offset, attempt: _search_page([], total=4)})

    coverage = board.scan("product lead")

    assert _titles(coverage) == ["Product Lead"]
    assert coverage.status == "partial"


def test_phenom_html_stops_early_when_the_board_repeats_a_page_without_titles(monkeypatch):
    same_page = lambda offset, attempt: _search_page([{**_other(1), "title": None}], total=15)
    board = FakeBoard(monkeypatch, same_page, {"BCG X product lead": same_page})

    assert board.scan("product lead").status == "partial"
    assert len(board.requests) == 6


def test_phenom_html_combines_two_readings_that_are_each_short(monkeypatch):
    readings = {1: [_other(1), _other(1), LEAD], 2: [_other(1), _other(2), _other(2)]}
    board = FakeBoard(monkeypatch, lambda offset, attempt: _search_page(readings[attempt], total=3))

    coverage = board.scan("product lead")

    assert coverage.status == "complete"
    assert _titles(coverage) == ["Product Lead"]
    assert board.requests == [("", 0), ("", 0)]


def test_phenom_html_lower_later_total_does_not_end_the_listing(monkeypatch):
    pages = {0: ([_other(1), _other(2)], 5), 2: ([_other(3)], 3), 3: ([_other(4), LEAD], 5)}
    board = FakeBoard(monkeypatch, lambda offset, attempt: _search_page(pages[offset][0], total=pages[offset][1]))

    coverage = board.scan("product lead")

    assert coverage.status == "complete"
    assert _titles(coverage) == ["Product Lead"]


def test_phenom_html_stops_early_when_the_board_ignores_paging(monkeypatch):
    same_page = lambda offset, attempt: _search_page([_other(index) for index in range(10)], total=150)
    board = FakeBoard(monkeypatch, same_page, {"BCG X product lead": same_page})

    coverage = board.scan("product lead")

    assert coverage.status == "partial"
    assert len(board.requests) == 6


@pytest.mark.parametrize("bad_detail", ["phApp.ddo = {bad};", 'phApp.ddo = {"jobDetail": "gone"};'])
def test_phenom_html_bad_detail_page_does_not_lose_the_other_jobs(monkeypatch, bad_detail):
    jobs = [LEAD, _job("8", "Product Lead II", "Own it at BCG X.")]

    def fetch(url: str, timeout_seconds: int) -> str:
        if "/job/7/" in url:
            return bad_detail
        return _detail_page("<p>Detail.</p>") if "/job/" in url else _search_page(jobs)

    monkeypatch.setattr(http, "fetch_text", fetch)

    coverage = discover_source(_source(), ["product lead"], 5)

    assert coverage.status == "partial"
    assert _titles(coverage) == ["Product Lead", "Product Lead II"]
    assert coverage.candidates[1].description == "Detail."
    assert coverage.limitations == ["Phenom detail page errored for 1 of 2 matched roles"]


@pytest.mark.parametrize("payload", ['{"jobDetail": {bad}}', '{"jobDetail": {"data": [1]}}'])
def test_phenom_html_keeps_the_page_text_when_the_embedded_job_is_broken(monkeypatch, payload):
    page = f"<script>phApp.ddo = {payload};</script><p>Real duties</p>"
    monkeypatch.setattr(http, "fetch_text", lambda url, timeout: page if "/job/" in url else _search_page([LEAD]))

    coverage = _scan_and_describe("product lead")

    assert coverage.status == "partial"
    assert coverage.candidates[0].description == "Real duties"


def test_phenom_html_unreadable_detail_page_costs_only_its_own_description(monkeypatch):
    pages = {"/job/7/": "phApp.ddo = {bad};", "/job/8/": _detail_page("<p>Detail.</p>")}
    jobs = [LEAD, _job("8", "Product Lead II", "Own it at BCG X.")]
    monkeypatch.setattr(
        http, "fetch_text", lambda url, timeout: next((page for part, page in pages.items() if part in url), _search_page(jobs))
    )

    def fail(html):
        raise AssertionError("unknown declaration")

    monkeypatch.setattr(helpers, "visible_text_from_html", fail)

    coverage = _scan_and_describe("product lead")

    assert coverage.status == "partial"
    assert [candidate.description for candidate in coverage.candidates] == ["", "Detail."]


def _slow_site(monkeypatch, listing, seconds_per_request: float, *, failing=()):
    """Serve a site on a simulated clock; its page text has navigation but no job description."""
    now = [0.0]
    requests: list[str] = []

    def fetch(url: str, timeout_seconds: int) -> str:
        requests.append(url)
        now[0] += seconds_per_request
        if any(part in url for part in failing):
            raise OSError("timed out")
        if "/job/" in url:
            return "<nav>Careers home</nav>" + _detail_page(f"<p>Duties for {url}</p>")
        offset = int(_query(url).get("from", ["0"])[0])
        return _search_page(listing[offset : offset + 500], total=len(listing))

    monkeypatch.setattr(http, "fetch_text", fetch)
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    return now, requests


def _scan_and_describe(*terms: str):
    """Run a source the way the runner does: discovery, then the shared description step."""
    coverage = discover_source(_source(), list(terms), 5)
    enrich_candidate_descriptions(coverage, 5)
    return coverage


def _leads(count: int) -> list[dict[str, object]]:
    return [_job(str(index), f"BCG X Product Lead {index}", "Own it.") for index in range(count)]


@pytest.mark.parametrize(("matches", "seconds_per_request"), [(76, 8.5), (330, 0.5)])
def test_phenom_html_describes_every_match_on_slow_and_broad_boards(monkeypatch, matches, seconds_per_request):
    _, requests = _slow_site(monkeypatch, [*_leads(matches), *map(_other, range(890))], seconds_per_request)

    coverage = _scan_and_describe("product lead")

    assert coverage.status == "complete"
    assert coverage.limitations == []
    assert len(coverage.candidates) == matches
    assert all(candidate.description == f"Duties for {candidate.url}" for candidate in coverage.candidates)
    assert sum("/job/" in url for url in requests) == matches


def test_phenom_html_reports_matches_left_undescribed_by_the_scan_limit(monkeypatch):
    """One early page fails for good and the clock runs out: neither step may ask for more after the limit."""
    now, requests = _slow_site(monkeypatch, _leads(150), 8.5, failing=["/job/3/"])

    coverage = _scan_and_describe("product lead")

    assert len(coverage.candidates) == 150
    described = [candidate for candidate in coverage.candidates if candidate.description]
    assert all(candidate.description == f"Duties for {candidate.url}" for candidate in described)
    assert len(described) == coverage.direct_job_pages_opened == 104
    assert {description_status(candidate.description) for candidate in coverage.candidates[105:]} == {"missing"}
    assert coverage.status == "partial"
    assert coverage.limitations == [
        "Phenom detail page errored for 1 of 150 matched roles",
        f"Phenom scan limit of {PHENOM_SCAN_SECONDS} seconds left 45 of 150 matched roles without a description",
    ]
    assert len(requests) == 106
    assert now[0] <= PHENOM_SCAN_SECONDS + 8.5


@pytest.mark.parametrize("recovers", [True, False])
def test_phenom_html_retries_a_failed_detail_page_once_after_the_others(monkeypatch, recovers):
    failures = ["/job/1/"]
    _, requests = _slow_site(monkeypatch, _leads(3), 1, failing=failures)
    fetch = http.fetch_text

    def recover_after_the_last_page(url: str, timeout_seconds: int) -> str:
        page = fetch(url, timeout_seconds)
        if recovers and "/job/2/" in url:
            failures.clear()
        return page

    monkeypatch.setattr(http, "fetch_text", recover_after_the_last_page)

    coverage = _scan_and_describe("product lead")

    assert [url.split("/job/")[1][0] for url in requests if "/job/" in url] == ["0", "1", "2", "1"]
    assert [bool(candidate.description) for candidate in coverage.candidates] == [True, recovers, True]
    assert coverage.status == ("complete" if recovers else "partial")
    assert coverage.limitations == ([] if recovers else ["Phenom detail page errored for 1 of 3 matched roles"])


def test_phenom_html_scan_limit_covers_slow_listings(monkeypatch):
    now = [0.0]

    def endless(offset: int, attempt: int) -> str:
        now[0] += 60
        return _search_page([_other(offset + index) for index in range(10)], total=0)

    board = FakeBoard(monkeypatch, endless, {"BCG X product lead": endless})
    monkeypatch.setattr(time, "monotonic", lambda: now[0])

    coverage = board.scan("product lead", "founder")

    assert len(board.requests) == PHENOM_SCAN_SECONDS / 60
    assert coverage.status == "partial"
    assert coverage.limitations == [
        f"Phenom scan limit of {PHENOM_SCAN_SECONDS} seconds reached for 2 of 2 searches"
    ]


@pytest.mark.parametrize("answer", [OSError("timed out"), "<html>Access denied</html>"], ids=["error", "blocked"])
def test_phenom_html_stops_term_searches_after_repeated_failures(monkeypatch, answer):
    def fail(offset: int, attempt: int) -> str:
        if isinstance(answer, Exception):
            raise answer
        return answer

    terms = [f"term {index}" for index in range(30)]
    board = FakeBoard(monkeypatch, fail, {f"BCG X {term}": fail for term in terms})

    coverage = board.scan(*terms)

    assert len(board.requests) == 3
    assert coverage.status == "partial"
    assert "Phenom search skipped after repeated failures for 28 of 30 searches" in coverage.limitations


def test_phenom_html_separate_failures_do_not_stop_the_term_searches(monkeypatch):
    def fail(offset: int, attempt: int) -> str:
        raise OSError("reset")

    searches = {"BCG X a": fail, "BCG X b": [_other(1)], "BCG X c": fail, "BCG X d": [_other(1)], "BCG X product lead": [LEAD]}
    board = FakeBoard(monkeypatch, fail, searches)

    coverage = board.scan("a", "b", "c", "d", "product lead")

    assert board.keyword_searches() == set(searches)
    assert coverage.status == "partial"
    assert _titles(coverage) == ["Product Lead"]


def test_phenom_html_known_match_may_come_from_any_term_search(monkeypatch):
    board = FakeBoard(
        monkeypatch,
        lambda offset, attempt: _search_page([LEAD, _other(1), _other(1)], total=3),
        {"BCG X founder": [_other(2)], "BCG X product lead": [LEAD]},
    )

    assert board.scan("founder", "product lead").status == "complete"


def test_phenom_html_bounds_long_detail_descriptions(monkeypatch):
    long_description = "<p>" + " ".join(f"sentence{index}" for index in range(1200)) + "</p>"

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        if "/job/" in url:
            return _detail_page(long_description)
        return _search_page([_job("58305", "BCG X Product Manager", "Ship products.")])

    monkeypatch.setattr(http, "fetch_text", fake_fetch_text)

    coverage = discover_phenom_html(_source(), ["product manager"], 5)

    candidate = coverage.candidates[0]
    assert candidate.description_truncated is True
    assert len(candidate.description) <= JD_DESCRIPTION_CHAR_BUDGET
    assert candidate.description.startswith("sentence0 sentence1")


def test_phenom_html_missing_payload_and_detail_failures_are_limitations(monkeypatch):
    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        if "/job/" in url:
            raise OSError("detail fetch failed")
        if _query(url).get("keywords") == ["BCG X product manager"]:
            return _search_page([_job("58305", "BCG X Product Manager", "Ship products.")])
        return "<html><body><p>No embedded search payload here.</p></body></html>"

    monkeypatch.setattr(http, "fetch_text", fake_fetch_text)

    coverage = discover_phenom_html(_source(), ["product manager", "founder"], 5)

    assert coverage.status == "partial"
    assert coverage.matched_jobs == 1
    assert coverage.direct_job_pages_opened == 0
    assert coverage.candidates[0].description == ""
    assert coverage.limitations == [
        "Phenom search payload for 'BCG X founder' was not found or not readable in the page HTML",
        "Phenom detail page errored for 1 of 1 matched roles",
    ]


def test_phenom_html_network_failure_returns_partial_without_candidates(monkeypatch):
    def raise_error(url: str, timeout_seconds: int) -> str:
        raise OSError("network down")

    monkeypatch.setattr(http, "fetch_text", raise_error)

    coverage = discover_source(_source(), ["product manager"], 5)

    assert coverage.status == "partial"
    assert coverage.candidates == []
    assert coverage.limitations == ["Errored Phenom searches: BCG X product manager"]


def test_phenom_search_payload_accepts_bare_eager_load_marker():
    html = '<script>window.__DATA__ = {"eagerLoadRefineSearch":{"hits":1,"totalHits":1,"data":{"jobs":[{"jobId":"1"}]}}};</script>'

    payload = extract_phenom_search_payload(html)

    assert payload is not None
    assert payload["data"]["jobs"] == [{"jobId": "1"}]
    assert extract_phenom_search_payload("<html></html>") is None


def test_phenom_url_builders_reuse_source_locale_path_and_query():
    assert (
        build_phenom_search_url("https://careers.bcg.com/global/en/search-results?keywords=BCG%20X&s=1", "BCG X CEO", 20)
        == "https://careers.bcg.com/global/en/search-results?keywords=BCG+X+CEO&from=20"
    )
    assert (
        build_phenom_search_url("https://jobs.example.com/en/search-results?size=50&locale=en", "", 500, 500)
        == "https://jobs.example.com/en/search-results?locale=en&size=500&from=500"
    )
    assert (
        build_phenom_job_url("https://careers.bcg.com/global/en/search-results?keywords=BCG%20X", "59145", "BCG X Global Product Marketing Manager")
        == "https://careers.bcg.com/global/en/job/59145/bcg-x-global-product-marketing-manager"
    )
    assert build_phenom_job_url("https://jobs.example.com/de/de/search-results", "7", "") == "https://jobs.example.com/de/de/job/7"


@pytest.mark.parametrize("swapped", [False, True])
@pytest.mark.parametrize(
    "shared",
    [
        {},
        {"reqId": "R"},
        {"jobSeqNo": "S"},
        # Neither row says which opening a row with only the job id belongs to.
        {"more_rows": [{"jobId": "7", "title": "Engineer", "location": "Unknown"}]},
    ],
    ids=["own-ids", "shared-requisition", "shared-sequence", "row-of-either-opening"],
)
def test_phenom_html_scope_and_term_of_different_openings_do_not_add_up(monkeypatch, tmp_path, shared, swapped):
    """Both openings have job id 7: one has the term, the other the scope, and neither has both."""
    more_rows = shared.get("more_rows", [])
    ids = {key: value for key, value in shared.items() if key != "more_rows"}
    rows = [
        _job("7", "Engineer", "Security services", **{"jobSeqNo": "S1", "reqId": "R1", **ids}),
        _job("7", "Engineer", "Payroll", location="Munich, Germany", **{"jobSeqNo": "S2", "reqId": "R2", **ids}),
        *more_rows,
    ]
    FakeBoard(monkeypatch, lambda offset, attempt: _search_page(rows[::-1] if swapped else rows, total=2))

    artifact = _run_with_track_rule(
        monkeypatch, tmp_path, "security", "security", url=UNSCOPED_SOURCE_URL + "?keywords=Germany"
    )

    assert artifact["sources"][0]["candidates"] == []
    assert artifact["sources"][0]["status"] == "complete"


@pytest.mark.parametrize("ids", [("S1", "S2"), (None, None)], ids=["other-sequence", "only-another-title"])
def test_phenom_html_other_opening_with_the_same_job_id_does_not_hide_an_omitted_match(monkeypatch, tmp_path, ids):
    """The short board shows two openings with job id 7, and the term search returns only one of them."""
    engineer, analyst = (
        {"jobId": "7", "jobSeqNo": sequence, "reqId": sequence and f"R-{sequence}", "title": title}
        for sequence, title in zip(ids, ["Security Engineer", "Security Analyst"])
    )
    FakeBoard(
        monkeypatch,
        lambda offset, attempt: _search_page([engineer, analyst, engineer], total=3),
        {"security": [analyst]},
    )

    artifact = _run_with_track_rule(monkeypatch, tmp_path, "security", "security", url=UNSCOPED_SOURCE_URL)

    source = artifact["sources"][0]
    assert [candidate["title"] for candidate in source["candidates"]] == ["Security Engineer", "Security Analyst"]
    assert source["limitations"] == ["Phenom term searches left out 1 matched roles the board listing showed"]
    assert complete_source_ids(artifact, {"bcg-x"}) == set()
    if ids[0]:
        assert source["enumerated_jobs"] == 2


@pytest.mark.parametrize("recovers", [True, False])
def test_phenom_html_empty_detail_page_is_read_again(monkeypatch, tmp_path, recovers):
    board = FakeBoard(monkeypatch, [LEAD])

    def fetch(url: str, timeout_seconds: int) -> str:
        page = board.fetch(url, timeout_seconds)
        if "/job/" not in url:
            return page
        return _detail_page("<p>Lead security.</p>") if recovers and len(board.details) == 2 else ""

    monkeypatch.setattr(http, "fetch_text", fetch)

    keep = "security" if recovers else "product lead"
    artifact = _run_with_track_rule(monkeypatch, tmp_path, keep, "product lead", "security", url=SCOPED_SOURCE_URL)

    source = artifact["sources"][0]
    assert [candidate["description"] for candidate in source["candidates"]] == ["Lead security." if recovers else ""]
    assert len(board.details) == 2
    assert complete_source_ids(artifact, {"bcg-x"}) == ({"bcg-x"} if recovers else set())
    assert source["limitations"] == ([] if recovers else ["Phenom detail page errored for 1 of 1 matched roles"])


def test_phenom_html_track_rules_see_a_term_that_only_the_description_names(monkeypatch, tmp_path):
    board = FakeBoard(monkeypatch, [LEAD])
    monkeypatch.setattr(
        http,
        "fetch_text",
        lambda url, timeout: _detail_page("Shape our security offer.") if "/job/" in url else board.fetch(url, timeout),
    )

    artifact = _run_with_track_rule(
        monkeypatch, tmp_path, "security", "product lead", "security", "founder", url=SCOPED_SOURCE_URL
    )

    candidates = artifact["sources"][0]["candidates"]
    assert [(candidate["title"], candidate["matched_terms"]) for candidate in candidates] == [
        ("Product Lead", ["product lead"])
    ]
    assert "founder" not in candidates[0]["notes"]


def test_phenom_html_detail_page_whose_embedded_description_is_only_markup_shows_its_text(monkeypatch):
    board = FakeBoard(monkeypatch, [LEAD])
    page = "<h1>Product Lead</h1>" + _detail_page("<p>&nbsp;</p>")
    monkeypatch.setattr(http, "fetch_text", lambda url, timeout: page if "/job/" in url else board.fetch(url, timeout))

    coverage = board.scan("product lead")

    assert coverage.status == "complete"
    assert "Product Lead" in coverage.candidates[0].description


def test_phenom_html_job_that_never_shows_a_title_is_still_a_lead(monkeypatch):
    """The term search returns it untitled as well, which can be the job the board showed."""
    untitled = {**LEAD, "title": ""}
    listing = lambda offset, attempt: _search_page([untitled], total=1)
    board = FakeBoard(monkeypatch, listing, {"BCG X roadmap": listing})

    coverage = board.scan("roadmap")

    assert [(candidate.title, candidate.posting_id) for candidate in coverage.candidates] == [("unknown", "7")]
    assert coverage.status == "partial"


def test_phenom_html_untitled_search_result_is_not_an_omitted_match(monkeypatch):
    board = FakeBoard(
        monkeypatch,
        lambda offset, attempt: _search_page([LEAD, _other(1), _other(1)], total=3),
        {"BCG X product lead": lambda offset, attempt: _search_page([{**LEAD, "title": ""}], total=1)},
    )

    coverage = board.scan("product lead")

    assert not any("left out" in limitation for limitation in coverage.limitations)
