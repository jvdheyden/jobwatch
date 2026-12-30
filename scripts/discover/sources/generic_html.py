"""Generic and filtered static HTML discovery providers."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from html.parser import HTMLParser
from typing import Any
from urllib.parse import unquote, urljoin, urlparse

from discover import helpers, http
from discover.core import Candidate, Coverage, SourceConfig
from discover.registry import SourceAdapter

KNDS_SEARCH_API_URL = "https://production.api.recruiting-solutions.org/search"
KNDS_SEARCH_API_HEADERS = {
    "customerId": "knds-prod",
    "x-api-key": "pk_knds-prod_vQoHZUfidPgNIsDClPNzfoBaJvKnKpXCNtxVmSctXTwKEYCbjNuFAnAKcVoJpdpjEpuLDuxCTazaJMEODATzaVvrzWwaZNnb",
    "internal": "false",
    "privateJobBoard": "false",
}
KNDS_SEARCH_FIELDS = "jobId,title,profile,tasks"
KNDS_TERM_ALIASES: dict[str, tuple[str, ...]] = {
    "it security": ("IT-Security",),
    "it-sicherheit": ("IT Sicherheit", "Informationssicherheit"),
}
WUPPERTAL_HR4YOU_LISTING_URL = "https://wuppertal.hr4you.org/job/listing/external"
WUPPERTAL_HR4YOU_JOB_RE = re.compile(
    r"window\.open\(\s*(['\"])(?P<url>https://wuppertal\.hr4you\.org/job/view/\d+(?:\?[^'\"]*)?)\1",
    flags=re.IGNORECASE,
)
SECUNET_JSON_LD_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(?P<payload>.*?)</script>',
    flags=re.IGNORECASE | re.DOTALL,
)


class Hr4YouOnclickLinkCollector(HTMLParser):
    """Collect HR4YOU listing anchors whose job URLs live in ``onclick``."""

    def __init__(self) -> None:
        super().__init__()
        self._current_url: str | None = None
        self._current_text: list[str] = []
        self.links: list[dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "a":
            return
        onclick = dict(attrs).get("onclick") or ""
        match = WUPPERTAL_HR4YOU_JOB_RE.search(onclick)
        if match:
            self._current_url = match.group("url")
            self._current_text = []

    def handle_data(self, data: str) -> None:
        if self._current_url is not None and helpers.normalize_whitespace(data):
            self._current_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag != "a" or self._current_url is None:
            return
        self.links.append(
            {
                "href": self._current_url,
                "text": helpers.normalize_whitespace(" ".join(self._current_text)),
            }
        )
        self._current_url = None
        self._current_text = []


def is_same_page_link(source_url: str, candidate_url: str) -> bool:
    return helpers.normalize_url_without_fragment(source_url) == helpers.normalize_url_without_fragment(candidate_url)


def is_lattica_news_source(source_url: str) -> bool:
    parsed = urlparse(source_url)
    return parsed.netloc.lower() in {"lattica.ai", "www.lattica.ai"} and parsed.path.rstrip("/") == "/news"


def is_duality_careers_source(source_url: str) -> bool:
    parsed = urlparse(source_url)
    return parsed.netloc.lower() in {"dualitytech.com", "www.dualitytech.com"} and parsed.path.rstrip(
        "/"
    ) == "/careers"


def is_duality_job_detail_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.netloc.lower() in {"dualitytech.com", "www.dualitytech.com"} and parsed.path.rstrip(
        "/"
    ).startswith("/careers/")


def looks_like_non_job_link(text: str, href: str) -> bool:
    text_lower = helpers.normalize_whitespace(text).lower()
    href_lower = href.lower()
    if text_lower in {
        "",
        "skip to content",
        "jump to main content.",
        "top of this page",
        "top of page",
        "privacy",
        "privacy policy",
        "impressum",
        "report this content",
        "collapse this bar",
        "customize",
        "accept all",
        "accept selection",
        "decline non-essential cookies",
        "subscribe",
        "subscribed",
    }:
        return True
    return any(
        marker in href_lower
        for marker in (
            "/privacy",
            "/cookie",
            "/impressum",
            "/learn/",
            "/resources/",
            "/resource/",
            "/services/",
            "/abuse/",
        )
    )


def probe_asdro_homepage(source: SourceConfig, terms: list[str], links: list[dict[str, str]]) -> Coverage:
    careers_urls = sorted({
        urljoin(source.url, link["href"])
        for link in links
        if helpers.normalize_whitespace(link["text"]).casefold() in {"karriere", "stellenangebote", "careers", "jobs"}
        and urlparse(urljoin(source.url, link["href"])).scheme in {"http", "https"}
        and not is_same_page_link(source.url, urljoin(source.url, link["href"]))
    })
    limitation = "ASDRO's homepage did not expose a linked careers board."
    if careers_urls:
        limitation = "ASDRO's homepage linked possible careers pages without establishing vacancy coverage: " + ", ".join(careers_urls)
    return Coverage(
        source=source.source, source_url=source.url, discovery_mode=source.discovery_mode,
        cadence_group=source.cadence_group, last_checked=source.last_checked, due_today=False,
        status="partial", listing_pages_scanned=1, search_terms_tried=terms,
        result_pages_scanned="homepage_probe=1", direct_job_pages_opened=0,
        enumerated_jobs=0, matched_jobs=0, limitations=[limitation],
    )


def collect_job_links(html: str, base_url: str, path_fragment: str) -> dict[str, str]:
    parser = helpers.LinkCollector()
    parser.feed(html)
    links: dict[str, str] = {}
    for link in parser.links:
        absolute_url = urljoin(base_url, link["href"])
        if path_fragment not in absolute_url:
            continue
        links[absolute_url] = link["text"]
    return links


def is_bwi_job_detail_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.netloc.lower() in {"bwi.de", "www.bwi.de"} and parsed.path.startswith(
        "/karriere/stellenangebote/job/"
    )


def extract_bwi_job_detail(html: str) -> str:
    text = helpers.strip_html_fragment(html)
    marker = re.search(r"\bStellen-ID:\s*\d+\b", text, flags=re.IGNORECASE)
    if not marker:
        return ""
    return helpers.normalize_whitespace(text[marker.start() :])


def extract_bwi_title(detail: str, fallback: str) -> str:
    match = re.match(
        r"Stellen-ID:\s*\d+\s+(.+?)\s+(?:ab sofort\b|Stellenbeschreibung\b)",
        detail,
        flags=re.IGNORECASE,
    )
    return helpers.normalize_whitespace(match.group(1) if match else fallback) or "unknown"


def extract_bwi_location(detail: str, title: str) -> str:
    heading = detail.split("Stellenbeschreibung", 1)[0]
    nationwide = re.search(
        r"\b(bundesweit\s+an\s+einem\s+unserer\s+BWI\s+Standorte)\b",
        heading,
        flags=re.IGNORECASE,
    )
    if nationwide:
        return helpers.normalize_whitespace(nationwide.group(1))
    location_marker = heading.lower().rfind(" in ")
    if location_marker >= 0:
        return helpers.normalize_whitespace(heading[location_marker + 4 :].rstrip(". "))
    title_location = re.search(r"\(m/w/d\)\s+in\s+(.+)$", title, flags=re.IGNORECASE)
    return helpers.normalize_whitespace(title_location.group(1)) if title_location else "unknown"


def discover_bwi_jobboard(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    listing_html = http.fetch_text(source.url, timeout_seconds)
    parser = helpers.LinkCollector()
    parser.feed(listing_html)
    links: dict[str, str] = {}
    for link in parser.links:
        absolute_url = helpers.normalize_url_without_fragment(urljoin(source.url, link["href"]))
        if is_bwi_job_detail_url(absolute_url):
            links.setdefault(absolute_url, helpers.normalize_whitespace(link["text"]))

    candidates: list[Candidate] = []
    limitations: list[str] = []
    opened_pages = 0
    for url, link_text in links.items():
        try:
            detail_html = http.fetch_text(url, timeout_seconds)
        except Exception as exc:
            limitations.append(f"BWI job detail fetch failed for {url}: {exc}")
            continue
        opened_pages += 1
        detail = extract_bwi_job_detail(detail_html)
        if not detail:
            limitations.append(f"BWI job detail marker was missing for {url}")
            continue
        title = extract_bwi_title(detail, link_text)
        searchable_text = f"{title} {detail}"
        matched_terms = sorted(set(helpers.match_terms(searchable_text, terms)))
        if not matched_terms:
            continue
        candidate = Candidate(
            employer=source.source,
            title=title,
            url=url,
            source_url=source.url,
            location=extract_bwi_location(detail, title),
            matched_terms=matched_terms,
            notes=f"BWI vacancy detail: {detail}",
        )
        helpers.set_candidate_description(candidate, detail)
        candidates.append(candidate)

    return Coverage(
        source=source.source,
        source_url=source.url,
        discovery_mode=source.discovery_mode,
        cadence_group=source.cadence_group,
        last_checked=source.last_checked,
        due_today=False,
        status="partial" if limitations else "complete",
        listing_pages_scanned=1,
        search_terms_tried=terms,
        result_pages_scanned=f"bwi_job_details={opened_pages}",
        direct_job_pages_opened=opened_pages,
        enumerated_jobs=len(links),
        matched_jobs=len(candidates),
        limitations=limitations,
        candidates=candidates,
    )


def is_wuppertal_jobs_source(source_url: str) -> bool:
    parsed = urlparse(source_url)
    return parsed.netloc.lower() in {"wuppertal.de", "www.wuppertal.de"} and parsed.path.endswith(
        "/ausbildung_stellen/stellenangebote/stellenangebote.php"
    )


def discover_wuppertal_hr4you(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    listing_html = http.fetch_text(WUPPERTAL_HR4YOU_LISTING_URL, timeout_seconds)
    parser = Hr4YouOnclickLinkCollector()
    parser.feed(listing_html)
    raw_urls: set[str] = set()
    candidates_by_url: dict[str, Candidate] = {}

    for link in parser.links:
        url = helpers.normalize_url_without_fragment(link["href"])
        raw_urls.add(url)
        title = helpers.normalize_whitespace(link["text"]) or "unknown"
        matched_terms = sorted(set(helpers.match_terms(f"{title} {url}", terms)))
        if not matched_terms:
            continue
        helpers.merge_candidate(
            candidates_by_url,
            Candidate(
                employer=source.source,
                title=title,
                url=url,
                source_url=source.url,
                location="Wuppertal",
                matched_terms=matched_terms,
                notes="Enumerated through the Stadt Wuppertal HR4YOU listing",
            ),
        )

    limitations = [] if raw_urls else ["No recognizable job links were found in the Stadt Wuppertal HR4YOU listing."]
    return Coverage(
        source=source.source,
        source_url=source.url,
        discovery_mode=source.discovery_mode,
        cadence_group=source.cadence_group,
        last_checked=source.last_checked,
        due_today=False,
        status="partial" if limitations else "complete",
        listing_pages_scanned=1,
        search_terms_tried=terms,
        result_pages_scanned="wuppertal_hr4you_listing=1",
        direct_job_pages_opened=0,
        enumerated_jobs=len(raw_urls),
        matched_jobs=len(candidates_by_url),
        limitations=limitations,
        candidates=list(candidates_by_url.values()),
    )


class AmodoDetailParser(HTMLParser):
    """Collect the vacancy body without site chrome or embedded scripts."""

    def __init__(self) -> None:
        super().__init__()
        self.title_parts: list[str] = []
        self.body_parts: list[str] = []
        self._stack: list[tuple[str, bool]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}:
            return
        classes = (dict(attrs).get("class") or "").split()
        self._stack.append((tag, "career-body" in classes))

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index][0] == tag:
                del self._stack[index:]
                break

    def handle_data(self, data: str) -> None:
        if any(tag in {"script", "style", "noscript", "template"} for tag, _ in self._stack):
            return
        if any(tag == "h1" for tag, _ in self._stack):
            self.title_parts.append(data)
        if any(is_body for _, is_body in self._stack):
            self.body_parts.append(data)


def enrich_amodo_candidate(candidate: Candidate, html: str, terms: list[str]) -> bool:
    parser = AmodoDetailParser()
    parser.feed(html)
    detail = helpers.normalize_whitespace(" ".join(parser.body_parts))
    if not detail:
        return False
    title = helpers.normalize_whitespace(" ".join(parser.title_parts))
    if title:
        candidate.title = title
    helpers.set_candidate_description(candidate, detail)
    # Keep late qualifications even when the bounded description ends earlier.
    candidate.notes = f"Amodo vacancy detail: {detail}"
    candidate.matched_terms = sorted(
        set(candidate.matched_terms + helpers.match_terms(f"{candidate.title} {detail}", terms))
    )
    return True


def discover_bergwaldprojekt(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    html = http.fetch_text(source.url, timeout_seconds)
    main = re.search(r"<main\b[^>]*>(.*?)</main>", html, flags=re.IGNORECASE | re.DOTALL)
    sections = re.split(
        r'<section\b(?=[^>]*data-component-id="bwp:layout")[^>]*\sid="([^"]+)"[^>]*>',
        main[1] if main else "",
        flags=re.IGNORECASE,
    )
    candidates: list[Candidate] = []
    limitations: list[str] = []
    role_ids: set[str] = set()
    for role_id, section in zip(sections[1::2], sections[2::2], strict=True):
        headings = [
            helpers.strip_html_fragment(text)
            for text in re.findall(r'<h3\b[^>]*class="[^"]*headline-text--title__title[^"]*"[^>]*>(.*?)</h3>',
                                   section, flags=re.IGNORECASE | re.DOTALL)
        ]
        if not headings or "Bewerbungsverfahren" not in headings[1:]:
            continue
        description_html = re.search(
            r'<div\b[^>]*class="headline-text__content text-formatted"[^>]*>(.*?)</div>',
            section,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if not description_html:
            limitations.append(f"Bergwaldprojekt opening '{role_id}' had no description.")
            continue
        if role_id in role_ids:
            continue
        role_ids.add(role_id)
        title = headings[0]
        description = helpers.visible_text_from_html(description_html[1])
        matched = sorted(set(helpers.match_terms(f"{title} {description}", terms)))
        if not matched:
            continue
        candidate = Candidate(source.source, title, urljoin(source.url, f"#{role_id}"), source.url,
                              posting_id=role_id, matched_terms=matched)
        helpers.set_candidate_description(candidate, description)
        candidates.append(candidate)
    if not role_ids and not limitations:
        limitations.append("Bergwaldprojekt did not expose a recognized vacancy section.")
    return Coverage(
        source=source.source, source_url=source.url, discovery_mode=source.discovery_mode,
        cadence_group=source.cadence_group, last_checked=source.last_checked, due_today=False,
        status="partial" if limitations else "complete", listing_pages_scanned=1, search_terms_tried=terms,
        result_pages_scanned=f"inline_roles={len(role_ids)}", direct_job_pages_opened=0,
        enumerated_jobs=len(role_ids), matched_jobs=len(candidates), limitations=limitations, candidates=candidates,
    )


def discover_html(source: SourceConfig, terms: list[str], timeout_seconds: int, *, html: str | None = None) -> Coverage:
    board = urlparse(source.url)
    if board.hostname in {"bergwaldprojekt.de", "www.bergwaldprojekt.de"} and board.path.rstrip("/") == "/ueber-uns/stellen":
        return discover_bergwaldprojekt(source, terms, timeout_seconds)
    if is_wuppertal_jobs_source(source.url):
        return discover_wuppertal_hr4you(source, terms, timeout_seconds)
    if urlparse(source.url).netloc.lower() in {"bwi.de", "www.bwi.de"}:
        return discover_bwi_jobboard(source, terms, timeout_seconds)
    duality_careers = is_duality_careers_source(source.url)
    if html is None:
        fetch_listing = http.fetch_text_ipv4 if duality_careers else http.fetch_text
        html = fetch_listing(source.url, timeout_seconds)
    board = urlparse(source.url)
    if (
        board.hostname in {"deutschewildtierstiftung.de", "www.deutschewildtierstiftung.de"}
        and board.path.rstrip("/") == "/ueber-uns/stellenangebote"
    ):
        return discover_wildtier_vacancies(source, terms, html)
    parser = helpers.LinkCollector()
    parser.feed(html)
    source_location = urlparse(source.url)
    if source_location.hostname in {"asdro.de", "www.asdro.de"} and source_location.path in {"", "/"}:
        return probe_asdro_homepage(source, terms, parser.links)
    candidates: list[Candidate] = []
    seen_urls: set[str] = set()
    enumerated_urls: set[str] = set()
    for link in parser.links:
        href = link["href"]
        text = helpers.normalize_whitespace(link["text"])
        if href.startswith("#"):
            continue
        absolute_url = helpers.normalize_url_without_fragment(urljoin(source.url, href))
        if absolute_url in seen_urls:
            continue
        if urlparse(absolute_url).scheme not in {"file", "http", "https"}:
            continue
        if duality_careers and not is_duality_job_detail_url(absolute_url):
            continue
        if duality_careers:
            enumerated_urls.add(absolute_url)
        if looks_like_non_job_link(text, absolute_url):
            continue
        if is_same_page_link(source.url, absolute_url):
            continue
        matched_terms = helpers.match_terms(f"{text} {absolute_url}", terms)
        if not matched_terms:
            continue
        seen_urls.add(absolute_url)
        candidates.append(
            Candidate(
                employer=source.source,
                title=text or "unknown",
                url=absolute_url,
                source_url=source.url,
                matched_terms=matched_terms,
                notes="Static HTML enumeration",
            )
        )
    coverage = Coverage(
        source=source.source,
        source_url=source.url,
        discovery_mode=source.discovery_mode,
        cadence_group=source.cadence_group,
        last_checked=source.last_checked,
        due_today=False,
        status="complete",
        listing_pages_scanned=1,
        search_terms_tried=terms,
        result_pages_scanned="local_filter=1",
        direct_job_pages_opened=0,
        enumerated_jobs=len(enumerated_urls) if duality_careers else len(parser.links),
        matched_jobs=len(candidates),
        limitations=[],
        candidates=candidates,
    )
    source_url = urlparse(source.url)
    amodo_hosts = {"amododesign.com", "www.amododesign.com"}
    if source_url.netloc.lower() in amodo_hosts and source_url.path.rstrip("/") == "/careers":
        for candidate in candidates:
            job_url = urlparse(candidate.url)
            if job_url.netloc.lower() not in amodo_hosts or not job_url.path.startswith("/career/"):
                continue
            try:
                detail_html = http.fetch_text(candidate.url, timeout_seconds)
            except Exception as exc:
                candidate.search_evidence_incomplete = http.is_suspended(exc)
                coverage.limitations.append(f"Amodo job detail fetch failed for {candidate.url}: {exc}")
                continue
            coverage.direct_job_pages_opened += 1
            if not enrich_amodo_candidate(candidate, detail_html, terms):
                coverage.limitations.append(f"Amodo vacancy body was missing for {candidate.url}")
        coverage.result_pages_scanned += f"; amodo_job_details={coverage.direct_job_pages_opened}"
    return coverage


def discover_wildtier_vacancies(source: SourceConfig, terms: list[str], html: str) -> Coverage:
    items = re.findall(
        r"<li\b[^>]*\bdata-accordion-item\b[^>]*>(.*?)</div>\s*</li>",
        html,
        flags=re.IGNORECASE | re.DOTALL,
    )
    candidates: list[Candidate] = []
    limitations: list[str] = []
    seen_ids: set[str] = set()
    for item in items:
        header = re.search(r'<a\b[^>]*href="#([^"]+)"[^>]*>\s*<h3\b[^>]*>(.*?)</h3>',
                           item, flags=re.IGNORECASE | re.DOTALL)
        panel = re.search(r"<div\b[^>]*\bdata-tab-content\b[^>]*>(.*)", item, flags=re.IGNORECASE | re.DOTALL)
        if not header or not panel:
            limitations.append("A Wildtier Stiftung vacancy accordion was missing its title or job body.")
            continue
        role_id = header[1]
        title = helpers.strip_html_fragment(header[2])
        description = helpers.visible_text_from_html(panel[1])
        if role_id in seen_ids:
            continue
        seen_ids.add(role_id)
        if not title or not description:
            limitations.append(f"Wildtier Stiftung opening '{role_id}' had no usable inline body.")
            continue
        matched = sorted(set(helpers.match_terms(f"{title} {description}", terms)))
        if not matched:
            continue
        links = helpers.LinkCollector()
        links.feed(panel[1])
        pdf = next(
            (urljoin(source.url, link["href"]) for link in links.links
             if urlparse(link["href"]).path.lower().endswith(".pdf")),
            "",
        )
        candidate = Candidate(source.source, title, urljoin(source.url, f"#{role_id}"), source.url,
                              alternate_url=pdf, posting_id=role_id, matched_terms=matched)
        helpers.set_candidate_description(candidate, description)
        candidates.append(candidate)
    if not items:
        limitations.append("Wildtier Stiftung did not expose a recognized vacancy accordion.")
    return Coverage(
        source=source.source, source_url=source.url, discovery_mode=source.discovery_mode,
        cadence_group=source.cadence_group, last_checked=source.last_checked, due_today=False,
        status="partial" if limitations else "complete", listing_pages_scanned=1, search_terms_tried=terms,
        result_pages_scanned=f"inline_roles={len(seen_ids)}", direct_job_pages_opened=0,
        enumerated_jobs=len(seen_ids), matched_jobs=len(candidates), limitations=limitations, candidates=candidates,
    )


def discover_filtered_html_links(
    source: SourceConfig,
    terms: list[str],
    timeout_seconds: int,
    url_filter: Callable[[str], bool],
    notes: str,
    limitation_if_empty: str | None = None,
) -> Coverage:
    html = http.fetch_text(source.url, timeout_seconds)
    parser = helpers.LinkCollector()
    parser.feed(html)
    raw_urls: set[str] = set()
    candidates_by_url: dict[str, Candidate] = {}

    for link in parser.links:
        absolute_url = helpers.normalize_url_without_fragment(urljoin(source.url, link["href"]))
        if urlparse(absolute_url).scheme not in {"http", "https"}:
            continue
        if not url_filter(absolute_url):
            continue
        raw_urls.add(absolute_url)
        text = helpers.normalize_whitespace(link["text"]) or "unknown"
        visible_lines = helpers.split_visible_lines(link["text"])
        title = visible_lines[0] if visible_lines else text
        searchable_text = f"{title} {text} {absolute_url}"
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
                matched_terms=matched_terms,
                notes=notes,
            ),
        )

    limitations = [limitation_if_empty] if not raw_urls and limitation_if_empty else []
    return Coverage(
        source=source.source,
        source_url=source.url,
        discovery_mode=source.discovery_mode,
        cadence_group=source.cadence_group,
        last_checked=source.last_checked,
        due_today=False,
        status="complete",
        listing_pages_scanned=1,
        search_terms_tried=terms,
        result_pages_scanned="filtered_links=1",
        direct_job_pages_opened=0,
        enumerated_jobs=len(raw_urls),
        matched_jobs=len(candidates_by_url),
        limitations=limitations,
        candidates=list(candidates_by_url.values()),
    )


def discover_cybernetica_teamdash(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    return discover_filtered_html_links(
        source,
        terms,
        timeout_seconds,
        lambda url: "cyber.teamdash.com/p/job/" in url,
        notes="Enumerated through Teamdash links on the Cybernetica careers page",
        limitation_if_empty="No Teamdash job links were visible on the Cybernetica careers page.",
    )


def iter_secunet_json_objects(value: object) -> Iterator[dict[str, object]]:
    if isinstance(value, dict):
        yield value
        for nested in value.values():
            yield from iter_secunet_json_objects(nested)
    elif isinstance(value, list):
        for item in value:
            yield from iter_secunet_json_objects(item)


def extract_secunet_job_posting(content: str) -> dict[str, object]:
    for match in SECUNET_JSON_LD_RE.finditer(content or ""):
        try:
            payload = json.loads(match.group("payload").strip())
        except json.JSONDecodeError:
            continue
        for item in iter_secunet_json_objects(payload):
            item_type = item.get("@type")
            item_types = item_type if isinstance(item_type, list) else [item_type]
            if "JobPosting" in item_types:
                return item
    return {}


def secunet_job_field_text(value: object) -> str:
    text = helpers.join_text(value)
    for _ in range(3):
        cleaned = helpers.visible_text_from_html(text)
        if cleaned == text or ("<" not in cleaned and "&lt;" not in cleaned):
            return cleaned
        text = cleaned
    return cleaned


def enrich_secunet_candidate(candidate: Candidate, content: str, terms: list[str]) -> bool:
    job_posting = extract_secunet_job_posting(content)
    if not job_posting:
        return False

    title = secunet_job_field_text(job_posting.get("title"))
    if title:
        candidate.title = title

    sections = {
        "Description": secunet_job_field_text(job_posting.get("description")),
        "Tasks": secunet_job_field_text(job_posting.get("responsibilities")),
        "Qualifications": secunet_job_field_text(
            job_posting.get("qualifications")
            or job_posting.get("experienceRequirements")
            or job_posting.get("skills")
        ),
        "Benefits": secunet_job_field_text(job_posting.get("jobBenefits")),
    }
    detail_text = " ".join(section for section in sections.values() if section)
    if not detail_text:
        return False

    candidate.matched_terms = sorted(
        set(candidate.matched_terms + helpers.match_terms(f"{candidate.title} {detail_text}", terms))
    )
    note_parts = [candidate.notes] if candidate.notes else []
    for label in ("Tasks", "Qualifications"):
        if sections[label]:
            note_parts.append(f"{label}: {helpers.truncate_text(sections[label], 600)}")
    candidate.notes = "; ".join(dict.fromkeys(note_parts))
    helpers.set_candidate_description(
        candidate,
        " ".join(f"{label}: {text}" for label, text in sections.items() if text),
    )
    return True


def discover_secunet_jobboard(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    pattern = re.compile(r"^https://jobs\.secunet\.com/.+-j\d+\.html$")
    coverage = discover_filtered_html_links(
        source,
        terms,
        timeout_seconds,
        lambda url: bool(pattern.match(url)),
        notes="Enumerated through direct secunet job-detail links",
        limitation_if_empty="No secunet job-detail links matching the standard job pattern were visible.",
    )
    for candidate in coverage.candidates:
        try:
            detail_html = http.fetch_text(candidate.url, timeout_seconds)
        except Exception as exc:
            candidate.search_evidence_incomplete = http.is_suspended(exc)
            coverage.limitations.append(f"secunet job detail fetch failed for {candidate.url}: {exc}")
            continue
        coverage.direct_job_pages_opened += 1
        if not enrich_secunet_candidate(candidate, detail_html, terms):
            coverage.limitations.append(f"secunet JobPosting detail was missing for {candidate.url}")
    if coverage.direct_job_pages_opened:
        coverage.result_pages_scanned = f"filtered_links=1; secunet_job_details={coverage.direct_job_pages_opened}"
    return coverage


def is_knds_job_detail_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.netloc == "jobs.knds.de" and (
        parsed.path.startswith("/job/") or parsed.path.startswith("/job-invite/")
    )


def is_knds_listing_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.netloc == "jobs.knds.de" and parsed.path.startswith("/viewalljobs/")


def knds_title_from_url(url: str) -> str:
    parsed = urlparse(url)
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 2 or parts[0] != "job":
        return "unknown"
    title_part = unquote(parts[1])
    return helpers.normalize_whitespace(re.sub(r"[-_]+", " ", title_part)) or "unknown"


def knds_search_term_variants(terms: list[str]) -> list[str]:
    variants: list[str] = []
    for term in terms:
        for variant in (term, *KNDS_TERM_ALIASES.get(term.lower(), ())):
            if variant not in variants:
                variants.append(variant)
    return variants


def knds_api_search_payload(term: str) -> dict[str, Any]:
    return {
        "count": True,
        "facets": [],
        "filter": "",
        "search": f"/.*{term}.*/",
        "queryType": "full",
        "searchFields": KNDS_SEARCH_FIELDS,
        "skip": 0,
        "top": 50,
    }


def knds_job_location(job: dict[str, Any]) -> str:
    addresses = job.get("addresses")
    if not isinstance(addresses, list):
        return "unknown"
    locations: list[str] = []
    for address in addresses:
        if not isinstance(address, dict):
            continue
        location = helpers.normalize_whitespace(str(address.get("city") or address.get("name") or ""))
        if location and location not in locations:
            locations.append(location)
    return "; ".join(locations) if locations else "unknown"


def knds_job_searchable_text(job: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in ("title", "externalTitle", "profile", "tasks"):
        value = job.get(key)
        if isinstance(value, str):
            parts.append(helpers.strip_html_fragment(value))
    category = job.get("category")
    if isinstance(category, list):
        parts.extend(str(value) for value in category)
    elif isinstance(category, str):
        parts.append(category)
    return " ".join(parts)


def knds_compact_detail(value: Any, max_length: int = 320) -> str:
    if not isinstance(value, str):
        return ""
    detail = helpers.strip_html_fragment(value)
    if len(detail) <= max_length:
        return detail
    return detail[:max_length].rsplit(" ", 1)[0] + "..."


def knds_role_detail_notes(job: dict[str, Any]) -> str:
    profile = knds_compact_detail(job.get("profile"))
    tasks = knds_compact_detail(job.get("tasks"))
    detail_parts = []
    if profile:
        detail_parts.append(f"Profile: {profile}")
    if tasks:
        detail_parts.append(f"Tasks: {tasks}")
    return "; ".join(detail_parts)


def merge_knds_candidate(
    candidates_by_url: dict[str, Candidate],
    source: SourceConfig,
    title: str,
    url: str,
    terms: list[str],
    searchable_extra: str,
    notes: str,
) -> bool:
    searchable_text = f"{title} {searchable_extra} {url}"
    matched_terms = sorted(set(helpers.match_terms_with_aliases(searchable_text, terms, KNDS_TERM_ALIASES)))
    if not matched_terms:
        return False
    helpers.merge_candidate(
        candidates_by_url,
        Candidate(
            employer=source.source,
            title=title,
            url=url,
            source_url=source.url,
            matched_terms=matched_terms,
            notes=notes,
        ),
    )
    return True


def merge_knds_api_candidate(
    candidates_by_url: dict[str, Candidate],
    source: SourceConfig,
    job: dict[str, Any],
    terms: list[str],
) -> bool:
    title = helpers.normalize_whitespace(str(job.get("title") or job.get("externalTitle") or "unknown"))
    link = helpers.normalize_whitespace(str(job.get("link") or ""))
    if not link and job.get("jobId"):
        link = f"https://jobs.knds.de/job-invite/{job.get('jobId')}/?locale=de_DE"
    absolute_url = helpers.normalize_url_without_fragment(urljoin(source.url, link))
    if not is_knds_job_detail_url(absolute_url):
        return False
    searchable_text = knds_job_searchable_text(job)
    matched_terms = sorted(set(helpers.match_terms_with_aliases(searchable_text, terms, KNDS_TERM_ALIASES)))
    if not matched_terms:
        return False
    helpers.merge_candidate(
        candidates_by_url,
        Candidate(
            employer=source.source,
            title=title,
            url=absolute_url,
            source_url=source.url,
            location=knds_job_location(job),
            matched_terms=matched_terms,
            notes="; ".join(
                part
                for part in [
                    "Enumerated through KNDS Recruiting Solutions search API",
                    knds_role_detail_notes(job),
                ]
                if part
            ),
        ),
    )
    return True


def discover_knds_jobboard(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    first_html = http.fetch_text(source.url, timeout_seconds)
    parser = helpers.LinkCollector()
    parser.feed(first_html)
    pages_by_url: dict[str, str] = {source.url: first_html}
    listing_urls: list[str] = []
    for link in parser.links:
        absolute_url = helpers.normalize_url_without_fragment(urljoin(source.url, link["href"]))
        if absolute_url == source.url:
            continue
        if is_knds_listing_url(absolute_url) and absolute_url not in pages_by_url and absolute_url not in listing_urls:
            listing_urls.append(absolute_url)

    limitations: list[str] = []
    listing_suspended = False
    for listing_url in listing_urls[:1]:
        try:
            pages_by_url[listing_url] = http.fetch_text(listing_url, timeout_seconds)
        except Exception as exc:
            limitations.append(f"KNDS listing page fetch failed for {listing_url}: {exc}")
            listing_suspended = http.is_suspended(exc)

    api_queries_scanned = 0
    raw_urls: set[str] = set()
    candidates_by_url: dict[str, Candidate] = {}
    for page_url, html in pages_by_url.items():
        page_parser = helpers.LinkCollector()
        page_parser.feed(html)
        for link in page_parser.links:
            absolute_url = helpers.normalize_url_without_fragment(urljoin(page_url, link["href"]))
            if not is_knds_job_detail_url(absolute_url):
                continue
            raw_urls.add(absolute_url)
            text = helpers.normalize_whitespace(link["text"])
            title = text or knds_title_from_url(absolute_url)
            merge_knds_candidate(
                candidates_by_url,
                source,
                title,
                absolute_url,
                terms,
                "",
                "Enumerated through KNDS job-detail links",
            )

    static_job_links = len(raw_urls)
    if not candidates_by_url:
        for term in knds_search_term_variants(terms):
            api_queries_scanned += 1
            try:
                payload = knds_api_search_payload(term)
                response = http.post_json(
                    KNDS_SEARCH_API_URL, payload, timeout_seconds, headers=KNDS_SEARCH_API_HEADERS, read_only=True,
                )
            except Exception as exc:
                limitations.append(f"KNDS API search failed for {term}: {exc}")
                if http.is_suspended(exc):
                    listing_suspended = True
                    break
                continue

            for job in response.get("value", []) if isinstance(response, dict) else []:
                if not isinstance(job, dict):
                    continue
                link = helpers.normalize_whitespace(str(job.get("link") or ""))
                if link:
                    absolute_url = helpers.normalize_url_without_fragment(urljoin(source.url, link))
                elif job.get("jobId"):
                    absolute_url = f"https://jobs.knds.de/job-invite/{job.get('jobId')}?locale=de_DE"
                else:
                    absolute_url = ""
                if is_knds_job_detail_url(absolute_url):
                    raw_urls.add(absolute_url)
                merge_knds_api_candidate(candidates_by_url, source, job, terms)

    if not raw_urls:
        limitations.append("No KNDS job-detail links were visible in static pages or API search results.")
    return Coverage(
        source=source.source,
        source_url=source.url,
        discovery_mode=source.discovery_mode,
        cadence_group=source.cadence_group,
        last_checked=source.last_checked,
        due_today=False,
        status="partial" if listing_suspended else "complete",
        listing_pages_scanned=len(pages_by_url),
        search_terms_tried=terms,
        result_pages_scanned=(
            f"knds_static_pages={len(pages_by_url)}; "
            f"knds_static_job_links={static_job_links}; "
            f"knds_api_queries={api_queries_scanned}"
        ),
        direct_job_pages_opened=0,
        enumerated_jobs=len(raw_urls),
        matched_jobs=len(candidates_by_url),
        limitations=limitations,
        candidates=list(candidates_by_url.values()),
    )


FACTORIAL_JOB_PATH_FRAGMENT = "/job_posting/"
FACTORIAL_NOTES_CHAR_BUDGET = 480
# Factorial ATS pages inline the GTM/Sentry <script> and theme <style> blocks as
# text nodes, so tag-stripping alone leaks them into extracted copy. Drop those
# blocks wholesale before reading visible text.
FACTORIAL_SCRIPT_STYLE_RE = re.compile(r"(?is)<(script|style)\b[^>]*>.*?</\1>")
# Header/breadcrumb/footer chrome that repeats on every Factorial job page.
FACTORIAL_CHROME_LINES = {
    "values",
    "benefits",
    "jobs",
    "offices",
    ">",
    "|",
    "→",
    "apply now",
    "apply now! \U0001f680",
}
FACTORIAL_FOOTER_MARKERS = (
    "privacy policy",
    "cookie settings",
    "manage cookies",
    "this website uses cookies",
    "factorial uses cookies",
)
# Single-token employment-type / work-model chips shown next to the title.
FACTORIAL_META_LINES = {
    "full time",
    "part time",
    "permanent",
    "intern",
    "internship",
    "temporary",
    "freelance",
    "working student",
    "contract",
    "hybrid",
    "remote",
    "on-site",
    "on site",
    "onsite",
}
FACTORIAL_WORK_TYPE_LINES = {"hybrid", "remote", "on-site", "on site", "onsite"}


def is_factorial_job_url(url: str) -> bool:
    return FACTORIAL_JOB_PATH_FRAGMENT in urlparse(url).path


def factorial_detail_lines(html: str) -> list[str]:
    stripped = FACTORIAL_SCRIPT_STYLE_RE.sub(" ", html or "")
    return helpers.extract_visible_text_lines_from_html(stripped)


def factorial_body_lines(lines: list[str]) -> list[str]:
    body: list[str] = []
    for line in lines:
        normalized = helpers.normalize_for_matching(line).strip()
        if any(normalized.startswith(marker) for marker in FACTORIAL_FOOTER_MARKERS):
            break
        body.append(line)
    return body


def factorial_title(lines: list[str]) -> str:
    """Prefer the breadcrumb target (``Jobs > <title>``), else the first real line."""
    for index, line in enumerate(lines):
        if line.strip() != ">":
            continue
        for candidate_line in lines[index + 1 :]:
            cleaned = helpers.normalize_whitespace(candidate_line)
            if cleaned and helpers.normalize_for_matching(cleaned) not in FACTORIAL_CHROME_LINES:
                return cleaned
    for line in lines:
        cleaned = helpers.normalize_whitespace(line)
        if cleaned and helpers.normalize_for_matching(cleaned) not in FACTORIAL_CHROME_LINES:
            return cleaned
    return ""


def factorial_location(body_lines: list[str]) -> str:
    for index, line in enumerate(body_lines):
        if helpers.normalize_for_matching(line).strip() not in FACTORIAL_WORK_TYPE_LINES:
            continue
        for candidate_line in body_lines[index + 1 : index + 3]:
            stripped = candidate_line.strip()
            if stripped.startswith("(") and stripped.endswith(")"):
                return helpers.normalize_whitespace(stripped[1:-1])
    return ""


def factorial_role_detail(title: str, body_lines: list[str]) -> str:
    title_normalized = helpers.normalize_for_matching(title).strip()
    content: list[str] = []
    for line in body_lines:
        cleaned = helpers.normalize_whitespace(line)
        if not cleaned:
            continue
        normalized = helpers.normalize_for_matching(cleaned).strip()
        if normalized in FACTORIAL_CHROME_LINES or normalized in FACTORIAL_META_LINES:
            continue
        if normalized == title_normalized:
            continue
        if cleaned.startswith("(") and cleaned.endswith(")"):
            continue
        content.append(cleaned)
    return helpers.normalize_whitespace(" ".join(content))


def enrich_factorial_candidate(candidate: Candidate, html: str) -> None:
    lines = factorial_detail_lines(html)
    if not lines:
        return
    title = factorial_title(lines)
    if title:
        candidate.title = title
    body_lines = factorial_body_lines(lines)
    location = factorial_location(body_lines)
    if location:
        candidate.location = location
    detail = factorial_role_detail(candidate.title, body_lines)
    if detail:
        helpers.set_candidate_description(candidate, detail)
        candidate.notes = helpers.truncate_text(detail, FACTORIAL_NOTES_CHAR_BUDGET)


def discover_factorial(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    """Enumerate Factorial job paths, then admit matches after detail enrichment.

    The listing only exposes anonymous "Apply now" links, so titles and JD copy
    come from the detail pages. The explicit Factorial job-path predicate is the
    source-protocol enumeration boundary; configured term evidence is applied
    only after enrichment recovers searchable content.
    """
    listing_html = http.fetch_text(source.url, timeout_seconds)
    parser = helpers.LinkCollector()
    parser.feed(listing_html)
    candidates_by_url: dict[str, Candidate] = {}
    enumerated_urls: set[str] = set()
    for link in parser.links:
        url = helpers.normalize_url_without_fragment(urljoin(source.url, link["href"]))
        if not is_factorial_job_url(url):
            continue
        enumerated_urls.add(url)
        candidates_by_url.setdefault(
            url,
            Candidate(
                employer=source.source,
                title=helpers.normalize_whitespace(link["text"]) or "unknown",
                url=url,
                source_url=source.url,
                matched_terms=[],
                notes="Enumerated through Factorial careers listing",
            ),
        )

    pages_opened = 0
    failures = 0
    matched_candidates: list[Candidate] = []
    for candidate in candidates_by_url.values():
        try:
            html = http.fetch_text(candidate.url, timeout_seconds)
        except Exception:
            failures += 1
            continue
        pages_opened += 1
        enrich_factorial_candidate(candidate, html)
        searchable_text = " ".join(
            part for part in [candidate.title, candidate.location, candidate.description] if part
        )
        candidate.matched_terms = sorted(set(helpers.match_terms(searchable_text, terms)))
        if candidate.matched_terms:
            matched_candidates.append(candidate)

    limitations: list[str] = []
    if failures:
        limitations.append(f"Factorial detail fetch failed for {failures} posting(s)")
    return Coverage(
        source=source.source,
        source_url=source.url,
        discovery_mode=source.discovery_mode,
        cadence_group=source.cadence_group,
        last_checked=source.last_checked,
        due_today=False,
        status="partial" if failures else "complete",
        listing_pages_scanned=1,
        search_terms_tried=terms,
        result_pages_scanned=f"local_filter=1; factorial_detail_pages={pages_opened}",
        direct_job_pages_opened=pages_opened,
        enumerated_jobs=len(enumerated_urls),
        matched_jobs=len(matched_candidates),
        limitations=limitations,
        candidates=matched_candidates,
    )


SOURCES = [
    SourceAdapter(modes=("html", "icims_html"), discover=discover_html),
    SourceAdapter(modes=("factorial",), discover=discover_factorial),
    SourceAdapter(modes=("cybernetica_teamdash",), discover=discover_cybernetica_teamdash),
    SourceAdapter(modes=("knds_jobboard",), discover=discover_knds_jobboard),
    SourceAdapter(modes=("secunet_jobboard",), discover=discover_secunet_jobboard),
]
