"""Workday scans against a fake board that refuses some requests."""

from __future__ import annotations

from collections.abc import Callable
from email.message import Message
from urllib.error import HTTPError

import pytest

from discover import http
from discover.core import SourceConfig, discover_source
from discover.sources import workday


SOURCE = SourceConfig(
    source="Example Workday",
    url="https://example.wd1.myworkdayjobs.com/Example",
    discovery_mode="workday_api",
    last_checked=None,
    cadence_group="every_run",
)
TERMS = ["security engineer", "cryptography", "privacy"]
DETAIL = {"jobPostingInfo": {"jobDescription": "Build security tools."}}


def _refusal() -> HTTPError:
    headers = Message()
    headers["Cf-Mitigated"] = "challenge"
    return HTTPError(SOURCE.url, 429, "Too Many Requests", headers, None)


class FakeBoard:
    """Ranks fuzzily like Workday: every search returns the whole board, title matches first."""

    def __init__(
        self,
        size: int,
        refuse: Callable[[str, int, int], bool] = lambda query, offset, attempt: False,
        bad_page: dict | None = None,
    ):
        self.jobs = [{"title": f"Store Assistant {n}", "externalPath": f"/job/{n}"} for n in range(size)]
        self.jobs[-1] = {"title": "Security Engineer, Platform", "externalPath": "/job/match"}
        self.refuse = refuse
        self.bad_page = bad_page
        self.requests: list[tuple[str, int]] = []

    def post(self, url, payload, timeout_seconds, headers=None, **kwargs):
        key = (payload["searchText"], payload["offset"])
        self.requests.append(key)
        if self.refuse(*key, self.requests.count(key)):
            if self.bad_page is not None:
                return self.bad_page
            raise _refusal()
        offset = payload["offset"]
        jobs = self.jobs
        if payload["searchText"]:
            jobs = sorted(jobs, key=lambda job: payload["searchText"] not in job["title"].lower())
        # Workday reports the total on the first page only.
        return {"total": 0 if offset else len(self.jobs), "jobPostings": jobs[offset : offset + payload["limit"]]}


