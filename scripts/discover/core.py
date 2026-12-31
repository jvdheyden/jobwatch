"""Core models and dispatch helpers for deterministic job discovery."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from discover.descriptions import DescriptionFailure, DescriptionSource


@dataclass
class DescriptionSections:
    """Plain-text role evidence and lower-priority context from one detail page."""

    primary: list[tuple[str, str]] = field(default_factory=list)
    extra: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class SourceConfig:
    source: str
    url: str
    discovery_mode: str
    last_checked: str | None
    cadence_group: str
    filters: dict[str, list[str]] = field(default_factory=dict)
    source_id: str = ""


@dataclass
class SourceTermRule:
    terms: list[str]
    mode: str = "append"


@dataclass
class Candidate:
    employer: str
    title: str
    url: str
    source_url: str
    alternate_url: str = ""
    location: str = "unknown"
    remote: str = "unknown"
    matched_terms: list[str] = field(default_factory=list)
    notes: str = ""
    description: str = ""
    description_truncated: bool = False
    posting_id: str = ""
    identity_ambiguous: bool = False
    # A suspended provider read could have supplied more searchable text.
    # Only needed until track filtering, never for description-only requests.
    search_evidence_incomplete: bool = False
    description_source: DescriptionSource = "unknown"
    description_failure_reason: DescriptionFailure | None = None


@dataclass
class Coverage:
    source: str
    source_url: str
    discovery_mode: str
    cadence_group: str
    last_checked: str | None
    due_today: bool
    status: str
    listing_pages_scanned: int | str
    search_terms_tried: list[str]
    result_pages_scanned: str
    direct_job_pages_opened: int
    enumerated_jobs: int
    matched_jobs: int
    limitations: list[str] = field(default_factory=list)
    candidates: list[Candidate] = field(default_factory=list)
    source_id: str = ""
    filters: dict[str, list[str]] = field(default_factory=dict)
    filter_rejections: list[dict[str, str]] = field(default_factory=list)


@dataclass
class BrowserPageResult:
    candidates: list[Candidate]
    raw_ids: list[str]
    visible_results: int
    declared_total: int | None
    page_signature: str
    limitations: list[str] = field(default_factory=list)
    page_count: int | None = None


@dataclass
class BrowserEnrichmentResult:
    direct_job_pages_opened: int = 0
    limitations: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class BrowserStrategy:
    search_url_builder: Callable[[SourceConfig, str, int], str]
    extract_page: Callable[[Any, SourceConfig, str, list[str], int], BrowserPageResult]
    prepare_page: Callable[[Any], None] | None = None
    advance_page: Callable[[Any, SourceConfig, str, int], bool] | None = None
    enrich_candidates: Callable[[Any, dict[str, Candidate], list[str], int], BrowserEnrichmentResult] | None = None
    supports_pagination: bool = False
    cumulative_results: bool = False
    page_size: int | None = None
    max_pages: int = 1


def partial_browser_unavailable_coverage(source: SourceConfig, terms: list[str], limitation: str) -> Coverage:
    return Coverage(
        source=source.source,
        source_url=source.url,
        discovery_mode=source.discovery_mode,
        cadence_group=source.cadence_group,
        last_checked=source.last_checked,
        due_today=False,
        status="partial",
        listing_pages_scanned="unknown",
        search_terms_tried=terms,
        result_pages_scanned="unknown",
        direct_job_pages_opened=0,
        enumerated_jobs=0,
        matched_jobs=0,
        limitations=[limitation],
        candidates=[],
        source_id=source.source_id,
        filters={key: list(values) for key, values in source.filters.items()},
    )


def attach_source_identity(source: SourceConfig, coverage: Coverage) -> Coverage:
    coverage.source_id = coverage.source_id or source.source_id or source.source
    coverage.filters = {key: list(values) for key, values in source.filters.items()}
    return coverage


def failed_coverage(source: SourceConfig, terms: list[str], limitation: str) -> Coverage:
    return Coverage(
        source=source.source,
        source_url=source.url,
        discovery_mode=source.discovery_mode,
        cadence_group=source.cadence_group,
        last_checked=source.last_checked,
        due_today=False,
        status="failed",
        listing_pages_scanned="unknown",
        search_terms_tried=terms,
        result_pages_scanned="unknown",
        direct_job_pages_opened=0,
        enumerated_jobs=0,
        matched_jobs=0,
        limitations=[limitation],
        candidates=[],
        source_id=source.source_id,
        filters={key: list(values) for key, values in source.filters.items()},
    )


class DescriptionBudgetExhausted(Exception):
    """Raised by a description fetcher that ran out of the enrichment deadline."""


def enrich_candidate_descriptions(
    coverage: Coverage,
    timeout_seconds: int,
    *,
    char_budget: int | None = None,
    max_seconds: float | None = None,
    max_fetches: int | None = None,
) -> None:
    """Fetch each matched candidate's URL and store the JD body in `description`.

    `notion_site` candidates are read through the Notion page API instead of
    their HTML, which is only a JavaScript shell.

    The runner calls this after track filtering, so only candidates that
    survived both term matching and track filters trigger a fetch. Candidates a
    provider already populated are skipped. Fetches continue until the wall-clock budget
    (`max_seconds`) is exhausted, or the hard ceiling (`max_fetches`) is reached
    as a runaway-protection safety net. Per-candidate fetch failures are recorded
    as a single coverage limitation rather than aborting; budget exhaustion is
    recorded separately so coverage truncation stays visible.
    """

    if coverage.discovery_mode == "phenom_html":
        # The provider opens these pages itself, within one time limit for its whole scan.
        return

    import time

    from discover import helpers, http
    from discover.constants import (
        JD_DESCRIPTION_CHAR_BUDGET,
        JD_FETCH_HARD_CEILING,
        JD_FETCH_WALL_CLOCK_BUDGET_SECONDS,
    )
    from discover.descriptions import is_bundeswehr_loading_shell

    if char_budget is None:
        char_budget = JD_DESCRIPTION_CHAR_BUDGET
    if max_seconds is None:
        max_seconds = JD_FETCH_WALL_CLOCK_BUDGET_SECONDS
    if max_fetches is None:
        max_fetches = JD_FETCH_HARD_CEILING

    attempts = 0
    failures = 0
    closed_urls: set[str] = set()
    budget_exhausted_at: int | None = None
    unattempted_from = len(coverage.candidates)
    started_at = time.monotonic()
    deadline = started_at + max_seconds

    # Fetchers return the body, its provenance and any observed empty-body reason.
    if coverage.discovery_mode == "notion_site":
        # A notion.site page's HTML is only a JavaScript shell, so read the
        # posting's blocks through the Notion API and never fall back to HTML.
        # One posting can take several requests, so the fetcher checks the
        # shared deadline before each one.
        from discover.sources.notion import fetch_notion_description

        def fetch_description(url: str, timeout: int) -> tuple[str | None, DescriptionSource, DescriptionFailure | None]:
            return fetch_notion_description(url, timeout, deadline=deadline), "detail_api", None
    elif coverage.discovery_mode == "enbw_phenom":
        from discover.sources.enbw import fetch_enbw_job_description

        def fetch_description(url: str, timeout: int) -> tuple[str | None, DescriptionSource, DescriptionFailure | None]:
            return fetch_enbw_job_description(url, timeout), "structured_data", None
    else:
        description_source: DescriptionSource = "html"
        headers = None
        if coverage.discovery_mode == "bnd_career_search":
            from discover.sources.public_service import BND_HTTP_HEADERS

            headers = BND_HTTP_HEADERS
        if coverage.discovery_mode in {"thales_html", "thales_browser"}:
            from discover.sources.thales import thales_description as extract_description

            # This extractor can return embedded structured data or visible HTML.
            description_source = "unknown"
        elif coverage.discovery_mode == "workday_api":
            from discover.sources.workday import workday_html_description as extract_description

            description_source = "structured_data"
        elif coverage.discovery_mode == "auswaertiges_amt_json":
            from discover.sources.public_service import auswaertiges_amt_description as extract_description
        else:
            extract_description = helpers.visible_text_from_html

        def fetch_description(
            url: str, timeout: int,
        ) -> tuple[str | DescriptionSections | None, DescriptionSource, DescriptionFailure | None]:
            html = http.fetch_text(url, timeout, headers=headers) if headers else http.fetch_text(url, timeout)
            empty_reason = "empty_response" if not html.strip() else None
            if coverage.discovery_mode == "apple_jobs":
                return html, description_source, empty_reason
            if coverage.discovery_mode == "eightfold_api":
                from discover.sources.eightfold import extract_eightfold_json_ld_description

                structured_description = extract_eightfold_json_ld_description(html)
                if structured_description:
                    return helpers.visible_text_from_html(structured_description), "structured_data", None
            return extract_description(html), description_source, empty_reason

    for index, candidate in enumerate(coverage.candidates):
        if candidate.description:
            continue
        if attempts >= max_fetches or time.monotonic() - started_at >= max_seconds:
            budget_exhausted_at = attempts
            unattempted_from = index
            break
        url = candidate.url
        if not url or not url.lower().startswith(("http://", "https://")):
            continue
        # Failed fetches count toward the hard ceiling too, so a source full of
        # dead links cannot spin through unbounded fetch attempts.
        attempts += 1
        try:
            text, provenance, empty_reason = fetch_description(url, timeout_seconds)
            if coverage.discovery_mode == "apple_jobs" and text is not None:
                from discover.sources.apple import set_apple_detail_description

                set_apple_detail_description(candidate, text, char_budget=char_budget)
                if candidate.description:
                    continue
                text = helpers.visible_text_from_html(text)
        except DescriptionBudgetExhausted:
            candidate.description_failure_reason = "budget_exhausted"
            budget_exhausted_at = attempts
            unattempted_from = index + 1
            break
        except Exception as exc:
            candidate.description_failure_reason = http.description_request_failure(exc)
            failures += 1
            continue
        if text is None:
            closed_urls.add(url)
            continue
        if isinstance(text, DescriptionSections):
            helpers.set_candidate_description_sections(
                candidate, text.primary, extra_sections=text.extra, char_budget=char_budget, source=provenance,
            )
            if not candidate.description:
                candidate.description_failure_reason = empty_reason or "extraction_failed"
            continue
        if coverage.discovery_mode == "bundeswehr_jobsuche" and is_bundeswehr_loading_shell(text):
            candidate.description_failure_reason = "application_shell"
            failures += 1
            continue
        if not text and coverage.discovery_mode in {"workday_api", "enbw_phenom", "thales_browser"}:
            candidate.description_failure_reason = empty_reason or "extraction_failed"
            failures += 1
            continue
        helpers.set_candidate_description(candidate, text, char_budget=char_budget, source=provenance)
        if not candidate.description:
            candidate.description_failure_reason = empty_reason or "extraction_failed"
    for candidate in coverage.candidates[unattempted_from:]:
        if (not candidate.description and candidate.description_failure_reason is None
                and candidate.url and candidate.url.lower().startswith(("http://", "https://"))):
            candidate.description_failure_reason = "budget_exhausted"
    if closed_urls:
        coverage.candidates[:] = [candidate for candidate in coverage.candidates if candidate.url not in closed_urls]
        coverage.matched_jobs = len(coverage.candidates)
    if failures:
        coverage.limitations.append(f"JD fetch failed for {failures} candidate(s)")
        if coverage.discovery_mode == "enbw_phenom" and coverage.status == "complete":
            coverage.status = "partial"
    if budget_exhausted_at is not None:
        unfilled = sum(1 for c in coverage.candidates if not c.description)
        coverage.limitations.append(
            f"JD fetch budget exhausted after {budget_exhausted_at} fetch attempt(s); "
            f"{unfilled} candidate(s) left without description"
        )
    if failures and coverage.discovery_mode == "thales_browser" and coverage.status == "complete":
        coverage.status = "partial"


def discover_source(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    """Dispatch a source through the provider registry with legacy failure semantics."""

    from discover.pacing import request_budget
    from discover.registry import load_registry

    adapter = load_registry().get(source.discovery_mode)
    if not adapter:
        return failed_coverage(source, terms, f"Unsupported discovery_mode: {source.discovery_mode}")
    try:
        with request_budget():
            return attach_source_identity(source, adapter.discover(source, terms, timeout_seconds))
    except Exception as exc:  # pragma: no cover - defensive output for live runs
        return failed_coverage(source, terms, f"{type(exc).__name__}: {exc}")
