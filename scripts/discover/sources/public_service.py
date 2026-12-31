"""Public-service deterministic source providers."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from html import unescape
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse

from discover import helpers, http
from discover.core import Candidate, Coverage, DescriptionSections, SourceConfig, failed_coverage
from discover.descriptions import SCRIPT_STYLE_RE
from discover.registry import SourceAdapter
from discover.sources.service_bund import should_keep_service_bund_candidate


VERFASSUNGSSCHUTZ_RSS_URL = "https://www.verfassungsschutz.de/SiteGlobals/Functions/RSSNewsFeed/Stellenangebote.xml"
AUSWAERTIGES_AMT_ACTION_RE = re.compile(
    r"""(?:action|data-?url)\s*=\s*(?P<quote>["'])(?P<endpoint>(?:https://[^/"']+)?/ajax/json-filterlist/[^"']+)(?P=quote)""",
    flags=re.IGNORECASE,
)
AUSWAERTIGES_AMT_MAIN_RE = re.compile(r"<main\b[^>]*>(.*?)</main\s*>", re.IGNORECASE | re.DOTALL)
AUSWAERTIGES_AMT_HEADING_RE = re.compile(
    r"<h(?P<level>[1-6])\b[^>]*>(?P<label>(?:(?!<h[1-6]\b).)*?)</h(?P=level)\s*>",
    re.IGNORECASE | re.DOTALL,
)
BND_HTTP_HEADERS = {"User-Agent": "jobwatch"}
BND_EMPTY_RE = re.compile(
    r'<div[^>]*id="sprg415980"[^>]*>\s*'
    r'<div class="row align-center">\s*<div class="column small-12 large-8 text-center">\s*'
    r'<h2>\s*</h2>\s*<p class="subheadline">\s*</p>\s*</div>\s*</div>\s*</div>',
    re.IGNORECASE,
)
BND_RESULT_RE = re.compile(
    r'<a[^>]+href="(?P<href>[^"]*SharedDocs/Stellenangebote/DE/Stellenangebote/[^"]*)"[^>]*class="c-career-item__link"[^>]*>'
    r'\s*<strong[^>]*class="c-career-item__title"[^>]*>(?P<title>.*?)</strong>'
    r"(?P<bubbles>.*?)</a>",
    flags=re.DOTALL | re.IGNORECASE,
)
BND_BUBBLE_RE = re.compile(r'<span[^>]*class="c-bubble"[^>]*>(?P<text>.*?)</span>', flags=re.DOTALL | re.IGNORECASE)


def extract_verfassungsschutz_value(html: str, label: str) -> str:
    patterns = [
        rf'<strong[^>]*class="label"[^>]*>\s*{re.escape(label)}\s*</strong>\s*<span[^>]*class="value"[^>]*>(?P<value>.*?)</span>',
        rf'<span[^>]*class="label"[^>]*>\s*{re.escape(label)}\s*</span>\s*<span[^>]*class="value"[^>]*>(?P<value>.*?)</span>',
    ]
    for pattern in patterns:
        match = re.search(pattern, html, re.DOTALL | re.IGNORECASE)
        if match:
            return helpers.strip_html_fragment(match.group("value"))
    return ""


def extract_verfassungsschutz_section(html: str, *headings: str) -> str:
    for heading in headings:
        pattern = rf'<h2[^>]*>\s*{re.escape(heading)}\s*</h2>\s*(?P<body>.*?)(?=<h2[^>]*>|</main>)'
        match = re.search(pattern, html, re.DOTALL | re.IGNORECASE)
        if match:
            return helpers.strip_html_fragment(match.group("body"))
    return ""


def fetch_verfassungsschutz_job_details(url: str, timeout_seconds: int) -> dict[str, str]:
    html = http.fetch_text(url, timeout_seconds)

    description = ""
    meta_match = re.search(
        r'<meta[^>]+name="description"[^>]+content="(?P<value>[^"]+)"',
        html,
        re.IGNORECASE,
    )
    if meta_match:
        description = helpers.strip_html_fragment(meta_match.group("value"))

    apply_match = re.search(
        r'<a[^>]+href="(?P<href>[^"]+)"[^>]*class="application-link"',
        html,
        re.IGNORECASE,
    )
    apply_url = ""
    if apply_match:
        apply_url = helpers.normalize_url_without_fragment(urljoin(url, apply_match.group("href")))

    return {
        "description": description,
        "deadline": extract_verfassungsschutz_value(html, "Bewerbungsfrist"),
        "career_track": extract_verfassungsschutz_value(html, "Laufbahn"),
        "working_time": extract_verfassungsschutz_value(html, "Arbeitszeit"),
        "location": extract_verfassungsschutz_value(html, "Arbeitsort"),
        "tasks": extract_verfassungsschutz_section(html, "Ihre Aufgaben", "Aufgaben"),
        "offer": extract_verfassungsschutz_section(html, "Wir bieten"),
        "profile": extract_verfassungsschutz_section(html, "Ihr Profil", "Anforderungen"),
        "apply_url": apply_url,
    }


def discover_verfassungsschutz_rss(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    xml_text = http.fetch_text(VERFASSUNGSSCHUTZ_RSS_URL, timeout_seconds)
    root = ET.fromstring(xml_text)
    items = root.findall("./channel/item")
    candidates_by_url: dict[str, Candidate] = {}
    direct_job_pages_opened = 0
    detail_fetch_failures = 0

    for item in items:
        title = helpers.normalize_whitespace(item.findtext("title") or "") or "unknown"
        link = helpers.normalize_url_without_fragment(item.findtext("link") or source.url)
        description = helpers.strip_html_fragment(item.findtext("description") or "")
        published = helpers.normalize_whitespace(item.findtext("pubDate") or "")
        location = "unknown"
        alternate_url = ""
        note_parts = ["Verfassungsschutz RSS feed"]
        searchable_parts = [title, description, published, link]

        if published:
            note_parts.append(f"published={published}")

        direct_job_pages_opened += 1
        details: dict[str, str] = {}
        try:
            details = fetch_verfassungsschutz_job_details(link, timeout_seconds)
            if details["location"]:
                location = details["location"]
            if details["apply_url"]:
                alternate_url = details["apply_url"]
            searchable_parts.extend(
                part
                for part in (
                    details["description"],
                    details["deadline"],
                    details["career_track"],
                    details["working_time"],
                    details["location"],
                    details["tasks"],
                    details["offer"],
                    details["profile"],
                    details["apply_url"],
                )
                if part
            )
            if details["description"]:
                note_parts.append(f"Description: {helpers.truncate_text(details['description'], 180)}")
            if details["deadline"]:
                note_parts.append(f"Deadline: {details['deadline']}")
            if details["career_track"]:
                note_parts.append(f"Laufbahn: {details['career_track']}")
            if details["working_time"]:
                note_parts.append(f"Arbeitszeit: {details['working_time']}")
            if details["location"]:
                note_parts.append(f"Location: {details['location']}")
            if details["tasks"]:
                note_parts.append(f"Tasks: {helpers.truncate_text(details['tasks'], 260)}")
            if details["profile"]:
                note_parts.append(f"Profile: {helpers.truncate_text(details['profile'], 260)}")
        except Exception:
            detail_fetch_failures += 1

        searchable_text = " ".join(part for part in searchable_parts if part)
        matched_terms = sorted(set(helpers.match_terms(searchable_text, terms)))
        if not should_keep_service_bund_candidate(title, matched_terms, searchable_text):
            continue
        candidate = Candidate(
            employer=source.source,
            title=title,
            url=link,
            source_url=source.url,
            alternate_url=alternate_url,
            location=location,
            matched_terms=matched_terms,
            notes="; ".join(note_parts),
        )
        tasks = details.get("tasks", "")
        profile = details.get("profile", "")
        if tasks or profile:
            helpers.set_candidate_description_sections(
                candidate,
                [("Ihre Aufgaben", tasks), ("Ihr Profil", profile)],
                extra_sections=[("Wir bieten", details.get("offer", ""))],
                source="html",
            )
        helpers.merge_candidate(candidates_by_url, candidate)

    limitations: list[str] = []
    status = "complete"
    if detail_fetch_failures:
        status = "partial"
        limitations.append(
            f"detail page enrichment failed for {detail_fetch_failures} of {len(items)} RSS items; affected roles fall back to feed metadata"
        )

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
        result_pages_scanned=f"rss_items={len(items)}",
        direct_job_pages_opened=direct_job_pages_opened,
        enumerated_jobs=len(items),
        matched_jobs=len(candidates_by_url),
        limitations=limitations,
        candidates=list(candidates_by_url.values()),
    )


def _aa_endpoint(source_url: str, html: str) -> str:
    match = AUSWAERTIGES_AMT_ACTION_RE.search(html)
    if not match:
        raise ValueError("Auswärtiges Amt listing has no JSON job-list endpoint")
    endpoint = helpers.normalize_url_without_fragment(urljoin(source_url, unescape(match.group("endpoint"))))
    if urlparse(endpoint).netloc != urlparse(source_url).netloc:
        raise ValueError("Auswärtiges Amt listing points to an unexpected JSON feed host")
    return endpoint


def auswaertiges_amt_description(html: str) -> str | DescriptionSections:
    """Extract role sections from a vacancy, falling back to visible page text."""
    markup = re.sub(r"<!--.*?-->", "", SCRIPT_STYLE_RE.sub("", html), flags=re.DOTALL)
    main = AUSWAERTIGES_AMT_MAIN_RE.search(markup)
    sections = DescriptionSections()
    if main:
        body = main[1]
        headings = list(AUSWAERTIGES_AMT_HEADING_RE.finditer(body))
        section_level = 0
        in_duties = False
        target = sections.primary
        for index, match in enumerate(headings):
            level = int(match["level"])
            label = helpers.visible_text_from_html(match["label"]).rstrip(": ")
            key = label.casefold()
            if key in {"ihre aufgaben", "ihr profil", "ihr profil (erforderlich)", "wir freuen uns ergänzend über"}:
                target = sections.extra if key == "wir freuen uns ergänzend über" else sections.primary
                section_level = level
                in_duties = key == "ihre aufgaben"
            elif not section_level or (
                level <= section_level and not (in_duties and key.startswith("schwerpunkte"))
            ):
                section_level = 0
                in_duties = False
                continue
            end = headings[index + 1].start() if index + 1 < len(headings) else len(body)
            text = helpers.visible_text_from_html(body[match.end():end])
            if text:
                target.append((label, text))
    return sections if sections.primary else helpers.visible_text_from_html(html)


def _aa_request_failure(source: SourceConfig, terms: list[str], stage: str, exc: Exception) -> Coverage:
    detail = f"HTTP {exc.code}" if isinstance(exc, HTTPError) else type(exc).__name__
    return failed_coverage(source, terms, f"Auswärtiges Amt {stage} failed: {detail}")


def discover_auswaertiges_amt_json(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    stage = "listing page"
    try:
        html = http.fetch_text(source.url, timeout_seconds)
        try:
            endpoint = _aa_endpoint(source.url, html)
        except ValueError as exc:
            return failed_coverage(source, terms, str(exc))
        stage = "JSON feed"
        payload = http.fetch_json(endpoint, timeout_seconds)
    except HTTPError as exc:
        # The public page navigates through Enodia in a normal browser session.
        # Let the first-party page load its own feed and consume that response.
        if exc.code == 400 and urlparse(exc.geturl() or "").path == "/.enodia/challenge":
            return _discover_aa_in_browser(source, terms, timeout_seconds)
        return _aa_request_failure(source, terms, stage, exc)
    except Exception as exc:
        return _aa_request_failure(source, terms, stage, exc)
    return _aa_job_coverage(source, terms, payload)


def _discover_aa_in_browser(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    from discover.sources.browser import load_sync_playwright

    timeout_ms = timeout_seconds * 1000
    stage = "browser listing"
    try:
        with load_sync_playwright()() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                feed_responses = {}

                def remember_feed(response):
                    parsed = urlparse(response.url)
                    if parsed.netloc == urlparse(source.url).netloc and parsed.path.startswith("/ajax/json-filterlist/"):
                        feed_responses[parsed.path] = response

                page.on("response", remember_feed)
                page.goto(source.url, wait_until="domcontentloaded", timeout=timeout_ms)
                page.locator(
                    'form[action*="/ajax/json-filterlist/"], [data-url*="/ajax/json-filterlist/"]',
                ).first.wait_for(state="attached", timeout=timeout_ms)
                endpoint = _aa_endpoint(source.url, page.content())
                feed_path = urlparse(endpoint).path
                stage = "browser JSON feed"
                response = feed_responses.get(feed_path)
                if response is None:
                    with page.expect_response(
                        lambda item: urlparse(item.url).netloc == urlparse(endpoint).netloc
                        and urlparse(item.url).path == feed_path,
                        timeout=timeout_ms,
                    ) as pending:
                        page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
                    response = pending.value
                if not response.ok:
                    return failed_coverage(source, terms, f"Auswärtiges Amt browser JSON feed failed: HTTP {response.status}")
                coverage = _aa_job_coverage(source, terms, response.json())
                _aa_enrich_browser_details(page, coverage, timeout_ms)
                return coverage
            finally:
                browser.close()
    except Exception as exc:
        return _aa_request_failure(source, terms, stage, exc)


def _aa_successful_detail_navigation(page, url: str, timeout_ms: int) -> bool:
    target = urlparse(url)

    def is_target(value: str) -> bool:
        parsed = urlparse(value)
        return (parsed.netloc, parsed.path) == (target.netloc, target.path)

    document_response = None

    def observe_response(response):
        nonlocal document_response
        if response.request.is_navigation_request() and response.frame == page.main_frame:
            document_response = response

    page.on("response", observe_response)
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        page.wait_for_url(is_target, timeout=timeout_ms)
        return (
            document_response is not None
            and document_response.ok
            and helpers.normalize_url_without_fragment(document_response.url)
            == helpers.normalize_url_without_fragment(page.url)
        )
    finally:
        page.remove_listener("response", observe_response)


def _aa_enrich_browser_details(page, coverage: Coverage, timeout_ms: int) -> None:
    failures = 0
    for candidate in coverage.candidates:
        try:
            if not _aa_successful_detail_navigation(page, candidate.url, timeout_ms):
                failures += 1
                continue
            main = page.locator("main")
            body = main.inner_text(timeout=timeout_ms)
            if not body or not main.locator("h1").count():
                failures += 1
                continue
            helpers.set_candidate_description(candidate, body)
            coverage.direct_job_pages_opened += 1
        except Exception:
            failures += 1
    if failures:
        coverage.status = "partial"
        coverage.limitations.append(f"Auswärtiges Amt browser detail text unavailable for {failures} candidate(s)")


def _aa_job_coverage(source: SourceConfig, terms: list[str], payload: object) -> Coverage:
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return failed_coverage(source, terms, "Auswärtiges Amt JSON feed is missing its items list")
    limitations: list[str] = []
    total = helpers.join_text(payload.get("itemsTotal"))
    if total.isdecimal() and len(items) < int(total):
        limitations.append(f"Auswärtiges Amt JSON feed exposed {len(items)} of {total} items")
    candidates_by_url: dict[str, Candidate] = {}

    valid_items = 0
    for item in items:
        if not isinstance(item, dict) or not item.get("headline") or not item.get("link"):
            continue
        valid_items += 1
        title = helpers.normalize_whitespace(helpers.join_text(item.get("headline"))) or "unknown"
        link = helpers.normalize_url_without_fragment(urljoin(source.url, helpers.join_text(item.get("link")) or source.url))
        description = helpers.strip_html_fragment(helpers.join_text(item.get("text")))
        location = "; ".join(
            helpers.normalize_whitespace(helpers.join_text(value)) for value in item.get("department") or [] if helpers.join_text(value)
        )
        published = helpers.normalize_whitespace(helpers.join_text(item.get("date")))
        closing = helpers.normalize_whitespace(helpers.join_text(item.get("closingDate")))
        searchable_text = " ".join(part for part in [title, location, description, published, closing, link] if part)
        matched_terms = sorted(set(helpers.match_terms(searchable_text, terms)))
        if not should_keep_service_bund_candidate(title, matched_terms, searchable_text):
            continue
        note_parts = ["Ausw\u00e4rtiges Amt JSON listings"]
        if published:
            note_parts.append(f"Published: {published}")
        if closing:
            note_parts.append(f"Deadline: {closing}")
        helpers.merge_candidate(
            candidates_by_url,
            Candidate(
                employer=source.source,
                title=title,
                url=link,
                source_url=source.url,
                location=location or "unknown",
                matched_terms=matched_terms,
                notes="; ".join(note_parts),
            ),
        )

    if valid_items < len(items):
        limitations.append(f"Auswärtiges Amt JSON feed has {len(items) - valid_items} malformed items")
    return Coverage(
        source=source.source,
        source_url=source.url,
        discovery_mode=source.discovery_mode,
        cadence_group=source.cadence_group,
        last_checked=source.last_checked,
        due_today=False,
        status=("partial" if valid_items or not items else "failed") if limitations else "complete",
        listing_pages_scanned=1,
        search_terms_tried=terms,
        result_pages_scanned=f"json_items={len(items)}",
        direct_job_pages_opened=0,
        enumerated_jobs=valid_items,
        matched_jobs=len(candidates_by_url),
        limitations=limitations,
        candidates=list(candidates_by_url.values()),
    )


def build_bnd_search_url(source_url: str, term: str, page_num: int) -> str:
    parsed = urlparse(source_url)
    params = dict(parse_qsl(parsed.query, keep_blank_values=True))
    params["nn"] = params.get("nn") or "415896"
    params["queryResultId"] = "null"
    params["pageNo"] = str(max(page_num - 1, 0))
    params["templateQueryString"] = term
    return parsed._replace(query=urlencode(params), fragment="sprg415980").geturl()


def discover_bnd_career_search(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    candidates_by_url: dict[str, Candidate] = {}
    raw_urls: set[str] = set()
    listing_pages_scanned = 0
    result_summaries: list[str] = []
    limitations: list[str] = []
    errored_terms: list[str] = []
    parsed_source = urlparse(source.url)
    base_url = f"{parsed_source.scheme}://{parsed_source.netloc}/"

    for term in terms:
        try:
            html = http.fetch_text(
                build_bnd_search_url(source.url, term, 1), timeout_seconds, headers=BND_HTTP_HEADERS,
            )
        except Exception as exc:
            if not limitations:
                detail = f"HTTP {exc.code}" if isinstance(exc, HTTPError) else type(exc).__name__
                limitations.append(f"BND listing request for {term!r} failed: {detail}")
            errored_terms.append(term)
            continue
        matches = list(BND_RESULT_RE.finditer(html))
        if not matches and not BND_EMPTY_RE.search(html):
            if not limitations:
                limitations.append(f"BND returned an unrecognized listing page for {term!r}")
            errored_terms.append(term)
            continue
        listing_pages_scanned += 1
        term_seen = 0
        for match in matches:
            absolute_url = helpers.normalize_url_without_fragment(urljoin(base_url, unescape(match.group("href"))))
            raw_urls.add(absolute_url)
            title = helpers.strip_html_fragment(match.group("title")) or "unknown"
            bubbles = [
                helpers.strip_html_fragment(bubble_match.group("text"))
                for bubble_match in BND_BUBBLE_RE.finditer(match.group("bubbles"))
                if helpers.strip_html_fragment(bubble_match.group("text"))
            ]
            location = bubbles[0] if bubbles else "unknown"
            searchable_text = " ".join(part for part in [title, *bubbles] if part)
            matched_terms = sorted(set(helpers.match_terms(searchable_text, terms)))
            if not should_keep_service_bund_candidate(title, matched_terms, searchable_text):
                continue
            term_seen += 1
            notes = f"BND native career search keyword='{term}'"
            if len(bubbles) > 1:
                notes = f"{notes}; tags={', '.join(bubbles[1:])}"
            helpers.merge_candidate(
                candidates_by_url,
                Candidate(
                    employer=source.source,
                    title=title,
                    url=absolute_url,
                    source_url=source.url,
                    location=location,
                    matched_terms=matched_terms,
                    notes=notes,
                ),
            )
        result_summaries.append(f"{term}:1p/{term_seen}")

    if errored_terms:
        limitations.append("Errored terms: " + ", ".join(sorted(set(errored_terms))))

    return Coverage(
        source=source.source,
        source_url=source.url,
        discovery_mode=source.discovery_mode,
        cadence_group=source.cadence_group,
        last_checked=source.last_checked,
        due_today=False,
        status=("partial" if listing_pages_scanned else "failed") if limitations else "complete",
        listing_pages_scanned=listing_pages_scanned,
        search_terms_tried=terms,
        result_pages_scanned=", ".join(result_summaries) if result_summaries else "none",
        direct_job_pages_opened=0,
        enumerated_jobs=len(raw_urls),
        matched_jobs=len(candidates_by_url),
        limitations=limitations,
        candidates=list(candidates_by_url.values()),
    )


def discover_bosch_autocomplete(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    candidates_by_url: dict[str, Candidate] = {}
    raw_hit_urls: set[str] = set()
    truncated_terms: list[str] = []
    errored_terms: list[str] = []
    term_summaries: list[str] = []

    for term in terms:
        query = urlencode({"query": term, "locale": "de"})
        endpoint = f"{source.url.rstrip('/')}/api/filter/autocomplete?{query}"
        try:
            payload = http.fetch_json(endpoint, timeout_seconds)
        except Exception:
            errored_terms.append(term)
            term_summaries.append(f"{term}=error")
            continue

        hits = payload.get("hits", [])
        found = int(payload.get("found", 0) or 0)
        term_summaries.append(f"{term}={len(hits)}/{found}")
        if found > len(hits):
            truncated_terms.append(term)

        for hit in hits:
            document = hit.get("document", {})
            data = document.get("data", {})
            content = document.get("content", {})

            title = data.get("title") or "unknown"
            application_url = data.get("applicationUrl") or data.get("jobBoard_link") or source.url
            raw_hit_urls.add(application_url)
            location = ", ".join(part for part in [data.get("city"), data.get("country")] if part) or "unknown"
            remote = data.get("remote") or "unknown"

            searchable_text = " ".join(
                part
                for part in [
                    title,
                    data.get("company"),
                    location,
                    helpers.join_text(data.get("jobField")),
                    helpers.join_text(data.get("entryLevel")),
                    helpers.join_text(data.get("employmentType")),
                    helpers.join_text(content.get("task")),
                    helpers.join_text(content.get("profile")),
                    helpers.join_text(content.get("offer")),
                    helpers.join_text(content.get("business")),
                ]
                if part
            )
            matched_terms = sorted(set(helpers.match_terms(searchable_text, terms)))
            if not matched_terms:
                continue

            notes = f"Bosch autocomplete hit for '{term}'"
            candidate = Candidate(
                employer=data.get("company") or source.source,
                title=title,
                url=application_url,
                source_url=source.url,
                location=location,
                remote=remote,
                matched_terms=matched_terms,
                notes=notes,
            )
            if application_url not in candidates_by_url:
                candidates_by_url[application_url] = candidate
                continue
            helpers.merge_candidate(candidates_by_url, candidate)

    limitations: list[str] = []
    if truncated_terms:
        limitations.append("Autocomplete is capped at 10 hits per term; truncated terms: " + ", ".join(truncated_terms))
    if errored_terms:
        limitations.append("Errored terms: " + ", ".join(errored_terms))

    status = "partial" if errored_terms or truncated_terms else "complete"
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
        result_pages_scanned=", ".join(term_summaries) if term_summaries else "none",
        direct_job_pages_opened=0,
        enumerated_jobs=len(raw_hit_urls),
        matched_jobs=len(candidates_by_url),
        limitations=limitations,
        candidates=list(candidates_by_url.values()),
    )


SOURCES = [
    SourceAdapter(modes=("verfassungsschutz_rss",), discover=discover_verfassungsschutz_rss),
    SourceAdapter(modes=("auswaertiges_amt_json",), discover=discover_auswaertiges_amt_json),
    SourceAdapter(modes=("bnd_career_search",), discover=discover_bnd_career_search),
    SourceAdapter(modes=("bosch_autocomplete",), discover=discover_bosch_autocomplete),
]
