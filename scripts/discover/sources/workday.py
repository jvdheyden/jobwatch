"""Workday jobs API provider.

Supported discovery modes:
- `workday_api`

Expected source URL shape:
- `https://<tenant>.wd*.myworkdayjobs.com/<site>`

On the boards observed so far, Workday search ranks fuzzily and each term returns
much of the same board. The provider therefore lists the whole board once when
that is cheap enough and only searches term by term on large boards. Terms are
always matched locally.

Workday's bot protection may refuse requests with HTTP 429. The scan waits as
long as the answer asks and tries the page again, then goes on with other pages.
Failed pages are retried once after the rest of the scan and reported when still
missing. A retry that shows fewer jobs than the answer it replaces does not end the
listing: the later pages are read, and the gap is reported until it is accounted for.
A run of failures pauses the scan; it ends when a pause did not help or
the wait budget is used up. A listing whose answers stay unusable rests until that
final retry, while the others go on. Term searches take turns page by page, so an
early end still leaves every term's best-ranked results.
These waits and stops cover the listing searches only. The pages of the jobs that were
matched are still requested, so that a refused search does not also cost their
descriptions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import chain
from urllib.error import HTTPError
from urllib.parse import urlparse

from discover import helpers, http
from discover.core import Candidate, Coverage, Enumeration, EnumerationOutcome, SourceConfig
from discover.registry import SourceAdapter
from discover.pacing import RequestDeferred, RouteDenied, policy_context, request_budget
from discover.progress import active_progress, digest
from discover.sources.eightfold import extract_eightfold_json_ld_description


WORKDAY_RESULTS_PAGE_SIZE = 20
# A larger total is damaged data, not a job board.
WORKDAY_MAX_TOTAL = 200_000
# List the whole board instead of searching per term up to this many pages.
WORKDAY_BOARD_PAGES_PER_TERM = 3
WORKDAY_MAX_BOARD_PAGES = 50
# After this many failed requests in a row, pause; end the scan if that did not help.
# After this many unusable answers in a row, leave the rest of that listing for the final retry.
WORKDAY_MAX_CONSECUTIVE_FAILURES = 5
WORKDAY_PAUSE_SECONDS = 30
WORKDAY_LISTING_ATTEMPTS = 3
# Seconds one scan may wait in total: up to three pauses plus the cooldowns around them.
WORKDAY_THROTTLE_WAIT_BUDGET = 120
WORKDAY_LISTING_REQUEST_LIMIT = 1000
WORKDAY_MAX_NAMED_TERMS = 5
WORKDAY_TASK_HEADINGS = (
    "Responsibilities",
    "Key Responsibilities",
    "Your Responsibilities",
    "What You'll Do",
    "What You Will Do",
    "What Youll Do",
    "What You'll Be Doing",
    "Job Description",
    "Position Summary",
    "Position Overview",
    "Role Summary",
    "The Role",
    "About the Role",
    "Your Role",
    "Your Mission",
)
WORKDAY_QUALIFICATION_HEADINGS = (
    "Qualifications",
    "Requirements",
    "Required Qualifications",
    "Required Skills",
    "Minimum Qualifications",
    "Preferred Qualifications",
    "Basic Qualifications",
    "What You Bring",
    "What You'll Bring",
    "What You Will Bring",
    "What We're Looking For",
    "Who You Are",
    "You Have",
    "You'll Need",
    "What You'll Need",
)
WORKDAY_COMPENSATION_HEADINGS = (
    "Compensation",
    "Pay Range",
    "Salary Range",
    "Total Rewards",
)
WORKDAY_DETAIL_STOP_HEADINGS = (
    *WORKDAY_TASK_HEADINGS,
    *WORKDAY_QUALIFICATION_HEADINGS,
    *WORKDAY_COMPENSATION_HEADINGS,
    "About Us",
    "About the Company",
    "About Bose",
    "Benefits",
    "Equal Opportunity",
    "Equal Employment Opportunity",
    "EEO Statement",
    "Apply",
)
WORKDAY_COMPENSATION_MARKERS = (
    "salary range",
    "pay range",
    "compensation",
    "base pay",
    "hourly rate",
)


def build_workday_job_url(source_url: str, external_path: str) -> str:
    if not external_path:
        return source_url
    parsed = urlparse(external_path)
    if parsed.scheme and parsed.netloc:
        return helpers.normalize_url_without_fragment(external_path)
    return helpers.normalize_url_without_fragment(source_url.rstrip("/") + "/" + external_path.lstrip("/"))


def build_workday_job_detail_endpoint(source_url: str, external_path: str) -> str:
    parsed = urlparse(source_url)
    tenant = parsed.netloc.split(".")[0]
    path_bits = [bit for bit in parsed.path.split("/") if bit]
    if not path_bits:
        raise ValueError(f"Could not derive Workday site token from {source_url}")
    site = path_bits[0]
    suffix = external_path if external_path.startswith("/") else "/" + external_path
    return f"{parsed.scheme}://{parsed.netloc}/wday/cxs/{tenant}/{site}{suffix}"


def extract_workday_detail_sections(job_description_html: str) -> dict[str, str]:
    detail_text = "\n".join(helpers.extract_visible_text_lines_from_html(job_description_html))
    tasks = helpers.extract_visible_text_section(
        detail_text,
        WORKDAY_TASK_HEADINGS,
        WORKDAY_DETAIL_STOP_HEADINGS,
    )
    qualifications = helpers.extract_visible_text_section(
        detail_text,
        WORKDAY_QUALIFICATION_HEADINGS,
        WORKDAY_DETAIL_STOP_HEADINGS,
    )
    compensation_section = helpers.extract_visible_text_section(
        detail_text,
        WORKDAY_COMPENSATION_HEADINGS,
        WORKDAY_DETAIL_STOP_HEADINGS,
    )
    compensation = compensation_section or helpers.extract_visible_text_marker_snippet(
        detail_text,
        WORKDAY_COMPENSATION_MARKERS,
        WORKDAY_DETAIL_STOP_HEADINGS,
    )
    return {
        "tasks": tasks,
        "qualifications": qualifications,
        "compensation": compensation,
    }


def build_workday_detail_note_parts(sections: dict[str, str]) -> list[str]:
    parts: list[str] = []
    if sections.get("tasks"):
        parts.append(f"Tasks: {helpers.truncate_text(sections['tasks'], 260)}")
    if sections.get("qualifications"):
        parts.append(f"Qualifications: {helpers.truncate_text(sections['qualifications'], 260)}")
    if sections.get("compensation"):
        parts.append(f"Compensation: {helpers.truncate_text(sections['compensation'], 200)}")
    return parts


def fetch_workday_job_detail(source_url: str, external_path: str, timeout_seconds: int) -> dict:
    detail_url = build_workday_job_detail_endpoint(source_url, external_path)
    response = http.fetch_json(detail_url, timeout_seconds)
    if not isinstance(response, dict):
        return {}
    info = response.get("jobPostingInfo")
    return info if isinstance(info, dict) else {}


def workday_html_description(html: str) -> str:
    # Public vacancy HTML is an app shell, with its role body in JobPosting JSON-LD.
    return helpers.visible_text_from_html(extract_eightfold_json_ld_description(html))


def describe_workday_error(exc: Exception) -> str:
    if isinstance(exc, HTTPError):
        challenged = exc.headers is not None and exc.headers.get("Cf-Mitigated") == "challenge"
        return f"HTTP {exc.code}" + (" bot-protection challenge" if challenged else "")
    return type(exc).__name__


def is_temporary_workday_error(exc: Exception) -> bool:
    # Bot protection can also answer with HTTP 403 or an HTML page, so only a missing board is final.
    return not (isinstance(exc, HTTPError) and exc.code in {404, 410})


def workday_text(posting: dict, key: str) -> str:
    return (posting.get(key) or "").strip()


def is_readable_workday_posting(posting: object) -> bool:
    """Whether the row holds enough of a job to look for a match in it."""
    return (
        isinstance(posting, dict)
        and all(isinstance(posting.get(key) or "", str) for key in ("title", "externalPath", "locationsText", "postedOn"))
        and bool(workday_posting_id(posting))
    )


def is_complete_workday_posting(posting: object) -> bool:
    """Whether the row can count as a listed job; without a title or path a match could go unseen."""
    return is_readable_workday_posting(posting) and all(workday_text(posting, key) for key in ("title", "externalPath"))


def workday_posting_id(posting: dict) -> str:
    return workday_text(posting, "externalPath") or workday_text(posting, "title")


@dataclass
class WorkdayListing:
    """Scan state of one search; an empty query lists the whole board."""

    query: str
    total: int = 0
    pages: int = 0
    pending: list[int] = field(default_factory=lambda: [0])
    queued: set[int] = field(default_factory=set)
    failed: list[int] = field(default_factory=list)
    retried: set[int] = field(default_factory=set)
    # What rejected answers showed: rows per offset, and the highest total they reported.
    rejected: dict[int, int] = field(default_factory=dict)
    rejected_total: int = 0
    unusable_in_a_row: int = 0
    ids: set[str] = field(default_factory=set)
    page_signatures: set[str] = field(default_factory=set)
    requested: bool = False
    valid_responses: int = 0
    total_missing: bool = False
    error: str = ""
    attempted_offsets: set[int] = field(default_factory=set)
    accepted_offsets: set[int] = field(default_factory=set)
    head_ids: list[str] = field(default_factory=list)
    boundary_changed: bool = False
    terminal: int | None = None

    @property
    def key(self) -> str:
        return f"workday-term:{self.query}" if self.query else "workday-board"

    @property
    def gaps(self) -> list[int]:
        extent = max(self.expected, max(self.accepted_offsets, default=-1) + 1)
        return sorted(set(self.failed + self.pending) | (
            set(range(0, extent, WORKDAY_RESULTS_PAGE_SIZE)) - self.accepted_offsets
        ))

    @property
    def label(self) -> str:
        return self.query or "all jobs"

    @property
    def incomplete(self) -> bool:
        return bool(self.failed or self.pending) or len(self.ids) < self.expected

    @property
    def expected(self) -> int:
        """Jobs to account for. A retry can report fewer than the answer it replaces, which proves nothing."""
        return max(self.total, self.rejected_total)

    @property
    def has_next_page(self) -> bool:
        """Whether to go on now; after a run of unusable pages the rest waits for the final retry."""
        return bool(self.pending) and self.unusable_in_a_row < WORKDAY_MAX_CONSECUTIVE_FAILURES

    def reject(self, offset: int, error: str, rows: int, total: int) -> None:
        """Leave an unusable page for a retry, and keep what it showed about the size of the listing."""
        self.unusable_in_a_row += 1
        self.mark_failed(offset, error)
        self.rejected[offset] = max(rows, self.rejected.get(offset, 0))
        self.rejected_total = max(total, self.rejected_total)

    def mark_failed(self, offset: int, error: str) -> None:
        self.failed.append(offset)
        self.error = error

    def queue_pages_after(self, offset: int, total: int, rows: int) -> None:
        """Queue every later page any answer reported, or else the next one after a full page."""
        self.total = max(self.total, total)
        offsets = list(range(offset + WORKDAY_RESULTS_PAGE_SIZE, self.expected, WORKDAY_RESULTS_PAGE_SIZE))
        if not total and max(rows, self.rejected.get(offset, 0)) >= WORKDAY_RESULTS_PAGE_SIZE:
            offsets.append(offset + WORKDAY_RESULTS_PAGE_SIZE)
        for later in offsets:
            if later not in self.queued:
                self.queued.add(later)
                self.pending.append(later)


class WorkdayBoardScan:
    """Pages through Workday listings and collects postings by external path."""

    def __init__(self, endpoint: str, source_url: str, timeout_seconds: int) -> None:
        self.endpoint = endpoint
        self.source_url = source_url
        self.timeout_seconds = timeout_seconds
        self.postings: dict[str, list[dict]] = {}
        self.searches: dict[str, set[str]] = {}
        self.pages = 0
        self.consecutive_failures = 0
        self.paused_since_success = False
        self.suspended = False
        self.progress = active_progress.get()
        self.stop_reason = ""

    @property
    def stopped(self) -> bool:
        return bool(self.stop_reason)

    def scan(self, listing: WorkdayListing, max_requests: int | None = None) -> None:
        """Request the listing's pending pages; a failed page never hides the ones after it."""
        requests = 0
        while listing.has_next_page and not self.stopped and (max_requests is None or requests < max_requests):
            requests += 1
            self._request_page(listing, listing.pending.pop(0))

    def finish(self, listing: WorkdayListing) -> None:
        """Retry each failed page once, then read on where the listing rested, as long as that brings something.

        Retries come first and are not limited by unusable answers, so no failed page is skipped. Unread pages
        then get their own run of answers, so pages that stay unusable do not hide the ones behind them.
        """
        before = None
        while True:
            self.retry_failed(listing)
            progress = (listing.pages, len(self.postings))
            if self.stopped or not listing.pending or progress == before:
                return
            before = progress
            listing.unusable_in_a_row = 0
            self.scan(listing)

    def retry_failed(self, listing: WorkdayListing) -> None:
        for offset in [offset for offset in listing.failed if offset not in listing.retried]:
            if self.stopped:
                return
            listing.failed.remove(offset)
            listing.retried.add(offset)
            self._request_page(listing, offset)
            if offset in listing.failed and offset in listing.rejected:
                # The page stays failed, but the jobs it did show must not hide the pages after it.
                listing.queue_pages_after(offset, 0, 0)

    def _request_page(self, listing: WorkdayListing, offset: int) -> None:
        payload = {"limit": WORKDAY_RESULTS_PAGE_SIZE, "offset": offset, "searchText": listing.query}
        policy = policy_context.get()
        requests_before = policy.requests if policy else 0
        try:
            response = self._request(payload)
        except Exception as exc:
            if not isinstance(exc, (RequestDeferred, RouteDenied)) or (policy and policy.requests > requests_before):
                listing.requested = True
                listing.attempted_offsets.add(offset)
            listing.mark_failed(offset, str(exc) if isinstance(exc, RequestDeferred) else describe_workday_error(exc))
            self._count_failure(exc)
        else:
            # The host answered, so an unusable page counts against its listing and not the scan.
            self.consecutive_failures = 0
            self.paused_since_success = False
            listing.requested = True
            listing.attempted_offsets.add(offset)
            self._read_page(listing, offset, response)
        finally:
            if offset and self.progress and policy and policy.requests > requests_before:
                self.progress.page_attempted()

    def _request(self, payload: dict) -> object:
        """Post one search, retrying after the cooldown a 429 asks for; after a failed page only probe once."""
        attempts = 1 if self.consecutive_failures else WORKDAY_LISTING_ATTEMPTS
        for attempt in range(attempts):
            try:
                return http.post_json(
                    self.endpoint,
                    payload,
                    self.timeout_seconds,
                    headers={"Referer": self.source_url},
                    raise_on_rate_limit=True,
                )
            except HTTPError as exc:
                if exc.code != 429 or http.is_denied(exc) or attempt + 1 == attempts:
                    raise

    def _count_failure(self, exc: Exception) -> None:
        self.consecutive_failures += 1
        if isinstance(exc, RequestDeferred) or http.is_denied(exc):
            self.stop_reason = f"listing suspended: {exc}"
            self.suspended = True
        if self.stopped or self.consecutive_failures < WORKDAY_MAX_CONSECUTIVE_FAILURES:
            return
        if self.paused_since_success or not is_temporary_workday_error(exc):
            self.stop_reason = f"requests kept failing with {describe_workday_error(exc)}"
        else:
            policy = policy_context.get()
            if policy:
                policy.backoff(self.endpoint, WORKDAY_PAUSE_SECONDS, increase=False)
            self.paused_since_success = True
            self.consecutive_failures = 0

    def resume(self) -> None:
        """Allow term fallback after a run of broken pages."""
        if not self.suspended:
            self.stop_reason = ""
            self.consecutive_failures = 0

    def _read_page(self, listing: WorkdayListing, offset: int, response: object) -> None:
        answer = response if isinstance(response, dict) else {}
        postings, reported_total = answer.get("jobPostings"), answer.get("total")
        total_is_valid = reported_total is None or (
            type(reported_total) is int and 0 <= reported_total <= WORKDAY_MAX_TOTAL
        )
        rows = len(postings) if isinstance(postings, list) else 0
        shown = max(rows, listing.rejected.get(offset, 0))
        # Workday only reports the total on the first page, so keep the highest one.
        total = max(listing.total, reported_total or 0 if total_is_valid else 0)
        if total < offset + shown:
            # A total below the rows any answer for this page showed is wrong, so it cannot mark the end of the list.
            total = 0
        if not isinstance(postings, list):
            listing.reject(offset, "malformed listing response", rows, total)
            return
        readable = [posting for posting in postings if is_readable_workday_posting(posting)]
        has_new_jobs = any(workday_posting_id(posting) not in self.postings for posting in readable)
        for posting in readable:
            self._keep_posting(posting, listing.query)
        # Reject an unusable page before it changes the listing, so that a retry starts clean.
        if not all(is_complete_workday_posting(posting) for posting in postings):
            listing.reject(offset, "page with unreadable job postings", rows, total)
            if has_new_jobs:
                # The listing still brings jobs, so go on with its next pages.
                listing.unusable_in_a_row = 0
            return
        if not total_is_valid:
            listing.reject(offset, "malformed listing response", rows, 0)
            return
        if not postings and offset < max(total, listing.expected):
            listing.reject(offset, "empty page before the reported total", rows, total)
            return
        hint = self.progress.hint(listing.key) if self.progress else None
        if not postings and not offset and hint and hint.next_position > 0:
            listing.reject(offset, "empty page after a nonempty listing", rows, 0)
            listing.total_missing = True
            return
        if not postings and listing.rejected.get(offset):
            # The rejected answer held jobs, so this is not the end of the list.
            listing.reject(offset, "page came back empty on retry", rows, total)
            return
        listing.valid_responses += 1
        listing.total_missing = listing.total_missing or (reported_total is None and not listing.total)
        if not postings:
            listing.unusable_in_a_row = 0
            listing.accepted_offsets.add(offset)
            if offset and offset - WORKDAY_RESULTS_PAGE_SIZE in listing.accepted_offsets:
                listing.terminal = offset
            return
        listing.queue_pages_after(offset, total, rows)
        ordered_ids = [workday_posting_id(posting) for posting in postings]
        signature = ",".join(ordered_ids)
        page_ids = set(ordered_ids)
        repeated = signature in listing.page_signatures
        nothing_new = not total and rows == WORKDAY_RESULTS_PAGE_SIZE and page_ids <= listing.ids
        if repeated or nothing_new:
            listing.unusable_in_a_row += 1
            if repeated or offset + rows >= listing.expected:
                # The host ignores the offset, so further pages would repeat too. A better retry can queue them again.
                listing.queued.difference_update(listing.pending)
                listing.pending.clear()
            if not total:
                # No total that shows how many jobs are missing.
                listing.mark_failed(offset, "page repeated")
            return
        listing.unusable_in_a_row = 0
        if len(page_ids) == rows and not page_ids & listing.ids and (
            rows >= WORKDAY_RESULTS_PAGE_SIZE or offset + rows >= listing.expected
        ):
            listing.accepted_offsets.add(offset)
            if offset == 0:
                listing.head_ids = ordered_ids
                if hint and total and hint.next_position >= total:
                    self.progress.restart(listing.key)
                    hint = None
            if offset + rows == listing.expected and (total or rows < WORKDAY_RESULTS_PAGE_SIZE and rows == shown):
                listing.terminal = offset + rows
            if self.progress and (listing.query or offset):
                self.progress.observe(listing.key, offset, offset + WORKDAY_RESULTS_PAGE_SIZE,
                                      ordered_ids, listing.expected or None, first_page=offset == 0)
        if hint and hint.boundary and offset == hint.overlap and hint.boundary != digest(ordered_ids):
            listing.boundary_changed = True
            rewind = offset - WORKDAY_RESULTS_PAGE_SIZE
            if rewind in listing.pending:
                listing.pending.remove(rewind)
                after = listing.pending.index(hint.next_position) + 1 if hint.next_position in listing.pending else 0
                listing.pending.insert(after, rewind)
        if hint and offset == 0 and 0 in listing.accepted_offsets:
            upper_bound = listing.expected or WORKDAY_MAX_TOTAL
            forward = [hint.next_position]
            if not hint.successor_first(ordered_ids, listing.expected or None):
                forward.insert(0, hint.overlap)
            holes = [position for position in hint.holes if position < hint.next_position][:2]
            targets = [
                position for position in [*forward, *holes]
                if 0 < position < upper_bound and position % WORKDAY_RESULTS_PAGE_SIZE == 0
            ]
            # An unknown total may only have queued the immediate page after
            # the head. A saved successor still needs an explicit slot.
            targets.extend(position for position in listing.pending if position >= hint.next_position)
            listing.pending = list(dict.fromkeys([*targets, *listing.pending]))
            listing.queued.update(targets)
        listing.page_signatures.add(signature)
        listing.pages += 1
        self.pages += 1
        listing.ids |= page_ids
        if rows < shown and not total:
            # The rejected answer held more jobs, and no accepted total tells whether they were found elsewhere.
            listing.mark_failed(offset, "page came back shorter on retry")

    def _keep_posting(self, posting: dict, query: str) -> None:
        """Keep each differing row of a job, since any of them can hold the matching text."""
        rows = self.postings.setdefault(workday_posting_id(posting), [])
        if posting not in rows:
            rows.append(posting)
        if query:
            self.searches.setdefault(workday_posting_id(posting), set()).add(query)


