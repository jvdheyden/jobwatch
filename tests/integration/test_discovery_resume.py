"""Continuation under a fixed listing ceiling across isolated discovery invocations."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from discover.core import EnumerationOutcome, SourceConfig, failed_coverage
from discover.progress import MAX_AGE, Progress


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
WORKER = r"""
import json
import sys
from email.message import Message
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from discover import http, runner
from discover.core import SourceConfig
from discover.sources import eightfold

root, mode, board, cap, fail, timebase = sys.argv[1:]
root = Path(root)
board = json.loads(board)
mode_name = "infineon_api" if mode == "infineon" else "eightfold_api"
source = SourceConfig("Example", "https://jobs.example.test/careers", mode_name, None,
                      "every_3_runs", source_id="example")
eightfold.EIGHTFOLD_MAX_PAGES = eightfold.INFINEON_MAX_PAGES = int(cap)
elapsed = 0.0
requests = []

def sleep(seconds):
    global elapsed
    elapsed += seconds

http.time.sleep = sleep
http.time.time = lambda: int(timebase) + elapsed
http.time.monotonic = lambda: elapsed

def transport(request, **kwargs):
    parsed = urlsplit(request.full_url)
    response = BytesIO(b"<p>Design and test engineering systems.</p>")
    if parsed.path.endswith("/search"):
        start = int(parse_qs(parsed.query)["start"][0])
        requests.append(start)
        count = len(board)
        positions = [{"id": job, "name": f"Engineer {job}", "positionUrl": f"/job/{job}"}
                     for job in board[start:start + 1]]
        if start == int(fail):
            count, positions = 0, []
        response = BytesIO(json.dumps({"data": {"count": count, "positions": positions}}).encode())
    response.headers = Message()
    return response

http.urlopen = transport
http.ssl_context = lambda: None

def write_output(path, data):
    if mode == "killed" and path.name == "latest.json":
        import os
        os._exit(23)
    path.write_text(data)

runner.write_output_text = write_output
args = ["--track", "test", "--today", "2026-12-30", "--output", str(root / "dated.json"),
        "--latest-output", str(root / "latest.json")]
if mode != "baseline":
    args += ["--runtime-dir", str(root / "state")]
result = runner.main(args, load_track_config_func=lambda _: ([source], ["engineer"], {}),
                     filter_coverage_func=lambda _, coverage: coverage)