@pytest.fixture(autouse=True)
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record waits: 1 second after each refusal without a Retry-After, 30 for a pause."""
    recorded: list[float] = []
    monkeypatch.setattr(workday.time, "sleep", recorded.append)
    return recorded


def _discover(monkeypatch: pytest.MonkeyPatch, board: FakeBoard, terms: list[str] = TERMS):
    monkeypatch.setattr(http, "post_json", board.post)
    monkeypatch.setattr(http, "fetch_json", lambda *a, **k: DETAIL)
    return discover_source(SOURCE, terms, 5)


def _titles(coverage) -> list[str]:
    return [candidate.title for candidate in coverage.candidates]


def test_small_board_is_listed_once_instead_of_once_per_term(monkeypatch):
    board = FakeBoard(100)

    coverage = _discover(monkeypatch, board)

    assert coverage.status == "complete"
    assert board.requests == [("", offset) for offset in range(0, 100, 20)]
    assert coverage.enumerated_jobs == 100
    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.candidates[0].matched_terms == ["security engineer"]
    assert coverage.search_terms_tried == TERMS


def test_large_board_is_searched_per_term(monkeypatch):
    # 200 jobs are 10 pages, more than the 3 pages allowed for a single term.
    board = FakeBoard(200)

    coverage = _discover(monkeypatch, board, ["security engineer"])

    assert coverage.status == "complete"
    assert [query for query, _ in board.requests] == [""] + ["security engineer"] * 10
    assert _titles(coverage) == ["Security Engineer, Platform"]


def test_empty_board_answer_is_confirmed_by_term_searches(monkeypatch):
    requests: list[str] = []

    def post(url, payload, timeout_seconds, headers=None, **kwargs):
        requests.append(payload["searchText"])
        if not payload["searchText"]:
            return {"total": 0, "jobPostings": []}
        return {"total": 1, "jobPostings": [{"title": "Security Engineer, Platform", "externalPath": "/job/match"}]}

    monkeypatch.setattr(http, "post_json", post)
    monkeypatch.setattr(http, "fetch_json", lambda *a, **k: DETAIL)

    coverage = discover_source(SOURCE, TERMS, 5)

    assert requests == ["", *TERMS]
    assert _titles(coverage) == ["Security Engineer, Platform"]


def test_refused_page_is_retried_and_does_not_hide_later_pages(monkeypatch):
    board = FakeBoard(100, refuse=lambda query, offset, attempt: offset == 40 and attempt <= 3)

    coverage = _discover(monkeypatch, board)

    assert coverage.status == "complete"
    assert coverage.limitations == []
    assert coverage.enumerated_jobs == 100
    assert board.requests == [("", offset) for offset in (0, 20, 40, 40, 40, 60, 80, 40)]


@pytest.mark.parametrize(
    "bad_page", [{"unexpected": "schema"}, {"total": 0, "jobPostings": []}], ids=["malformed", "early_empty"]
)
def test_bad_page_mid_board_is_retried_and_does_not_hide_later_pages(monkeypatch, bad_page):
    board = FakeBoard(100, refuse=lambda query, offset, attempt: offset == 40 and attempt == 1, bad_page=bad_page)

    coverage = _discover(monkeypatch, board)

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 100


def test_missing_board_page_is_partial_with_cause_and_terms_recover_its_match(monkeypatch):
    # The only match is on the last board page, which stays refused.
    board = FakeBoard(100, refuse=lambda query, offset, attempt: query == "" and offset == 80)

    coverage = _discover(monkeypatch, board)

    assert coverage.status == "partial"
    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.limitations == [
        "Workday board listing is missing 1 page(s) (HTTP 429 bot-protection challenge)",
        "Workday search enumerated only part of the results: 'all jobs' 80 of 100 jobs",
    ]


def test_burst_of_refusals_pauses_once_then_finishes_the_board(monkeypatch, waits):
    # The first refused page gets three attempts, the ones after it a single probe.
    board = FakeBoard(
        180, refuse=lambda query, offset, attempt: 40 <= offset < 140 and attempt <= (3 if offset == 40 else 1)
    )

    coverage = _discover(monkeypatch, board)

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 180
    assert waits == [1] * 6 + [30]


def test_two_separate_bursts_each_get_a_pause(monkeypatch, waits):
    board = FakeBoard(
        400,
        refuse=lambda query, offset, attempt: (20 <= offset < 120 or 200 <= offset < 300)
        and attempt <= (3 if offset in (20, 200) else 1),
    )

    coverage = _discover(monkeypatch, board, [f"term {n}" for n in range(9)] + ["security engineer"])

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 400
    assert waits.count(30) == 2


def test_waits_are_limited_by_one_budget(monkeypatch, waits):
    # Five refused pages after every good one: each burst earns a pause until the budget is used up.
    board = FakeBoard(1000, refuse=lambda query, offset, attempt: query == "" and offset // 20 % 6 != 0)

    coverage = _discover(monkeypatch, board, [f"term {n}" for n in range(16)] + ["security engineer"])

    assert waits.count(30) == 3
    assert sum(waits) <= 120
    assert coverage.status == "partial"
    assert _titles(coverage) == ["Security Engineer, Platform"]


def test_two_timed_bursts_lose_no_matching_job(monkeypatch):
    """Two outages on a 1000-job board used to end the scan with 8 of 20 matching jobs."""
    clock = 0.0

    def wait(seconds: float) -> None:
        nonlocal clock
        clock += seconds

    def refused_during_outage(query: str, offset: int, attempt: int) -> bool:
        wait(0.3)
        return 3 <= clock < 18 or 50 <= clock < 65

    terms = [f"specialty {letter}" for letter in "abcdefghijklmnopqrst"]
    board = FakeBoard(1000, refuse=refused_during_outage)
    for term, position in zip(terms, range(200, 1000, 40)):
        board.jobs[position] = {"title": f"{term} engineer", "externalPath": f"/job/{position}"}
    monkeypatch.setattr(workday.time, "sleep", wait)

    coverage = _discover(monkeypatch, board, terms)

    assert len(coverage.candidates) == 20
    assert coverage.status == "complete"


def test_terms_recover_matches_after_deep_board_pages_stay_refused(monkeypatch):
    # The match is on the last page; every page from offset 200 on stays refused.
    board = FakeBoard(600, refuse=lambda query, offset, attempt: offset >= 200)

    coverage = _discover(monkeypatch, board, [f"term {n}" for n in range(11)] + ["security engineer"])

    assert coverage.status == "partial"
    assert _titles(coverage) == ["Security Engineer, Platform"]


def test_term_searches_take_turns_so_a_stop_leaves_no_term_behind(monkeypatch):
    # Too large to list whole; a stop during deep paging must not leave the last term unsearched.
    board = FakeBoard(1020, refuse=lambda query, offset, attempt: offset >= 200)
    terms = [f"term {n}" for n in range(9)] + ["security engineer"]

    coverage = _discover(monkeypatch, board, terms)

    assert board.requests[1:21] == [(term, offset) for offset in (0, 20) for term in terms]
    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.limitations == [
        "Errored terms: term 0, term 1, term 2, term 3, term 4 and 5 more (HTTP 429 bot-protection challenge)",
        "Workday search enumerated only part of the results: 'term 0' 200 of 1020 jobs, 'term 1' 200 of 1020 jobs, "
        "'term 2' 200 of 1020 jobs, 'term 3' 200 of 1020 jobs, 'term 4' 200 of 1020 jobs and 5 more",
    ]


def test_missing_board_does_not_pause(monkeypatch, waits):
    def post(url, payload, timeout_seconds, headers=None, **kwargs):
        raise HTTPError(url, 404, "Not Found", Message(), None)

    monkeypatch.setattr(http, "post_json", post)

    coverage = discover_source(SOURCE, TERMS, 5)

    assert coverage.status == "failed"
    assert coverage.limitations == ["Errored terms: security engineer, cryptography, privacy (HTTP 404)"]
    assert waits == []


def test_pages_are_followed_when_no_total_is_reported(monkeypatch):
    board = FakeBoard(50)

    def post(url, payload, timeout_seconds, headers=None, **kwargs):
        return board.post(url, payload, timeout_seconds) | {"total": 0}

    monkeypatch.setattr(http, "post_json", post)
    monkeypatch.setattr(http, "fetch_json", lambda *a, **k: DETAIL)

    coverage = discover_source(SOURCE, ["privacy", "security"], 5)

    assert coverage.enumerated_jobs == 50
    assert _titles(coverage) == ["Security Engineer, Platform"]


def test_host_that_ignores_the_offset_is_not_paged_to_the_end(monkeypatch):
    board = FakeBoard(400)

    def post(url, payload, timeout_seconds, headers=None, **kwargs):
        return board.post(url, payload | {"offset": 0}, timeout_seconds)

    monkeypatch.setattr(http, "post_json", post)
    terms = [f"term {n}" for n in range(10)]

    coverage = discover_source(SOURCE, terms, 5)

    assert coverage.status == "partial"
    assert len(board.requests) == 2 + len(terms)


def test_terms_recover_a_job_the_board_listing_left_out(monkeypatch):
    board = FakeBoard(45)

    def post(url, payload, timeout_seconds, headers=None, **kwargs):
        response = board.post(url, payload, timeout_seconds)
        if not payload["searchText"]:
            response["jobPostings"] = [job for job in response["jobPostings"] if job["externalPath"] != "/job/match"]
        return response

    monkeypatch.setattr(http, "post_json", post)
    monkeypatch.setattr(http, "fetch_json", lambda *a, **k: DETAIL)

    coverage = discover_source(SOURCE, TERMS, 5)

    assert coverage.status == "partial"
    assert _titles(coverage) == ["Security Engineer, Platform"]


def test_failed_job_detail_names_its_cause(monkeypatch):
    def refuse(*args, **kwargs):
        raise _refusal()

    monkeypatch.setattr(http, "post_json", FakeBoard(5).post)
    monkeypatch.setattr(http, "fetch_json", refuse)

    coverage = discover_source(SOURCE, TERMS, 5)

    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.limitations == [
        "Detail fetch failed for https://example.wd1.myworkdayjobs.com/Example/job/match: "
        "HTTP 429 bot-protection challenge"
    ]


def test_scattered_refusals_do_not_pause_or_stop_the_scan(monkeypatch, waits):
    board = FakeBoard(400, refuse=lambda query, offset, attempt: offset % 40 == 20 and attempt <= 3)

    coverage = _discover(monkeypatch, board, [f"term {n}" for n in range(9)] + ["security engineer"])

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 400
    assert waits == [1] * 30


@pytest.mark.parametrize(("size", "listed_whole"), [(1000, True), (1020, False)])
def test_board_is_listed_whole_up_to_fifty_pages(monkeypatch, size, listed_whole):
    # Both sizes fit within 3 pages for each of 20 terms, so only the fixed limit decides.
    board = FakeBoard(size)
    terms = [f"term {n}" for n in range(20)]

    _discover(monkeypatch, board, terms)

    assert {query for query, _ in board.requests} == ({""} if listed_whole else {"", *terms})


def test_refused_board_listing_falls_back_to_term_searches(monkeypatch):
    board = FakeBoard(20, refuse=lambda query, offset, attempt: query == "")

    coverage = _discover(monkeypatch, board)

    assert board.requests == [("", 0)] * 4 + [(term, 0) for term in TERMS]
    assert coverage.status == "complete"
    assert _titles(coverage) == ["Security Engineer, Platform"]


def test_refused_first_page_of_a_term_is_resumed_through_its_last_page(monkeypatch):
    # The board listing uses up its four attempts, the term its first probe.
    refused = {"": 4, "security engineer": 1}
    board = FakeBoard(100, refuse=lambda query, offset, attempt: offset == 0 and attempt <= refused[query])

    coverage = _discover(monkeypatch, board, ["security engineer"])

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 100
    assert _titles(coverage) == ["Security Engineer, Platform"]


def test_scan_stops_after_repeated_refusals_and_summarizes_unsearched_terms(monkeypatch, waits):
    board = FakeBoard(100, refuse=lambda query, offset, attempt: True)
    terms = [f"term {n}" for n in range(9)]

    coverage = _discover(monkeypatch, board, terms)

    assert len(board.requests) == 14
    assert waits.count(30) == 1
    assert coverage.status == "failed"
    assert coverage.search_terms_tried == terms[:8]
    assert coverage.limitations == [
        "Errored terms: term 0, term 1, term 2, term 3, term 4 and 3 more (HTTP 429 bot-protection challenge)",
        "Workday terms skipped because requests kept failing with HTTP 429 bot-protection challenge: term 8",
    ]
