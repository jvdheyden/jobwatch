"""Shared text, URL, HTML, and candidate helpers for discovery providers."""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Iterable
from html import unescape
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlparse

from discover.constants import JD_DESCRIPTION_CHAR_BUDGET
from discover.core import Candidate
from discover.descriptions import DescriptionSource


HTML_TAG_RE = re.compile(r"<[^>]+>")


class LinkCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._current_href: str | None = None
        self._current_text: list[str] = []
        self.links: list[dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "a":
            return
        attr_map = dict(attrs)
        href = attr_map.get("href")
        if href:
            self._current_href = href
            self._current_text = []

    def handle_data(self, data: str) -> None:
        if self._current_href is not None:
            text = data.strip()
            if text:
                self._current_text.append(text)

    def handle_endtag(self, tag: str) -> None:
        if tag != "a" or self._current_href is None:
            return
        text = " ".join(self._current_text).strip()
        self.links.append({"href": self._current_href, "text": text})
        self._current_href = None
        self._current_text = []


class DataPageCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.payloads: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "div":
            return
        attr_map = dict(attrs)
        payload = attr_map.get("data-page")
        if payload:
            self.payloads.append(payload)


def normalize_for_matching(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value or "")
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii")
    return ascii_text.lower()


def match_terms(text: str, terms: list[str]) -> list[str]:
    haystack = normalize_for_matching(text)
    return [term for term in terms if normalize_for_matching(term) in haystack]


def match_terms_with_aliases(
    text: str,
    terms: list[str],
    aliases: dict[str, tuple[str, ...]],
) -> list[str]:
    haystack = normalize_for_matching(text)
    matched: list[str] = []
    for term in terms:
        candidates = (term, *aliases.get(term.lower(), ()))
        if any(normalize_for_matching(candidate) in haystack for candidate in candidates):
            matched.append(term)
    return matched


def strip_html_fragment(value: str) -> str:
    return re.sub(r"\s+", " ", unescape(HTML_TAG_RE.sub(" ", value or ""))).strip()


def normalize_whitespace(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def split_visible_lines(value: str) -> list[str]:
    return [normalize_whitespace(part) for part in value.splitlines() if normalize_whitespace(part)]


def extract_visible_text_lines_from_html(html: str) -> list[str]:
    text = re.sub(r"(?i)<\s*br\s*/?\s*>", "\n", html or "")
    text = re.sub(r"(?i)</?\s*(?:p|div|li|ul|ol|h[1-6]|section|article|tr|td|th|dl|dt|dd)\b[^>]*>", "\n", text)
    text = unescape(HTML_TAG_RE.sub(" ", text))
    return split_visible_lines(text)


def normalize_heading_line(value: str) -> str:
    return normalize_for_matching(re.sub(r":\s*$", "", normalize_whitespace(value)))


def extract_visible_text_section(
    text: str,
    headings: tuple[str, ...],
    stop_headings: tuple[str, ...],
    ignored_lines: set[str] | None = None,
) -> str:
    lines = split_visible_lines(text)
    target_headings = {normalize_heading_line(heading) for heading in headings}
    stop_heading_set = {normalize_heading_line(heading) for heading in stop_headings}
    ignored_lines = ignored_lines or set()
    collected: list[str] = []
    collecting = False

    for line in lines:
        normalized_line = normalize_heading_line(line)
        if not collecting:
            if normalized_line in target_headings:
                collecting = True
            continue
        if normalized_line in stop_heading_set:
            break
        cleaned = normalize_whitespace(re.sub(r"^[\u2022*\-]+\s*", "", line))
        if not cleaned or cleaned in ignored_lines:
            continue
        collected.append(cleaned)

    return normalize_whitespace(" ".join(collected))


def extract_visible_text_marker_snippet(
    text: str,
    markers: tuple[str, ...],
    stop_headings: tuple[str, ...],
    *,
    max_lines: int = 3,
) -> str:
    lines = split_visible_lines(text)
    stop_heading_set = {normalize_heading_line(heading) for heading in stop_headings}
    normalized_markers = tuple(normalize_for_matching(marker) for marker in markers)
    for index, line in enumerate(lines):
        normalized_line = normalize_for_matching(line)
        if not any(marker in normalized_line for marker in normalized_markers):
            continue
        collected: list[str] = []
        for candidate_line in lines[index : index + max_lines]:
            if collected and normalize_heading_line(candidate_line) in stop_heading_set:
                break
            cleaned = normalize_whitespace(re.sub(r"^[\u2022*\-]+\s*", "", candidate_line))
            if cleaned:
                collected.append(cleaned)
        if collected:
            return normalize_whitespace(" ".join(collected))
    return ""


def truncate_text(value: str, limit: int = 240) -> str:
    text = normalize_whitespace(value)
    if len(text) <= limit:
        return text
    boundary = text.rfind(" ", 0, limit - 3)
    if boundary == -1 or boundary < limit // 2:
        boundary = limit - 3
    return text[:boundary].rstrip() + "..."


def slugify_title(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value or "")
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"-{2,}", "-", re.sub(r"[^A-Za-z0-9]+", "-", ascii_text)).strip("-").lower()


def normalize_url_without_fragment(value: str) -> str:
    parsed = urlparse(value)
    path = parsed.path.rstrip("/") or "/"
    return parsed._replace(path=path, fragment="").geturl()


def join_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(join_text(item) for item in value if join_text(item))
    if isinstance(value, dict):
        return " ".join(join_text(item) for item in value.values() if join_text(item))
    return str(value)


def extract_json_array_after_marker(text: str, marker: str) -> list[Any] | None:
    marker_index = text.find(marker)
    if marker_index == -1:
        return None
    start = text.find("[", marker_index + len(marker))
    if start == -1:
        return None

    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                return json.loads(text[start : index + 1])
    return None


def extract_json_object_after_marker(text: str, marker: str) -> dict[str, Any] | None:
    marker_index = text.find(marker)
    if marker_index == -1:
        return None
    start = text.find("{", marker_index + len(marker))
    if start == -1:
        return None

    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return json.loads(text[start : index + 1])
    return None


def infer_remote_status(*values: str) -> str:
    haystack = normalize_for_matching(" ".join(value for value in values if value))
    if "hybrid" in haystack:
        return "hybrid"
    if "remote" in haystack:
        return "remote"
    if "on-site" in haystack or "onsite" in haystack:
        return "on-site"
    return "unknown"


def merge_candidate(candidates_by_url: dict[str, Candidate], candidate: Candidate) -> None:
    existing = candidates_by_url.get(candidate.url)
    if not existing:
        candidates_by_url[candidate.url] = candidate
        return
    if existing.posting_id and candidate.posting_id and existing.posting_id != candidate.posting_id:
        existing.identity_ambiguous = True
    existing.search_evidence_incomplete |= candidate.search_evidence_incomplete
    existing.matched_terms = sorted(set(existing.matched_terms + candidate.matched_terms))
    if existing.location == "unknown" and candidate.location != "unknown":
        existing.location = candidate.location
    if existing.remote == "unknown" and candidate.remote != "unknown":
        existing.remote = candidate.remote
    if candidate.notes and candidate.notes not in existing.notes:
        existing.notes = "; ".join(part for part in [existing.notes, candidate.notes] if part)
    if candidate.description and candidate.description not in existing.description:
        previous = existing.description
        previous_source = existing.description_source
        combined = " ".join(part for part in [previous, candidate.description] if part)
        source = candidate.description_source if not previous or previous_source == candidate.description_source else "unknown"
        existing.description = ""
        existing.description_truncated = existing.description_truncated or candidate.description_truncated
        set_candidate_description(existing, combined, source=source)
        if previous and existing.description == previous:
            existing.description_source = previous_source
    elif not existing.description and existing.description_failure_reason is None:
        existing.description_failure_reason = candidate.description_failure_reason


class _VisibleTextCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._ignored_tag: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self._ignored_tag = tag

    def handle_endtag(self, tag: str) -> None:
        if tag == self._ignored_tag:
            self._ignored_tag = None

    def handle_data(self, data: str) -> None:
        if self._ignored_tag is None:
            self.parts.append(data)


def visible_text_from_html(html: str) -> str:
    """Strip markup and script/style bodies before applying the JD text budget."""
    parser = _VisibleTextCollector()
    parser.feed(html or "")
    parser.close()
    return normalize_whitespace(" ".join(parser.parts))


def set_candidate_description(
    candidate: Candidate,
    text: str,
    *,
    char_budget: int = JD_DESCRIPTION_CHAR_BUDGET,
    source: DescriptionSource = "unknown",
) -> None:
    """Store a JD body on the candidate, bounded with a truncation flag.

    Every writer of `Candidate.description` (providers and the fallback fetch)
    must go through this helper so artifact fields stay bounded uniformly.
    """
    cleaned = normalize_whitespace(text or "")
    if not cleaned:
        return
    if len(cleaned) > char_budget:
        candidate.description = truncate_text(cleaned, char_budget)
        candidate.description_truncated = True
    else:
        candidate.description = cleaned
    candidate.description_source = source
    candidate.description_failure_reason = None


def _fit_section(prefix: str, body: str, limit: int) -> str:
    # Prefer actual text to a heading alone or a bare ellipsis.
    if len(prefix) + min(4, len(body)) > limit:
        prefix = ""
    available = limit - len(prefix)
    return prefix + (truncate_text(body, available) if available > 3 else body[:available].rstrip())


def _section_separator(previous: str) -> str:
    # The canonical writer collapses newlines. Keep a boundary before each heading.
    if not previous:
        return ""
    return " " if previous.endswith((".", "!", "?", ";")) else "; "


def _join_sections(parts: list[str]) -> str:
    text = ""
    for part in parts:
        text += _section_separator(text) + part
    return text


def set_candidate_description_sections(
    candidate: Candidate,
    sections: Iterable[tuple[str, str]],
    *,
    extra_sections: Iterable[tuple[str, str]] = (),
    char_budget: int = JD_DESCRIPTION_CHAR_BUDGET,
    source: DescriptionSource = "unknown",
) -> None:
    """Share the budget among role sections, then append optional context in order.

    Providers supply (heading, plain text) pairs in display order. Use an
    empty heading for unlabeled text.
    """
    if char_budget <= 0:
        return

    seen: set[str] = set()

    def distinct(items: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
        result = []
        for heading, body in items:
            body = normalize_whitespace(body)
            if not body or body in seen:
                continue
            seen.add(body)
            heading = normalize_whitespace(heading).rstrip(": ")
            result.append((f"{heading}: " if heading else "", body))
        return result

    role = distinct(sections)
    extras = distinct(extra_sections)
    parts = [prefix + body for prefix, body in role]

    text = _join_sections(parts)
    if len(text) > char_budget:
        # Allow one body character plus up to two separator characters per
        # section. Fit short sections first so longer ones share the rest.
        count = min(len(role), (char_budget + 2) // 3)
        remaining = char_budget - 2 * (count - 1)
        for n, index in enumerate(sorted(range(count), key=lambda i: len(parts[i]))):
            parts[index] = _fit_section(*role[index], remaining // (count - n))
            remaining -= len(parts[index])
        text = _join_sections(parts[:count])
        candidate.description_truncated = True
    else:
        for prefix, body in extras:
            separator = _section_separator(text)
            available = char_budget - len(text) - len(separator)
            if len(prefix) + len(body) > available:
                candidate.description_truncated = True
                if available > 0 and (not text or available >= len(prefix) + 4):
                    text += separator + _fit_section(prefix, body, available)
                break
            text += separator + prefix + body
    set_candidate_description(candidate, text, char_budget=char_budget, source=source)
