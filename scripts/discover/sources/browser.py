"""Playwright-backed browser discovery providers."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlencode, urljoin

from discover import helpers, http
from discover.constants import DEFAULT_BROWSER_TIMEOUT_MS, MAX_BROWSER_PAGES
from discover.core import (
    Enumeration,
    EnumerationOutcome,
    BrowserEnrichmentResult,
    BrowserPageResult,
    BrowserStrategy,
    Candidate,
    Coverage,
    SourceConfig,
    partial_browser_unavailable_coverage,
)
from discover.registry import SourceAdapter
from discover.pacing import RequestDeferred, budget_context, policy_context
from discover.progress import active_progress


GOOGLE_RESULTS_PAGE_SIZE = 20
GOOGLE_MAX_RESULT_PAGES = 15
GIZ_JOBS_CATALOG_URL = "https://jobs.giz.de/index.php?ac=search_result"
GIZ_JOBS_SEARCH_API_URL = "https://giz-beesite-production-gjb.app.beesite.de/search/"
GIZ_RESULTS_PAGE_SIZE = 10
GOOGLE_LOCATION_FILTERS = (
    "Munich, Germany",
    "Zurich, Switzerland",
    "London, UK",
    "New York, NY, USA",
)

META_CARD_SELECTOR = 'a[href^="/profile/job_details/"]'
META_EMPTY_MESSAGE = "There are currently no open roles matching your search."
META_PAGE_LABEL = re.compile(r"^Page (\d+) of (\d+)$", flags=re.MULTILINE)
META_NEXT_PAGE_SELECTOR = '[role="button"][aria-label="Button to select next week"]:not([aria-disabled="true"])'
META_COOKIE_DIALOG_SELECTOR = '[role="dialog"]:visible:has-text("Accept cookies from Meta Careers on this browser?")'
META_MAX_RESULT_PAGES = 25
META_PROGRESS_PREFIX = "meta-replay:"

META_TASK_HEADINGS = (
    "Responsibilities",
    "What You'll Do",
    "What You Will Do",
)
META_MINIMUM_QUALIFICATION_HEADINGS = (
    "Minimum Qualifications",
    "Qualifications",
    "Requirements",
)
META_PREFERRED_QUALIFICATION_HEADINGS = ("Preferred Qualifications",)
META_DETAIL_STOP_HEADINGS = (
    *META_TASK_HEADINGS,
    *META_MINIMUM_QUALIFICATION_HEADINGS,
    *META_PREFERRED_QUALIFICATION_HEADINGS,
    "Locations",
    "About Meta",
    "About Us",
    "Team",
    "Job Interviews",
    "Culture",
    "Benefits",
    "Compensation",
    "Equal Employment Opportunity",
)
META_DETAIL_IGNORED_LINES = {
    "Apply to Job",
    "Save Job",
    "Share Job",
    "See all jobs",
    "Show more",
    "Read more",
}


match_terms = helpers.match_terms
normalize_for_matching = helpers.normalize_for_matching
normalize_url_without_fragment = helpers.normalize_url_without_fragment
normalize_whitespace = helpers.normalize_whitespace
slugify_title = helpers.slugify_title
split_visible_lines = helpers.split_visible_lines
strip_html_fragment = helpers.strip_html_fragment
truncate_text = helpers.truncate_text
join_text = helpers.join_text
merge_candidate = helpers.merge_candidate


def load_sync_playwright() -> Any:
    from playwright.sync_api import sync_playwright  # type: ignore

    return sync_playwright


def playwright_import_missing_coverage(source: SourceConfig, terms: list[str], detail: str) -> Coverage:
    return partial_browser_unavailable_coverage(source, terms, f"Playwright is not installed; {detail}")


def playwright_browsers_missing_coverage(source: SourceConfig, terms: list[str], exc: BaseException) -> Coverage | None:
    message = normalize_whitespace(str(exc))
    lowered = message.lower()
    if "executable doesn't exist" not in lowered:
        return None
    if "playwright install" not in lowered and "chromium" not in lowered and "chrome-headless-shell" not in lowered:
        return None
    return partial_browser_unavailable_coverage(
        source,
        terms,
        "Playwright browser binaries are not installed; run ./.venv/bin/python -m playwright install chromium",
    )


def google_search_url(source: SourceConfig, term: str, page_num: int) -> str:
    params: list[tuple[str, str | int]] = [("q", term)]
    params.extend(("location", location) for location in google_location_filters(source))
    params.extend(("degree", normalize_google_degree_filter(degree)) for degree in google_degree_filters(source))
    if page_num > 1:
        params.append(("page", page_num))
    return f"{source.url}?{urlencode(params)}"


def google_location_filters(source: SourceConfig) -> list[str]:
    return source.filters.get("location") or list(GOOGLE_LOCATION_FILTERS)


def google_degree_filters(source: SourceConfig) -> list[str]:
    return source.filters.get("degree") or []


def normalize_google_degree_filter(value: str) -> str:
    normalized = re.sub(r"[^a-z0-9]+", "", value.lower())
    aliases = {
        "phd": "DOCTORATE",
        "doctorate": "DOCTORATE",
        "doctoral": "DOCTORATE",
    }
    return aliases.get(normalized, value)


def google_filter_note(source: SourceConfig) -> str:
    note_parts = [f"locations={', '.join(google_location_filters(source))}"]
    degree_filters = google_degree_filters(source)
    if degree_filters:
        note_parts.append(f"degree={', '.join(degree_filters)}")
    return " ".join(note_parts)


def meta_search_url(source: SourceConfig, term: str, page_num: int) -> str:
    del page_num
    base = urljoin(source.url.rstrip("/") + "/", "/jobsearch")
    return f"{base}?{urlencode({'q': term})}"


def giz_search_url(source: SourceConfig, term: str, page_num: int) -> str:
    del source, page_num
    params = {
        "ac": "search_result",
        "search_criterion_keyword": term,
        "btn_dosearch": "1",
        "language": "2",
    }
    return f"https://jobs.giz.de/index.php?{urlencode(params)}"


def prepare_giz_results(page: Any) -> None:
    try:
        page.wait_for_function(
            "() => !document.querySelector('[data-gjb-hidden-until-loaded]')?.hidden",
            timeout=10000,
        )
    except Exception:
        page.wait_for_timeout(1000)


def advance_giz_results(page: Any, source: SourceConfig, term: str, page_num: int) -> bool:
    del source, term
    next_link = page.locator('ul.pagination a[title="Next page"]').first
    if not next_link.count():
        return False
    parent_class = next_link.locator("xpath=parent::li").get_attribute("class") or ""
    if "disabled" in parent_class.split():
        return False

    first_link = page.locator('a[href*="ac=jobad"]').first
    current_first = first_link.get_attribute("href") if first_link.count() else ""
    next_link.click(timeout=5000)
    for _ in range(20):
        page.wait_for_timeout(250)
        active_page = page.locator("ul.pagination li.active a").first
        active_label = active_page.inner_text().strip() if active_page.count() else ""
        first_link = page.locator('a[href*="ac=jobad"]').first
        next_first = first_link.get_attribute("href") if first_link.count() else ""
        if active_label == str(page_num) and next_first != current_first:
            return True
    return False


def giz_api_search_url(term: str, page_num: int) -> str:
    payload = {
        "LanguageCode": "EN",
        "SearchParameters": {
            "FirstItem": (page_num - 1) * GIZ_RESULTS_PAGE_SIZE + 1,
            "CountItem": GIZ_RESULTS_PAGE_SIZE,
            "Sort": [{"Criterion": "PublicationStartDate", "Direction": "DESC"}],
            "MatchedObjectDescriptor": [
                "ID",
                "PositionTitle",
                "PositionURI",
                "PositionLocation.CountryName",
                "PositionLocation.CityName",
                "JobCategory.Name",
                "PublicationEndDate",
            ],
        },
        "SearchCriteria": [
            {
                "CriterionName": "PositionFormattedDescription.Content",
                "CriterionValue": [term],
            },
            {
                "CriterionName": "PublicationChannel.Code",
                "CriterionValue": ["12"],
            },
        ],
    }
    return f"{GIZ_JOBS_SEARCH_API_URL}?{urlencode({'data': json.dumps(payload, separators=(',', ':'))})}"


def giz_location_from_descriptor(descriptor: dict[str, Any]) -> str:
    raw_locations = descriptor.get("PositionLocation")
    if not isinstance(raw_locations, list):
        return "unknown"
    locations: list[str] = []
    for raw_location in raw_locations:
        if not isinstance(raw_location, dict):
            continue
        city = normalize_whitespace(str(raw_location.get("CityName") or ""))
        country = normalize_whitespace(str(raw_location.get("CountryName") or ""))
        location = city or country
        if location and location not in locations:
            locations.append(location)
    return "; ".join(locations) or "unknown"


def extract_giz_detail_text(detail_html: str) -> str:
    detail_text = helpers.visible_text_from_html(detail_html)
    start_matches = [
        match
        for pattern in (r"\bJob[- ]ID\s*:", r"\bEinsatzort\s*:?", r"\bLocation\s*:?")
        if (match := re.search(pattern, detail_text, flags=re.IGNORECASE))
    ]
    if start_matches:
        detail_text = detail_text[min(match.start() for match in start_matches) :]
    stop_matches = [
        match.start()
        for pattern in (
            r"\bJavaScript is disabled\b",
            r"\bBitte aktivieren Sie JavaScript\b",
        )
        if (match := re.search(pattern, detail_text, flags=re.IGNORECASE))
    ]
    if stop_matches:
        detail_text = detail_text[: min(stop_matches)]
    return normalize_whitespace(detail_text)


def extract_giz_detail_location(detail_text: str) -> str:
    match = re.search(
        r"(?:Einsatzort|Location)\s*:?\s*(.+?)"
        r"(?=\s+(?:Einsatzzeitraum|Period of assignment|Fachgebiet|Field of activity|"
        r"Art der Anstellung|Type of employment|Bewerbungsfrist|Application deadline|"
        r"Tätigkeitsbereich|Your tasks|Ihre Aufgaben)\s*:?|$)",
        detail_text,
        flags=re.IGNORECASE,
    )
    return normalize_whitespace(match.group(1)) if match else "unknown"


def discover_giz_jobs_api(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    candidates_by_url: dict[str, Candidate] = {}
    raw_seen_ids: set[str] = set()
    limitations: list[str] = []
    result_summaries: list[str] = []
    listing_pages_scanned = 0

    for term in terms:
        term_pages_scanned = 0
        term_seen_urls: set[str] = set()
        term_declared_total: int | None = None
        term_page_signatures: set[tuple[str, ...]] = set()
        page_num = 1
        while page_num <= MAX_BROWSER_PAGES:
            page_label = f"GIZ search API for '{term}' page {page_num}"
            try:
                response = http.fetch_json(giz_api_search_url(term, page_num), timeout_seconds)
            except Exception as exc:
                limitations.append(f"{page_label} could not be read: {exc}")
                break

            search_result = response.get("SearchResult") if isinstance(response, dict) else None
            if not isinstance(search_result, dict):
                limitations.append(f"{page_label} returned an invalid search response")
                break
            items = search_result.get("SearchResultItems")
            if not isinstance(items, list):
                limitations.append(f"{page_label} returned an invalid result list")
                break

            try:
                declared_total = int(str(search_result.get("SearchResultCountAll")))
                page_count = int(str(search_result.get("SearchResultCount", len(items))))
            except ValueError:
                limitations.append(f"{page_label} returned invalid result counts")
            else:
                if page_count == len(items) and declared_total >= page_count:
                    term_declared_total = max(term_declared_total or 0, declared_total)
                else:
                    limitations.append(f"{page_label} returned inconsistent result counts")

            page_urls: list[str] = []
            parsed_items: list[tuple[dict[str, Any], str]] = []
            for item in items:
                descriptor = item.get("MatchedObjectDescriptor", {}) if isinstance(item, dict) else {}
                if not isinstance(descriptor, dict):
                    continue
                url = normalize_url_without_fragment(str(descriptor.get("PositionURI") or ""))
                if not url:
                    continue
                page_urls.append(url)
                parsed_items.append((descriptor, url))

            signature = tuple(page_urls)
            if signature and signature in term_page_signatures:
                limitations.append(f"GIZ search API repeated a result page for '{term}'")
                break
            if signature:
                term_page_signatures.add(signature)

            term_pages_scanned += 1
            listing_pages_scanned += 1
            term_seen_urls.update(page_urls)
            for descriptor, url in parsed_items:
                raw_seen_ids.add(url)
                matched_terms = sorted(set([term, *match_terms(join_text(descriptor), terms)]))
                merge_candidate(
                    candidates_by_url,
                    Candidate(
                        employer=source.source,
                        title=normalize_whitespace(str(descriptor.get("PositionTitle") or "")) or "unknown",
                        url=url,
                        source_url=source.url,
                        location=giz_location_from_descriptor(descriptor),
                        matched_terms=matched_terms,
                        notes=f"GIZ career search API q='{term}' page={page_num}",
                    ),
                )

            if not parsed_items or (
                term_declared_total is not None and page_num * GIZ_RESULTS_PAGE_SIZE >= term_declared_total
            ):
                break
            if page_num == MAX_BROWSER_PAGES:
                limitations.append(
                    f"GIZ search API for '{term}' hit the page cap ({MAX_BROWSER_PAGES}) "
                    f"after {len(term_seen_urls)} of {term_declared_total or 'unknown'} results"
                )
                break
            page_num += 1

        term_unique_total = len(term_seen_urls)
        if term_declared_total is not None and term_unique_total < term_declared_total:
            limitations.append(
                f"GIZ search API returned {term_unique_total} unique vacancies for '{term}' "
                f"out of {term_declared_total} reported"
            )
        declared_label = term_declared_total if term_declared_total is not None else "unknown"
        result_summaries.append(f"{term}={term_pages_scanned}page/{term_unique_total}of{declared_label}")

    detail_failures = 0
    missing_details = 0
    direct_job_pages_opened = 0
    for candidate in candidates_by_url.values():
        try:
            detail_html = http.fetch_text(candidate.url, timeout_seconds)
        except Exception:
            detail_failures += 1
            continue
        direct_job_pages_opened += 1
        detail_text = extract_giz_detail_text(detail_html)
        if not detail_text:
            missing_details += 1
            continue
        detail_location = extract_giz_detail_location(detail_text)
        if detail_location != "unknown":
            candidate.location = detail_location
        candidate.matched_terms = sorted(set(candidate.matched_terms + match_terms(detail_text, terms)))
        helpers.set_candidate_description(candidate, detail_text)

    if detail_failures:
        limitations.append(f"GIZ detail fetch failed for {detail_failures} matched role(s)")
    if missing_details:
        limitations.append(f"GIZ detail parsing yielded no substantive text for {missing_details} matched role(s)")

    return Coverage(
        source=source.source,
        source_url=source.url,
        discovery_mode=source.discovery_mode,
        cadence_group=source.cadence_group,
        last_checked=source.last_checked,
        due_today=False,
        status="partial" if limitations else "complete",
        listing_pages_scanned=listing_pages_scanned,
        search_terms_tried=terms,
        result_pages_scanned=", ".join(result_summaries) if result_summaries else "none",
        direct_job_pages_opened=direct_job_pages_opened,
        enumerated_jobs=len(raw_seen_ids),
        matched_jobs=len(candidates_by_url),
        limitations=limitations,
        candidates=list(candidates_by_url.values()),
    )


def extract_visible_text_section(text: str, headings: tuple[str, ...], stop_headings: tuple[str, ...]) -> str:
    return helpers.extract_visible_text_section(
        text,
        headings,
        stop_headings,
        ignored_lines=META_DETAIL_IGNORED_LINES,
    )


def extract_meta_detail_sections(detail_text: str, *, title: str = "") -> dict[str, str]:
    task_headings = (*META_TASK_HEADINGS, f"{title} Responsibilities") if title else META_TASK_HEADINGS
    stop_headings = (*META_DETAIL_STOP_HEADINGS, f"{title} Responsibilities") if title else META_DETAIL_STOP_HEADINGS
    tasks = extract_visible_text_section(detail_text, task_headings, stop_headings)
    minimum_qualifications = extract_visible_text_section(
        detail_text,
        META_MINIMUM_QUALIFICATION_HEADINGS,
        stop_headings,
    )
    preferred_qualifications = extract_visible_text_section(
        detail_text,
        META_PREFERRED_QUALIFICATION_HEADINGS,
        stop_headings,
    )
    qualifications = "; ".join(part for part in [minimum_qualifications, preferred_qualifications] if part)
    return {
        "tasks": tasks,
        "qualifications": qualifications,
    }


def apply_meta_detail_text(candidate: Candidate, detail_text: str, terms: list[str]) -> bool:
    sections = extract_meta_detail_sections(detail_text, title=candidate.title)
    detail_text_for_matching = " ".join(part for part in sections.values() if part)
    original_terms = list(candidate.matched_terms)
    original_description = candidate.description
    if detail_text_for_matching:
        candidate.matched_terms = sorted(set(candidate.matched_terms + match_terms(detail_text_for_matching, terms)))
        helpers.set_candidate_description(candidate, " ".join(
            f"{label}: {sections[key]}"
            for label, key in (("Responsibilities", "tasks"), ("Qualifications", "qualifications"))
            if sections[key]
        ))

    original_notes = candidate.notes
    note_parts = [candidate.notes] if candidate.notes else []
    if sections["tasks"]:
        task_note = f"Tasks: {truncate_text(sections['tasks'], 260)}"
        if not candidate.notes or task_note not in candidate.notes:
            note_parts.append(task_note)
    if sections["qualifications"]:
        qualifications_note = f"Qualifications: {truncate_text(sections['qualifications'], 260)}"
        if not candidate.notes or qualifications_note not in candidate.notes:
            note_parts.append(qualifications_note)

    updated_notes = "; ".join(dict.fromkeys(part for part in note_parts if part))
    candidate.notes = updated_notes
    return candidate.notes != original_notes or candidate.matched_terms != original_terms


def enrich_meta_candidates(
    page: Any,
    candidates_by_url: dict[str, Candidate],
    terms: list[str],
    timeout_ms: int,
) -> BrowserEnrichmentResult:
    if not candidates_by_url:
        return BrowserEnrichmentResult()

    context = page.context
    browser_attr = getattr(context, "browser", None)
    browser = browser_attr() if callable(browser_attr) else browser_attr
    if browser is not None:
        detail_page = browser.new_page(viewport={"width": 1440, "height": 2200})
    else:
        detail_page = context.new_page()
    opened_pages = 0
    missing_detail_urls: list[str] = []

    try:
        for candidate in sorted(candidates_by_url.values(), key=lambda item: item.url):
            try:
                response = detail_page.goto(candidate.url, wait_until="domcontentloaded",
                                            timeout=meta_timeout(timeout_ms))
                if meta_access_denied(response):
                    missing_detail_urls.append(candidate.url)
                    continue
            except Exception:
                missing_detail_urls.append(candidate.url)
                continue
            opened_pages += 1
            try:
                detail_page.wait_for_function(
                    """
                    () => {
                      const text = (document.body && document.body.innerText || '').toLowerCase();
                      return text.includes('responsibilities')
                        || text.includes('minimum qualifications')
                        || text.includes('preferred qualifications')
                        || text.includes('not logged in');
                    }
                    """,
                    timeout=meta_timeout(5000),
                )
            except Exception:
                pass
            try:
                detail_text = detail_page.locator("body").inner_text(timeout=meta_timeout(5000))
            except Exception:
                missing_detail_urls.append(candidate.url)
                continue
            if not apply_meta_detail_text(candidate, detail_text, terms):
                missing_detail_urls.append(candidate.url)
    finally:
        detail_page.close()

    limitations: list[str] = []
    if missing_detail_urls:
        limitations.append(
            f"Meta detail page enrichment yielded no substantive role detail for {len(missing_detail_urls)} of {len(candidates_by_url)} matched roles"
        )

    return BrowserEnrichmentResult(
        direct_job_pages_opened=opened_pages,
        limitations=limitations,
    )


def google_public_job_url(source: SourceConfig, job_id: str, title: str) -> str:
    base = source.url.rstrip("/")
    if not job_id or job_id == "unknown":
        return base
    slug = slugify_title(title)
    if slug:
        return f"{base}/{job_id}-{slug}"
    return f"{base}/{job_id}"


def build_google_candidate_notes(
    source: SourceConfig,
    term: str,
    page_num: int,
    *,
    summary: str,
    responsibilities: str,
    requirements: str,
) -> str:
    note_parts = [
        (
            f"Google browser search q='{term}' {google_filter_note(source)} "
            f"page={page_num}; public overview URL synthesized from Google ds:1 payload"
        )
    ]
    if summary:
        note_parts.append(f"Summary: {truncate_text(summary, 220)}")
    if responsibilities:
        note_parts.append(f"Tasks: {truncate_text(responsibilities, 260)}")
    if requirements:
        note_parts.append(f"Qualifications: {truncate_text(requirements, 260)}")
    return "; ".join(note_parts)


def bosch_search_url(source: SourceConfig, term: str, page_num: int) -> str:
    del page_num
    return f"{source.url.rstrip('/')}/?{urlencode({'search': term})}"


def accept_bosch_cookies(page: Any) -> None:
    host = page.locator("dock-privacy-settings").first
    if not host.count():
        return
    host.evaluate(
        """
