"""Greenhouse board provider.

Supported discovery modes:
- `greenhouse_api`

Expected source URL shape:
- `https://job-boards.greenhouse.io/<board-token>`
- `https://boards.greenhouse.io/<board-token>`
"""

from __future__ import annotations

import re
from html import unescape
from html.parser import HTMLParser
from urllib.parse import urlparse

from discover import helpers, http
from discover.core import Candidate, Coverage, SourceConfig
from discover.registry import SourceAdapter


GREENHOUSE_TASK_HEADINGS = (
    "Responsibilities",
    "What You'll Do",
    "What You Will Do",
    "What Youll Do",
    "What You'll Be Doing",
    "The Role",
    "About the Role",
    "Your Role",
)
GREENHOUSE_QUALIFICATION_HEADINGS = (
    "Qualifications",
    "Requirements",
    "Minimum Qualifications",
    "What We're Looking For",
    "What Were Looking For",
    "What You Bring",
    "Who You Are",
    "You Have",
)
GREENHOUSE_PROFILE_HEADINGS = (
    "About You",
    "Profile",
    "Ideal Candidate",
)
GREENHOUSE_DETAIL_STOP_HEADINGS = (
    *GREENHOUSE_TASK_HEADINGS,
    *GREENHOUSE_QUALIFICATION_HEADINGS,
    *GREENHOUSE_PROFILE_HEADINGS,
    "About Us",
    "About the Company",
    "Benefits",
    "Compensation",
    "Equal Opportunity",
    "Equal Employment Opportunity",
    "Apply",
)
GREENHOUSE_DETAIL_IGNORED_LINES = {
    "Apply for this job",
    "Apply to this job",
    "Apply now",
}
GREENHOUSE_FALLBACK_IGNORED_HEADINGS = {
    helpers.normalize_heading_line(heading) for heading in GREENHOUSE_DETAIL_STOP_HEADINGS
}

# Cloudflare repeats this product blurb across its board. Require both ends
# and the distinctive middle, and keep any surrounding text on the same line.
CLOUDFLARE_DNS_BLURB = re.compile(
    r"\b1\.1\.1\.1\s*:\s*We released\s*1\.1\.1\.1\b.{0,150}?privacy-centric public DNS resolver"
    r".{0,270}?privacy commitment.{0,100}?used to target consumers\.",
    re.IGNORECASE,
)


