"""Workday scans against a fake board that refuses some requests."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, replace
from email.message import Message
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError

import pytest

from discover import http, runner
from discover.core import SourceConfig, discover_source
from discover.track_filters import filter_coverage_for_track
from update_source_state import complete_source_ids


SOURCE = SourceConfig(
    source="Example Workday",
    url="https://example.wd1.myworkdayjobs.com/Example",
    discovery_mode="workday_api",
    last_checked=None,
    cadence_group="every_run",
)
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "sources" / "workday_api"
TERMS = ["security engineer", "cryptography", "privacy"]
DETAIL = {"jobPostingInfo": {"jobDescription": "Build security tools."}}


def _refusal(*, challenge=False) -> HTTPError:
    headers = Message()
    if challenge:
        headers["Cf-Mitigated"] = "challenge"
    return HTTPError(SOURCE.url, 429, "Too Many Requests", headers, None)


class FakeBoard:
    """Ranks fuzzily like Workday: every search returns the whole board, title matches first."""

    def __init__(
        self,
        size: int,
        refuse: Callable[[str, int, int], bool] = lambda query, offset, attempt: False,
        bad_page: dict | None = None,
        error: Exception | Callable[[int], Exception] | None = None,
    ):
        self.jobs = [{"title": f"Store Assistant {n}", "externalPath": f"/job/{n}"} for n in range(size)]
        self.jobs[-1] = {"title": "Security Engineer, Platform", "externalPath": "/job/match"}
        self.refuse = refuse
        self.bad_page = bad_page
        self.error = error
        self.requests: list[tuple[str, int]] = []

    def post(self, url, payload, timeout_seconds, headers=None, **kwargs):
        key = (payload["searchText"], payload["offset"])
        self.requests.append(key)
        if self.refuse(*key, self.requests.count(key)):
            if self.bad_page is not None:
                return self.bad_page
            if self.error is not None:
                raise self.error(payload["offset"]) if callable(self.error) else self.error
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
    monkeypatch.setattr(http.time, "sleep", recorded.append)
    monkeypatch.setattr(http.time, "time", lambda: 1000 + sum(recorded))
    monkeypatch.setattr(http.time, "monotonic", lambda: sum(recorded))
    monkeypatch.setattr("discover.pacing.random.uniform", lambda *a: 1.0)
    return recorded


def _discover(monkeypatch: pytest.MonkeyPatch, board: FakeBoard, terms: list[str] = TERMS):
    monkeypatch.setattr(http, "post_json", board.post)
    monkeypatch.setattr(http, "fetch_json", lambda *a, **k: DETAIL)
    return discover_source(SOURCE, terms, 5)


def _discover_transport(monkeypatch, post, terms=TERMS):
    def urlopen(request, timeout, context):
        payload = post(request.full_url, json.loads(request.data), timeout)
        response = BytesIO(json.dumps(payload).encode())
        response.headers = Message()
        return response

    monkeypatch.setattr(http, "urlopen", urlopen)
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
        "Workday board listing is missing 1 page(s) (HTTP 429)",
        "Workday search enumerated only part of the results: 'all jobs' 80 of 100 jobs",
    ]


def test_burst_of_refusals_pauses_once_then_finishes_the_board(monkeypatch, waits):
    # The first refused page gets three attempts, the ones after it a single probe.
    board = FakeBoard(
        180, refuse=lambda query, offset, attempt: 40 <= offset < 140 and attempt <= (3 if offset == 40 else 1)
    )

    coverage = _discover_transport(monkeypatch, board.post)

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 180
    assert max(waits) == pytest.approx(30)


def test_two_separate_bursts_each_get_a_pause(monkeypatch, waits):
    board = FakeBoard(
        400,
        refuse=lambda query, offset, attempt: (20 <= offset < 120 or 200 <= offset < 300)
        and attempt <= (3 if offset in (20, 200) else 1),
    )

    coverage = _discover_transport(monkeypatch, board.post, [f"term {n}" for n in range(9)] + ["security engineer"])

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 400
    assert sum(delay == pytest.approx(30) for delay in waits) == 2


def test_waits_are_limited_by_one_budget(monkeypatch, waits):
    # Five refused pages after every good one: each burst earns a pause until the budget is used up.
    board = FakeBoard(1000, refuse=lambda query, offset, attempt: query == "" and offset // 20 % 6 != 0)
    board.jobs[0], board.jobs[-1] = board.jobs[-1], board.jobs[0]

    coverage = _discover_transport(monkeypatch, board.post, [f"term {n}" for n in range(16)] + ["security engineer"])

    assert sum(delay >= 30 for delay in waits) <= 3
    assert sum(waits) <= 122  # Cooldown budget plus healthy spacing.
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
    monkeypatch.setattr(http.time, "sleep", wait)
    monkeypatch.setattr(http.time, "time", lambda: 1000 + clock)
    monkeypatch.setattr(http.time, "monotonic", lambda: clock)

    coverage = _discover_transport(monkeypatch, board.post, terms)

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
        "Errored terms: term 0, term 1, term 2, term 3, term 4 and 5 more (HTTP 429)",
        "Workday search enumerated only part of the results: 'term 0' 200 of 1020 jobs, 'term 1' 200 of 1020 jobs, "
        "'term 2' 200 of 1020 jobs, 'term 3' 200 of 1020 jobs, 'term 4' 200 of 1020 jobs and 5 more",
    ]


@pytest.mark.parametrize(
    "error",
    [HTTPError(SOURCE.url, 500, "Error", Message(), None), TimeoutError()],
    ids=["server_error", "timeout"],
)
def test_burst_of_other_errors_pauses_before_the_scan_goes_on(monkeypatch, waits, error):
    board = FakeBoard(180, refuse=lambda query, offset, attempt: 40 <= offset < 140 and attempt == 1, error=error)

    coverage = _discover_transport(monkeypatch, board.post)

    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.status == "complete"
    assert max(waits) == pytest.approx(30)


def test_pause_lasts_as_long_as_the_host_asks(monkeypatch, waits):
    headers = Message()
    headers["Retry-After"] = "45"
    # Four pages fail with another error; the fifth asks for 45 seconds.
    board = FakeBoard(
        180,
        refuse=lambda query, offset, attempt: 40 <= offset < 140 and attempt == 1,
        error=lambda offset: HTTPError(SOURCE.url, 429 if offset == 120 else 500, "Error", headers if offset == 120 else None, None),
    )

    coverage = _discover_transport(monkeypatch, board.post)

    assert max(waits) == pytest.approx(45)
    assert coverage.status == "complete"


def test_terms_get_all_attempts_after_a_board_listing_was_stopped(monkeypatch):
    board = FakeBoard(600, refuse=lambda query, offset, attempt: offset >= 200 or (query != "" and attempt == 1))

    coverage = _discover(monkeypatch, board, [f"term {n}" for n in range(11)] + ["security engineer"])

    assert _titles(coverage) == ["Security Engineer, Platform"]


@pytest.mark.parametrize(
    "bad_page",
    [{"total": 0, "jobPostings": []}, {"error": "unavailable"}, {"total": 0, "jobPostings": [None]}],
    ids=["empty", "error_object", "unreadable_row"],
)
def test_unusable_deep_pages_do_not_cost_a_request_each(monkeypatch, bad_page):
    # 2000 jobs are 100 pages; every term answers its first 10 pages only.
    board = FakeBoard(2000, refuse=lambda query, offset, attempt: offset >= 200, bad_page=bad_page)

    coverage = _discover(monkeypatch, board, [f"term {n}" for n in range(19)] + ["security engineer"])

    # Per term: 10 good pages, then twice 5 unusable ones, each tried again once.
    assert len(board.requests) == 1 + 20 * (10 + 2 * (5 + 5))
    assert max(board.requests.count(request) for request in board.requests) == 2
    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.status == "partial"


def test_one_bad_row_on_every_deep_page_hides_no_other_job(monkeypatch):
    # The board has no ranking to help: the match is in the middle of the last page.
    board = FakeBoard(2000)
    board.jobs[1990] = {"title": "Engineer", "externalPath": "/job/deep", "bulletFields": ["Cryptography"]}

    def post(url, payload, timeout_seconds, headers=None, **kwargs):
        page = board.post(url, payload, timeout_seconds)
        if payload["offset"] >= 100:
            page["jobPostings"][0] = None
        return page

    monkeypatch.setattr(http, "post_json", post)
    monkeypatch.setattr(http, "fetch_json", lambda *a, **k: DETAIL)

    coverage = discover_source(SOURCE, ["cryptography"] + [f"term {n}" for n in range(19)], 5)

    assert _titles(coverage) == ["Engineer"]
    assert coverage.status == "partial"
    # One term reads all 100 pages. The others rest once five pages bring nothing new, at most twice after page 5.
    assert len(board.requests) <= 1 + 2 * (100 + 19 * 15)


def test_rows_that_change_with_every_request_do_not_lift_the_request_limit(monkeypatch):
    board = FakeBoard(2000)

    def post(url, payload, timeout_seconds, headers=None, **kwargs):
        page = board.post(url, payload, timeout_seconds)
        if payload["offset"] >= 100:
            page["jobPostings"] = [job | {"postedOn": f"Request {len(board.requests)}"} for job in page["jobPostings"]]
            page["jobPostings"][0] = None
        return page

    monkeypatch.setattr(http, "post_json", post)
    monkeypatch.setattr(http, "fetch_json", lambda *a, **k: DETAIL)

    coverage = discover_source(SOURCE, [f"term {n}" for n in range(20)], 5)

    assert len(board.requests) <= 1 + 2 * (100 + 19 * 15)
    assert coverage.status == "partial"


def test_listing_goes_on_after_a_burst_of_unusable_pages(monkeypatch):
    board = FakeBoard(
        400,
        refuse=lambda query, offset, attempt: 100 <= offset < 200 and attempt == 1,
        bad_page={"error": "unavailable"},
    )

    coverage = _discover(monkeypatch, board, [f"term {n}" for n in range(9)] + ["security engineer"])

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 400


def test_lasting_bad_pages_do_not_hide_unread_pages(monkeypatch):
    # Five pages in a row stay unusable, also when they are tried again; the pages behind them are good.
    board = FakeBoard(400, refuse=lambda query, offset, attempt: 100 <= offset < 200, bad_page={"error": "unavailable"})

    coverage = _discover(monkeypatch, board, [f"term {n}" for n in range(9)] + ["security engineer"])

    assert coverage.enumerated_jobs == 300
    assert coverage.status == "partial"


def test_failed_pages_are_retried_before_the_scan_moves_deeper(monkeypatch):
    # Every later page is empty on its first try only.
    jobs = _jobs(*range(220))
    jobs[20] = MATCH

    def answer(term, offset, attempt):
        return {"total": 0 if offset else 220, "jobPostings": [] if offset and attempt == 1 else jobs[offset : offset + 20]}

    coverage, requests, _ = _discover_terms(monkeypatch, answer, ["security engineer"])

    offsets = [offset for _, offset in requests]
    assert offsets == [0, 20, 40, 60, 80, 100, 20, 40, 60, 80, 100, 120, 140, 160, 180, 200, 120, 140, 160, 180, 200]
    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.enumerated_jobs == 220
    assert coverage.status == "complete"


def test_lasting_bad_pages_do_not_use_up_the_retry_of_others(monkeypatch):
    # Pages 2 to 6 stay empty; pages 7 to 11 are empty once, and the match is on the first of those.
    jobs = _jobs(*range(400))
    jobs[120] = MATCH

    def answer(term, offset, attempt):
        empty = 20 <= offset < 120 or (120 <= offset < 220 and attempt == 1)
        return {"total": 0 if offset else 400, "jobPostings": [] if empty else jobs[offset : offset + 20]}

    coverage, requests, _ = _discover_terms(monkeypatch, answer, ["security engineer"])

    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.enumerated_jobs == 300
    assert coverage.status == "partial"
    assert max(requests.count(request) for request in requests) == 2


def test_refused_page_is_retried_behind_many_pages_with_a_bad_row(monkeypatch):
    # Pages 3 to 12 always hold one bad row; page 21 is refused once and holds the match.
    jobs = _jobs(*range(1000))
    jobs[405] = MATCH

    def answer(term, offset, attempt):
        if offset == 400 and attempt <= 3:
            raise _refusal()
        page = jobs[offset : offset + 20]
        if 40 <= offset < 240:
            page[0] = None
        return {"total": 0 if offset else 1000, "jobPostings": page}

    coverage, _, _ = _discover_terms(monkeypatch, answer, ["security engineer"])

    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.enumerated_jobs == 990
    assert coverage.status == "partial"


def test_scattered_unusable_pages_do_not_hide_later_pages(monkeypatch):
    # Every other page stays unusable: 24 of the 50 pages.
    board = FakeBoard(1000, refuse=lambda query, offset, attempt: offset and offset % 40 == 0, bad_page={"error": "x"})

    coverage = _discover(monkeypatch, board, [f"term {n}" for n in range(19)] + ["security engineer"])

    assert coverage.enumerated_jobs == 1000 - 24 * 20
    assert coverage.status == "partial"


def test_no_terms_is_a_complete_scan(monkeypatch):
    coverage = _discover(monkeypatch, FakeBoard(5), [])

    assert coverage.status == "complete"
    assert coverage.candidates == []


def test_no_requests_follow_a_cooldown_longer_than_the_budget(monkeypatch, waits):
    board = FakeBoard(100)

    def post(url, payload, timeout_seconds, headers=None, **kwargs):
        page = board.post(url, payload, timeout_seconds)
        if payload["offset"] == 40:
            headers = Message()
            headers["Retry-After"] = "3600"
            raise HTTPError(url, 429, "Too Many Requests", headers, None)
        return page

    coverage = _discover_transport(monkeypatch, post)

    assert board.requests == [("", 0), ("", 20), ("", 40)]
    assert sum(waits) == pytest.approx(0.2)
    assert coverage.status == "partial"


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
        raise _refusal(challenge=True)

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

    coverage = _discover_transport(monkeypatch, board.post, [f"term {n}" for n in range(9)] + ["security engineer"])

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 400
    assert max(waits) <= 16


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

    coverage = _discover_transport(monkeypatch, board.post, terms)

    assert len(board.requests) == 14
    assert max(waits) == pytest.approx(30)
    assert coverage.status == "failed"
    assert coverage.search_terms_tried == terms[:8]
    assert coverage.limitations == [
        "Errored terms: term 0, term 1, term 2, term 3, term 4 and 3 more (HTTP 429)",
        "Workday terms skipped because requests kept failing with HTTP 429: term 8",
    ]


DUPLICATE_ROWS = json.loads((FIXTURES / "duplicates.json").read_text())["jobPostings"]
MATCH = {"title": "Security Engineer, Platform", "externalPath": "/job/match"}


def _jobs(*numbers: int) -> list[dict]:
    return [{"title": f"Store Assistant {n}", "externalPath": f"/job/{n}"} for n in numbers]


def _discover_terms(monkeypatch, answer: Callable[[str, int, int], dict], terms: list[str]):
    """Scan a host whose board listing is empty, so only `answer(term, offset, attempt)` holds jobs.

    A page that names no total gets 0, as on the later pages of a real board.
    """
    requests: list[tuple[str, int]] = []
    details: list[str] = []

    def post(url, payload, timeout_seconds, headers=None, **kwargs):
        key = (payload["searchText"], payload["offset"])
        requests.append(key)
        page = answer(*key, requests.count(key)) if key[0] else {"jobPostings": []}
        return {"total": 0} | page

    def fetch_detail(url, timeout_seconds):
        details.append(url)
        return DETAIL

    monkeypatch.setattr(http, "post_json", post)
    monkeypatch.setattr(http, "fetch_json", fetch_detail)
    return discover_source(SOURCE, terms, 5), requests[1:], details


def _advances_last_checked(coverage) -> bool:
    return bool(complete_source_ids({"sources": [asdict(coverage) | {"source_id": "example"}]}, {"example"}))


@pytest.mark.parametrize("rows", [DUPLICATE_ROWS, DUPLICATE_ROWS[::-1]], ids=["match_last", "match_first"])
def test_any_row_of_a_repeated_job_can_hold_the_match(monkeypatch, rows):
    coverage, _, details = _discover_terms(
        monkeypatch, lambda term, offset, attempt: {"total": 2, "jobPostings": rows}, ["cryptography"]
    )

    assert [(job.title, job.matched_terms) for job in coverage.candidates] == [("Security Engineer", ["cryptography"])]
    assert coverage.enumerated_jobs == 1
    assert len(details) == 1
    assert coverage.limitations == [
        "Workday search enumerated only part of the results: 'cryptography' 1 of 2 jobs"
    ]


def test_row_from_a_later_term_can_hold_the_only_match(monkeypatch):
    rows = dict(zip(["privacy", "cryptography"], DUPLICATE_ROWS))

    coverage, _, details = _discover_terms(
        monkeypatch, lambda term, offset, attempt: {"total": 1, "jobPostings": [rows[term]]}, list(rows)
    )

    assert coverage.status == "complete"
    assert [job.matched_terms for job in coverage.candidates] == [["cryptography"]]
    assert coverage.enumerated_jobs == 1
    assert len(details) == 1


def test_matches_from_differing_rows_are_merged_into_one_job(monkeypatch):
    coverage, _, details = _discover_terms(
        monkeypatch,
        lambda term, offset, attempt: {"total": 2, "jobPostings": DUPLICATE_ROWS},
        ["cryptography", "security"],
    )

    assert [job.matched_terms for job in coverage.candidates] == [["cryptography", "security"]]
    assert len(details) == 1


def test_same_row_in_every_term_search_is_noted_once(monkeypatch):
    coverage, _, _ = _discover_terms(
        monkeypatch, lambda term, offset, attempt: {"total": 1, "jobPostings": [dict(MATCH)]}, ["privacy", "security"]
    )

    assert coverage.candidates[0].notes.count("Enumerated through Workday jobs API") == 1


BAD_ROWS = pytest.mark.parametrize(
    "bad_row",
    [
        None,
        {"title": "Broken", "externalPath": ["/job/x"]},
        {"title": 7, "externalPath": "/job/x"},
        {},
        {"title": " ", "externalPath": " "},
    ],
    ids=["null", "unhashable_path", "numeric_title", "empty", "blank"],
)


@BAD_ROWS
@pytest.mark.parametrize("total", [None, 0, 25], ids=["missing_total", "no_total", "total"])
def test_corrected_page_is_read_in_full_and_paging_continues(monkeypatch, bad_row, total):
    first_page = [*_jobs(*range(19)), MATCH]

    def answer(term, offset, attempt):
        if offset:
            return {"jobPostings": _jobs(*range(20, 25))}
        if attempt == 1:
            return {"total": total, "jobPostings": [*first_page[:12], bad_row, *first_page[13:]]}
        return {"total": total, "jobPostings": first_page}

    coverage, requests, _ = _discover_terms(monkeypatch, answer, ["security engineer"])

    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert requests == [("security engineer", 0), ("security engineer", 0), ("security engineer", 20)]
    assert coverage.enumerated_jobs == 25
    # A missing total cannot confirm that every job was listed.
    assert coverage.status == ("partial" if total is None else "complete")
    assert coverage.limitations == (["Workday reported no total for: security engineer"] if total is None else [])


@BAD_ROWS
def test_page_that_stays_malformed_is_partial_and_keeps_its_readable_matches(monkeypatch, bad_row):
    page = {"jobPostings": [*_jobs(*range(12)), bad_row, *_jobs(*range(13, 19)), MATCH]}

    coverage, _, _ = _discover_terms(monkeypatch, lambda term, offset, attempt: page, ["security engineer"])

    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.status == "partial"
    assert coverage.limitations == [
        "Errored terms: security engineer (page with unreadable job postings)"
    ]
    assert not _advances_last_checked(coverage)


INCOMPLETE_ROWS = pytest.mark.parametrize(
    "incomplete_row",
    [{}, {"title": " ", "externalPath": ""}, {"externalPath": "/job/match"}, {"title": "Security Engineer, Platform"}],
    ids=["empty", "blank", "no_title", "no_path"],
)


@INCOMPLETE_ROWS
def test_match_behind_an_incomplete_row_is_recovered_on_retry(monkeypatch, incomplete_row):
    coverage, requests, _ = _discover_terms(
        monkeypatch,
        lambda term, offset, attempt: {"total": 2, "jobPostings": [*_jobs(1), incomplete_row if attempt == 1 else MATCH | {"locationsText": "Berlin"}]},
        ["security engineer"],
    )

    assert requests == [("security engineer", 0)] * 2
    assert [(job.title, job.url) for job in coverage.candidates] == [
        ("Security Engineer, Platform", f"{SOURCE.url}/job/match")
    ]
    assert coverage.enumerated_jobs == 2
    assert coverage.status == "complete"


@INCOMPLETE_ROWS
def test_lasting_incomplete_row_does_not_advance_last_checked(monkeypatch, incomplete_row):
    coverage, _, _ = _discover_terms(
        monkeypatch,
        lambda term, offset, attempt: {"total": 2, "jobPostings": [*_jobs(1), incomplete_row]},
        ["security engineer"],
    )

    # A title is enough to report a match, though not to count the page as read.
    has_match = bool(incomplete_row.get("title", "").strip())
    assert _titles(coverage) == (["Security Engineer, Platform"] if has_match else [])
    assert coverage.status == ("partial" if has_match else "failed")
    assert not _advances_last_checked(coverage)


def test_incomplete_row_that_says_more_than_a_similar_job_keeps_its_match(monkeypatch):
    # Two openings share a title and location; only the one without a path matches, through its bullet fields.
    listed = {"title": "Engineer", "externalPath": "/job/1", "locationsText": "Berlin"}
    without_path = {"title": "Engineer", "locationsText": "Berlin", "bulletFields": ["Security Engineer"]}

    coverage, _, _ = _discover_terms(
        monkeypatch, lambda term, offset, attempt: {"total": 2, "jobPostings": [listed, without_path]}, ["security engineer"]
    )

    assert _titles(coverage) == ["Engineer"]
    assert coverage.status == "partial"


@pytest.mark.parametrize("searches_are_complete", [True, False])
def test_lasting_incomplete_row_on_the_board_needs_another_search(monkeypatch, searches_are_complete):
    def post(url, payload, timeout_seconds, headers=None, **kwargs):
        complete = payload["searchText"] and searches_are_complete
        return {"total": 2, "jobPostings": [*_jobs(1), MATCH if complete else {}]}

    monkeypatch.setattr(http, "post_json", post)
    monkeypatch.setattr(http, "fetch_json", lambda *a, **k: DETAIL)

    coverage = discover_source(SOURCE, TERMS, 5)

    assert _titles(coverage) == (["Security Engineer, Platform"] if searches_are_complete else [])
    assert _advances_last_checked(coverage) is searches_are_complete


def test_title_from_a_corrected_row_replaces_a_missing_one(monkeypatch):
    # The row without a title matches by itself, through its bullet fields.
    row = {"externalPath": "/job/match", "bulletFields": ["Security Engineer"]}

    coverage, _, _ = _discover_terms(
        monkeypatch,
        lambda term, offset, attempt: {"total": 1, "jobPostings": [row if attempt == 1 else row | MATCH]},
        ["security engineer"],
    )

    assert _titles(coverage) == ["Security Engineer, Platform"]


@pytest.mark.parametrize("total", [60, None], ids=["total", "no_total"])
@pytest.mark.parametrize("bad_row", [None, {}], ids=["null", "empty"])
def test_lasting_bad_row_on_the_first_page_does_not_hide_later_pages(monkeypatch, bad_row, total):
    jobs = [*_jobs(*range(59)), MATCH]
    jobs[3] = bad_row

    def answer(term, offset, attempt):
        return {"total": 0 if offset and total else total, "jobPostings": jobs[offset : offset + 20]}

    coverage, requests, _ = _discover_terms(monkeypatch, answer, ["security engineer"])

    assert [offset for _, offset in requests][:4] == [0, 0, 20, 40]
    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.enumerated_jobs == 59
    assert coverage.status == "partial"


@pytest.mark.parametrize("bad_row", [None, {}], ids=["null", "empty"])
@pytest.mark.parametrize("offset_with_bad_row", [0, 20], ids=["first_page", "last_page"])
def test_page_that_comes_back_empty_after_a_bad_row_is_not_read(monkeypatch, bad_row, offset_with_bad_row):
    # Without a total, an empty page usually means the end of the list.
    pages = {0: _jobs(*range(20)), 20: _jobs(20, 21)}
    pages[offset_with_bad_row][-1] = bad_row

    def answer(term, offset, attempt):
        return {"jobPostings": [] if offset == offset_with_bad_row and attempt == 2 else pages[offset]}

    coverage, _, _ = _discover_terms(monkeypatch, answer, ["security engineer"])

    assert coverage.status == "partial"
    assert coverage.limitations == ["Errored terms: security engineer (page came back empty on retry)"]
    assert not _advances_last_checked(coverage)


@pytest.mark.parametrize("total", [60, 0], ids=["total", "no_total"])
@pytest.mark.parametrize("retry", ["empty", "refused", "no_job_list"])
def test_failed_retry_of_a_first_page_with_a_bad_row_does_not_hide_later_pages(monkeypatch, retry, total):
    jobs = [*_jobs(*range(59)), MATCH]
    jobs[3] = None

    def answer(term, offset, attempt):
        if offset or attempt == 1:
            return {"total": 0 if offset else total, "jobPostings": jobs[offset : offset + 20]}
        if retry == "refused":
            raise _refusal()
        return {"jobPostings": []} if retry == "empty" else {"error": "x"}

    coverage, _, _ = _discover_terms(monkeypatch, answer, ["security engineer"])

    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.enumerated_jobs == 59
    assert coverage.status == "partial"


def test_host_that_ignores_the_offset_and_sends_bad_rows_once_is_not_paged_to_the_end(monkeypatch):
    jobs = _jobs(*range(20))

    def answer(term, offset, attempt):
        # The empty page only ends the test if paging does not end by itself.
        return {"jobPostings": [] if offset >= 2000 else [None, *jobs[1:]] if attempt == 1 else jobs}

    coverage, requests, _ = _discover_terms(monkeypatch, answer, ["security engineer"])

    assert [offset for _, offset in requests] == [0, 0, 20, 20]
    assert coverage.status == "partial"


@pytest.mark.parametrize("bad_rows", [[*_jobs(*range(19)), None], []], ids=["unreadable_row", "empty"])
def test_total_of_a_rejected_page_is_not_trusted(monkeypatch, bad_rows):
    jobs = [*_jobs(*range(39)), MATCH]

    def answer(term, offset, attempt):
        if not offset and attempt == 1:
            return {"total": 20, "jobPostings": bad_rows}
        return {"total": 0 if offset else 40, "jobPostings": jobs[offset : offset + 20]}

    coverage, _, _ = _discover_terms(monkeypatch, answer, ["security engineer"])

    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.status == "complete"


def test_page_that_only_starts_like_an_earlier_one_is_still_read(monkeypatch):
    pages = {0: _jobs(*range(20)), 20: [*_jobs(*range(10)), *_jobs(*range(20, 29)), MATCH], 40: _jobs(30)}

    coverage, _, _ = _discover_terms(
        monkeypatch, lambda term, offset, attempt: {"jobPostings": pages[offset]}, ["security engineer"]
    )

    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.enumerated_jobs == 31
    assert coverage.status == "complete"


@pytest.mark.parametrize("rotate", [0, 1], ids=["same_order", "new_order_each_time"])
def test_repeated_page_without_a_total_is_partial_and_ends(monkeypatch, rotate):
    jobs = _jobs(*range(20))

    def answer(term, offset, attempt):
        shift = rotate * (offset // 20 + attempt) % 20
        # The empty page only ends the test if paging does not end by itself.
        return {"jobPostings": jobs[shift:] + jobs[:shift] if offset < 400 else []}

    coverage, requests, _ = _discover_terms(monkeypatch, answer, ["security engineer"])

    assert [offset for _, offset in requests] == [0, 20, 20]
    assert coverage.status == "partial"
    assert coverage.limitations == ["Errored terms: security engineer (page repeated)"]
    assert not _advances_last_checked(coverage)


def test_short_last_page_of_known_jobs_completes_a_board_without_total(monkeypatch):
    pages = {0: [*_jobs(*range(19)), MATCH], 20: _jobs(3)}

    coverage, _, _ = _discover_terms(
        monkeypatch, lambda term, offset, attempt: {"jobPostings": pages[offset]}, ["security engineer"]
    )

    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.status == "complete"


def test_reordered_page_of_known_jobs_does_not_hide_later_pages(monkeypatch):
    pages = {0: _jobs(*range(20)), 20: _jobs(*reversed(range(20))), 40: [MATCH]}

    coverage, _, _ = _discover_terms(
        monkeypatch,
        lambda term, offset, attempt: {"total": 0 if offset else 41, "jobPostings": pages[offset]},
        ["security engineer"],
    )

    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.status == "partial"


def test_null_fields_do_not_make_a_page_malformed(monkeypatch):
    row = MATCH | {"locationsText": None, "postedOn": None, "bulletFields": None}

    coverage, _, _ = _discover_terms(
        monkeypatch, lambda term, offset, attempt: {"total": 1, "jobPostings": [row]}, ["security engineer"]
    )

    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.status == "complete"


def test_malformed_pages_do_not_end_the_scan_for_later_terms(monkeypatch):
    # The same bad row comes back in the board listing and in every search.
    def post(url, payload, timeout_seconds, headers=None, **kwargs):
        jobs = [MATCH] if payload["searchText"] == "security engineer" else _jobs(1)
        return {"total": 100, "jobPostings": [None, *jobs]}

    monkeypatch.setattr(http, "post_json", post)
    monkeypatch.setattr(http, "fetch_json", lambda *a, **k: DETAIL)

    coverage = discover_source(SOURCE, [f"term {n}" for n in range(9)] + ["security engineer"], 5)

    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.status == "partial"


@pytest.mark.parametrize(
    "page_between",
    [[*_jobs(*range(120, 139)), None], _jobs(*reversed(range(20)))],
    ids=["new_jobs_and_a_bad_row", "readable_page_of_known_jobs"],
)
def test_scan_goes_on_after_a_second_run_of_bad_pages(monkeypatch, page_between):
    # Pages 2 to 6 and 8 to 12 stay empty; only the page between them brings something.
    pages = {0: _jobs(*range(20)), 120: page_between, 240: [MATCH]}

    coverage, _, _ = _discover_terms(
        monkeypatch,
        lambda term, offset, attempt: {"total": 0 if offset else 241, "jobPostings": pages.get(offset, [])},
        ["security engineer"],
    )

    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.status == "partial"


def test_repeated_pages_do_not_end_the_scan_for_deeper_terms(monkeypatch):
    # Without totals, six terms repeat their only page; the last term still has pages to read.
    shallow = [f"term {n}" for n in range(6)]
    deep = {0: _jobs(*range(100, 120)), 20: _jobs(*range(120, 140)), 40: [MATCH]}

    def answer(term, offset, attempt):
        return {"jobPostings": deep[offset] if term == "security engineer" else _jobs(*range(20))}

    coverage, _, _ = _discover_terms(monkeypatch, answer, [*shallow, "security engineer"])

    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.status == "partial"


@pytest.mark.parametrize("rows", [[MATCH], [MATCH, None]], ids=["good_rows", "bad_row"])
@pytest.mark.parametrize("total", ["20", -1, True], ids=["text", "negative", "boolean"])
def test_page_with_an_invalid_total_is_partial_and_keeps_its_matches(monkeypatch, total, rows):
    coverage, requests, _ = _discover_terms(
        monkeypatch, lambda term, offset, attempt: {"total": total, "jobPostings": rows}, ["security engineer"]
    )

    assert requests == [("security engineer", 0)] * 2

    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.status == "partial"
    error = "page with unreadable job postings" if None in rows else "malformed listing response"
    assert coverage.limitations == [f"Errored terms: security engineer ({error})"]


# What a first page can say before its retry contradicts it: 19 jobs without a match, and no word of the later pages.
SHORT_RETRY = {"total": 0, "jobPostings": _jobs(*range(19))}


@pytest.mark.parametrize(
    ("first", "retry"),
    [
        ({"total": 60, "jobPostings": [*_jobs(*range(19)), {}]}, SHORT_RETRY),
        ({"total": 60, "jobPostings": []}, SHORT_RETRY),
        ({"total": 60, "jobPostings": []}, {"total": 0, "jobPostings": []}),
        ({"total": 60, "jobPostings": None}, SHORT_RETRY),
        ({"total": 60, "jobPostings": None}, {"total": 0, "jobPostings": []}),
        ({"total": "60", "jobPostings": _jobs(*range(20))}, SHORT_RETRY),
        ({"total": 0, "jobPostings": [*_jobs(*range(19)), {}]}, SHORT_RETRY),
        ({"total": 60, "jobPostings": [*_jobs(*range(19)), {}]}, {"total": 19, "jobPostings": _jobs(*range(19))}),
        ({"total": 60, "jobPostings": [*_jobs(*range(19)), {}]}, {"total": None, "jobPostings": _jobs(*range(19))}),
        ({"total": 0, "jobPostings": [*_jobs(*range(19)), {}]}, {"total": None, "jobPostings": _jobs(*range(19))}),
        ({"total": 60, "jobPostings": [*_jobs(*range(19)), {}]}, {"total": 0, "jobPostings": [None]}),
    ],
    ids=[
        "bad_row", "empty", "empty_twice", "no_job_list", "no_job_list_then_empty", "text_total", "full_page_without_total",
        "smaller_total", "missing_total", "full_page_then_missing_total", "second_bad_row",
    ],
)
def test_retry_that_shows_less_does_not_hide_the_pages_after_it(monkeypatch, first, retry):
    later = {20: [MATCH, *_jobs(*range(21, 40))], 40: _jobs(*range(40, 60))}

    def answer(term, offset, attempt):
        if offset:
            return {"jobPostings": later.get(offset, [])}
        return first if attempt == 1 else retry

    coverage, requests, _ = _discover_terms(monkeypatch, answer, ["security engineer"])

    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert [offset for _, offset in requests] in ([0, 0, 20, 40], [0, 0, 20, 40, 60])
    assert coverage.status == "partial"
    assert not _advances_last_checked(coverage)


def test_total_of_a_rejected_page_still_counts_when_a_later_page_is_short(monkeypatch):
    pages = {0: _jobs(*range(20)), 20: _jobs(*range(20, 39)), 40: [*_jobs(*range(40, 59)), MATCH]}

    def answer(term, offset, attempt):
        if not offset and attempt == 1:
            return {"total": 60, "jobPostings": [None, *pages[0][1:]]}
        return {"jobPostings": pages.get(offset, [])}

    coverage, _, _ = _discover_terms(monkeypatch, answer, ["security engineer"])

    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.status == "partial"
    assert coverage.limitations == [
        "Workday search enumerated only part of the results: 'security engineer' 59 of 60 jobs"
    ]


def test_pages_that_account_for_a_rejected_total_complete_the_search(monkeypatch):
    jobs = [*_jobs(*range(59)), MATCH]

    def answer(term, offset, attempt):
        if not offset and attempt == 1:
            return {"total": 60, "jobPostings": [None, *jobs[1:20]]}
        return {"jobPostings": jobs[offset : offset + 20]}

    coverage, requests, _ = _discover_terms(monkeypatch, answer, ["security engineer"])

    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert [offset for _, offset in requests] == [0, 0, 20, 40, 60]
    assert coverage.status == "complete"


def test_reordered_page_after_a_rejected_total_does_not_hide_later_pages(monkeypatch):
    pages = {0: _jobs(*range(20)), 20: _jobs(*reversed(range(20))), 40: [*_jobs(*range(40, 59)), MATCH]}

    def answer(term, offset, attempt):
        if not offset and attempt == 1:
            return {"total": 60, "jobPostings": [None, *pages[0][1:]]}
        return {"jobPostings": pages.get(offset, [])}

    coverage, _, _ = _discover_terms(monkeypatch, answer, ["security engineer"])

    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.status == "partial"


@pytest.mark.parametrize("bad_answer", [{"error": "x"}, {"total": None, "jobPostings": None}], ids=["error", "null_total"])
def test_page_that_answers_properly_after_one_without_a_job_list_can_be_the_end(monkeypatch, bad_answer):
    def answer(term, offset, attempt):
        return bad_answer if attempt == 1 else {"jobPostings": []}

    coverage, requests, _ = _discover_terms(monkeypatch, answer, ["security engineer"])

    assert [offset for _, offset in requests] == [0, 0]
    assert coverage.status == "complete"


def test_large_total_of_a_rejected_board_page_does_not_list_the_board_whole(monkeypatch):
    """The board first claims 2000 jobs, then 20; listing it whole would take 100 requests."""
    requests: list[tuple[str, int]] = []

    def post(url, payload, timeout_seconds, headers=None, **kwargs):
        key = (payload["searchText"], payload["offset"])
        requests.append(key)
        if key[0]:
            return {"total": 1, "jobPostings": [MATCH]}
        if requests.count(key) == 1:
            return {"total": 2000, "jobPostings": [*_jobs(*range(19)), None]}
        return {"total": 20, "jobPostings": _jobs(*range(20))}

    monkeypatch.setattr(http, "post_json", post)
    monkeypatch.setattr(http, "fetch_json", lambda *a, **k: DETAIL)

    coverage = discover_source(SOURCE, ["security engineer"], 5)

    assert requests == [("", 0), ("", 0), ("security engineer", 0)]
    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.status == "complete"


def test_total_below_the_rows_of_its_own_page_does_not_end_the_listing(monkeypatch):
    jobs = [*_jobs(*range(59)), MATCH]

    def answer(term, offset, attempt):
        if offset == 20 and attempt == 1:
            return {"jobPostings": None}
        return {"total": 20 if offset == 20 else 0, "jobPostings": jobs[offset : offset + 20]}

    coverage, _, _ = _discover_terms(monkeypatch, answer, ["security engineer"])

    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.enumerated_jobs == 60


def test_empty_answer_without_a_total_is_partial_and_not_a_crash(monkeypatch):
    coverage, requests, _ = _discover_terms(
        monkeypatch, lambda term, offset, attempt: {"total": None, "jobPostings": []}, ["security engineer"]
    )

    assert requests == [("security engineer", 0)]
    assert coverage.status == "partial"
    assert coverage.limitations == ["Workday reported no total for: security engineer"]


@pytest.mark.parametrize("reorder", [False, True], ids=["same_order", "reordered"])
def test_pages_after_a_repeated_page_are_read_once_its_retry_is_right(monkeypatch, reorder):
    jobs = [*_jobs(*range(45)), MATCH, *_jobs(*range(46, 60))]

    def answer(term, offset, attempt):
        if offset == 20 and attempt == 1:
            return {"jobPostings": jobs[19::-1] if reorder else jobs[:20]}
        return {"jobPostings": jobs[offset : offset + 20]}

    coverage, requests, _ = _discover_terms(monkeypatch, answer, ["security engineer"])

    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert [offset for _, offset in requests] == [0, 20, 20, 40, 60]
    assert coverage.status == "complete"


def test_reordered_page_below_a_rejected_total_is_retried(monkeypatch):
    jobs = [*_jobs(*range(30)), MATCH, *_jobs(*range(31, 100))]

    def answer(term, offset, attempt):
        if attempt == 1 and not offset:
            return {"total": 100, "jobPostings": [None, *jobs[1:20]]}
        if attempt == 1 and offset == 20:
            return {"jobPostings": jobs[19::-1]}
        return {"jobPostings": jobs[offset : offset + 20]}

    coverage, _, _ = _discover_terms(monkeypatch, answer, ["security engineer"])

    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.status == "complete"


def test_host_that_ignores_the_offset_is_not_paged_to_a_large_rejected_total(monkeypatch):
    jobs = _jobs(*range(20))

    def answer(term, offset, attempt):
        if not offset and attempt == 1:
            return {"total": 20000, "jobPostings": [None, *jobs[1:]]}
        # Never the same order twice, so that no page counts as an exact repeat.
        shift = offset and 1 + (offset // 20 + attempt) % 19
        return {"jobPostings": [*jobs[shift:], *jobs[:shift]]}

    coverage, requests, _ = _discover_terms(monkeypatch, answer, ["security engineer"])

    assert len(requests) <= 25
    assert coverage.status == "partial"


@pytest.mark.parametrize(
    ("later_offset", "later_total"), [(20, 100), (0, 0)], ids=["larger_total_later", "own_size_as_total"]
)
def test_answers_that_disagree_about_the_size_do_not_hide_later_pages(monkeypatch, later_offset, later_total):
    """Either a later rejected page reports more jobs, or the retry of a full page claims to be the whole list."""
    jobs = [*_jobs(*range(70)), MATCH, *_jobs(*range(71, 100))]

    def answer(term, offset, attempt):
        page = jobs[offset : offset + 20]
        if offset == later_offset and attempt == 1:
            return {"total": later_total, "jobPostings": [*page[:19], {}]}
        if later_offset:
            return {"total": 0 if offset else 40, "jobPostings": page}
        return {"jobPostings": page} if offset else {"total": 19, "jobPostings": page[:19]}

    coverage, _, _ = _discover_terms(monkeypatch, answer, ["security engineer"])

    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert (coverage.status, coverage.enumerated_jobs) == (("complete", 100) if later_offset else ("partial", 99))


def test_job_missing_from_a_shorter_retry_is_not_made_up_by_a_low_total(monkeypatch):
    """61 jobs, a first answer that says 60, and a retry that leaves the unreadable one out."""
    jobs = [*_jobs(*range(19)), MATCH, *_jobs(*range(20, 61))]

    def answer(term, offset, attempt):
        if offset:
            return {"jobPostings": jobs[offset : offset + 20]}
        return {"total": 60, "jobPostings": [*jobs[:19], {}]} if attempt == 1 else {"jobPostings": jobs[:19]}

    coverage, _, _ = _discover_terms(monkeypatch, answer, ["security engineer"])

    assert coverage.enumerated_jobs == 60
    assert coverage.status == "partial"


@pytest.mark.parametrize("total", [10**30, 10**9, float("inf")], ids=["huge", "billion", "infinite"])
@pytest.mark.parametrize("offset_with_total", [0, 20])
@pytest.mark.parametrize("bad_row", [True, False])
def test_absurd_total_does_not_lose_the_source(monkeypatch, total, offset_with_total, bad_row):
    jobs = [*_jobs(*range(59)), MATCH]

    def answer(term, offset, attempt):
        page = jobs[offset : offset + 20]
        if offset == offset_with_total and attempt == 1:
            return {"total": total, "jobPostings": [None, *page[1:]] if bad_row else page}
        return {"total": 0 if offset else 60, "jobPostings": page}

    coverage, requests, _ = _discover_terms(monkeypatch, answer, ["security engineer"])

    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 60
    assert len(requests) <= 5


def test_terms_recover_jobs_that_only_a_rejected_board_total_shows_missing(monkeypatch):
    """The board first says 60 jobs, then 40, and its last page repeats an earlier one."""
    jobs = _jobs(*range(40))
    attempts: list[tuple[str, int]] = []

    def post(url, payload, timeout_seconds, headers=None, **kwargs):
        key = (payload["searchText"], payload["offset"])
        attempts.append(key)
        if key[0]:
            return {"total": 1, "jobPostings": [MATCH]}
        if attempts == [("", 0)]:
            return {"total": 60, "jobPostings": [None, *jobs[1:20]]}
        offset = key[1] if key[1] < 40 else 20
        return {"total": 0 if key[1] else 40, "jobPostings": jobs[offset : offset + 20]}

    monkeypatch.setattr(http, "post_json", post)
    monkeypatch.setattr(http, "fetch_json", lambda *a, **k: {"jobPostingInfo": {}})

    coverage = discover_source(SOURCE, ["security engineer"], 5)

    assert ("security engineer", 0) in attempts
    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.status == "partial"


def test_shorter_retry_past_a_low_total_is_partial(monkeypatch):
    """The first page says 30 jobs; the second shows 20 rows, one unreadable, and 10 on its retry."""
    jobs = [*_jobs(*range(37)), MATCH, *_jobs(38, 39)]

    def answer(term, offset, attempt):
        page = jobs[offset : offset + 20]
        if offset == 20:
            page = [row if row is not MATCH else None for row in page] if attempt == 1 else page[:10]
        return {"total": 0 if offset else 30, "jobPostings": page}

    coverage, _, _ = _discover_terms(monkeypatch, answer, ["security engineer"])

    assert coverage.status == "partial"


@pytest.mark.parametrize("later_total", [60, 0, None], ids=["larger_total", "full_page_past_total", "no_later_total"])
def test_accepted_later_page_that_shows_more_jobs_leads_on(monkeypatch, later_total):
    jobs = [*_jobs(*range(59)), MATCH]
    first = 40 if later_total else 30
    coverage, _, _ = _discover_terms(
        monkeypatch,
        lambda term, offset, attempt: {"total": later_total if offset else first, "jobPostings": jobs[offset : offset + 20]},
        ["security engineer"],
    )

    assert _titles(coverage) == ["Security Engineer, Platform"]
    assert coverage.status == "complete"


@pytest.mark.parametrize("reorder", [False, True], ids=["same_order", "reordered"])
def test_page_that_repeats_past_a_low_total_is_partial(monkeypatch, reorder):
    """The board says 30 jobs but shows more, and its third page repeats the second."""
    jobs = [*_jobs(*range(59)), MATCH, *_jobs(*range(60, 80))]

    def answer(term, offset, attempt):
        start = 20 if offset == 40 else offset
        page = jobs[start : start + 20]
        return {"total": 0 if offset else 30, "jobPostings": page[::-1] if reorder and offset == 40 else page}

    coverage, _, _ = _discover_terms(monkeypatch, answer, ["security engineer"])

    assert coverage.status == "partial"


def _describe(text: str, **fields: object) -> Callable[..., dict]:
    return lambda *a, **k: {"jobPostingInfo": {"jobDescription": text, **fields}}


def _run_with_track_rule(
    monkeypatch, tmp_path, post, terms: list[str], keep: list[str], *, detail=_describe("Join the team.")
) -> dict:
    """Run discovery for a track that keeps only candidates whose text mentions one of ``keep``."""
    rule = {"id": "keep", "source_ids": ["example"], "keep_if_any_text_term": keep}
    (tmp_path / "demo").mkdir()
    (tmp_path / "demo" / "match_rules.json").write_text(
        json.dumps({"schema_version": 1, "track": "demo", "rules": [rule]})
    )
    monkeypatch.setattr(http, "post_json", post)
    monkeypatch.setattr(http, "fetch_json", detail)
    output = tmp_path / "artifact.json"
    runner.main(
        ["--track", "demo", "--today", "2026-12-27", "--output", str(output)],
        load_track_config_func=lambda track: ([replace(SOURCE, source_id="example")], terms, {}),
        filter_coverage_func=lambda track, coverage: filter_coverage_for_track(track, coverage, tmp_path),
    )
    return json.loads(output.read_text())


@pytest.mark.parametrize("terms", [["engineering"], ["privacy", "engineering"]], ids=["one_term", "later_term"])
def test_match_in_the_bullet_fields_reaches_the_track_rules(monkeypatch, tmp_path, terms):
    """Only the bullet fields say engineering, and a track rule reads none of them."""
    answer = json.loads((FIXTURES / "response.json").read_text())

    artifact = _run_with_track_rule(monkeypatch, tmp_path, lambda *a, **k: answer, terms, ["engineering"])

    assert [job["url"] for job in artifact["sources"][0]["candidates"]] == [f"{SOURCE.url}/job/123"]
    assert complete_source_ids(artifact, {"example"}) == {"example"}


@pytest.mark.parametrize("keep", ["san diego", "retail"])
def test_track_rules_see_every_matching_term_of_a_job_on_a_large_board(monkeypatch, tmp_path, keep):
    """The unfiltered first page and both term searches return the same row, and only its bullets name the terms."""
    board = FakeBoard(200)
    board.jobs[0] = {"title": "Team Leader", "externalPath": "/job/leader", "bulletFields": ["San Diego", "Retail"]}

    artifact = _run_with_track_rule(monkeypatch, tmp_path, board.post, ["retail", "san diego"], [keep])

    assert {query for query, _ in board.requests} == {"", "retail", "san diego"}
    candidates = artifact["sources"][0]["candidates"]
    assert [(job["title"], job["matched_terms"]) for job in candidates] == [("Team Leader", ["retail", "san diego"])]


def test_track_rules_do_not_keep_a_job_for_a_term_it_does_not_show(monkeypatch, tmp_path):
    """Every search returns the whole board, so being returned for a term says nothing about the job."""
    board = FakeBoard(200)

    artifact = _run_with_track_rule(
        monkeypatch, tmp_path, board.post, ["cryptography", "security engineer"], ["cryptography"]
    )

    assert artifact["sources"][0]["candidates"] == []


def test_track_rules_see_a_term_that_only_the_vacancy_text_names(monkeypatch, tmp_path):
    """Workday also searches the vacancy text, so a search can find a job for a term its listing row does not show."""
    board = FakeBoard(100)

    artifact = _run_with_track_rule(
        monkeypatch, tmp_path, board.post, TERMS, ["cryptography"], detail=_describe("<p>Build cryptography tools.</p>")
    )

    candidates = artifact["sources"][0]["candidates"]
    assert [(job["title"], job["matched_terms"]) for job in candidates] == [
        ("Security Engineer, Platform", ["security engineer"])
    ]
    assert "privacy" not in candidates[0]["notes"]


@pytest.mark.parametrize(("size", "kept"), [(200, ["Security Engineer, Platform"]), (100, [])], ids=["searched", "listed"])
def test_search_that_returned_a_job_counts_while_its_vacancy_text_is_refused(monkeypatch, tmp_path, size, kept):
    """Only the refused vacancy text could tell why the search returned the job. A listed board has no searches."""
    refused = lambda *a, **k: (_ for _ in ()).throw(_refusal())
    monkeypatch.setattr(http, "fetch_text", refused)

    artifact = _run_with_track_rule(
        monkeypatch, tmp_path, FakeBoard(size).post, ["cryptography", "security engineer"], ["cryptography"], detail=refused
    )

    assert [job["title"] for job in artifact["sources"][0]["candidates"]] == kept
    assert complete_source_ids(artifact, {"example"}) == set()


@pytest.mark.parametrize("size", [100, 200], ids=["listed", "searched"])
@pytest.mark.parametrize("keep", ["bengaluru", "pune", "india"])
def test_track_rules_see_the_places_that_only_the_job_page_names(monkeypatch, tmp_path, size, keep):
    """The row of a job in several places only counts them."""
    board = FakeBoard(size)
    board.jobs[-1]["locationsText"] = "2 Locations"
    detail = _describe(
        "Join the team.", location="Bengaluru", additionalLocations=["Pune"], country={"descriptor": "India", "id": "c4f78be1"}
    )

    terms = ["security engineer", keep, "c4"]
    artifact = _run_with_track_rule(monkeypatch, tmp_path, board.post, terms, [keep], detail=detail)

    candidates = artifact["sources"][0]["candidates"]
    assert [job["title"] for job in candidates] == ["Security Engineer, Platform"]
    assert "c4" not in candidates[0]["notes"]


@pytest.mark.parametrize("description", ["", None, ["text"]], ids=["empty", "missing", "not_text"])
def test_job_page_without_vacancy_text_is_partial(monkeypatch, tmp_path, description):
    monkeypatch.setattr(http, "fetch_text", lambda *a, **k: "")

    artifact = _run_with_track_rule(
        monkeypatch, tmp_path, FakeBoard(100).post, TERMS, ["security"], detail=_describe(description)
    )

    assert [job["title"] for job in artifact["sources"][0]["candidates"]] == ["Security Engineer, Platform"]
    assert artifact["sources"][0]["status"] == "partial"


@pytest.mark.parametrize("detail_blocked", [False, True])
def test_enumeration_finishes_independently_of_details(monkeypatch, detail_blocked):
    board = FakeBoard(60)
    monkeypatch.setattr(http, "post_json", board.post)
    monkeypatch.setattr(http, "fetch_json", lambda *a, **k: DETAIL)
    if detail_blocked:
        monkeypatch.setattr(http, "fetch_json", lambda *a, **k: (_ for _ in ()).throw(_refusal()))

    coverage = discover_source(SOURCE, TERMS, 5)

    assert asdict(coverage)["enumeration"] == [{"query": "", "outcome": "exhausted", "pending": []}]
    assert coverage.status == ("partial" if detail_blocked else "complete")
    assert _titles(coverage) == ["Security Engineer, Platform"]


def test_missing_middle_page_remains_pending_with_successful_details(monkeypatch):
    board = FakeBoard(60, refuse=lambda query, offset, attempt: offset == 20,
                      error=TimeoutError())

    coverage = _discover(monkeypatch, board)

    assert asdict(coverage)["enumeration"] == [{"query": "", "outcome": "missing_page", "pending": [20]}]
    assert coverage.status == "partial"
    assert coverage.direct_job_pages_opened == 1
    assert _titles(coverage) == ["Security Engineer, Platform"]


def test_stable_board_head_does_not_report_drift_after_resume(tmp_path, monkeypatch):
    from discover.sources import workday

    board = FakeBoard(40)
    monkeypatch.setattr(workday, "WORKDAY_LISTING_REQUEST_LIMIT", 1)

    def transport(request, timeout, context):
        if request.data:
            page = board.post(request.full_url, json.loads(request.data), timeout)
        else:
            page = DETAIL
        response = BytesIO(json.dumps(page).encode())
        response.headers = Message()
        return response

    monkeypatch.setattr(http, "urlopen", transport)
    monkeypatch.setattr(http, "ssl_context", lambda: None)

    def run():
        runner.main(
            ["--track", "test", "--today", "2026-12-30", "--runtime-dir", str(tmp_path / "state"),
             "--output", str(tmp_path / "dated.json"), "--latest-output", str(tmp_path / "latest.json")],
            load_track_config_func=lambda _: ([SOURCE], TERMS, {}),
            filter_coverage_func=lambda _, coverage: coverage,
        )
        return json.loads((tmp_path / "latest.json").read_text())["sources"][0]

    assert run()["status"] == "partial"
    monkeypatch.setattr(workday, "WORKDAY_LISTING_REQUEST_LIMIT", 4)
    resumed = run()
    assert resumed["enumeration"] == [{"query": "", "outcome": "exhausted", "pending": []}]
    assert resumed["enumerated_jobs"] == 40
    assert resumed["status"] == "complete"


def test_workday_reaches_late_board_page_without_replaying_unobserved_prefix(tmp_path, monkeypatch, waits):
    board = FakeBoard(240)
    requests = []
    terms = [*TERMS, "hardware designer", "network developer"]

    def transport(request, timeout, context):
        payload = json.loads(request.data)
        assert not payload["searchText"]  # The board qualifies for whole-board scans.
        requests.append(payload["offset"])
        if len(requests) == 7:
            headers = Message()
            headers["Retry-After"] = "180"
            raise HTTPError(request.full_url, 429, "Rate limited", headers, None)
        response = BytesIO(json.dumps(board.post(request.full_url, payload, timeout)).encode())
        response.headers = Message()
        return response

    monkeypatch.setattr(http, "urlopen", transport)
    monkeypatch.setattr(http, "ssl_context", lambda: None)
    monkeypatch.setattr(http, "fetch_json", lambda *a, **k: DETAIL)

    def run():
        requests.clear()
        waits.append(300)
        runner.main(
            ["--track", "test", "--today", "2026-12-30", "--runtime-dir", str(tmp_path / "state"),
             "--output", str(tmp_path / "dated.json"), "--latest-output", str(tmp_path / "latest.json")],
            load_track_config_func=lambda _: ([SOURCE], terms, {}),
            filter_coverage_func=lambda _, coverage: coverage,
        )
        return json.loads((tmp_path / "latest.json").read_text())["sources"][0]

    for _ in range(3):
        snapshot = run()
        assert snapshot["status"] == "partial"
        assert snapshot["enumerated_jobs"] == 120
        if snapshot["candidates"]:
            break
    assert [job["title"] for job in snapshot["candidates"]] == ["Security Engineer, Platform"]
    assert 220 in requests[:6]
    assert 80 in snapshot["enumeration"][0]["pending"]