def scan_workday_board(scan: WorkdayBoardScan, terms: list[str]) -> list[WorkdayListing]:
    """List the whole board when that is cheap, otherwise run one search per term."""
    board = WorkdayListing(query="")
    scan.scan(board, max_requests=1)
    if board.failed:
        scan.retry_failed(board)
    max_board_pages = min(WORKDAY_MAX_BOARD_PAGES, WORKDAY_BOARD_PAGES_PER_TERM * len(terms))
    list_board = bool(board.ids) and board.total > 0 and board.expected <= max_board_pages * WORKDAY_RESULTS_PAGE_SIZE
    if list_board and scan.progress and 0 in board.accepted_offsets:
        scan.progress.observe(board.key, 0, WORKDAY_RESULTS_PAGE_SIZE, board.head_ids, board.expected or None, first_page=True)
    if not list_board and scan.progress:
        prioritized = scan.progress.prioritize([f"workday-term:{term}" for term in terms])
        terms = [key.removeprefix("workday-term:") for key in prioritized]
    listings = [board] if list_board else [WorkdayListing(query=term) for term in terms]
    while any(listing.has_next_page for listing in listings) and not scan.stopped:
        for listing in listings:
            offset = listing.pending[0] if listing.pending else None
            hint = scan.progress.hint(listing.key) if scan.progress else None
            scan.scan(listing, max_requests=1)
            if (hint and offset and offset == hint.overlap and offset in listing.accepted_offsets
                    and listing.pending and listing.pending[0] == hint.next_position):
                # Spend the same turn on the first unseen page after the overlap.
                scan.scan(listing, max_requests=1)
    for listing in listings:
        scan.finish(listing)
    if list_board and board.incomplete:
        # Each term's first page recovers the likeliest jobs from missing pages.
        scan.resume()
        progress, scan.progress = scan.progress, None
        for term in terms:
            scan.scan(WorkdayListing(query=term), max_requests=1)
        scan.progress = progress
    return listings