class _SearchText(HTMLParser):
    """Keep words intact across inline formatting and separate block elements."""

    blocks = {"p", "div", "li", "tr", "td", "th", "section", "article", "h1", "h2", "h3", "h4", "h5", "h6"}
    void = {"area", "base", "col", "embed", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.ignored: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.void:
            return
        if self.ignored:
            if tag == self.ignored[-1]:
                self.ignored.append(tag)
            return
        if tag in {"br", "hr"}:
            self.parts.append("\n")
        elif tag in {"head", "script", "style", "template", "noscript"} or "hidden" in dict(attrs):
            self.ignored.append(tag)
        elif tag in self.blocks:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if self.ignored:
            if tag == self.ignored[-1]:
                self.ignored.pop()
        elif tag in self.blocks:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.ignored:
            self.parts.append(data)


def greenhouse_search_text(content_html: str, token: str) -> str:
    parser = _SearchText()
    parser.feed(content_html.replace("\n", " ") if token == "cloudflare" else content_html)
    parser.close()
    lines = helpers.split_visible_lines("".join(parser.parts))
    if token == "coinbase":
        return " ".join(coinbase_role_lines(lines))
    if token == "cloudflare":
        return " ".join(CLOUDFLARE_DNS_BLURB.sub(" ", line) for line in lines)
    return " ".join(lines)


def greenhouse_board_token(source_url: str) -> str:
    board = urlparse(source_url)
    if board.hostname in {"coinbase.com", "www.coinbase.com"} and board.path.rstrip("/") == "/careers/positions":
        return "coinbase"
    path_bits = [bit for bit in board.path.split("/") if bit]
    if not path_bits:
        raise ValueError(f"Could not derive Greenhouse board token from {source_url}")
    return path_bits[0]


def consensys_greenhouse_job_url(source_url: str, job: dict) -> str:
    job_id = job.get("id")
    if job_id:
        return f"{source_url.rstrip('/')}/jobs/{job_id}"
    return job.get("absolute_url") or source_url


def greenhouse_content_text(content: str) -> str:
    return "\n".join(helpers.extract_visible_text_lines_from_html(content))


def greenhouse_fallback_detail_snippet(detail_text: str) -> str:
    selected: list[str] = []
    for line in helpers.split_visible_lines(detail_text):
        if line in GREENHOUSE_DETAIL_IGNORED_LINES:
            continue
        if helpers.normalize_heading_line(line) in GREENHOUSE_FALLBACK_IGNORED_HEADINGS:
            continue
        selected.append(line)
        if len(selected) >= 3:
            break
    return helpers.normalize_whitespace(" ".join(selected))


def extract_greenhouse_detail_sections(content: str) -> dict[str, str]:
    detail_text = greenhouse_content_text(content)
    tasks = helpers.extract_visible_text_section(
        detail_text,
        GREENHOUSE_TASK_HEADINGS,
        GREENHOUSE_DETAIL_STOP_HEADINGS,
        ignored_lines=GREENHOUSE_DETAIL_IGNORED_LINES,
    )
    qualifications = helpers.extract_visible_text_section(
        detail_text,
        GREENHOUSE_QUALIFICATION_HEADINGS,
        GREENHOUSE_DETAIL_STOP_HEADINGS,
        ignored_lines=GREENHOUSE_DETAIL_IGNORED_LINES,
    )
    profile = helpers.extract_visible_text_section(
        detail_text,
        GREENHOUSE_PROFILE_HEADINGS,
        GREENHOUSE_DETAIL_STOP_HEADINGS,
        ignored_lines=GREENHOUSE_DETAIL_IGNORED_LINES,
    )
    details = "" if any((tasks, qualifications, profile)) else greenhouse_fallback_detail_snippet(detail_text)
    return {
        "tasks": tasks,
        "qualifications": qualifications,
        "profile": profile,
        "details": details,
    }


def build_greenhouse_candidate_notes(content: str) -> str:
    sections = extract_greenhouse_detail_sections(content)
    note_parts = ["Enumerated through Greenhouse board API"]
    if sections["tasks"]:
        note_parts.append(f"Tasks: {helpers.truncate_text(sections['tasks'], 260)}")
    if sections["qualifications"]:
        note_parts.append(f"Qualifications: {helpers.truncate_text(sections['qualifications'], 260)}")
    if sections["profile"]:
        note_parts.append(f"Profile: {helpers.truncate_text(sections['profile'], 260)}")
    if sections["details"]:
        note_parts.append(f"Details: {helpers.truncate_text(sections['details'], 320)}")
    return "; ".join(note_parts)


def coinbase_role_lines(lines: list[str]) -> list[str]:
    for index, line in enumerate(lines):
        if line.casefold().startswith(("application limit:", "equal opportunity employer:", "data privacy & arbitration:")):
            return lines[:index]
    return lines


def coinbase_description(content_html: str) -> str:
    return "\n".join(coinbase_role_lines(helpers.extract_visible_text_lines_from_html(content_html)))


def discover_greenhouse_api(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    token = greenhouse_board_token(source.url)
    board = token.casefold()
    description = coinbase_description if board == "coinbase" else greenhouse_content_text
    api_url = f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true"
    payload = http.fetch_json(api_url, timeout_seconds)
    jobs = payload.get("jobs") if isinstance(payload, dict) else None
    if not isinstance(jobs, list):
        raise ValueError("Greenhouse response is missing a jobs list")
    candidates_by_url: dict[str, Candidate] = {}
    enumerated_jobs = 0

    for job in jobs:
        if not isinstance(job, dict):
            continue
        title = job.get("title")
        content = job.get("content")
        if not isinstance(title, str) or not title.strip() or (content is not None and not isinstance(content, str)):
            continue
        candidate_url = job.get("absolute_url")
        if board == "consensys" and job.get("id"):
            candidate_url = consensys_greenhouse_job_url(source.url, job)
        try:
            if not isinstance(candidate_url, str):
                continue
            parsed_url = urlparse(candidate_url)
            if parsed_url.scheme not in {"https", "http"} or not parsed_url.hostname:
                continue
        except ValueError:
            continue
        location_payload = job.get("location")
        location = location_payload.get("name") if isinstance(location_payload, dict) else None
        location = location if isinstance(location, str) and location.strip() else "unknown"
        enumerated_jobs += 1
        content_html = unescape(content or "")
        searchable_text = f"{title} {location} {greenhouse_search_text(content_html, board)}"
        matched = helpers.match_terms(searchable_text, terms)
        if not matched:
            continue
        candidate = Candidate(
            employer=source.source,
            title=title,
            url=helpers.normalize_url_without_fragment(candidate_url),
            source_url=source.url,
            location=location,
            matched_terms=matched,
            notes=build_greenhouse_candidate_notes(content_html),
            posting_id=str(job.get("id") or ""),
        )
        helpers.set_candidate_description(candidate, description(content_html), source="listing_api")
        helpers.merge_candidate(candidates_by_url, candidate)

    if jobs and not enumerated_jobs:
        raise ValueError("Greenhouse jobs list contains no usable postings")
    skipped = len(jobs) - enumerated_jobs
    limitations = [f"Greenhouse skipped {skipped} malformed job rows"] if skipped else []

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
        result_pages_scanned="local_filter=1",
        direct_job_pages_opened=0,
        enumerated_jobs=enumerated_jobs,
        matched_jobs=len(candidates_by_url),
        limitations=limitations,
        candidates=list(candidates_by_url.values()),
    )


SOURCE = SourceAdapter(modes=("greenhouse_api",), discover=discover_greenhouse_api)