(el) => {
  const root = el.shadowRoot;
  const button = root && Array.from(root.querySelectorAll('button')).find(
    (candidate) => (candidate.innerText || '').includes('Alles akzeptieren')
  );
  if (button) button.click();
}
"""
    )
    page.wait_for_timeout(500)
    page.locator("dock-privacy-settings").evaluate_all(
        """
(elements) => {
  for (const element of elements) {
    element.remove();
  }
}
"""
    )
    page.wait_for_timeout(250)


def advance_bosch_results(page: Any, source: SourceConfig, term: str, page_num: int) -> bool:
    del source, term, page_num
    button = page.locator('button:has-text("Weitere Ergebnisse laden"), button:has-text("Load more results")').first
    if not button.count():
        return False
    before_count = page.locator('a[href*="/job/"][href*="searchTerm="]').count()
    button.scroll_into_view_if_needed(timeout=5000)
    button.evaluate("(element) => element.click()")
    for _ in range(12):
        page.wait_for_timeout(500)
        after_count = page.locator('a[href*="/job/"][href*="searchTerm="]').count()
        if after_count > before_count:
            return True
    return False


def accept_thales_cookies(page: Any) -> None:
    accept = page.get_by_role("button", name="Accept").first
    if accept.count():
        accept.click(timeout=5000)
        page.wait_for_timeout(500)
    page.locator('[ph-module="gdpr"]').evaluate_all(
        """