def summarize_workday_terms(labels: list[str]) -> str:
    named = ", ".join(labels[:WORKDAY_MAX_NAMED_TERMS])
    hidden = len(labels) - WORKDAY_MAX_NAMED_TERMS
    return f"{named} and {hidden} more" if hidden > 0 else named


def workday_listing_limitations(listings: list[WorkdayListing], stop_reason: str) -> list[str]:
    limitations: list[str] = []
    errored = [listing for listing in listings if listing.requested and (listing.failed or listing.pending)]
    if errored:
        cause = "; ".join(dict.fromkeys(listing.error for listing in errored if listing.error)) or stop_reason
        if errored[0].query:
            limitations.append(f"Errored terms: {summarize_workday_terms([listing.label for listing in errored])} ({cause})")
        else:
            missing = len(errored[0].failed) + len(errored[0].pending)
            limitations.append(f"Workday board listing is missing {missing} page(s) ({cause})")
    skipped = [listing.label for listing in listings if not listing.requested]
    if skipped:
        limitations.append(f"Workday terms skipped because {stop_reason}: {summarize_workday_terms(skipped)}")
    unconfirmed = [listing.label for listing in listings if listing.total_missing]
    if unconfirmed:
        limitations.append(f"Workday reported no total for: {summarize_workday_terms(unconfirmed)}")
    short = [
        f"'{listing.label}' {len(listing.ids)} of {listing.expected} jobs"
        for listing in listings
        if len(listing.ids) < listing.expected
    ]
    if short:
        limitations.append(f"Workday search enumerated only part of the results: {summarize_workday_terms(short)}")
    return limitations


