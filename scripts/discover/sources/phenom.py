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
  every term search is.
- Pages with ``from=<offset>`` and without ``s=1``, which makes Phenom drop the
  keyword query.
- Parses the ``phApp.ddo`` / ``eagerLoadRefineSearch`` payload embedded in the
  static HTML; no JavaScript is executed.
- Opens matched job detail pages within the shared ``JD_FETCH_*`` limits and
  stores the embedded ``jobDetail`` description, bounded through
  ``helpers.set_candidate_description``.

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
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse

from discover import helpers, http
from discover.constants import JD_FETCH_HARD_CEILING, JD_FETCH_WALL_CLOCK_BUDGET_SECONDS
from discover.core import Candidate, Coverage, SourceConfig
from discover.registry import SourceAdapter


# Phenom serves at most 500 jobs per page.
PHENOM_BOARD_PAGE_SIZE = 500
PHENOM_MAX_BOARD_PAGES = 20
PHENOM_MAX_PAGES_PER_TERM = 5
PHENOM_DDO_MARKER = "phApp.ddo = "
PHENOM_SEARCH_MARKER = '"eagerLoadRefineSearch":'
PHENOM_SEARCH_PATH = "/search-results"
PHENOM_SEARCH_QUERY_KEYS = {"keywords", "from", "s"}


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


def phenom_job_location(job: dict[str, Any]) -> str:
    location = helpers.normalize_whitespace(helpers.join_text(job.get("cityStateCountry") or job.get("location")))
    if not location:
        parts = (helpers.normalize_whitespace(helpers.join_text(job.get(key))) for key in ("city", "state", "country"))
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
    description = helpers.join_text(job.get("description")) if isinstance(job, dict) else ""
    if description.strip():
        return helpers.strip_html_fragment(description)
    return helpers.visible_text_from_html(html or "")


def enrich_phenom_candidate_details(
    candidates_by_url: dict[str, Candidate],
    timeout_seconds: int,
    limitations: list[str],
) -> tuple[int, int]:
    """Return how many detail pages were opened and how many the fetch limits left out."""
    direct_job_pages_opened = 0
    failed = 0
    deadline = time.monotonic() + JD_FETCH_WALL_CLOCK_BUDGET_SECONDS
    for candidate in candidates_by_url.values():
        if direct_job_pages_opened + failed >= JD_FETCH_HARD_CEILING or time.monotonic() >= deadline:
            break
        try:
            detail_html = http.fetch_text(candidate.url, timeout_seconds)
        except Exception:
            failed += 1
            continue
        direct_job_pages_opened += 1
        helpers.set_candidate_description(candidate, phenom_detail_description(detail_html))
    if failed:
        limitations.append(f"Phenom detail page fetch errored for {failed} of {len(candidates_by_url)} matched roles")
    return direct_job_pages_opened, len(candidates_by_url) - direct_job_pages_opened - failed


@dataclass
class PhenomListing:
    """Everything one search yielded, and why it stopped before being complete."""

    keywords: str
    rows: list[dict[str, Any]] = field(default_factory=list)
    distinct_ids: set[str] = field(default_factory=set)
    total: int | None = None
    pages: int = 0
    problem: str = ""

    def summary(self, label: str) -> str:
        total = "unknown" if self.total is None else self.total
        return f"{label}={self.pages}p/{len(self.distinct_ids)}of{total}"


def phenom_row_id(row: object, *keys: str) -> str:
    if not isinstance(row, dict):
        return ""
    values = (helpers.normalize_whitespace(helpers.join_text(row.get(key))) for key in keys)
    return next((value for value in values if value), "")


def phenom_row_identity(row: object) -> str:
    """Identify a posting; empty unless the row can be identified and matched."""
    # `jobId` can repeat across postings that `totalHits` counts separately.
    return phenom_row_id(row, "jobSeqNo", "jobId", "reqId") if phenom_row_id(row, "title") else ""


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
    total = int(total_text) if total_text.isdecimal() else None
    return rows, None if total == 0 and rows else total