(elements) => {
  for (const element of elements) {
    element.remove();
  }
}
"""
    )
    page.wait_for_timeout(250)


def extract_google_jobs(page: Any, source: SourceConfig, term: str, terms: list[str], page_num: int) -> BrowserPageResult:
    scripts = page.locator("script").all_inner_texts()
    target = next((script for script in scripts if "key: 'ds:1'" in script and "data:" in script), None)
    if not target:
        return BrowserPageResult(
            candidates=[],
            raw_ids=[],
            visible_results=0,
            declared_total=None,
            page_signature=f"{term}:{page_num}:missing-ds1",
            limitations=["Google ds:1 payload not found in rendered page"],
        )
    match = re.search(r"data:(\[.*\]),\s*sideChannel:", target, re.DOTALL)
    if not match:
        return BrowserPageResult(
            candidates=[],
            raw_ids=[],
            visible_results=0,
            declared_total=None,
            page_signature=f"{term}:{page_num}:unparseable-ds1",
            limitations=["Google ds:1 payload could not be parsed"],
        )

    try:
        payload = json.loads(match.group(1))
    except ValueError:
        payload = []
    total = payload[2] if len(payload) > 2 and type(payload[2]) is int and payload[2] >= 0 else None
    if not payload or (not isinstance(payload[0], list) and not (payload[0] is None and total == 0)):
        return BrowserPageResult(
            candidates=[],
            raw_ids=[],
            visible_results=0,
            declared_total=total,
            page_signature=f"{term}:{page_num}:invalid-ds1",
            limitations=[f"Google search for '{term}' returned an invalid listing payload on page {page_num}"],
        )
    jobs = payload[0] or []
    candidates: list[Candidate] = []
    raw_ids: list[str] = []
    for job in jobs:
        if not isinstance(job, list) or len(job) < 10:
            continue
        job_id = join_text(job[0]) or join_text(job[2])
        if not job_id:
            continue
        title = join_text(job[1]) or "unknown"
        apply_url = join_text(job[2]) or ""
        url = google_public_job_url(source, job_id, title) or apply_url or source.url
        responsibilities = strip_html_fragment(
            join_text(job[3][1] if len(job) > 3 and isinstance(job[3], list) and len(job[3]) > 1 else "")
        )
        requirements = strip_html_fragment(
            join_text(job[4][1] if len(job) > 4 and isinstance(job[4], list) and len(job[4]) > 1 else "")
        )
        employer = join_text(job[7] if len(job) > 7 else "") or source.source
        location_entries = job[9] if len(job) > 9 and isinstance(job[9], list) else []
        location = "; ".join(
            join_text(entry[0]) for entry in location_entries if isinstance(entry, list) and entry and join_text(entry[0])
        ) or "unknown"
        summary = strip_html_fragment(
            join_text(job[10][1] if len(job) > 10 and isinstance(job[10], list) and len(job[10]) > 1 else "")
        )
        working_location = strip_html_fragment(
            join_text(job[18][1] if len(job) > 18 and isinstance(job[18], list) and len(job[18]) > 1 else "")
        )
        searchable_text = " ".join(
            part for part in [title, employer, location, summary, responsibilities, requirements, working_location] if part
        )
        matched_terms = sorted(set(match_terms(searchable_text, terms)))
        raw_ids.append(job_id)
        if not matched_terms:
            continue
        candidate = Candidate(
            employer=employer,
            title=title,
            url=url,
            source_url=source.url,
            alternate_url=apply_url if apply_url and apply_url != url else "",
            location=location,
            matched_terms=matched_terms,
            notes=build_google_candidate_notes(
                source,
                term,
                page_num,
                summary=summary,
                responsibilities=responsibilities,
                requirements=requirements,
            ),
        )
        if responsibilities or requirements or summary:
            # Keep role evidence ahead of boilerplate in the bounded description.
            description = " ".join(
                f"{heading}: {text}"
                for heading, text in (
                    ("Responsibilities", responsibilities),
                    ("Qualifications", requirements),
                    ("Working location", working_location),
                    ("About the job", summary),
                )
                if text
            )
            helpers.set_candidate_description(candidate, description)
        candidates.append(candidate)
    page_signature = ",".join(sorted(set(raw_ids))) if raw_ids else f"{term}:{page_num}:empty"
    return BrowserPageResult(
        candidates=candidates,
        raw_ids=raw_ids,
        visible_results=len(raw_ids),
        declared_total=total,
        page_signature=page_signature,
        limitations=[f"Google search for '{term}' returned malformed job rows on page {page_num}"]
        if len(raw_ids) < len(jobs) else [],
    )


def meta_access_denied(response: Any) -> bool:
    return response is not None and (
        getattr(response, "status", None) in {401, 403, 429}
        or getattr(response, "headers", {}).get("cf-mitigated") == "challenge"
    )


def meta_timeout(milliseconds: float) -> float:
    budget, policy = budget_context.get(), policy_context.get()
    if budget and policy:
        remaining = (budget.deadline - policy.monotonic()) * 1000
        if remaining <= 0:
            raise RequestDeferred("Meta browser deadline reached")
        return min(milliseconds, remaining)
    return milliseconds


def extract_meta_jobs(page: Any, source: SourceConfig, term: str, terms: list[str], page_num: int) -> BrowserPageResult:
    links = page.locator(META_CARD_SELECTOR)
    if not links.count():
        try:
            page.wait_for_function(
                """([selector, empty]) => Boolean(document.querySelector(selector))
                    || (document.body?.innerText || '').includes(empty)""",
                arg=[META_CARD_SELECTOR, META_EMPTY_MESSAGE],
                timeout=meta_timeout(5000),
            )
        except Exception:
            pass
        links = page.locator(META_CARD_SELECTOR)
    visible_count = links.count()
    text = page.locator("body").inner_text(timeout=meta_timeout(5000))
    count_match = re.search(r"^([0-9][0-9,]*) Items?$", text, flags=re.MULTILINE)
    declared_total = int(count_match[1].replace(",", "")) if count_match else None
    page_label = META_PAGE_LABEL.search(text)
    raw_ids: list[str] = []
    candidates: list[Candidate] = []
    seen_urls: set[str] = set()

    for index in range(visible_count):
        element = links.nth(index)
        href = element.get_attribute("href") or ""
        absolute_url = urljoin(source.url, href)
        if not href or absolute_url in seen_urls:
            continue
        seen_urls.add(absolute_url)
        raw_ids.append(absolute_url)

        lines = [line for line in split_visible_lines(element.inner_text()) if line != "⋅"]
        title = lines[0] if lines else "unknown"
        location = next((line for line in lines[1:] if "," in line or "Multiple Locations" in line), "unknown")
        searchable_text = " ".join(lines)
        matched_terms = sorted(set(match_terms(searchable_text, terms)))
        if not matched_terms:
            continue

        candidates.append(
            Candidate(
                employer=source.source,
                title=title,
                url=absolute_url,
                source_url=source.url,
                location=location,
                matched_terms=matched_terms,
                notes=f"Meta browser search q='{term}' page={page_num}",
            )
        )

    page_signature = f"{term}:{page_num}:{len(raw_ids)}:{','.join(raw_ids[:10])}" if raw_ids else f"{term}:{page_num}:empty"
    limitations: list[str] = []
    if page_label and int(page_label[1]) != page_num:
        limitations.append(f"Meta browser search for '{term}' yielded an unexpected page marker")
    if not raw_ids and not (declared_total == 0 and META_EMPTY_MESSAGE in text):
        limitations.append(f"Meta browser search for '{term}' showed no job cards or confirmed empty state")
    return BrowserPageResult(
        candidates=candidates,
        raw_ids=raw_ids,
        visible_results=len(raw_ids),
        declared_total=declared_total,
        page_signature=page_signature,
        limitations=limitations,
        page_count=int(page_label[2]) if page_label else None,
    )


def extract_giz_jobs(page: Any, source: SourceConfig, term: str, terms: list[str], page_num: int) -> BrowserPageResult:
    links = page.locator('a[href*="ac=jobad"]')
    visible_count = links.count()
    raw_ids: list[str] = []
    candidates: list[Candidate] = []
    seen_urls: set[str] = set()

    for index in range(visible_count):
        element = links.nth(index)
        href = element.get_attribute("href") or ""
        absolute_url = normalize_url_without_fragment(urljoin(GIZ_JOBS_CATALOG_URL, href))
        if not href or absolute_url in seen_urls:
            continue
        seen_urls.add(absolute_url)
        raw_ids.append(absolute_url)

        title = normalize_whitespace(element.inner_text()) or "unknown"
        row_text = element.evaluate("(element) => element.closest('tr')?.innerText || element.innerText")
        row_lines = split_visible_lines(row_text)
        location = row_lines[1] if len(row_lines) > 1 else "unknown"
        searchable_text = " ".join([title, *row_lines[1:]])
        matched_terms = sorted(set(match_terms(searchable_text, terms)))
        if not matched_terms:
            continue

        candidates.append(
            Candidate(
                employer=source.source,
                title=title,
                url=absolute_url,
                source_url=source.url,
                location=location,
                matched_terms=matched_terms,
                notes=f"GIZ career portal browser enumeration q='{term}' page={page_num}",
            )
        )

    declared_total = None
    hits = page.locator(".js-gjb-hits").first
    if hits.count():
        count_text = re.sub(r"[^0-9]", "", hits.inner_text())
        if count_text:
            declared_total = int(count_text)

    page_signature = f"{term}:{page_num}:{','.join(raw_ids[:10])}" if raw_ids else f"{term}:{page_num}:empty"
    limitations: list[str] = []
    if not raw_ids:
        limitations.append(f"GIZ career portal search for '{term}' showed no visible job links")
    return BrowserPageResult(
        candidates=candidates,
        raw_ids=raw_ids,
        visible_results=len(raw_ids),
        declared_total=declared_total,
        page_signature=page_signature,
        limitations=limitations,
    )


def extract_helsing_jobs(page: Any, source: SourceConfig, term: str, terms: list[str], page_num: int) -> BrowserPageResult:
    del term
    links = page.locator('a[href^="/jobs/"]')
    visible_count = links.count()
    raw_ids: list[str] = []
    candidates: list[Candidate] = []
    seen_urls: set[str] = set()

    for index in range(visible_count):
        element = links.nth(index)
        href = element.get_attribute("href") or ""
        absolute_url = normalize_url_without_fragment(urljoin(source.url, href))
        if not href or absolute_url in seen_urls:
            continue
        seen_urls.add(absolute_url)
        raw_ids.append(absolute_url)

        lines = split_visible_lines(element.inner_text())
        title = lines[0] if lines else "unknown"
        team = lines[1] if len(lines) > 1 else ""
        employment_type = lines[2] if len(lines) > 2 else ""
        location = lines[3] if len(lines) > 3 else "unknown"
        searchable_text = " ".join(part for part in [title, team, employment_type, location] if part)
        matched_terms = sorted(set(match_terms(searchable_text, terms)))
        if not matched_terms:
            continue

        note = f"Helsing jobs page browser enumeration page={page_num}"
        if team:
            note = f"{note}; team={team}"
        candidates.append(
            Candidate(
                employer=source.source,
                title=title,
                url=absolute_url,
                source_url=source.url,
                location=location,
                matched_terms=matched_terms,
                notes=note,
            )
        )

    page_signature = ",".join(raw_ids[:10]) if raw_ids else f"helsing:{page_num}:empty"
    limitations: list[str] = []
    if not raw_ids:
        limitations.append("Helsing jobs page showed no visible job cards")
    return BrowserPageResult(
        candidates=candidates,
        raw_ids=raw_ids,
        visible_results=len(raw_ids),
        declared_total=None,
        page_signature=page_signature,
        limitations=limitations,
    )


def extract_asml_jobs(page: Any, source: SourceConfig, terms: list[str], page_num: int) -> BrowserPageResult:
    links = page.locator("a.search-results__item")
    visible_count = links.count()
    raw_ids: list[str] = []
    candidates: list[Candidate] = []
    seen_urls: set[str] = set()

    for index in range(visible_count):
        element = links.nth(index)
        href = element.get_attribute("href") or ""
        absolute_url = normalize_url_without_fragment(urljoin(source.url, href))
        if not href or absolute_url in seen_urls:
            continue
        seen_urls.add(absolute_url)
        raw_ids.append(absolute_url)

        try:
            # ASML uses h3 titles now. Snapshot optional fields so an absent
            # heading never triggers Playwright's per-card auto-wait timeout.
            titles = element.locator(".search-results-title-text, h2, h3").all_inner_texts()
            fields = element.locator("ul.search-results__fields li").all_inner_texts()
        except Exception:
            titles, fields = [], []
        if titles:
            title = titles[0].strip() or "unknown"
            location = fields[0].strip() if fields else "unknown"
            team = fields[1].strip() if len(fields) > 1 else ""
        else:
            lines = [line for line in split_visible_lines(element.inner_text()) if line]
            while lines and lines[0].upper() == "NEW":
                lines.pop(0)
            title = lines[0] if lines else "unknown"
            location = lines[1] if len(lines) > 1 else "unknown"
            team = lines[2] if len(lines) > 2 else ""
        searchable_text = " ".join(part for part in [title, location, team] if part)
        matched_terms = sorted(set(match_terms(searchable_text, terms)))
        if not matched_terms:
            continue

        note = f"ASML browser enumeration page={page_num}"
        if team:
            note = f"{note}; team={team}"
        candidates.append(
            Candidate(
                employer=source.source,
                title=title,
                url=absolute_url,
                source_url=source.url,
                location=location,
                matched_terms=matched_terms,
                notes=note,
            )
        )

    page_signature = ",".join(raw_ids[:10]) if raw_ids else f"asml:{page_num}:empty"
    limitations: list[str] = []
    if not raw_ids:
        limitations.append(f"ASML browser page {page_num} showed no visible job cards")
    return BrowserPageResult(
        candidates=candidates,
        raw_ids=raw_ids,
        visible_results=len(raw_ids),
        declared_total=None,
        page_signature=page_signature,
        limitations=limitations,
    )


def dismiss_onetrust_banner(page: Any) -> None:
    def wait_for_results() -> None:
        try:
            page.wait_for_function(
                "() => document.querySelectorAll('a.search-results__item').length > 0",
                timeout=5000,
            )
        except Exception:
            page.wait_for_timeout(1000)

    reject_button = page.locator("#onetrust-reject-all-handler").first
    if reject_button.count():
        try:
            reject_button.click(timeout=3000)
            wait_for_results()
            return
        except Exception:
            pass
    accept_button = page.locator("#onetrust-accept-btn-handler").first
    if accept_button.count():
        try:
            accept_button.click(timeout=3000)
            wait_for_results()
            return
        except Exception:
            pass
    try:
        page.evaluate(
            """
            () => {
              const root = document.querySelector('#onetrust-consent-sdk');
              if (root) root.remove();
              document.querySelectorAll('.onetrust-pc-dark-filter').forEach((node) => node.remove());
            }
            """
        )
    except Exception:
        pass


def meta_show_more_button(page: Any) -> Any:
    return page.get_by_role("button", name="Show more", exact=True).first


def advance_meta_results(page: Any, source: SourceConfig, term: str, page_num: int) -> bool:
    del source, term
    # Consent is confined to the browser's temporary, unauthenticated context.
    dialog = page.locator(META_COOKIE_DIALOG_SELECTOR).first
    if dialog.count():
        dialog.get_by_role("button", name="Accept All", exact=True).first.click(timeout=meta_timeout(4000))
        dialog.wait_for(state="hidden", timeout=meta_timeout(4000))

    cards = page.locator(META_CARD_SELECTOR)
    page_label = page.get_by_text(re.compile(rf"^Page {page_num - 1} of \d+$")).first
    if page_label.count():
        # The results pager uses week labels. Scope the selector to the pager
        # because a separate Teams filter has a "Show more" control.
        button = page_label.locator("xpath=..").locator(META_NEXT_PAGE_SELECTOR).first
        if not button.count():
            return False
        before = cards.evaluate_all("cards => cards.map(card => card.getAttribute('href'))")
        button.click(timeout=meta_timeout(5000))
        page.wait_for_function(
            r"""([selector, number, before]) =>
                (document.body?.innerText || '').includes('Page ' + number + ' of ')
                && Array.from(document.querySelectorAll(selector)).some(
                    card => !before.includes(card.getAttribute('href'))
                )""",
            arg=[META_CARD_SELECTOR, page_num, before],
            timeout=meta_timeout(8000),
        )
        return True

    # Older layouts can still expose a cumulative results control.
    button = meta_show_more_button(page)
    if not button.count():
        return False
    before_count = cards.count()
    button.click(timeout=meta_timeout(5000))
    page.wait_for_function(
        "([selector, count]) => document.querySelectorAll(selector).length > count",
        arg=[META_CARD_SELECTOR, before_count],
        timeout=meta_timeout(8000),
    )
    return page.locator(META_CARD_SELECTOR).count() > before_count


def advance_asml_results(page: Any, source: SourceConfig, page_num: int) -> bool:
    del source
    dismiss_onetrust_banner(page)
    next_button = page.locator('nav[aria-label="Pagination"] li.pagination-next button[role="link"]').first
    if not next_button.count():
        return False
    try:
        disabled = next_button.evaluate("(element) => Boolean(element.disabled)")
    except Exception:
        disabled = False
    if disabled:
        return False
    active_page = page.locator('nav[aria-label="Pagination"] li.pagination-link.active button[role="link"]').first
    current_page = active_page.inner_text().strip() if active_page.count() else ""
    current_first = ""
    first_card = page.locator("a.search-results__item").first
    if first_card.count():
        current_first = first_card.get_attribute("href") or ""
    next_button.click(timeout=5000)
    for _ in range(20):
        page.wait_for_timeout(500)
        active_page = page.locator('nav[aria-label="Pagination"] li.pagination-link.active button[role="link"]').first
        active_label = active_page.inner_text().strip() if active_page.count() else ""
        first_card = page.locator("a.search-results__item").first
        next_first = first_card.get_attribute("href") if first_card.count() else ""
        if active_label == str(page_num) and next_first != current_first:
            return True
        if current_page != active_label and active_label == str(page_num):
            return True
    return False


def discover_asml_browser(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    try:
        sync_playwright = load_sync_playwright()
    except ImportError:
        return playwright_import_missing_coverage(source, terms, "ASML browser discovery is scaffolded but inactive")

    candidates_by_url: dict[str, Candidate] = {}
    raw_seen_ids: set[str] = set()
    limitations: list[str] = []
    pages_scanned = 0
    declared_total: int | None = None
    timeout_ms = max(timeout_seconds * 1000, DEFAULT_BROWSER_TIMEOUT_MS)
    max_pages = 40

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 2200})
            page.goto(source.url, wait_until="networkidle", timeout=timeout_ms)
            page.wait_for_timeout(1000)
            dismiss_onetrust_banner(page)
            count_label = page.locator(".pagination-results strong").first
            if count_label.count():
                count_text = re.sub(r"[^0-9]", "", count_label.inner_text())
                if count_text:
                    declared_total = int(count_text)

            page_num = 1
            while page_num <= max_pages:
                result = extract_asml_jobs(page, source, terms, page_num)
                pages_scanned += 1
                if declared_total == 0 and not result.raw_ids:
                    break
                limitations.extend(result.limitations)
                if result.raw_ids and raw_seen_ids.issuperset(result.raw_ids):
                    limitations.append(f"ASML browser page {page_num} repeated previously seen jobs")
                    break
                raw_seen_ids.update(result.raw_ids)
                for candidate in result.candidates:
                    merge_candidate(candidates_by_url, candidate)
                if result.visible_results == 0 or (
                    declared_total is not None and len(raw_seen_ids) >= declared_total
                ):
                    break
                next_page_num = page_num + 1
                if next_page_num > max_pages:
                    limitations.append(f"ASML browser enumeration hit the page cap ({max_pages})")
                    break
                if not advance_asml_results(page, source, next_page_num):
                    break
                page_num = next_page_num
            browser.close()
    except Exception as exc:  # pragma: no cover - defensive output for live runs
        setup_issue = playwright_browsers_missing_coverage(source, terms, exc)
        if setup_issue is not None:
            return setup_issue
        limitations.append(f"ASML browser discovery failed: {exc}")

    result_summary = (
        f"all_jobs={pages_scanned}p/{len(raw_seen_ids)}of{declared_total}"
        if declared_total is not None
        else f"all_jobs={pages_scanned}p/{len(raw_seen_ids)}"
    )
    if declared_total is not None and len(raw_seen_ids) < declared_total:
        limitations.append(f"ASML browser enumeration surfaced {len(raw_seen_ids)} of {declared_total} jobs")

    return Coverage(
        source=source.source,
        source_url=source.url,
        discovery_mode=source.discovery_mode,
        cadence_group=source.cadence_group,
        last_checked=source.last_checked,
        due_today=False,
        status="partial" if limitations else "complete",
        listing_pages_scanned=pages_scanned,
        search_terms_tried=terms,
        result_pages_scanned=result_summary,
        direct_job_pages_opened=0,
        enumerated_jobs=len(raw_seen_ids),
        matched_jobs=len(candidates_by_url),
        limitations=limitations,
        candidates=list(candidates_by_url.values()),
    )


def extract_bosch_jobs(page: Any, source: SourceConfig, term: str, terms: list[str], page_num: int) -> BrowserPageResult:
    del page_num
    body_text = page.locator("body").inner_text()
    count_match = re.search(r"(\d+)\s+passende Jobs gefunden", body_text)
    declared_total = int(count_match.group(1)) if count_match else None
    links = page.locator('a[href*="/job/"][href*="searchTerm="]')
    visible_count = links.count()
    raw_ids: list[str] = []
    candidates: list[Candidate] = []
    seen_urls: set[str] = set()

    for index in range(visible_count):
        element = links.nth(index)
        href = element.get_attribute("href") or ""
        absolute_url = urljoin(source.url, href)
        if absolute_url in seen_urls:
            continue
        seen_urls.add(absolute_url)
        raw_ids.append(absolute_url)
        text = element.inner_text().strip()
        title = re.split(r"\s+(?:Standort|Location):", text, maxsplit=1)[0].strip() or "unknown"
        location_match = re.search(r"(?:Standort|Location):\s*(.*?)(?:\s+Arbeitsbereich:|\s+Job veröffentlicht|\s+Job posted|$)", text)
        location = location_match.group(1).strip() if location_match else "unknown"
        matched_terms = sorted(set(match_terms(text, terms)))
        if not matched_terms:
            continue
        candidates.append(
            Candidate(
                employer=source.source,
                title=title,
                url=absolute_url,
                source_url=source.url,
                location=location,
                matched_terms=matched_terms,
                notes=f"Bosch browser search q='{term}'",
            )
        )

    page_signature = f"{len(raw_ids)}:{','.join(raw_ids[-10:])}" if raw_ids else f"{term}:empty"
    return BrowserPageResult(
        candidates=candidates,
        raw_ids=raw_ids,
        visible_results=len(raw_ids),
        declared_total=declared_total,
        page_signature=page_signature,
    )


def discover_trailofbits_browser(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    try:
        sync_playwright = load_sync_playwright()
    except ImportError:
        return playwright_import_missing_coverage(source, terms, "Trail of Bits browser discovery is unavailable")

    timeout_ms = max(timeout_seconds * 1000, DEFAULT_BROWSER_TIMEOUT_MS)
    raw_urls: set[str] = set()
    candidates_by_url: dict[str, Candidate] = {}

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 2200})
            page.goto(source.url, wait_until="domcontentloaded", timeout=timeout_ms)
            page.wait_for_timeout(2000)
            links = page.locator('a[href*="apply.workable.com"]')
            count = links.count()
            for index in range(count):
                element = links.nth(index)
                href = normalize_url_without_fragment(element.get_attribute("href") or "")
                if not href or href in raw_urls:
                    continue
                raw_urls.add(href)
                lines = split_visible_lines(element.inner_text())
                title = lines[0] if lines else "unknown"
                searchable_text = " ".join(lines) or title
                matched_terms = sorted(set(match_terms(searchable_text, terms)))
                if not matched_terms:
                    continue
                merge_candidate(
                    candidates_by_url,
                    Candidate(
                        employer=source.source,
                        title=title,
                        url=href,
                        source_url=source.url,
                        matched_terms=matched_terms,
                        notes="Enumerated through Trail of Bits career-page Workable links",
                    ),
                )
            browser.close()
    except Exception as exc:  # pragma: no cover - defensive output for live runs
        setup_issue = playwright_browsers_missing_coverage(source, terms, exc)
        if setup_issue is not None:
            return setup_issue
        raise

    limitations = []
    if not raw_urls:
        limitations.append("No Workable job links were visible on the Trail of Bits careers page.")
    return Coverage(
        source=source.source,
        source_url=source.url,
        discovery_mode=source.discovery_mode,
        cadence_group=source.cadence_group,
        last_checked=source.last_checked,
        due_today=False,
        status="complete" if raw_urls else "partial",
        listing_pages_scanned=1,
        search_terms_tried=terms,
        result_pages_scanned="career_page=1",
        direct_job_pages_opened=0,
        enumerated_jobs=len(raw_urls),
        matched_jobs=len(candidates_by_url),
        limitations=limitations,
        candidates=list(candidates_by_url.values()),
    )


def discover_automattic_browser(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    try:
        sync_playwright = load_sync_playwright()
    except ImportError:
        return playwright_import_missing_coverage(source, terms, "Automattic browser discovery is unavailable")

    timeout_ms = max(timeout_seconds * 1000, DEFAULT_BROWSER_TIMEOUT_MS)
    raw_urls: set[str] = set()
    candidates_by_url: dict[str, Candidate] = {}

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 2200})
            page.goto(source.url, wait_until="domcontentloaded", timeout=timeout_ms)
            page.wait_for_timeout(2000)
            links = page.locator('a[href*="/work-with-us/job/"]')
            count = links.count()
            for index in range(count):
                element = links.nth(index)
                href = normalize_url_without_fragment(element.get_attribute("href") or "")
                if not href or href in raw_urls:
                    continue
                raw_urls.add(href)
                lines = split_visible_lines(element.inner_text())
                title = lines[0] if lines else "unknown"
                searchable_text = " ".join(lines) or title
                matched_terms = sorted(set(match_terms(searchable_text, terms)))
                if not matched_terms:
                    continue
                merge_candidate(
                    candidates_by_url,
                    Candidate(
                        employer=source.source,
                        title=title,
                        url=href,
                        source_url=source.url,
                        matched_terms=matched_terms,
                        notes="Enumerated through Automattic jobs-page cards",
                    ),
                )
            browser.close()
    except Exception as exc:  # pragma: no cover - defensive output for live runs
        setup_issue = playwright_browsers_missing_coverage(source, terms, exc)
        if setup_issue is not None:
            return setup_issue
        raise

    limitations = []
    if not raw_urls:
        limitations.append("No Automattic job-detail links were visible on the jobs page.")
    return Coverage(
        source=source.source,
        source_url=source.url,
        discovery_mode=source.discovery_mode,
        cadence_group=source.cadence_group,
        last_checked=source.last_checked,
        due_today=False,
        status="complete" if raw_urls else "partial",
        listing_pages_scanned=1,
        search_terms_tried=terms,
        result_pages_scanned="jobs_page=1",
        direct_job_pages_opened=0,
        enumerated_jobs=len(raw_urls),
        matched_jobs=len(candidates_by_url),
        limitations=limitations,
        candidates=list(candidates_by_url.values()),
    )


def discover_coinbase_browser(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    try:
        sync_playwright = load_sync_playwright()
    except ImportError:
        return playwright_import_missing_coverage(source, terms, "Coinbase browser discovery is unavailable")

    timeout_ms = max(timeout_seconds * 1000, DEFAULT_BROWSER_TIMEOUT_MS)
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 2200})
            page.goto(source.url, wait_until="domcontentloaded", timeout=timeout_ms)
            page.wait_for_timeout(10000)
            title = page.title()
            body_text = normalize_whitespace(page.locator("body").inner_text())
            browser.close()
    except Exception as exc:  # pragma: no cover - defensive output for live runs
        setup_issue = playwright_browsers_missing_coverage(source, terms, exc)
        if setup_issue is not None:
            return setup_issue
        raise

    if "performing security verification" in body_text.lower() or title.lower() == "just a moment...":
        return Coverage(
            source=source.source,
            source_url=source.url,
            discovery_mode=source.discovery_mode,
            cadence_group=source.cadence_group,
            last_checked=source.last_checked,
            due_today=False,
            status="partial",
            listing_pages_scanned=1,
            search_terms_tried=terms,
            result_pages_scanned="challenge_page=1",
            direct_job_pages_opened=0,
            enumerated_jobs=0,
            matched_jobs=0,
            limitations=["Cloudflare challenge blocked automated access to Coinbase careers listings."],
            candidates=[],
        )

    return Coverage(
        source=source.source,
        source_url=source.url,
        discovery_mode=source.discovery_mode,
        cadence_group=source.cadence_group,
        last_checked=source.last_checked,
        due_today=False,
        status="partial",
        listing_pages_scanned=1,
        search_terms_tried=terms,
        result_pages_scanned="browser_probe=1",
        direct_job_pages_opened=0,
        enumerated_jobs=0,
        matched_jobs=0,
        limitations=["Coinbase careers loaded, but no deterministic job-listing extraction path is implemented yet."],
        candidates=[],
    )


def discover_thales_browser(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    try:
        sync_playwright = load_sync_playwright()
    except ImportError:
        return playwright_import_missing_coverage(source, terms, "Thales browser discovery is unavailable")

    candidates_by_url: dict[str, Candidate] = {}
    raw_seen_ids: set[str] = set()
    limitations: list[str] = []
    term_summaries: list[str] = []
    total_pages_scanned = 0

    def extract_page(page: Any, term: str) -> BrowserPageResult:
        body_text = page.locator("body").inner_text()
        count_match = re.search(r"Showing\s+\d+\s*-\s*\d+\s+of\s+(\d+)\s+results?", body_text)
        declared_total = int(count_match.group(1)) if count_match else None
        links = page.locator('a[href*="/global/en/job/"]')
        visible_count = links.count()
        raw_ids: list[str] = []
        candidates: list[Candidate] = []
        seen_urls: set[str] = set()

        for index in range(visible_count):
            element = links.nth(index)
            href = element.get_attribute("href") or ""
            absolute_url = urljoin(source.url, href)
            if absolute_url in seen_urls:
                continue
            seen_urls.add(absolute_url)
            raw_ids.append(absolute_url)
            title = element.inner_text().strip() or "unknown"
            card_text = element.evaluate(
                """
