"""Generic Phenom-hosted careers search provider.

Supported ``discovery_mode`` values: ``phenom_html``.

Expected source URL shape: a Phenom search-results page such as
``https://careers.bcg.com/global/en/search-results?keywords=BCG%20X``. The
path prefix before ``/search-results`` is reused as the locale path for job
detail URLs (``<origin>/<locale-path>/job/<id>/<slug>``), and every query
parameter on the source URL is preserved on the search requests.

Behaviour:

- Lists the whole board once without keywords, asking for
  ``PHENOM_BOARD_PAGE_SIZE`` jobs per page, and matches the configured terms
  locally. Phenom keyword search ranks fuzzily and can leave out postings that
  contain the keywords, so the listing does not depend on it.
- ``keywords=`` in the source URL is the configured scope of the source: a
  posting is only kept when its searchable payload also contains those keywords.
- Ranking can shift between page requests, which repeats some jobs and skips
  others. A listing is complete only when it yields as many distinct, identified
  jobs as the reported total; the board is read a second time to reach that.
- When the board listing stays incomplete, fails, or needs more than
  ``PHENOM_MAX_BOARD_PAGES`` pages (some tenants ignore ``size`` and serve 10 jobs
  per page), one keyword search per term runs as well, up to
  ``PHENOM_MAX_PAGES_PER_TERM`` pages each. Coverage is then complete only when
  every term search is, none left out a match the board listing showed, and
  pacing did not suspend the board listing.
- Pages with ``from=<offset>`` and without ``s=1``, which makes Phenom drop the
  keyword query.
- Parses the ``phApp.ddo`` / ``eagerLoadRefineSearch`` payload embedded in the
  static HTML; no JavaScript is executed.
- Skips the remaining term searches after
  ``PHENOM_MAX_FAILED_SEARCHES_IN_A_ROW`` failures in a row.
- Combines what all rows of a job show, since a repeated job can carry its title in
  one row and the matching text in another. Rows show the same job only when they
  share an identifier and no identifier contradicts another.
- Opens matched job detail pages and stores the embedded ``jobDetail``
  description, bounded through ``helpers.set_candidate_description``. Pages that
  fail or hold no text are tried once more after the others. Configured terms that
  only the description names are added to the notes, which track match rules read.
- Starts to fetch no page later than ``PHENOM_SCAN_SECONDS`` into the scan, which is
  why the shared description step leaves this mode alone. A fetch that started in
  time can end later, as the HTTP helper tries a page up to three times. Matched
  jobs whose page was not opened by then have no description, and coverage is
  partial.

Supported source ``filters``: none; encode native Phenom parameters in the
source URL.

Known limitations: terms are matched against title, teaser, skills, category and
location, not the full description. Term searches that exceed the page cap, or
end before the reported total, are reported as a coverage limitation. Tenants
with bespoke URL layouts keep their dedicated providers (``thales_html``,
``enbw_phenom``).
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse

from discover import helpers, http
from discover.core import Candidate, Coverage, SourceConfig
from discover.registry import SourceAdapter


# Phenom serves at most 500 jobs per page.
PHENOM_BOARD_PAGE_SIZE = 500
PHENOM_MAX_BOARD_PAGES = 20
PHENOM_MAX_PAGES_PER_TERM = 5
PHENOM_MAX_FAILED_SEARCHES_IN_A_ROW = 2
# Half of run_track.sh's 1800-second discovery limit, which all sources share. It
# still opens about 100 job pages at 8.5 seconds each, as measured on a slow host.
PHENOM_SCAN_SECONDS = 900
PHENOM_DDO_MARKER = "phApp.ddo = "
PHENOM_SEARCH_MARKER = '"eagerLoadRefineSearch":'
PHENOM_SEARCH_PATH = "/search-results"
PHENOM_SEARCH_QUERY_KEYS = {"keywords", "from", "s"}
UNTITLED = "unknown"


def extract_phenom_search_payload(html: str) -> dict[str, Any] | None:
    """Return the embedded ``eagerLoadRefineSearch`` payload when the page has one."""
    ddo = helpers.extract_json_object_after_marker(html or "", PHENOM_DDO_MARKER)
    payload = ddo.get("eagerLoadRefineSearch") if isinstance(ddo, dict) else None
    if not isinstance(payload, dict):
        payload = helpers.extract_json_object_after_marker(html or "", PHENOM_SEARCH_MARKER)
    return payload if isinstance(payload, dict) else None


def phenom_url_keywords(source_url: str) -> str:
    query = parse_qsl(urlparse(source_url).query, keep_blank_values=True)
    return helpers.normalize_whitespace(" ".join(value for key, value in query if key == "keywords"))


def build_phenom_search_url(source_url: str, keywords: str, offset: int, page_size: int | None = None) -> str:
    parsed = urlparse(source_url)
    replaced_keys = PHENOM_SEARCH_QUERY_KEYS | ({"size"} if page_size else set())
    params = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key not in replaced_keys
    ]
    if keywords:
        params.append(("keywords", keywords))
    if page_size:
        params.append(("size", str(page_size)))
    if offset:
        # Phenom drops the keyword query when the `s=1` flag accompanies `from=`,
        # so paging sends the offset alone.
        params.append(("from", str(offset)))
    return parsed._replace(query=urlencode(params), fragment="").geturl()


def phenom_locale_base(source_url: str) -> str:
    parsed = urlparse(source_url)
    index = parsed.path.find(PHENOM_SEARCH_PATH)
    prefix = parsed.path[:index] if index != -1 else parsed.path
    return f"{parsed.scheme}://{parsed.netloc}{prefix.rstrip('/')}"


def build_phenom_job_url(source_url: str, job_id: str, title: str) -> str:
    slug = helpers.slugify_title(title)
    url = f"{phenom_locale_base(source_url)}/job/{job_id}"
    if slug:
        url = f"{url}/{slug}"
    return helpers.normalize_url_without_fragment(url)


def phenom_place(value: object) -> str:
    """Return a location field as text, ignoring flags and numbers."""
    return helpers.normalize_whitespace(helpers.join_text(value)) if isinstance(value, (str, list, dict)) else ""


def phenom_job_location(job: dict[str, Any]) -> str:
    location = phenom_place(job.get("cityStateCountry")) or phenom_place(job.get("location"))
    if not location:
        parts = (phenom_place(job.get(key)) for key in ("city", "state", "country"))
        location = ", ".join(part for part in parts if part)
    return location or "unknown"


def phenom_job_searchable_text(job: dict[str, Any], title: str, location: str) -> str:
    parts = [
        title,
        helpers.strip_html_fragment(helpers.join_text(job.get("descriptionTeaser"))),
        helpers.join_text(job.get("ml_skills")),
        helpers.join_text(job.get("category")),
        helpers.join_text(job.get("subCategory")),
        location,
        helpers.join_text(job.get("multi_location")),
    ]
    return " ".join(part for part in parts if part)


def read_phenom_job_detail(html: str) -> tuple[dict[str, Any], bool]:
    """Read the embedded job and whether a successful lookup explicitly found none."""
    marker = re.search(r"\bphApp\.ddo\s*=\s*(?=\{)", html)
    if not marker:
        return {}, False
    try:
        payload = helpers.extract_json_object_after_marker(html, marker[0]) or {}
    except (ValueError, RecursionError):
        return {}, False
    detail = payload.get("jobDetail")
    data = detail.get("data") if isinstance(detail, dict) else None
    if not isinstance(data, dict):
        return {}, False
    job = data.get("job")
    empty = detail.get("status") == 200 and type(detail.get("hits")) is int and detail["hits"] == 0 and not data
    return (job if isinstance(job, dict) else {}), empty


def _json_objects(value: object) -> Iterator[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _json_objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from _json_objects(child)


def read_phenom_job_posting(html: str) -> dict[str, Any]:
    for match in re.finditer(
        r"""<script\b[^>]*\stype\s*=\s*(["'])application/ld\+json\1[^>]*>(.*?)</script\s*>""",
        html, flags=re.IGNORECASE | re.DOTALL,
    ):
        try:
            for item in _json_objects(json.loads(match[2])):
                item_type = item.get("@type")
                if item_type == "JobPosting" or isinstance(item_type, list) and "JobPosting" in item_type:
                    return item
        except (ValueError, RecursionError):
            continue
    return {}


def phenom_detail_description(html: str) -> str:
    """Prefer the embedded ``jobDetail`` description; fall back to visible page text."""
    ddo = helpers.extract_json_object_after_marker(html or "", PHENOM_DDO_MARKER)
    job = None
    if isinstance(ddo, dict):
        job = ((ddo.get("jobDetail") or {}).get("data") or {}).get("job")
    description = helpers.strip_html_fragment(helpers.join_text(job.get("description"))) if isinstance(job, dict) else ""
    return description or helpers.visible_text_from_html(html or "")


def open_phenom_detail_page(candidate: Candidate, terms: list[str], timeout_seconds: int) -> bool:
    """Store the page's description and return whether the page was read as intended and holds any text."""
    try:
        html = http.fetch_text(candidate.url, timeout_seconds)
    except Exception as exc:
        if not candidate.description:
            candidate.description_failure_reason = http.description_request_failure(exc)
        return False
    try:
        description = phenom_detail_description(html)
    except Exception:
        # The embedded job is broken, but the page may still show its text.
        with suppress(Exception):
            helpers.set_candidate_description(candidate, helpers.visible_text_from_html(html), source="html")
        if not candidate.description:
            candidate.description_failure_reason = "extraction_failed"
        return False
    helpers.set_candidate_description(candidate, description)
    if not candidate.description:
        candidate.description_failure_reason = "extraction_failed" if html.strip() else "empty_response"
    # A search can find a job for a term that only its description names, and track match rules read the notes.
    described_terms = sorted(set(helpers.match_terms(description, terms)) - set(candidate.matched_terms))
    if described_terms:
        candidate.notes += "; Job description names " + ", ".join(f"'{term}'" for term in described_terms)
    return bool(description.strip())


def enrich_phenom_candidate_details(
    candidates_by_url: dict[str, Candidate],
    terms: list[str],
    timeout_seconds: int,
    limitations: list[str],
    deadline: float,
) -> int:
    unopened = 0
    failed: list[Candidate] = []
    for candidate in candidates_by_url.values():
        if time.monotonic() >= deadline:
            unopened += 1
            if not candidate.description:
                candidate.description_failure_reason = "budget_exhausted"
        elif not open_phenom_detail_page(candidate, terms, timeout_seconds):
            failed.append(candidate)
    failed = [
        candidate
        for candidate in failed
        if time.monotonic() >= deadline or not open_phenom_detail_page(candidate, terms, timeout_seconds)
    ]
    if failed:
        limitations.append(f"Phenom detail page errored for {len(failed)} of {len(candidates_by_url)} matched roles")
    if unopened:
        limitations.append(
            f"Phenom scan limit of {PHENOM_SCAN_SECONDS} seconds left {unopened} of "
            f"{len(candidates_by_url)} matched roles without a description"
        )
    return len(candidates_by_url) - len(failed) - unopened


# A row's own sequence number, job id and requisition id, each empty when unusable.
PhenomIds = tuple[str, str, str]
# A row's identifiers with its title, which is empty when unusable.
PhenomRow = tuple[PhenomIds, str]


@dataclass
class PhenomListing:
    """What one search yielded, and why it stopped before being complete."""

    keywords: str
    rows: set[PhenomRow] = field(default_factory=set)
    distinct_jobs: int = 0
    total: int | None = None
    pages: int = 0
    problem: str = ""
    suspended: bool = False

    def summary(self, label: str) -> str:
        total = "unknown" if self.total is None else self.total
        return f"{label}={self.pages}p/{self.distinct_jobs}of{total}"


def phenom_row_title(row: dict[str, Any]) -> str:
    title = row.get("title")
    return helpers.normalize_whitespace(title) if isinstance(title, str) else ""


def phenom_row_ids(row: dict[str, Any]) -> PhenomIds:
    """Return a row's identifiers. Only text and positive whole numbers are usable."""
    ids = []
    for key in ("jobSeqNo", "jobId", "reqId"):
        value = row.get(key)
        if type(value) is int and value > 0:
            value = str(value)
        ids.append(helpers.normalize_whitespace(value) if isinstance(value, str) else "")
    return tuple(ids)


def phenom_row_identity(row: object) -> PhenomIds | None:
    """Return a posting's identifiers, or None for a row too incomplete to match."""
    if not isinstance(row, dict) or not phenom_row_title(row):
        return None
    ids = phenom_row_ids(row)
    return ids if any(ids) else None


def count_phenom_jobs(identities: set[PhenomIds]) -> int:
    """Return how many postings the rows show at least, as a posting has at most one value of each identifier."""
    return max((len({value for value in values if value}) for values in zip(*identities)), default=0)


class PhenomOpenings:
    """Sorts rows into openings, as one shared identifier does not prove that two rows show the same one.

    Rows show one opening when they share an identifier and no identifier contradicts another. A row that
    could show either of two openings stands alone, so that it cannot combine them.
    """

    def __init__(self, rows: Iterable[PhenomIds]) -> None:
        rows = set(rows)
        self.opening = {ids: frozenset({ids}) for ids in rows}
        self.ambiguous: dict[PhenomIds, set[PhenomIds]] = {}
        rows_by_identifier: dict[tuple[bool, str], list[PhenomIds]] = {}
        for ids in rows:
            for identifier in self.identifiers(ids):
                rows_by_identifier.setdefault(identifier, []).append(ids)
        related: dict[PhenomIds, set[PhenomIds]] = {}
        for ids in rows:
            # Rows with every identifier are either equal or contradict each other, so only the others link rows.
            if not all(ids):
                related[ids] = {
                    other
                    for identifier in self.identifiers(ids)
                    for other in rows_by_identifier[identifier]
                    if all(not mine or not its or mine == its for mine, its in zip(ids, other))
                }
                if count_phenom_jobs(related[ids]) > 1:
                    self.ambiguous[ids] = related[ids] - {ids}
        for ids in related.keys() - self.ambiguous.keys():
            merged = frozenset().union(*(self.opening[other] for other in related[ids] - self.ambiguous.keys()))
            self.opening.update(dict.fromkeys(merged, merged))

    @staticmethod
    def identifiers(ids: PhenomIds) -> set[tuple[bool, str]]:
        """Return what links the row to others. A row can name the job id as its requisition id."""
        return {(key > 0, value) for key, value in enumerate(ids) if value}

    def link_id(self, ids: PhenomIds) -> str:
        """Return the job id, or else the requisition id, that every opening the row can show agrees on."""
        openings = [self.opening[other] for other in self.ambiguous.get(ids, {ids})]
        for key in (1, 2):
            shown = {ids[key]} if ids[key] else {max(row[key] for row in opening) for opening in openings}
            if len(shown) == 1 and "" not in shown:
                return shown.pop()
        return ids[0]

    def missing(self, rows: set[PhenomRow], found: set[PhenomRow]) -> int:
        """Return how many of the openings in ``rows`` are not in ``found``. Titles tell apart what the ids do not."""
        titles: dict[frozenset[PhenomIds], set[str]] = {}
        for ids, title in found:
            titles.setdefault(self.opening[ids], set()).add(title)
        wanted = {(self.opening[ids], title) for ids, title in rows}
        # An untitled row can show a job of any title.
        omitted = 0
        for opening, title in wanted:
            shown = titles.get(opening, set())
            omitted += not (shown & {title, ""} if title else shown)
        return omitted


def read_phenom_results_page(html: str) -> tuple[list[object], int | None] | None:
    """Return a page's rows and usable total, or None when it has no readable result."""
    try:
        payload = extract_phenom_search_payload(html)
    except (ValueError, RecursionError):
        return None
    if payload is None or payload.get("status") not in (None, 200, "200"):
        return None
    data = payload.get("data")
    rows = data.get("jobs") if isinstance(data, dict) else data
    if rows is None:
        rows = []
    if not isinstance(rows, list):
        return None
    total_text = str(payload.get("totalHits"))
    return rows, int(total_text) if total_text.isdecimal() else None


@dataclass
class PhenomEvidence:
    """What rows of one job showed together."""

    in_scope: bool = False
    terms: set[str] = field(default_factory=set)
    location: str = "unknown"
    location_matched: bool = False

    def add(self, other: PhenomEvidence) -> None:
        self.in_scope = self.in_scope or other.in_scope
        self.terms |= other.terms
        # An opening can show several places, so prefer the one of a row that matched by itself.
        if other.location != "unknown" and (
            self.location == "unknown" or (other.location_matched and not self.location_matched)
        ):
            self.location = other.location
            self.location_matched = other.location_matched


class PhenomMatches:
    """Matches the rows of all listings, so any occurrence of a job can supply its title or evidence."""

    def __init__(self, source: SourceConfig, terms: list[str]) -> None:
        self.source = source
        self.terms = terms
        self.scope_keywords = phenom_url_keywords(source.url)
        self.rows: dict[PhenomIds, dict[str, PhenomEvidence]] = {}

    def add(self, rows: list[object]) -> set[PhenomRow]:
        """Record what each row shows, and return the rows that have an identifier."""
        added: set[PhenomRow] = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            ids = phenom_row_ids(row)
            if not any(ids):
                continue
            title = phenom_row_title(row)
            added.add((ids, title))
            location = phenom_job_location(row)
            text = phenom_job_searchable_text(row, title, location)
            in_scope = not self.scope_keywords or bool(helpers.match_terms(text, [self.scope_keywords]))
            terms = set(helpers.match_terms(text, self.terms))
            found = PhenomEvidence(in_scope, terms, location, location_matched=in_scope and bool(terms))
            self.rows.setdefault(ids, {}).setdefault(title, PhenomEvidence()).add(found)
        return added

    def openings(self) -> PhenomOpenings:
        return PhenomOpenings(self.rows)

    def matched(self, openings: PhenomOpenings) -> dict[PhenomRow, PhenomEvidence]:
        """Return what each matching job showed, by one of its rows. Jobs differ by opening or by title."""
        jobs: dict[frozenset[PhenomIds], dict[str, PhenomEvidence]] = {}
        for ids, by_title in self.rows.items():
            job = jobs.setdefault(openings.opening[ids], {})
            for title, found in by_title.items():
                job.setdefault(title, PhenomEvidence()).add(found)
        matched: dict[PhenomRow, PhenomEvidence] = {}
        for opening, job in jobs.items():
            untitled = job.pop("", None) if len(job) > 1 else None
            for title, found in job.items():
                if untitled:
                    found.add(untitled)
                if found.in_scope and found.terms:
                    matched[max(opening), title] = found
        return matched

    def candidates(self, openings: PhenomOpenings) -> dict[str, Candidate]:
        candidates_by_url: dict[str, Candidate] = {}
        for (ids, title), found in self.matched(openings).items():
            candidate = self._candidate(openings.link_id(ids), title or UNTITLED, found)
            helpers.merge_candidate(candidates_by_url, candidate)
        return candidates_by_url

    def _candidate(self, posting_id: str, title: str, found: PhenomEvidence) -> Candidate:
        matched_terms = sorted(found.terms)
        # Track match rules read the notes, so name the evidence rather than the listing.
        evidence = ", ".join(
            f"'{helpers.normalize_whitespace(f'{self.scope_keywords} {term}')}'" for term in matched_terms
        )
        return Candidate(
            employer=self.source.source,
            title=title,
            url=build_phenom_job_url(self.source.url, posting_id, title),
            posting_id=posting_id,
            source_url=self.source.url,
            location=found.location,
            matched_terms=matched_terms,
            notes=f"Enumerated through Phenom search-results HTML for {evidence}",
        )


def read_phenom_listing(
    matches: PhenomMatches,
    keywords: str,
    timeout_seconds: int,
    *,
    deadline: float,
    page_size: int | None,
    max_pages: int,
    passes: int = 1,
) -> PhenomListing:
    """Read one search until it yields its reported total of distinct jobs.

    Each pass requests at most ``max_pages`` pages. A pass that ends short is
    repeated while ``passes`` allow, keeping what earlier passes found. A job
    replaced by another between requests can go unnoticed, as with any paging by
    offset.
    """
    listing = PhenomListing(keywords)
    identities: set[PhenomIds] = set()
    had_unusable_rows = False
    total_disproved = False
    for _ in range(passes):
        offset = 0
        pass_identities: set[PhenomIds] = set()
        pass_rows: set[PhenomRow] = set()
        unusable_rows = False
        listing.problem = "capped"
        for _ in range(max_pages):
            if time.monotonic() >= deadline:
                listing.problem = "out of time"
                return listing
            try:
                html = http.fetch_text(
                    build_phenom_search_url(matches.source.url, keywords, offset, page_size), timeout_seconds
                )
            except Exception as exc:
                listing.problem = "errored"
                listing.suspended = http.is_suspended(exc)
                return listing
            page = read_phenom_results_page(html)
            if page is None:
                listing.problem = "unreadable"
                return listing
            rows, total = page
            listing.pages += 1
            page_rows = matches.add(rows)
            listing.rows |= page_rows
            offset += len(rows)
            page_identities = {phenom_row_identity(row) for row in rows}
            if None in page_identities:
                unusable_rows = True
                page_identities.remove(None)
            repeated = bool(page_rows) and page_rows <= pass_rows
            pass_rows |= page_rows
            pass_identities |= page_identities
            identities |= page_identities
            listing.distinct_jobs = count_phenom_jobs(identities)
            if total is not None:
                # The board can change while it is read, so keep the largest total.
                listing.total = max(listing.total or 0, total)

            # A total below the jobs read in one pass is wrong and proves nothing.
            total_disproved = total_disproved or (
                listing.total is not None and count_phenom_jobs(pass_identities) > listing.total
            )
            total_usable = listing.total is not None and not total_disproved
            read_to_end = total_usable and offset >= listing.total
            if (
                total_usable
                and listing.distinct_jobs >= listing.total
                and not unusable_rows
                and (read_to_end or not had_unusable_rows)
            ):
                listing.problem = ""
                return listing
            if read_to_end:
                listing.problem = "incomplete"
                break
            if not rows or repeated:
                listing.problem = "stalled" if total_usable else "untotalled"
                break
            if passes > 1 and listing.pages == 1 and total_usable and listing.total > len(rows) * max_pages:
                # Out of reach at this page size; leave the requests to the term searches.
                return listing
        had_unusable_rows = had_unusable_rows or unusable_rows
        if listing.problem == "capped":
            return listing
    return listing


def phenom_search_limitations(searches: list[PhenomListing]) -> list[str]:
    by_problem: dict[str, list[str]] = {}
    for search in searches:
        by_problem.setdefault(search.problem, []).append(search.keywords)
    limitations = [
        f"Phenom search payload for '{keywords}' was not found or not readable in the page HTML"
        for keywords in by_problem.get("unreadable", [])
    ]
    if errored := by_problem.get("errored"):
        limitations.append("Errored Phenom searches: " + ", ".join(sorted(set(errored))))
    reasons = {
        "capped": f"Phenom page cap of {PHENOM_MAX_PAGES_PER_TERM} pages per term reached",
        "stalled": "Phenom search repeated or returned an empty page before exhausting the listing",
        "incomplete": "Phenom search returned fewer distinct, identified jobs than its reported total",
        "untotalled": "Phenom search reported no usable total",
        "out of time": f"Phenom scan limit of {PHENOM_SCAN_SECONDS} seconds reached",
        "skipped": "Phenom search skipped after repeated failures",
    }
    limitations.extend(
        f"{reason} for {len(by_problem[problem])} of {len(searches)} searches"
        for problem, reason in reasons.items()
        if problem in by_problem
    )
    return limitations


def discover_phenom_html(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    deadline = time.monotonic() + PHENOM_SCAN_SECONDS
    matches = PhenomMatches(source, terms)
    board = read_phenom_listing(
        matches,
        "",
        timeout_seconds,
        deadline=deadline,
        page_size=PHENOM_BOARD_PAGE_SIZE,
        max_pages=PHENOM_MAX_BOARD_PAGES,
        passes=2,
    )
    searches: list[PhenomListing] = []
    if board.problem or not board.distinct_jobs:
        board_matches = set(matches.matched(matches.openings()))
        scope_keywords = phenom_url_keywords(source.url)
        # A board that yields nothing may be refusing the page size, so search with its default.
        page_size = PHENOM_BOARD_PAGE_SIZE if board.distinct_jobs else None
        failed_in_a_row = 0
        for term in terms:
            keywords = helpers.normalize_whitespace(f"{scope_keywords} {term}")
            if failed_in_a_row >= PHENOM_MAX_FAILED_SEARCHES_IN_A_ROW:
                searches.append(PhenomListing(keywords, problem="skipped"))
                continue
            search = read_phenom_listing(
                matches,
                keywords,
                timeout_seconds,
                deadline=deadline,
                page_size=page_size,
                max_pages=PHENOM_MAX_PAGES_PER_TERM,
            )
            searches.append(search)
            failed_in_a_row = failed_in_a_row + 1 if search.problem in {"errored", "unreadable"} else 0

    listings = [board, *searches]
    limitations = phenom_search_limitations(searches)
    if board.suspended:
        # Fuzzy searches can miss a term that is visible on the whole board.
        limitations.append("Phenom whole-board listing was suspended before all jobs could be checked.")
    openings = matches.openings()
    if searches:
        omitted = openings.missing(board_matches, set().union(*(search.rows for search in searches)))
        if omitted:
            # Searches that miss a known match may miss others the board listing did not reach.
            limitations.append(f"Phenom term searches left out {omitted} matched roles the board listing showed")
    candidates_by_url = matches.candidates(openings)
    direct_job_pages_opened = enrich_phenom_candidate_details(
        candidates_by_url, terms, timeout_seconds, limitations, deadline
    )

    board_label = f"whole board ({board.problem})" if board.problem else "whole board"
    return Coverage(
        source=source.source,
        source_url=source.url,
        discovery_mode=source.discovery_mode,
        cadence_group=source.cadence_group,
        last_checked=source.last_checked,
        due_today=False,
        status="partial" if limitations else "complete",
        listing_pages_scanned=sum(listing.pages for listing in listings),
        search_terms_tried=terms,
        result_pages_scanned=", ".join(
            [board.summary(board_label), *(search.summary(search.keywords) for search in searches)]
        ),
        direct_job_pages_opened=direct_job_pages_opened,
        enumerated_jobs=count_phenom_jobs(set(matches.rows)),
        matched_jobs=len(candidates_by_url),
        limitations=limitations,
        candidates=list(candidates_by_url.values()),
    )


SOURCE = SourceAdapter(modes=("phenom_html",), discover=discover_phenom_html)