def merge_corrected_workday_rows(postings: dict[str, list[dict]]) -> dict[str, list[dict]]:
    """Drop a row without a path that a complete row repeats in full, and fill in a title another row of the job has."""
    complete = [row for row in chain.from_iterable(postings.values()) if is_complete_workday_posting(row)]
    titles = {workday_text(row, "externalPath"): row["title"] for row in complete}
    merged: dict[str, list[dict]] = {}
    for posting_id, rows in postings.items():
        for row in rows:
            if not workday_text(row, "externalPath"):
                known = {key: value for key, value in row.items() if value and key != "externalPath"}
                if any(known.items() <= other.items() for other in complete):
                    continue
            elif not workday_text(row, "title"):
                row = row | {"title": titles.get(posting_id)}
            merged.setdefault(posting_id, []).append(row)
    return merged


def quote_workday_terms(terms: list[str]) -> str:
    return ", ".join(f"'{term}'" for term in terms)


def discover_workday_api(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    parsed_source = urlparse(source.url)
    if "myworkdayjobs.com" not in parsed_source.netloc:
        raise ValueError(f"Workday discovery requires a Workday board URL, got {source.url}")
    path_bits = [bit for bit in parsed_source.path.split("/") if bit]
    if not path_bits:
        raise ValueError(f"Could not derive Workday site token from {source.url}")
    tenant = parsed_source.netloc.split(".")[0]
    site = path_bits[0]
    endpoint = f"{parsed_source.scheme}://{parsed_source.netloc}/wday/cxs/{tenant}/{site}/jobs"
    scan = WorkdayBoardScan(endpoint, source.url, timeout_seconds)
    with request_budget(WORKDAY_THROTTLE_WAIT_BUDGET, requests=WORKDAY_LISTING_REQUEST_LIMIT):
        listings = scan_workday_board(scan, terms)
    limitations = workday_listing_limitations(listings, scan.stop_reason)
    enumeration = []
    for listing in listings[:64]:
        pending = listing.gaps[:64]
        if not listing.requested:
            outcome = EnumerationOutcome.SKIPPED
        elif scan.stopped and pending:
            outcome = EnumerationOutcome.INTERRUPTED
        elif pending:
            outcome = EnumerationOutcome.MISSING_PAGE
        elif listing.incomplete or listing.total_missing:
            outcome = EnumerationOutcome.UNVERIFIED
        else:
            outcome = EnumerationOutcome.EXHAUSTED if listing.ids else EnumerationOutcome.EMPTY
        if listing.boundary_changed:
            outcome = EnumerationOutcome.UNVERIFIED
            limitations.append(f"Workday listing boundary moved for {listing.label}")
        if pending and scan.progress and not limitations and outcome != EnumerationOutcome.SKIPPED:
            limitations.append(f"Workday enumeration has unverified offsets for {listing.label}")
        enumeration.append(Enumeration(listing.query, outcome, pending))
        if scan.progress:
            reached_end = listing.terminal is not None and listing.terminal >= listing.expected
            holes = sorted(set(listing.gaps) & listing.attempted_offsets)
            scan.progress.finish(listing.key, outcome, holes, reached_end=reached_end)

    postings = merge_corrected_workday_rows(scan.postings)
    candidates_by_url: dict[str, Candidate] = {}
    external_paths_by_url: dict[str, str] = {}
    for posting in chain.from_iterable(postings.values()):
        external_path = workday_text(posting, "externalPath")
        title = workday_text(posting, "title") or "unknown"
        absolute_url = build_workday_job_url(source.url, external_path)
        location = posting.get("locationsText") or "unknown"
        searchable_text = " ".join(
            part
            for part in [
                title,
                location,
                posting.get("postedOn") or "",
                helpers.join_text(posting.get("bulletFields")),
            ]
            if part
        )
        matched_terms = sorted(set(helpers.match_terms(searchable_text, terms)))
        if not matched_terms:
            continue
        helpers.merge_candidate(
            candidates_by_url,
            Candidate(
                employer=source.source,
                title=title,
                url=absolute_url,
                source_url=source.url,
                location=location,
                matched_terms=matched_terms,
            ),
        )
        if external_path and absolute_url not in external_paths_by_url:
            external_paths_by_url[absolute_url] = external_path

    # Track match rules read the notes and not the matched terms, so the notes name what each job showed.
    for candidate in candidates_by_url.values():
        candidate.notes = f"Enumerated through Workday jobs API for {quote_workday_terms(candidate.matched_terms)}"

    direct_job_pages_opened = 0
    for candidate_url, external_path in external_paths_by_url.items():
        candidate = candidates_by_url.get(candidate_url)
        if candidate is None:
            continue
        try:
            posting_info = fetch_workday_job_detail(source.url, external_path, timeout_seconds)
        except Exception as exc:
            limitations.append(f"Detail fetch failed for {candidate_url}: {describe_workday_error(exc)}")
            continue
        direct_job_pages_opened += 1
        job_description_html = posting_info.get("jobDescription")
        if not isinstance(job_description_html, str) or not helpers.visible_text_from_html(job_description_html):
            limitations.append(f"Workday detail response missing vacancy text for {candidate_url}")
            continue
        sections = extract_workday_detail_sections(job_description_html)
        detail_parts = build_workday_detail_note_parts(sections)
        description = helpers.visible_text_from_html(job_description_html)
        # The row of a job in several places only counts them, such as "2 Locations".
        country = posting_info.get("country")
        country_name = country.get("descriptor") if isinstance(country, dict) else ""
        places = helpers.join_text([posting_info.get("location"), posting_info.get("additionalLocations"), country_name])
        page_terms = sorted(set(helpers.match_terms(f"{description} {places}", terms)) - set(candidate.matched_terms))
        if page_terms:
            detail_parts.insert(0, f"Job page names {quote_workday_terms(page_terms)}")
        candidate.notes = "; ".join([candidate.notes, *detail_parts])
        helpers.set_candidate_description(candidate, description)
        job_id = posting_info.get("jobReqId")
        if isinstance(job_id, str):
            candidate.posting_id = job_id

    for candidate_url, external_path in external_paths_by_url.items():
        candidate = candidates_by_url[candidate_url]
        searches = sorted(scan.searches.get(external_path, set()) - set(candidate.matched_terms))
        if searches and not candidate.description:
            # Workday also searches the vacancy text, which is unread here and could name these terms.
            candidate.notes += f"; Returned by the searches for {quote_workday_terms(searches)}"

    covered = bool(candidates_by_url) or any(listing.valid_responses for listing in listings)
    # A whole-board listing covers every term, since terms are matched locally.
    tried_terms = [listing.query for listing in listings if listing.requested] if listings and listings[0].query else terms

    return Coverage(
        source=source.source,
        source_url=source.url,
        discovery_mode=source.discovery_mode,
        cadence_group=source.cadence_group,
        last_checked=source.last_checked,
        due_today=False,
        status=("partial" if covered else "failed") if limitations else "complete",
        listing_pages_scanned=scan.pages,
        search_terms_tried=tried_terms,
        result_pages_scanned=", ".join(f"{listing.label}={listing.pages}p/{listing.expected}" for listing in listings) or "none",
        direct_job_pages_opened=direct_job_pages_opened,
        enumerated_jobs=len(postings),
        matched_jobs=len(candidates_by_url),
        limitations=limitations,
        candidates=list(candidates_by_url.values()),
        enumeration=enumeration,
    )


SOURCE = SourceAdapter(modes=("workday_api",), discover=discover_workday_api)