(el) => {
  let node = el;
  while (node && node.parentElement && (!node.innerText || node.innerText.length < 220)) {
    node = node.parentElement;
  }
  return (node && node.innerText) ? node.innerText : (el.innerText || '');
}
"""
            )
            matched_terms = sorted(set(match_terms(card_text, terms)))
            if not matched_terms:
                continue
            location_match = re.search(r"Work Location\\s+(.+?)(?:\\s+Join our team|\\s+Save|$)", card_text, flags=re.DOTALL)
            location = re.sub(r"\\s+", " ", location_match.group(1)).strip() if location_match else "unknown"
            candidates.append(
                Candidate(
                    employer=source.source,
                    title=title,
                    url=absolute_url,
                    source_url=source.url,
                    location=location,
                    matched_terms=matched_terms,
                    notes=f"Enumerated through Thales browser pagination for '{term}'",
                )
            )

        page_signature = ",".join(raw_ids[:10]) if raw_ids else f"{term}:empty"
        return BrowserPageResult(
            candidates=candidates,
            raw_ids=raw_ids,
            visible_results=len(raw_ids),
            declared_total=declared_total,
            page_signature=page_signature,
        )

    timeout_ms = max(timeout_seconds * 1000, DEFAULT_BROWSER_TIMEOUT_MS)
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 2200})
            for term in terms:
                search_url = f"{source.url}?{urlencode({'keywords': term})}"
                page.goto(search_url, wait_until="domcontentloaded", timeout=timeout_ms)
                accept_thales_cookies(page)
                page.wait_for_timeout(1000)

                term_pages_scanned = 0
                term_visible_total = 0
                term_seen_ids: set[str] = set()
                term_declared_total: int | None = None
                term_page_signatures: set[str] = set()

                while True:
                    result = extract_page(page, term)
                    if not result.page_signature or result.page_signature in term_page_signatures:
                        break
                    term_page_signatures.add(result.page_signature)
                    total_pages_scanned += 1
                    term_pages_scanned += 1
                    term_visible_total += result.visible_results
                    if term_declared_total is None and result.declared_total is not None:
                        term_declared_total = result.declared_total
                    for raw_id in result.raw_ids:
                        raw_seen_ids.add(raw_id)
                    for candidate in result.candidates:
                        merge_candidate(candidates_by_url, candidate)
                    if result.visible_results == 0:
                        break
                    if term_declared_total is not None and term_visible_total >= term_declared_total:
                        break
                    next_link = page.locator('a[data-ph-at-id="pagination-next-link"]').first
                    if not next_link.count():
                        break
                    next_href = next_link.get_attribute("href")
                    if not next_href:
                        break
                    page.goto(next_href, wait_until="domcontentloaded", timeout=timeout_ms)
                    accept_thales_cookies(page)
                    page.wait_for_timeout(1000)

                term_summaries.append(f"{term}={term_pages_scanned}p/{term_visible_total}of{term_declared_total or 0}")
                if term_declared_total is not None and term_visible_total < term_declared_total:
                    limitations.append(
                        f"Thales browser search for '{term}' surfaced {term_visible_total} of {term_declared_total} results"
                    )

            browser.close()
    except Exception as exc:  # pragma: no cover - defensive output for live runs
        setup_issue = playwright_browsers_missing_coverage(source, terms, exc)
        if setup_issue is not None:
            return setup_issue
        raise

    return Coverage(
        source=source.source,
        source_url=source.url,
        discovery_mode=source.discovery_mode,
        cadence_group=source.cadence_group,
        last_checked=source.last_checked,
        due_today=False,
        status="partial" if limitations else "complete",
        listing_pages_scanned=total_pages_scanned,
        search_terms_tried=terms,
        result_pages_scanned=", ".join(term_summaries) if term_summaries else "none",
        direct_job_pages_opened=0,
        enumerated_jobs=len(raw_seen_ids),
        matched_jobs=len(candidates_by_url),
        limitations=limitations,
        candidates=list(candidates_by_url.values()),
    )


def discover_helsing_browser(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    try:
        sync_playwright = load_sync_playwright()
    except ImportError:
        return playwright_import_missing_coverage(source, terms, "Helsing browser discovery is unavailable")

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 2200})
            page.goto(source.url, wait_until="domcontentloaded", timeout=max(timeout_seconds * 1000, DEFAULT_BROWSER_TIMEOUT_MS))
            page.wait_for_timeout(3000)
            result = extract_helsing_jobs(page, source, "catalog", terms, 1)
            browser.close()
    except Exception as exc:  # pragma: no cover - defensive output for live runs
        setup_issue = playwright_browsers_missing_coverage(source, terms, exc)
        if setup_issue is not None:
            return setup_issue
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
            limitations=[f"Helsing browser discovery failed: {type(exc).__name__}: {exc}"],
            candidates=[],
        )

    status = "complete" if result.raw_ids else "partial"
    return Coverage(
        source=source.source,
        source_url=source.url,
        discovery_mode=source.discovery_mode,
        cadence_group=source.cadence_group,
        last_checked=source.last_checked,
        due_today=False,
        status=status,
        listing_pages_scanned=1,
        search_terms_tried=terms,
        result_pages_scanned="catalog=1",
        direct_job_pages_opened=0,
        enumerated_jobs=len(result.raw_ids),
        matched_jobs=len(result.candidates),
        limitations=result.limitations,
        candidates=result.candidates,
    )


BROWSER_STRATEGIES = {
    "Bosch": BrowserStrategy(
        search_url_builder=bosch_search_url,
        extract_page=extract_bosch_jobs,
        prepare_page=accept_bosch_cookies,
        advance_page=advance_bosch_results,
        supports_pagination=True,
        cumulative_results=True,
        max_pages=30,
    ),
    "Google": BrowserStrategy(
        search_url_builder=google_search_url,
        extract_page=extract_google_jobs,
        supports_pagination=True,
        page_size=GOOGLE_RESULTS_PAGE_SIZE,
        max_pages=GOOGLE_MAX_RESULT_PAGES,
    ),
    "Meta": BrowserStrategy(
        search_url_builder=meta_search_url,
        extract_page=extract_meta_jobs,
        advance_page=advance_meta_results,
        enrich_candidates=enrich_meta_candidates,
        supports_pagination=True,
        cumulative_results=True,
        max_pages=META_MAX_RESULT_PAGES,
    ),
}


def discover_browser(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    if source.source == "GIZ Career Opportunities":
        return discover_giz_jobs_api(source, terms, timeout_seconds)

    try:
        sync_playwright = load_sync_playwright()
    except ImportError:
        return playwright_import_missing_coverage(source, terms, "browser-mode discovery is scaffolded but inactive")
    strategy = BROWSER_STRATEGIES.get(source.source)
    if not strategy:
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
            limitations=[f"No browser strategy is implemented yet for {source.source}"],
            candidates=[],
        )

    candidates_by_url: dict[str, Candidate] = {}
    raw_seen_ids: set[str] = set()
    limitations: list[str] = []
    result_summaries: list[str] = []
    pages_scanned = 0
    status = "complete"
    attempted_terms: list[str] = []
    direct_job_pages_opened = 0
    enumeration: list[Enumeration] = []
    meta = source.source == "Meta"
    progress = active_progress.get() if meta else None
    ordered_terms = terms
    if progress:
        ordered_terms = [
            key.removeprefix(META_PROGRESS_PREFIX)
            for key in progress.prioritize([META_PROGRESS_PREFIX + term for term in terms], replay=True)
        ]
    listing_suspended = False

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 2200})
            timeout_ms = max(timeout_seconds * 1000, DEFAULT_BROWSER_TIMEOUT_MS)
            for term in ordered_terms:
                key = META_PROGRESS_PREFIX + term
                hint = progress.hint(key) if progress else None
                if listing_suspended:
                    enumeration.append(Enumeration(term, EnumerationOutcome.SKIPPED, [1]))
                    if progress:
                        progress.finish(key, EnumerationOutcome.SKIPPED, [1])
                    continue
                attempted_terms.append(term)
                limitation_start = len(limitations)
                term_page_signatures: set[str] = set()
                term_pages_scanned = 0
                term_visible_total = 0
                term_seen_ids: set[str] = set()
                term_declared_total: int | None = None
                term_hit_page_cap = False
                term_count_conflict = False
                meta_has_more = False
                page_num = 1
                while page_num <= strategy.max_pages:
                    try:
                        if page_num == 1 or strategy.advance_page is None:
                            search_url = strategy.search_url_builder(source, term, page_num)
                            response = page.goto(search_url, wait_until="domcontentloaded",
                                                 timeout=meta_timeout(timeout_ms) if meta else timeout_ms)
                            if progress:
                                progress.page_attempted()
                            if meta and meta_access_denied(response):
                                listing_suspended = True
                                limitations.append(f"Meta browser access denied or throttled at page {page_num}")
                                break
                            if strategy.prepare_page:
                                strategy.prepare_page(page)
                            if source.source != "Google":
                                page.wait_for_timeout(meta_timeout(1000) if meta else 1000)
                        elif not strategy.advance_page(page, source, term, page_num):
                            break
                        result = strategy.extract_page(page, source, term, terms, page_num)
                    except Exception as exc:
                        listing_suspended = meta and isinstance(exc, RequestDeferred)
                        status = "partial"
                        limitations.append(
                            f"{source.source} browser search for '{term}' failed on page {page_num}: {type(exc).__name__}: {exc}"
                        )
                        break
                    for candidate in result.candidates:
                        merge_candidate(candidates_by_url, candidate)
                    if not result.page_signature or result.page_signature in term_page_signatures or (
                        result.raw_ids and term_seen_ids.issuperset(result.raw_ids)
                    ):
                        status = "partial"
                        limitations.append(f"{source.source} browser search repeated a page before enumeration finished")
                        break
                    term_pages_scanned += 1
                    pages_scanned += 1
                    term_seen_ids.update(result.raw_ids)
                    if source.source in {"Google", "Meta"}:
                        term_visible_total = len(term_seen_ids)
                    elif strategy.cumulative_results:
                        term_visible_total = max(term_visible_total, result.visible_results)
                    else:
                        term_visible_total += result.visible_results
                    if result.declared_total is not None:
                        if source.source == "Google":
                            term_declared_total = max(term_declared_total or 0, result.declared_total)
                        elif term_declared_total is None:
                            term_declared_total = result.declared_total
                    limitations.extend(result.limitations)
                    if result.limitations:
                        status = "partial"
                    for raw_id in result.raw_ids:
                        raw_seen_ids.add(raw_id)
                    term_page_signatures.add(result.page_signature)
                    if source.source == "Meta":
                        if result.declared_total is not None:
                            term_declared_total = result.declared_total
                        term_count_conflict = term_declared_total is not None and term_declared_total < term_visible_total
                    if progress and result.raw_ids and not result.limitations:
                        progress.observe(key, page_num, page_num + 1, result.raw_ids, result.page_count)
                    if result.visible_results == 0:
                        break
                    if source.source == "Meta":
                        if result.page_count is not None:
                            meta_has_more = page_num < result.page_count
                            if not meta_has_more:
                                break
                        else:
                            try:
                                meta_has_more = bool(meta_show_more_button(page).count())
                            except Exception as exc:
                                status = "partial"
                                limitations.append(
                                    f"Meta browser search for '{term}' could not inspect Show more on page {page_num}: "
                                    f"{type(exc).__name__}"
                                )
                                break
                    if (
                        term_declared_total is not None and term_visible_total >= term_declared_total
                        and not term_count_conflict and not meta_has_more
                    ):
                        break
                    if not strategy.supports_pagination:
                        break
                    if term_declared_total is None and strategy.page_size is not None and result.visible_results < strategy.page_size:
                        break
                    next_page_num = page_num + 1
                    if next_page_num > strategy.max_pages:
                        term_hit_page_cap = True
                        break
                    page_num = next_page_num
                if term_count_conflict:
                    term_declared_total = None
                if term_declared_total is not None:
                    result_summaries.append(f"{term}={term_pages_scanned}p/{term_visible_total}of{term_declared_total}")
                    if term_visible_total < term_declared_total:
                        status = "partial"
                        limitations.append(
                            f"{source.source} browser search for '{term}' surfaced {term_visible_total} of {term_declared_total} results"
                        )
                else:
                    result_summaries.append(f"{term}={term_pages_scanned}p/{term_visible_total}")
                if term_count_conflict:
                    status = "partial"
                    limitations.append(f"Meta browser search for '{term}' showed more visible jobs than its displayed count")
                if term_hit_page_cap:
                    status = "partial"
                    limitations.append(f"{source.source} browser search for '{term}' hit the page cap ({strategy.max_pages})")
                elif meta_has_more:
                    status = "partial"
                    limitations.append(f"Meta browser search for '{term}' did not advance through the results pager")
                if meta:
                    unverified = len(limitations) > limitation_start
                    if hint and hint.next_position > 1 and not term_seen_ids and not unverified:
                        unverified = True
                        limitations.append(f"Meta browser search for '{term}' showed an empty result after a nonempty listing")
                    if hint and term_hit_page_cap and term_pages_scanned + 1 <= hint.next_position:
                        limitations.append(f"Meta replay for '{term}' reached the same page cap without advancing")
                    if listing_suspended or term_hit_page_cap:
                        outcome = EnumerationOutcome.INTERRUPTED
                    elif unverified:
                        outcome = EnumerationOutcome.UNVERIFIED
                    else:
                        outcome = EnumerationOutcome.EXHAUSTED if term_seen_ids else EnumerationOutcome.EMPTY
                    if outcome not in {EnumerationOutcome.EXHAUSTED, EnumerationOutcome.EMPTY}:
                        status = "partial"
                    outstanding = [term_pages_scanned + 1] if outcome not in {
                        EnumerationOutcome.EXHAUSTED, EnumerationOutcome.EMPTY
                    } else []
                    enumeration.append(Enumeration(term, outcome, outstanding))
                    if progress:
                        progress.finish(key, outcome, outstanding)
            if strategy.enrich_candidates and not listing_suspended:
                enrichment = strategy.enrich_candidates(page, candidates_by_url, terms, timeout_ms)
                direct_job_pages_opened += enrichment.direct_job_pages_opened
                if enrichment.limitations:
                    status = "partial"
                    limitations.extend(enrichment.limitations)
            browser.close()
    except Exception as exc:  # pragma: no cover - defensive output for live runs
        setup_issue = playwright_browsers_missing_coverage(source, terms, exc)
        if setup_issue is not None:
            return setup_issue
        return Coverage(
            source=source.source,
            source_url=source.url,
            discovery_mode=source.discovery_mode,
            cadence_group=source.cadence_group,
            last_checked=source.last_checked,
            due_today=False,
            status="partial",
            listing_pages_scanned="unknown",
            search_terms_tried=attempted_terms,
            result_pages_scanned="unknown",
            direct_job_pages_opened=0,
            enumerated_jobs=0,
            matched_jobs=0,
            limitations=[f"Browser discovery failed: {type(exc).__name__}: {exc}"],
            candidates=[],
        )

    deduped_limitations = list(dict.fromkeys(limitations))
    return Coverage(
        source=source.source,
        source_url=source.url,
        discovery_mode=source.discovery_mode,
        cadence_group=source.cadence_group,
        last_checked=source.last_checked,
        due_today=False,
        status=status,
        listing_pages_scanned=pages_scanned,
        search_terms_tried=attempted_terms,
        result_pages_scanned=", ".join(result_summaries) if result_summaries else "none",
        direct_job_pages_opened=direct_job_pages_opened,
        enumerated_jobs=len(raw_seen_ids),
        matched_jobs=len(candidates_by_url),
        limitations=deduped_limitations,
        candidates=list(candidates_by_url.values()),
        enumeration=enumeration[:64],
    )


SOURCES = [
    SourceAdapter(modes=("asml_browser",), discover=discover_asml_browser, requires=("playwright.sync_api",)),
    SourceAdapter(modes=("automattic_browser",), discover=discover_automattic_browser, requires=("playwright.sync_api",)),
    SourceAdapter(modes=("browser",), discover=discover_browser, requires=("playwright.sync_api",)),
    SourceAdapter(modes=("coinbase_browser",), discover=discover_coinbase_browser, requires=("playwright.sync_api",), emits_candidates=False),
    SourceAdapter(modes=("helsing_browser",), discover=discover_helsing_browser, requires=("playwright.sync_api",)),
    SourceAdapter(modes=("thales_browser",), discover=discover_thales_browser, requires=("playwright.sync_api",)),
    SourceAdapter(modes=("trailofbits_browser",), discover=discover_trailofbits_browser, requires=("playwright.sync_api",)),
]