print(json.dumps(requests))
raise SystemExit(result)
"""


def run_board(root, mode, board, cap=6, fail=-1):
    env = os.environ | {"PYTHONPATH": str(SCRIPTS), "JOB_AGENT_ROOT": str(root)}
    stamp = root / "test-clock"
    now = int(stamp.read_text()) + 60 if stamp.exists() else 1800000000
    stamp.write_text(str(now))
    process = subprocess.run(
        [sys.executable, "-c", WORKER, str(root), mode, json.dumps(board), str(cap), str(fail), str(now)],
        env=env, text=True, capture_output=True, timeout=10,
    )
    if mode == "killed":
        assert process.returncode == 23, process.stderr
        return None, []
    assert process.returncode == 0, process.stderr
    return json.loads((root / "latest.json").read_text()), json.loads(process.stdout)


def ids(artifact):
    return {candidate["posting_id"] for candidate in artifact["sources"][0]["candidates"]}


@pytest.mark.parametrize("mode", ["eightfold", "infineon"])
def test_restart_refreshes_head_and_finds_late_jobs_under_same_cap(tmp_path, mode):
    board = list(range(1, 11))
    first, first_requests = run_board(tmp_path, mode, board)
    assert first_requests == [0, 1, 2, 3, 4, 5]
    assert ids(first) == {"1", "2", "3", "4", "5", "6"}
    assert first["http_requests"] == 12
    assert first["http_wait_seconds"] == pytest.approx(1.1)

    # Same count, a new head, removal and a reorder at the saved boundary.
    board = [99, 2, 3, 4, 6, 5, 7, 8, 9, 10]
    baseline, baseline_requests = run_board(tmp_path, "baseline", board)
    assert baseline_requests == first_requests
    assert ids(baseline) == {"99", "2", "3", "4", "5", "6"}

    recovered, requests = run_board(tmp_path, mode, board)
    assert requests == [0, 5, 4, 6, 7, 8]
    assert ids(recovered) == {"99", "5", "6", "7", "8", "9"}
    assert recovered["http_requests"] == baseline["http_requests"] == 12
    assert recovered["http_wait_seconds"] == baseline["http_wait_seconds"] == pytest.approx(1.1)
    assert recovered["sources"][0]["status"] == "partial"
    assert recovered["sources"][0]["enumerated_jobs"] == 6
    assert "moved at the saved boundary" in " ".join(recovered["sources"][0]["limitations"])

    reconciled, _ = run_board(tmp_path, mode, board, cap=12)
    # This first wider run can still use a continuation hint and remains partial.
    if reconciled["sources"][0]["status"] == "partial":
        reconciled, _ = run_board(tmp_path, mode, board, cap=12)
    assert ids(reconciled) == {"99", "2", "3", "4", "5", "6", "7", "8", "9", "10"}
    assert reconciled["sources"][0]["enumeration"] == [{"query": "engineer", "outcome": "exhausted", "pending": []}]


def test_empty_middle_page_stays_outstanding_and_is_retried(tmp_path):
    board = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
    first, requests = run_board(tmp_path, "eightfold", board, fail=3)
    assert requests == [0, 1, 2, 3]
    assert ids(first) == {"1", "2", "3"}
    assert first["sources"][0]["enumeration"] == [{"query": "engineer", "outcome": "unverified", "pending": [3]}]
    recovered, requests = run_board(tmp_path, "eightfold", board)
    assert 3 in requests
    assert {"1", "4", "7"} <= ids(recovered)


def test_kill_before_latest_publication_replays_uncommitted_pages(tmp_path):
    board = list(range(1, 11))
    run_board(tmp_path, "killed", board)
    assert not (tmp_path / "latest.json").exists()
    record = json.loads(next(path for path in (tmp_path / "state" / "progress").glob("*/*.json")
                             if path.name != "publication.json").read_text())
    assert record["staged"] and not record["published"]
    recovered, requests = run_board(tmp_path, "eightfold", board)
    assert requests == [0, 1, 2, 3, 4, 5]
    assert ids(recovered) == {"1", "2", "3", "4", "5", "6"}


def test_late_writer_and_incompatible_or_expired_progress(tmp_path):
    now = 1000000
    source = SourceConfig("Example", "https://example.test", "eightfold_api", None, "every_run")

    def progress(terms=None, rules=b""):
        return Progress(tmp_path, "test", source, terms or ["engineer"], rules, wall=lambda: now)

    older = progress()
    older.observe("engineer", 0, 1, ["a"], 5)
    newer = progress()
    newer.observe("engineer", 3, 4, ["d"], 5)
    newer.finish("engineer", EnumerationOutcome.INTERRUPTED, [4])
    newer.publish()
    older.finish("engineer", EnumerationOutcome.EXHAUSTED, [])
    older.publish()
    unrelated = progress()
    unrelated.finish("other query", EnumerationOutcome.SKIPPED, [0])
    unrelated.publish()
    assert progress().hint("engineer").next_position == 4
    now += MAX_AGE + 1
    assert progress().hint("engineer") is None
    newer = progress()
    newer.observe("engineer", 0, 1, ["a"], 5)
    newer.finish("engineer", EnumerationOutcome.INTERRUPTED, [1])
    newer.publish()
    assert progress(rules=b'{"changed": true}').hint("engineer") is None
    assert progress(["new term"]).hint("engineer") is None


@pytest.mark.parametrize("strategy", ["workday_board", "workday_term", "rheinmetall"])
def test_numbered_and_workday_offsets_refresh_head_and_continue(tmp_path, monkeypatch, strategy):
    from email.message import Message
    from io import BytesIO
    from urllib.parse import parse_qs, urlsplit

    from discover import http, runner
    from discover.sources import rheinmetall, workday

    cards = list(range(1, 11))
    calls = []
    mode = "rheinmetall_html" if strategy == "rheinmetall" else "workday_api"
    source = SourceConfig("Example", "https://example.wd1.myworkdayjobs.com/Example", mode, None, "every_run")
    monkeypatch.setattr(workday, "WORKDAY_RESULTS_PAGE_SIZE", 1)
    monkeypatch.setattr(workday, "WORKDAY_BOARD_PAGES_PER_TERM", 3 if strategy == "workday_term" else 20)
    monkeypatch.setattr(workday, "WORKDAY_LISTING_REQUEST_LIMIT", 7 if strategy == "workday_term" else 6)
    monkeypatch.setattr(rheinmetall, "MAX_RHEINMETALL_PAGES", 6)

    def transport(request, **kwargs):
        parsed = urlsplit(request.full_url)
        if request.data:
            post = json.loads(request.data)
            position = post["offset"]
            calls.append(position)
            data = {"total": len(cards) if not position else 0,
                    "jobPostings": [{"title": f"Engineer {cards[position]}", "externalPath": f"/job/{cards[position]}"}]}
            body = json.dumps(data)
        elif parsed.path.startswith("/wday/"):
            body = '{"jobPostingInfo":{"jobDescription":"<p>Build tools.</p>"}}'
        elif "/job/" in parsed.path:
            body = "<p>Build tools.</p>"
        else:
            position = int(parse_qs(parsed.query).get("page", ["1"])[0]) - 1
            calls.append(position)
            body = (
                '<div class="flex gap-0.5 group">'
                f'<a href="/de/job/vacancy/{cards[position]}" class="print-avoid-page-break flex-grow pr-8">'
                f'<div class="text-sm font-bold md:text-xl mb-2">Engineer {cards[position]}</div></a></div>'
                '<a class="cursor-pointer inline-flex">10</a>'
            )
        reply = BytesIO(body.encode())
        reply.headers = Message()
        return reply

    monkeypatch.setattr(http, "urlopen", transport)
    monkeypatch.setattr(http, "ssl_context", lambda: None)
    time = [1800000000.0]
    monkeypatch.setattr(http.time, "time", lambda: time[0])
    monkeypatch.setattr(http.time, "sleep", lambda wait: time.__setitem__(0, time[0] + wait))

    def run():
        runner.main(
            ["--track", "test", "--today", "2026-12-30", "--runtime-dir", str(tmp_path / "state"),
             "--output", str(tmp_path / "dated.json"), "--latest-output", str(tmp_path / "latest.json")],
            load_track_config_func=lambda _: ([source], ["engineer"], {}),
            filter_coverage_func=lambda _, coverage: coverage,
        )
        return json.loads((tmp_path / "latest.json").read_text())["sources"][0]

    first = run()
    probe = [0] if strategy == "workday_term" else []
    assert calls == probe + list(range(6))
    assert {candidate["url"].rsplit("/", 1)[-1] for candidate in first["candidates"]} == set("123456")
    assert first["status"] == "partial"
    calls.clear()
    cards[0] = 99
    recovered = run()
    assert calls == probe + [0, 5, 6, 7, 8, 9]
    assert {candidate["url"].rsplit("/", 1)[-1] for candidate in recovered["candidates"]} == {
        "99", "6", "7", "8", "9", "10",
    }
    assert recovered["status"] == "partial"
    assert recovered["enumerated_jobs"] == 6


@pytest.mark.parametrize(("mode", "host", "code", "first_outcome"), [
    ("infineon_api", "jobs.example.test", 429, "missing_page"),
    ("infineon_api", "jobs.example.test", 503, "interrupted"),
    ("eightfold_api", "apply.careers.microsoft.com", 503, "interrupted"),
    ("eightfold_api", "jobs.example.test", 429, "interrupted"),
])
def test_suspended_terms_are_prioritized_on_restart_without_stalling_another_host(
    tmp_path, monkeypatch, mode, host, code, first_outcome,
):
    from email.message import Message
    from io import BytesIO
    from urllib.error import HTTPError
    from urllib.parse import parse_qs, urlsplit

    from discover import http, runner

    source = SourceConfig("Example", f"https://{host}/careers", mode, None, "every_run")
    other = SourceConfig("Other", "https://other.example.test/board", "html", None, "every_run")
    calls = []
    now = [1800000000.0]
    throttled = True

    def transport(request, **kwargs):
        parsed = urlsplit(request.full_url)
        headers = Message()
        if parsed.path.endswith("/search"):
            term = parse_qs(parsed.query)["query"][0]
            calls.append(term)
            if throttled:
                headers["Retry-After"] = "360"
                raise HTTPError(request.full_url, code, "Try later", headers, None)
            text = '{"data":{"count":0,"positions":[]}}'
        else:
            calls.append(parsed.netloc)
            text = '<a href="/jobs/9">Engineer</a>'
        response = BytesIO(text.encode())
        response.headers = headers
        return response

    monkeypatch.setattr(http, "urlopen", transport)
    monkeypatch.setattr(http, "ssl_context", lambda: None)
    monkeypatch.setattr(http.time, "time", lambda: now[0])
    monkeypatch.setattr(http.time, "sleep", lambda wait: now.__setitem__(0, now[0] + wait))

    def run():
        runner.main(
            ["--track", "test", "--today", "2026-12-30", "--runtime-dir", str(tmp_path / "state"),
             "--output", str(tmp_path / "dated.json"), "--latest-output", str(tmp_path / "latest.json")],
            load_track_config_func=lambda _: ([source, other], ["engineer", "developer", "designer"], {}),
            filter_coverage_func=lambda _, coverage: coverage,
        )
        return json.loads((tmp_path / "latest.json").read_text())["sources"]

    first, healthy = run()
    assert calls[0] == "engineer"
    assert calls[1:] == ["other.example.test"] * 2
    assert healthy["candidates"][0]["url"] == "https://other.example.test/jobs/9"
    assert first["search_terms_tried"] == ["engineer"]
    assert [query["outcome"] for query in first["enumeration"]] == [first_outcome, "skipped", "skipped"]

    calls.clear()
    run()
    assert calls == ["other.example.test"] * 2
    calls.clear()
    now[0] += 360
    throttled = False
    run()
    # The second run was suspended before any listing call. Preserve the still-starved terms first.
    assert calls[:3] == ["developer", "designer", "engineer"]


@pytest.mark.parametrize("flag", [[], ["--plan-only"], ["--list-sources"]])
def test_maintenance_and_planning_leave_runtime_state_untouched(tmp_path, monkeypatch, flag):
    from discover import runner

    monkeypatch.setenv("JOB_AGENT_ROOT", str(tmp_path))
    source = SourceConfig("Example", "https://jobs.example.test", "infineon_api", None, "every_run")
    if flag:
        args = [*flag, "--runtime-dir", str(tmp_path / "artifacts" / "discovery-state")]
    else:
        args = ["--output", str(tmp_path / "diagnostic.json")]
    runner.main(
        args, load_track_config_func=lambda _: ([source], ["engineer"], {}),
        discover_source_func=lambda *args: failed_coverage(source, ["engineer"], "fixture listing unavailable"),
    )
    assert not (tmp_path / "artifacts").exists()


def test_duplicate_overlap_cannot_complete_or_discard_late_jobs(tmp_path):
    run_board(tmp_path, "eightfold", list(range(1, 11)))
    duplicate_at_boundary = [99, 2, 3, 4, 5, 99, 7, 8, 9, 10]
    snapshot, calls = run_board(tmp_path, "eightfold", duplicate_at_boundary)
    assert calls == [0, 5, 4, 6, 7, 8, 9]
    assert ids(snapshot) == {"99", "5", "7", "8", "9", "10"}
    assert snapshot["sources"][0]["enumerated_jobs"] == 6
    assert snapshot["sources"][0]["listing_pages_scanned"] == 6
    assert snapshot["sources"][0]["status"] == "partial"
    assert 5 in snapshot["sources"][0]["enumeration"][0]["pending"]


def test_superseded_invocation_cannot_overwrite_a_newer_snapshot(tmp_path, capsys):
    from discover import runner

    source = SourceConfig("Example", "https://jobs.example.test", "infineon_api", None, "every_run")
    args = ["--track", "test", "--today", "2026-12-30", "--runtime-dir", str(tmp_path / "state"),
            "--output", str(tmp_path / "dated.json"), "--latest-output", str(tmp_path / "latest.json")]

    def run(discover):
        return runner.main(
            args, load_track_config_func=lambda _: ([source], ["engineer"], {}),
            discover_source_func=discover,
        )

    def older(*args):
        assert run(lambda *args: failed_coverage(source, ["engineer"], "newer result")) == 0
        return failed_coverage(source, ["engineer"], "older result")

    assert run(older) == 1
    assert "superseded" in capsys.readouterr().err
    for name in ("dated.json", "latest.json"):
        assert json.loads((tmp_path / name).read_text())["sources"][0]["limitations"] == ["newer result"]


def test_periodic_reconciliation_does_not_reset_unfinished_frontier(tmp_path):
    board = list(range(1, 21))
    for offsets in ([0, 1, 2, 3], [0, 3, 4, 5], [0, 5, 6, 7], [0, 7, 8, 9], [0, 1, 2, 3]):
        snapshot, requests = run_board(tmp_path, "eightfold", board, cap=4)
        assert requests == offsets
        assert snapshot["sources"][0]["status"] == "partial"
    reconciliation_attempts = 1
    for _ in range(12):
        snapshot, requests = run_board(tmp_path, "eightfold", board, cap=4)
        assert snapshot["sources"][0]["status"] == "partial"
        assert ids(snapshot) == {str(board[offset]) for offset in requests}
        if requests == [0, 1, 2, 3]:
            reconciliation_attempts += 1
        if "20" in ids(snapshot):
            break
    assert "20" in ids(snapshot)
    assert reconciliation_attempts >= 2


def test_read_only_workable_search_retries_a_transient_later_page(monkeypatch):
    from email.message import Message
    from io import BytesIO
    from urllib.error import HTTPError

    from discover import http
    from discover.core import discover_source

    source = SourceConfig("Example", "https://apply.workable.com/example/", "workable_api", None, "every_run")
    requests = []
    clock = [1800000000.0]

    def transport(request, **kwargs):
        token = json.loads(request.data).get("token")
        requests.append(token)
        if requests == [None, "second-page"]:
            raise HTTPError(request.full_url, 503, "Service unavailable", Message(), None)
        page = {"total": 2, "results": [{"title": "Engineer 2", "shortcode": "2"}]}
        if token is None:
            page = {"total": 2, "results": [{"title": "Engineer 1", "shortcode": "1"}], "nextPage": "second-page"}
        response = BytesIO(json.dumps(page).encode())
        response.headers = Message()
        return response

    monkeypatch.setattr(http, "urlopen", transport)
    monkeypatch.setattr(http.time, "time", lambda: clock[0])
    monkeypatch.setattr(http.time, "sleep", lambda delay: clock.__setitem__(0, clock[0] + delay))

    coverage = discover_source(source, ["engineer"], 5)

    assert requests == [None, "second-page", "second-page"]
    assert {candidate.posting_id for candidate in coverage.candidates} == {"1", "2"}
    assert coverage.status == "complete"


def test_workday_reorders_unattempted_terms_after_cooldown_deferral(tmp_path, monkeypatch):
    from email.message import Message
    from io import BytesIO
    from urllib.error import HTTPError

    from discover import http, runner

    source = SourceConfig("Example", "https://example.wd1.myworkdayjobs.com/Example", "workday_api", None, "every_run")
    requests = []
    clock = [1800000000.0]
    terms = ["first", "second", "third"]

    def transport(request, **kwargs):
        headers = Message()
        if request.data:
            term = json.loads(request.data)["searchText"]
            requests.append(term)
            if term == "first":
                headers["Retry-After"] = "180"
                raise HTTPError(request.full_url, 429, "Rate limited", headers, None)
            if term:
                page = {"total": 1, "jobPostings": [{"title": term, "externalPath": f"/job/{term}"}]}
            else:
                page = {"total": 1000, "jobPostings": [
                    {"title": "Other", "externalPath": f"/job/other-{n}"} for n in range(20)
                ]}
        else:
            page = {"jobPostingInfo": {"jobDescription": "<p>Build tools.</p>"}}
        reply = BytesIO(json.dumps(page).encode())
        reply.headers = headers
        return reply

    monkeypatch.setattr(http, "urlopen", transport)
    monkeypatch.setattr(http, "ssl_context", lambda: None)
    monkeypatch.setattr(http.time, "time", lambda: clock[0])
    monkeypatch.setattr(http.time, "sleep", lambda delay: clock.__setitem__(0, clock[0] + delay))

    def run():
        runner.main(
            ["--track", "test", "--today", "2026-12-30", "--runtime-dir", str(tmp_path / "state"),
             "--output", str(tmp_path / "dated.json"), "--latest-output", str(tmp_path / "latest.json")],
            load_track_config_func=lambda _: ([source], terms, {}),
            filter_coverage_func=lambda _, coverage: coverage,
        )
        return json.loads((tmp_path / "latest.json").read_text())["sources"][0]

    first = run()
    assert requests == ["", "first"]
    assert first["search_terms_tried"] == ["first"]
    assert [query["outcome"] for query in first["enumeration"]] == ["interrupted", "skipped", "skipped"]

    requests.clear()
    clock[0] += 300
    second = run()
    assert requests == ["", "second", "third", "first"]
    assert {candidate["title"] for candidate in second["candidates"]} == {"second", "third"}
    assert {query["query"]: query["outcome"] for query in second["enumeration"]} == {
        "second": "exhausted", "third": "exhausted", "first": "interrupted",
    }
    assert second["status"] == "partial"
    for _ in range(2):
        requests.clear()
        clock[0] += 300
        later = run()
    assert {candidate["title"] for candidate in later["candidates"]} == {"second", "third"}


def test_longest_skipped_term_keeps_priority_without_discarding_its_progress(tmp_path):
    source = SourceConfig("Example", "https://example.test", "workday_api", None, "every_run")
    terms = ["first", "second", "third"]

    def progress():
        return Progress(tmp_path, "test", source, terms, b"")

    initial = progress()
    initial.observe("third", 40, 60, ["a", "b"], 100)
    initial.finish("third", EnumerationOutcome.MISSING_PAGE, [20])
    initial.publish()

    for attempted in terms:
        run = progress()
        run.finish(attempted, EnumerationOutcome.INTERRUPTED, [0, 20] if attempted == "third" else [0])
        for term in terms:
            if term != attempted:
                run.finish(term, EnumerationOutcome.SKIPPED, [])
        run.publish()
    run = progress()
    assert run.prioritize(terms) == terms
    hint = run.hint("third", replay=True)
    assert hint.next_position == 60
    assert hint.holes == [0, 20]

    run.finish("first", EnumerationOutcome.INTERRUPTED, [0])
    run.finish("second", EnumerationOutcome.SKIPPED, [])
    run.finish("third", EnumerationOutcome.SKIPPED, [])
    run.publish()
    run = progress()
    assert run.prioritize(terms) == ["second", "third", "first"]
    assert run.hint("third", replay=True).next_position == 60
    assert run.hint("third", replay=True).holes == [0, 20]


@pytest.mark.parametrize(("term_count", "pages", "deadline_only", "run_interval"), [
    (3, 2, False, 300), (3, 3, False, 300), (3, 4, False, 300), (4, 3, False, 300), (6, 4, True, 300),
    pytest.param(7, 4, False, 86400, id="daily-throttle"),
    pytest.param(7, 4, True, 86400, id="daily-deadline"),
])
@pytest.mark.parametrize(("mode", "host", "code", "size"), [
    ("workday_api", "example.wd1.myworkdayjobs.com", 429, 20),
    ("eightfold_api", "apply.careers.microsoft.com", 503, 10),
    ("eightfold_api", "jobs.example.test", 429, 10),
    ("infineon_api", "jobs.example.test", 503, 10),
])
def test_unfinished_term_tails_take_turns_after_fresh_heads(
    tmp_path, monkeypatch, mode, host, code, size, term_count, pages, deadline_only, run_interval,
):
    from datetime import datetime, timezone
    from email.message import Message
    from functools import partial
    from io import BytesIO
    from urllib.error import HTTPError
    from urllib.parse import parse_qs, urlsplit

    from discover import http, runner

    source = SourceConfig("Example", f"https://{host}/Example", mode, None, "every_run")
    terms = ["engineer", "designer", "developer", "analyst", "architect", "director", "researcher"][:term_count]
    calls = []
    clock = [1800000000.0]
    workday = mode == "workday_api"
    listing_limit = len(terms) + min(2, pages - 1) + workday
    request_duration = 3
    budget_args = ["--discovery-budget-seconds", str(listing_limit * request_duration + 2)] if deadline_only else []

    def transport(request, **kwargs):
        parts = urlsplit(request.full_url)
        if request.data or parts.path.endswith("/search"):
            if workday:
                data = json.loads(request.data)
                term, offset = data["searchText"], data["offset"]
            else:
                params = parse_qs(parts.query)
                term, offset = params["query"][0], int(params["start"][0])
            calls.append((term, offset))
            if deadline_only:
                clock[0] += request_duration
            elif len(calls) == listing_limit + 1:
                headers = Message()
                headers["Retry-After"] = "180"
                raise HTTPError(request.full_url, code, "Try later", headers, None)
            total = size * (pages - 1) + 1 if term else 1000
            jobs = [
                (f"{term}-{index}", f"{term} tail" if index == total - 1 else "Other")
                for index in range(offset, min(offset + size, total))
            ]
            if workday:
                payload = {"total": total if not offset else 0,
                           "jobPostings": [{"title": title, "externalPath": f"/job/{job_id}"} for job_id, title in jobs]}
            else:
                payload = {"data": {"count": total, "positions": [
                    {"id": job_id, "name": title, "positionUrl": f"/job/{job_id}"} for job_id, title in jobs
                ]}}
            body = json.dumps(payload)
        elif workday:
            body = '{"jobPostingInfo":{"jobDescription":"<p>Build tools.</p>"}}'
        else:
            body = "<p>Build tools.</p>"
        reply = BytesIO(body.encode())
        reply.headers = Message()
        return reply

    monkeypatch.setattr(http, "urlopen", transport)
    monkeypatch.setattr(http, "ssl_context", lambda: None)
    monkeypatch.setattr(http.time, "time", lambda: clock[0])
    monkeypatch.setattr(http.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(http.time, "sleep", lambda wait: clock.__setitem__(0, clock[0] + wait))

    monkeypatch.setattr(runner, "Progress", partial(Progress, wall=lambda: clock[0]))

    observed = set()
    for _ in range(12 * len(terms)):
        calls.clear()
        clock[0] += run_interval
        today = datetime.fromtimestamp(clock[0], timezone.utc).date().isoformat()
        runner.main(
            ["--track", "test", "--today", today, "--due-only", "--runtime-dir", str(tmp_path / "state"),
             "--output", str(tmp_path / "dated.json"), "--latest-output", str(tmp_path / "latest.json"), *budget_args],
            load_track_config_func=lambda _: ([source], terms, {}),
            filter_coverage_func=lambda _, coverage: coverage,
        )
        snapshot = json.loads((tmp_path / "latest.json").read_text())["sources"][0]
        assert snapshot["status"] == "partial"
        assert len(calls) == listing_limit + (not deadline_only)
        assert {term for term, offset in calls if term and offset == 0} == set(terms)
        for candidate in snapshot["candidates"]:
            term = candidate["title"].removesuffix(" tail")
            offset = size * (pages - 1)
            assert (term, offset) in calls[:listing_limit]
            assert candidate["url"].endswith(f"/job/{term}-{offset}")
            observed.add(candidate["title"])
        if len(observed) == len(terms):
            break
    assert observed == {f"{term} tail" for term in terms}


@pytest.mark.parametrize(("head_ids", "total", "expected"), [
    pytest.param(["initial"], 3, 2, id="stable-head"),
    pytest.param(["changed"], 3, 1, id="changed-ids"),
    pytest.param(["initial"], 4, 1, id="changed-total"),
    pytest.param(None, None, 0, id="head-unavailable"),
])
def test_only_a_matching_head_keeps_a_frontier_across_daily_runs(tmp_path, head_ids, total, expected):
    now = 1800000000
    source = SourceConfig("Example", "https://example.test", "eightfold_api", None, "every_run")

    def progress():
        return Progress(tmp_path, "test", source, ["engineer"], b"", wall=lambda: now)

    initial = progress()
    initial.observe("engineer", 0, 1, ["initial"], 3, first_page=True)
    initial.observe("engineer", 1, 2, ["boundary"], 3)
    initial.finish("engineer", EnumerationOutcome.INTERRUPTED, [])
    initial.publish()

    for _ in range(8):
        now += 86400
        run = progress()
        if head_ids is not None:
            run.observe("engineer", 0, 1, head_ids, total, first_page=True)
        run.finish("engineer", EnumerationOutcome.INTERRUPTED, [])
        run.publish()

    hint = progress().hint("engineer", replay=True)
    assert hint.next_position == expected
    assert hint.overlap == max(0, expected - 1)


def test_expired_offsets_keep_their_turn_in_an_active_source(tmp_path):
    now = 1800000000
    terms = ["engineer", "designer", "developer"]
    source = SourceConfig("Example", "https://example.test", "eightfold_api", None, "every_run")

    def progress():
        return Progress(tmp_path, "test", source, terms, b"", wall=lambda: now)

    initial = progress()
    for term in terms:
        initial.observe(term, 0, 10, [term], 30)
        initial.finish(term, EnumerationOutcome.INTERRUPTED, [])
    initial.publish()

    now += MAX_AGE
    before_expiry = progress()
    for term in terms:
        before_expiry.finish(term, EnumerationOutcome.INTERRUPTED, [])
    before_expiry.publish()

    now += 1
    after_expiry = progress()
    assert after_expiry.prioritize(terms) == ["developer", "engineer", "designer"]
    assert all(after_expiry.hint(term, replay=True) is None for term in terms)
