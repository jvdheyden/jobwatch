"""Lever Jobs provider.

Supported discovery modes:
- `lever_json`

Expected source URL shape:
- `https://jobs.lever.co/<board-token>`
- `https://jobs.<custom-domain>.lever.co/<board-token>`
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

from discover import helpers, http
from discover.core import Candidate, Coverage, SourceConfig
from discover.registry import SourceAdapter


ROLE_HEADING = re.compile(
    r"\b(?:responsibilit(?:y|ies)|responsiblities|duties|tasks|qualifications?|requirements?|"
    r"must have|nice to have|what we require(?:d)?|(?:what )?we value|"
    r"what you(?:['’]ll| will) (?:do|need)|what we(?:['’]re| are) looking for)\b",
    re.IGNORECASE,
)
CONTEXT_HEADING = re.compile(
    r"\b(?:benefits|perks|compensation|equal opportunity|about us|about the company|overview|"
    r"to apply)\b",
    re.IGNORECASE,
)


def lever_api_url(source_url: str) -> str:
    path_bits = [bit for bit in urlparse(source_url).path.split("/") if bit]
    if not path_bits:
        raise ValueError(f"Could not derive Lever board token from {source_url}")
    token = path_bits[0]
    parsed = urlparse(source_url)
    if parsed.netloc == "jobs.lever.co":
        api_host = "api.lever.co"
    elif parsed.netloc.startswith("jobs.") and parsed.netloc.endswith(".lever.co"):
        api_host = "api." + parsed.netloc[len("jobs.") :]
    else:
        api_host = "api.lever.co"
    return f"{parsed.scheme or 'https'}://{api_host}/v0/postings/{token}?mode=json"


def _posting_detail_text(posting: dict[str, object]) -> str:
    detail_parts: list[str] = []
    for key in ("descriptionPlain", "additionalPlain"):
        value = posting.get(key)
        if isinstance(value, str):
            cleaned = helpers.normalize_whitespace(value)
            if cleaned:
                detail_parts.append(cleaned)
    return " ".join(detail_parts)


def _posting_notes(posting: dict[str, object]) -> str:
    detail_text = _posting_detail_text(posting)
    if not detail_text:
        return ""
    return "Description: " + helpers.truncate_text(detail_text, 480)


def _list_fragment_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    try:
        return helpers.visible_text_from_html(value)
    except AssertionError:
        # Some HTMLParser versions raise on malformed declarations.
        return ""


def _set_posting_description(candidate: Candidate, posting: dict[str, object]) -> None:
    lists = posting.get("lists")
    role_sections: list[tuple[str, str]] = []
    other_sections: list[tuple[str, str]] = []
    context_sections: list[tuple[str, str]] = []
    if isinstance(lists, list):
        for item in lists:
            if not isinstance(item, dict):
                continue
            body = _list_fragment_text(item.get("content"))
            if not body:
                continue
            heading = _list_fragment_text(item.get("text"))
            section = (heading, body)
            if ROLE_HEADING.search(heading):
                role_sections.append(section)
            elif CONTEXT_HEADING.search(heading):
                context_sections.append(section)
            else:
                other_sections.append(section)

    if not (role_sections or other_sections):
        plain_text = _posting_detail_text(posting)
        # Keep detail enrichment available when the listing contains only optional context.
        if not context_sections or not plain_text:
            helpers.set_candidate_description(candidate, plain_text, source="listing_api")
            return

    overview = posting.get("descriptionPlain")
    closing = posting.get("additionalPlain")
    helpers.set_candidate_description_sections(
        candidate,
        role_sections,
        extra_sections=[
            *other_sections,
            ("", overview if isinstance(overview, str) else ""),
            *context_sections,
            ("", closing if isinstance(closing, str) else ""),
        ],
        source="listing_api",
    )


def discover_lever_json(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    postings = http.fetch_json(lever_api_url(source.url), timeout_seconds)
    if not isinstance(postings, list):
        postings = []

    candidates_by_url: dict[str, Candidate] = {}
    for posting in postings:
        if not isinstance(posting, dict):
            continue
        title = posting.get("text", "unknown")
        categories = posting.get("categories", {})
        if not isinstance(categories, dict):
            categories = {}
        location = categories.get("location") or "unknown"
        description = posting.get("descriptionPlain")
        payload = " ".join(
            filter(
                None,
                [
                    title,
                    description if isinstance(description, str) else "",
                    categories.get("team", ""),
                    location,
                ],
            )
        )
        matched = helpers.match_terms(payload, terms)
        if not matched:
            continue
        raw_url = posting.get("hostedUrl") or posting.get("applyUrl") or source.url
        candidate = Candidate(
            employer=source.source,
            title=title,
            url=helpers.normalize_url_without_fragment(raw_url),
            source_url=source.url,
            location=location,
            matched_terms=matched,
            notes=_posting_notes(posting),
            posting_id=posting.get("id") or "",
        )
        _set_posting_description(candidate, posting)
        helpers.merge_candidate(candidates_by_url, candidate)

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
        result_pages_scanned="local_filter=1",
        direct_job_pages_opened=0,
        enumerated_jobs=len(postings),
        matched_jobs=len(candidates_by_url),
        limitations=[],
        candidates=list(candidates_by_url.values()),
    )


SOURCE = SourceAdapter(modes=("lever_json",), discover=discover_lever_json)