def read_phenom_listing(
    source_url: str,
    keywords: str,
    timeout_seconds: int,
    *,
    page_size: int | None,
    max_pages: int,
    passes: int = 1,
) -> PhenomListing:
    """Read one search until it yields its reported total of distinct jobs.

    Each pass requests at most ``max_pages`` pages. A pass that ends short is
    repeated while ``passes`` allow, keeping what earlier passes found.
    """
    listing = PhenomListing(keywords)
    had_unusable_rows = False
    total_disproved = False
    for _ in range(passes):
        offset = 0
        pass_ids: set[str] = set()
        unusable_rows = False
        listing.problem = "capped"
        for _ in range(max_pages):
            try:
                html = http.fetch_text(
                    build_phenom_search_url(source_url, keywords, offset, page_size), timeout_seconds
                )
            except Exception:
                listing.problem = "errored"
                return listing
            page = read_phenom_results_page(html)
            if page is None:
                listing.problem = "unreadable"
                return listing
            rows, total = page
            listing.pages += 1
            listing.rows.extend(row for row in rows if isinstance(row, dict))
            offset += len(rows)
            page_ids = {phenom_row_identity(row) for row in rows}
            if "" in page_ids:
                unusable_rows = True
                page_ids.remove("")
            repeated = page_ids <= pass_ids
            pass_ids |= page_ids
            listing.distinct_ids |= page_ids
            if total is not None:
                # The board can change while it is read, so keep the largest total.
                listing.total = max(listing.total or 0, total)

            # A total below the jobs read in one pass is wrong and proves nothing.
            total_disproved = total_disproved or (listing.total is not None and len(pass_ids) > listing.total)
            total_usable = listing.total is not None and not total_disproved
            read_to_end = total_usable and offset >= listing.total
            if (
                total_usable
                and len(listing.distinct_ids) >= listing.total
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
    }
    limitations.extend(
        f"{reason} for {len(by_problem[problem])} of {len(searches)} searches"
        for problem, reason in reasons.items()
        if problem in by_problem
    )
    return limitations


def match_phenom_rows(
    source: SourceConfig, terms: list[str], listings: list[tuple[str, PhenomListing]]
) -> tuple[dict[str, Candidate], set[str]]:
    """Match every listed row, so any occurrence of a job can supply the evidence."""
    scope_keywords = phenom_url_keywords(source.url)
    candidates_by_url: dict[str, Candidate] = {}
    rows = [
        (phenom_row_id(row, "jobId", "reqId", "jobSeqNo"), phenom_row_id(row, "title"), row, label)
        for label, listing in listings
        for row in listing.rows
    ]
    titled_ids = {job_id for job_id, title, _, _ in rows if title}
    for job_id, title, row, label in rows:
        # An untitled row would get its own URL, so prefer a titled row of the same job.
        if not job_id or (not title and job_id in titled_ids):
            continue
        title = title or "unknown"
        location = phenom_job_location(row)
        searchable_text = phenom_job_searchable_text(row, title, location)
        if scope_keywords and not helpers.match_terms(searchable_text, [scope_keywords]):
            continue
        matched_terms = sorted(set(helpers.match_terms(searchable_text, terms)))
        if not matched_terms:
            continue
        helpers.merge_candidate(
            candidates_by_url,
            Candidate(
                employer=source.source,
                title=title,
                url=build_phenom_job_url(source.url, job_id, title),
                posting_id=job_id,
                source_url=source.url,
                location=location,
                matched_terms=matched_terms,
                notes=f"Enumerated through Phenom search-results HTML for {label}",
            ),
        )
    return candidates_by_url, {job_id for job_id, _, _, _ in rows if job_id}


def discover_phenom_html(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    board = read_phenom_listing(
        source.url,
        "",
        timeout_seconds,
        page_size=PHENOM_BOARD_PAGE_SIZE,
        max_pages=PHENOM_MAX_BOARD_PAGES,
        passes=2,
    )
    searches: list[PhenomListing] = []
    if board.problem or not board.distinct_ids:
        scope_keywords = phenom_url_keywords(source.url)
        # A board that fails may be rejecting the page size, so search with its default.
        page_size = None if board.problem in {"errored", "unreadable"} else PHENOM_BOARD_PAGE_SIZE
        searches = [
            read_phenom_listing(
                source.url,
                helpers.normalize_whitespace(f"{scope_keywords} {term}"),
                timeout_seconds,
                page_size=page_size,
                max_pages=PHENOM_MAX_PAGES_PER_TERM,
            )
            for term in terms
        ]

    listings = [("the whole board", board), *((f"'{search.keywords}'", search) for search in searches)]
    candidates_by_url, seen_ids = match_phenom_rows(source, terms, listings)
    limitations = phenom_search_limitations(searches)
    direct_job_pages_opened, details_left = enrich_phenom_candidate_details(candidates_by_url, timeout_seconds, limitations)
    status = "partial" if limitations else "complete"
    if details_left:
        # The jobs themselves were listed, so this does not make the coverage partial.
        limitations.append(
            f"Phenom detail fetch limit reached; {details_left} of {len(candidates_by_url)} matched roles not opened"
        )

    board_label = f"whole board ({board.problem})" if board.problem else "whole board"
    return Coverage(
        source=source.source,
        source_url=source.url,
        discovery_mode=source.discovery_mode,
        cadence_group=source.cadence_group,
        last_checked=source.last_checked,
        due_today=False,
        status=status,
        listing_pages_scanned=sum(listing.pages for _, listing in listings),
        search_terms_tried=terms,
        result_pages_scanned=", ".join(
            [board.summary(board_label), *(search.summary(search.keywords) for search in searches)]
        ),
        direct_job_pages_opened=direct_job_pages_opened,
        enumerated_jobs=len(seen_ids),
        matched_jobs=len(candidates_by_url),
        limitations=limitations,
        candidates=list(candidates_by_url.values()),
    )


SOURCE = SourceAdapter(modes=("phenom_html",), discover=discover_phenom_html)
