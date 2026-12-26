#!/usr/bin/env python3
"""Helpers for source-integration quality evaluation."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from html import unescape
from pathlib import Path
from typing import Any, Callable

from source_evidence import identity_url, matches_posting, INDEPENDENT_PROVENANCES
from discover.constants import DEFAULT_TIMEOUT_SECONDS
from discover.helpers import match_terms
from discover.http import ssl_context
from urllib.parse import urljoin, urlparse
from urllib.request import Request, urlopen

from agent_provider import build_reviewer_command, resolve_model_policy
from discover.helpers import LinkCollector, is_bundeswehr_loading_shell


USER_AGENT = "job-agent-source-quality/0.1"
DEFAULT_REVIEW_TIMEOUT_SECONDS = 120
REVIEWER_MAX_CANDIDATES = 10
LISTING_SAMPLE_CHAR_BUDGET = 8000
LISTING_SAMPLE_MAX_LINKS = 200
REVIEWER_REASONING_EFFORT = "low"
HTML_TAG_RE = re.compile(r"<[^>]+>")
SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1\s*>", flags=re.IGNORECASE | re.DOTALL)
NON_JOB_TITLE_MARKERS = (
    "open positions",
    "open jobs",
    "search results",
    "rss",
    "twitter",
    "join us",
    "karrieremessen",
    "offene stellen",
    "newsletter",
    "feed",
)
NON_JOB_URL_MARKERS = (
    "/rss",
    "/feed",
    "twitter.com",
    "/newsletter",
    "/impressum",
    "mailto:",
)
DETAIL_FIELD_KEYS = ("tasks", "responsibilities", "qualifications", "requirements", "profile", "JobDesc", "RequireDesc")
HIGH_VOLUME_CANDIDATE_THRESHOLD = 40
DETAIL_SAMPLE_LIMIT = 3
ROLE_HEADINGS = (
    r"what you'll (?:do|need)|what you (?:will do|need)|your (?:tasks|profile)|"
    r"ihre aufgaben|ihr profil|job description|(?:required|minimum|preferred) qualifications|"
    r"responsibilit(?:y|ies)|requirements|qualifications|aufgaben|anforderungen|tasks|profile"
)
DESCRIPTION_ROLE_CONTEXT_RE = re.compile(
    rf"(?:^|[.!?;\n]\s*)(?:{ROLE_HEADINGS})\b\s*:?\s*"
    r"|\b(?:what you'll (?:do|need)|what you (?:will do|need)|your tasks|ihre aufgaben|ihr profil|"
    r"(?:minimum|preferred) qualifications)\s*:?\s*",
    re.MULTILINE,
)
ROLE_PROSE_RE = re.compile(
    r"(?:^|[.!?;\n]\s*)(?:"
    r"(?:in this role,? |as (?:an?|the) [^.!?;\n]{2,65},? )?(?:you(?:'ll| will)|the successful candidate will) |"
    r"(?:design|develop|build|maintain|implement|manage|lead|analyse|analyze|conduct|coordinate|"
    r"support|evaluate|write|monitor|operate|research|oversee|collaborate|review) |"
    r"(?:sie (?:entwickeln|betreuen|leiten|analysieren|koordinieren|uberwachen|verantworten|"
    r"planen|implementieren|bearbeiten|unterstutzen|sind verantwortlich)|du (?:entwickelst|betreust|leitest|analysierst)|"
    r"(?:entwicklung|betreuung|wartung|implementierung|betrieb) (?:von|der|des|fur)) |"
    r"(?:experience (?:with|in)|erfahrung (?:mit|in)|(?:a )?(?:bachelor|master|ph\.?d\.?)(?:'s)? (?:degree )?in|"
    r"degree in|abgeschlossenes studium|abgeschlossene (?:berufs)?ausbildung|"
    r"\d+\+? (?:years|jahre)(?: of experience| berufserfahrung)?)\b\s*)",
    re.MULTILINE,
)
# Reject recognizable shells and common non-role sections. Unclassified prose
# remains eligible for review.
NO_BODY_RE = re.compile(
    r"^\s*(?:"
    r"(?:please wait[,. ]+)?loading\b|(?:bitte warten[,. ]+)?(?:wird )?geladen\b|"
    r"(?:you(?:'re| are) )?not logged in\b|(?:please )?(?:log|sign) in\b|(?:bitte )?melden sie sich an\b|anmelden\b|"
    r"enable javascript\b|access denied\b|verify (?:that )?you are human\b)"
)
NON_ROLE_TEXT_RE = re.compile(
    r"^(?:about (?:us|\w+)[.!:]|uber uns\b|careers\b|"
    r"(?:(?:our|your) )?benefits\b|(?:unsere |ihre )?vorteile\b|(?:competitive )?salary\b|compensation\b|"
    r"(?:we offer|wir bieten|learn more|read more|find out more|apply now|jetzt bewerben|"
    r"skip to|contact us|privacy policy|cookie policy|deadline|bewerbungsfrist|paid time off|"
    r"home|menu|browse jobs|equal opportunity|be redirected|enjoy|be eligible|have access to|"
    r"receive (?:an? )?(?:competitive|generous|health|paid|equity|salary|benefits))\b)"
)
HTML_BLOCK_RE = re.compile(r"</?(?:h[1-6]|p|div|li|ul|ol|section|br)\b[^>]*>", re.IGNORECASE)
NOTE_SECTION_RE = re.compile(r"(?:^|[;\n]\s*)([\w ]+):\s*")


@dataclass(frozen=True)
class ValidatorResult:
    name: str
    status: str
    severity: str
    details: str


def positive_timeout_seconds(value: str) -> int:
    try:
        seconds = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a positive number of seconds") from None
    if seconds <= 0:
        raise argparse.ArgumentTypeError("expected a positive number of seconds")
    return seconds


def generated_at() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def normalize_whitespace(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def strip_html_fragment(value: str) -> str:
    return normalize_whitespace(unescape(HTML_TAG_RE.sub(" ", value or "")))


def truncate_text(value: str, limit: int = 400) -> str:
    text = normalize_whitespace(value)
    if len(text) <= limit:
        return text
    boundary = text.rfind(" ", 0, limit - 3)
    if boundary == -1 or boundary < limit // 2:
        boundary = limit - 3
    return text[:boundary].rstrip() + "..."


# Typographic apostrophes would be dropped by the ASCII step below, turning
# "What you’ll do" into "what youll do", which no marker matches.
APOSTROPHE_TRANSLATION = str.maketrans({"\u2019": "'", "\u2018": "'", "\u02bc": "'"})


def normalize_for_matching(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", (value or "").translate(APOSTROPHE_TRANSLATION))
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii")
    return ascii_text.lower()


def normalize_url_without_fragment(value: str) -> str:
    parsed = urlparse(value or "")
    path = parsed.path.rstrip("/") or "/"
    return parsed._replace(path=path, fragment="").geturl()


def source_slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")


def fetch_text(url: str, timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS) -> str:
    request = Request(url, headers={"User-Agent": USER_AGENT})
    context = ssl_context()
    with urlopen(request, timeout=timeout_seconds, context=context) as response:
        content_type = response.headers.get_content_charset() or "utf-8"
        return response.read().decode(content_type, errors="replace")


def registrable_domain(url: str) -> str:
    host = (urlparse(url).hostname or "").lower().strip(".")
    if not host:
        return ""
    if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", host):
        return host
    parts = host.split(".")
    if len(parts) <= 2:
        return host
    return ".".join(parts[-2:])


def is_allowed_candidate_domain(source_url: str, candidate_url: str) -> bool:
    source_host = (urlparse(source_url).hostname or "").lower()
    candidate_host = (urlparse(candidate_url).hostname or "").lower()
    if not candidate_host:
        return False
    if candidate_host == source_host or candidate_host.endswith("." + source_host):
        return True
    return registrable_domain(source_url) == registrable_domain(candidate_url)


def extract_json_from_text(text: str) -> Any:
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char not in "[{":
            continue
        try:
            value, end = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            continue
        remainder = text[index + end :].strip()
        if not remainder:
            return value
    raise ValueError("no JSON object found in reviewer output")


def load_source_coverage(artifact_path: Path, source_name: str) -> tuple[dict[str, Any], dict[str, Any]]:
    payload = json.loads(artifact_path.read_text())
    for source in payload.get("sources", []):
        if source.get("source") == source_name:
            return payload, source
    raise KeyError(f"source {source_name!r} not found in {artifact_path}")


def _missing_core_field(value: Any) -> bool:
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    return normalize_whitespace(value) == ""


def _suspicious_candidate(candidate: dict[str, Any]) -> list[str]:
    title = normalize_for_matching(candidate.get("title", ""))
    url = normalize_for_matching(candidate.get("url", ""))
    reasons: list[str] = []
    if any(marker in title for marker in NON_JOB_TITLE_MARKERS):
        reasons.append("title looks like navigation or category text")
    if any(marker in url for marker in NON_JOB_URL_MARKERS):
        reasons.append("url looks like feed or navigation page")
    if re.fullmatch(r"\d+\s+offene\s+stellen", title):
        reasons.append("title is only a result count")
    return reasons


def _description_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    visible = SCRIPT_STYLE_RE.sub(" ", value)
    visible = HTML_BLOCK_RE.sub("\n", visible)
    visible = unescape(HTML_TAG_RE.sub(" ", visible))
    return "\n".join(line for part in visible.splitlines() if (line := normalize_whitespace(part)))


def _substantive_role_section(text: str) -> bool:
    text = text.strip(" .:;-")
    if not text or NO_BODY_RE.match(text) or NON_ROLE_TEXT_RE.match(text):
        return False
    chunks = re.split(r"[;.!?]\s+|\n", text)
    end = next((index for index, chunk in enumerate(chunks) if NON_ROLE_TEXT_RE.match(chunk)), len(chunks))
    text = " ".join(chunks[:end])
    # A section label needs actual content. Empty placeholders and other
    # headings alone do not describe duties or qualifications.
    text = re.sub(r"\b(?:include[sd]?|the following|unknown|not available|n/a)\b", "", text).strip()
    text = re.sub(rf"\b(?:{ROLE_HEADINGS})\b", "", text).strip(" .:;-")
    return not NON_ROLE_TEXT_RE.match(text) and len(re.findall(r"\b[a-z0-9]{2,}\b", text)) >= 2


def _role_excerpt(text: str) -> str:
    headings = list(DESCRIPTION_ROLE_CONTEXT_RE.finditer(text))
    for index, heading in enumerate(headings):
        end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
        if _substantive_role_section(text[heading.end():end]):
            return text[heading.start():end].lstrip(" .;!?:")
    for match in ROLE_PROSE_RE.finditer(text):
        if _substantive_role_section(text[match.end():]):
            return text[match.start():].lstrip(" .;!?:")
    return ""


def description_status(value: Any) -> str:
    text = normalize_for_matching(_description_text(value))
    if text in {"", "unknown", "n/a", "none"} or NO_BODY_RE.match(text) or is_bundeswehr_loading_shell(text):
        return "missing"
    if _role_excerpt(text):
        return "usable"
    if DESCRIPTION_ROLE_CONTEXT_RE.match(text) or NON_ROLE_TEXT_RE.match(text):
        return "missing"
    return "ambiguous"


def _detail_outside_description(candidate: dict[str, Any]) -> tuple[str, str] | None:
    for field in DETAIL_FIELD_KEYS:
        value = candidate.get(field)
        if isinstance(value, list):
            value = ". ".join(item for item in value if isinstance(item, str))
        if _substantive_role_section(normalize_for_matching(_description_text(value))):
            return field, value

    notes = _description_text(candidate.get("notes"))
    sections = list(NOTE_SECTION_RE.finditer(notes))
    for index, section in enumerate(sections):
        if not re.fullmatch(rf"{ROLE_HEADINGS}|job|description", section[1], re.IGNORECASE):
            continue
        end = sections[index + 1].start() if index + 1 < len(sections) else len(notes)
        excerpt = notes[section.end():end].strip()
        if _substantive_role_section(normalize_for_matching(excerpt)):
            return "notes", excerpt
    if not sections and description_status(notes) == "usable":
        return "notes", notes
    return None


def _assess_descriptions(
    candidates: list[dict[str, Any]],
    source_url: str,
    timeout_seconds: int,
    fetcher: Callable[[str, int], str],
) -> dict[str, Any]:
    statuses = [description_status(candidate.get("description")) for candidate in candidates]
    affected_postings: list[dict[str, str]] = []
    evidence: list[dict[str, str]] = []
    pending_samples: dict[str, int] = {}

    def record_role_evidence(index: int, origin: str, role_text: str) -> None:
        candidate = candidates[index]
        role_excerpt = truncate_text(role_text, 200)
        excerpt = normalize_whitespace(normalize_for_matching(role_excerpt)).rstrip(" .")
        if heading := DESCRIPTION_ROLE_CONTEXT_RE.match(excerpt):
            excerpt = excerpt[heading.end():]
        body = normalize_whitespace(normalize_for_matching(_description_text(candidate.get("description"))))
        if excerpt and re.search(rf"(?<!\w){re.escape(excerpt)}(?!\w)", body):
            # The outside text is already stored. The body still needs semantic review.
            statuses[index] = "ambiguous"
            return
        posting_id = candidate.get("posting_id") or candidate.get("job_id") or candidate.get("requisition_id")
        affected_postings.append({"posting_id": str(posting_id or ""), "url": candidate.get("url") or ""})
        if len(evidence) < DETAIL_SAMPLE_LIMIT:
            evidence.append(_description_omission(candidate, origin, role_excerpt))

    for index, (candidate, status) in enumerate(zip(candidates, statuses)):
        if status != "missing":
            continue
        outside_detail = _detail_outside_description(candidate)
        if outside_detail:
            record_role_evidence(index, *outside_detail)
        elif len(pending_samples) < DETAIL_SAMPLE_LIMIT and _candidate_has_direct_job_url(source_url, candidate):
            url = normalize_url_without_fragment(candidate.get("url", ""))
            if urlparse(url).scheme in {"http", "https"} and is_allowed_candidate_domain(source_url, url):
                pending_samples.setdefault(url, index)

    unavailable = 0
    for url, index in pending_samples.items():
        try:
            raw_text = normalize_for_matching(_description_text(fetcher(url, timeout_seconds)))
        except Exception:
            unavailable += 1
            continue
        if NO_BODY_RE.match(raw_text) or is_bundeswehr_loading_shell(raw_text):
            unavailable += 1
            continue
        if role_text := _role_excerpt(raw_text):
            record_role_evidence(index, "official posting", role_text)

    usable = statuses.count("usable")
    return {
        "total": len(candidates),
        "usable": usable,
        "missing": statuses.count("missing"),
        "ambiguous": statuses.count("ambiguous"),
        "fraction": usable / len(candidates) if candidates else None,
        "legacy_missing_field": sum("description" not in candidate for candidate in candidates),
        "sampled_pages": len(pending_samples),
        "sampled_pages_unavailable": unavailable,
        "demonstrated_omissions": len(affected_postings),
        "affected_postings": affected_postings,
        "evidence": evidence,
        "ambiguous_urls": [
            candidate["url"] for candidate, status in zip(candidates, statuses)
            if status == "ambiguous" and candidate.get("url")
        ][:REVIEWER_MAX_CANDIDATES],
    }


def _description_omission(candidate: dict[str, Any], origin: str, role_excerpt: str) -> dict[str, str]:
    return {
        "title": candidate.get("title") or "",
        "url": candidate.get("url") or "",
        "description_excerpt": truncate_text(_description_text(candidate.get("description")), 140),
        "role_text_source": origin,
        "role_text_excerpt": role_excerpt,
    }


def _candidate_has_direct_job_url(source_url: str, candidate: dict[str, Any]) -> bool:
    candidate_url = normalize_url_without_fragment(candidate.get("url", ""))
    normalized_source_url = normalize_url_without_fragment(source_url)
    if not candidate_url or candidate_url == normalized_source_url:
        return False
    parsed = urlparse(candidate_url)
    source_path = urlparse(normalized_source_url).path.rstrip("/")
    candidate_path = parsed.path.rstrip("/")
    return bool(candidate_path and candidate_path != source_path and candidate_path != "/")


def _candidate_matches_canary(candidate: dict[str, Any], canary_title: str, canary_url: str) -> bool:
    return matches_posting(candidate, {"title": canary_title, "url": canary_url})


def _select_reviewer_candidates(
    candidates: list[dict[str, Any]],
    *,
    canary_title: str,
    canary_url: str,
    limit: int = REVIEWER_MAX_CANDIDATES,
) -> list[dict[str, Any]]:
    if len(candidates) <= limit:
        return list(candidates)

    selected = list(candidates[:limit])
    canary_candidate = next(
        (candidate for candidate in candidates if _candidate_matches_canary(candidate, canary_title, canary_url)),
        None,
    )
    if canary_candidate is None or any(
        _candidate_matches_canary(candidate, canary_title, canary_url) for candidate in selected
    ):
        return selected

    for index in range(len(selected) - 1, -1, -1):
        if not _candidate_matches_canary(selected[index], canary_title, canary_url):
            selected[index] = canary_candidate
            break
    return selected


def validate_source_coverage(
    source: dict[str, Any],
    *,
    canary_title: str = "",
    canary_url: str = "",
    canaries: list[dict[str, Any]] | None = None,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    minimum_candidates: int | None = None,
    minimum_enumerated: int | None = None,
    minimum_detail_fraction: float | None = None,
    raw_text_fetcher: Callable[[str, int], str] = fetch_text,
) -> dict[str, Any]:
    candidates = source.get("candidates", [])
    source_url = source.get("source_url", "")
    results: list[ValidatorResult] = []
    warnings: list[str] = []

    if minimum_detail_fraction is not None and not 0 <= minimum_detail_fraction <= 1:
        raise ValueError("Reviewed minimum detail fraction must be between 0 and 1")
    detail = _assess_descriptions(candidates, source_url, timeout_seconds, raw_text_fetcher)
    fraction = detail["fraction"]
    detail_counts = (
        f'{detail["usable"]}/{detail["total"]} candidates have usable duties or qualifications in description'
        f' ({detail["missing"]} missing, {detail["ambiguous"]} ambiguous).'
    )
    if minimum_detail_fraction is not None:
        status = "skip" if fraction is None else "pass" if fraction >= minimum_detail_fraction else "fail"
        results.append(ValidatorResult(
            "detail_coverage", status, "blocking" if status == "fail" else "info",
            f"{detail_counts} Reviewed minimum fraction is {minimum_detail_fraction}.",
        ))

    if source.get("status") in {"partial", "failed"}:
        results.append(ValidatorResult("execution_complete", "fail", "blocking",
            f"Source execution was {source['status']}: {source.get('limitations', [])}"))
    for name, minimum, observed in (
        ("candidate_recall", minimum_candidates, len(candidates)),
        ("enumeration_recall", minimum_enumerated, source.get("enumerated_jobs", 0)),
    ):
        if minimum is not None:
            if minimum < 0:
                raise ValueError("Reviewed minimum counts must be nonnegative")
            results.append(ValidatorResult(name, "pass" if observed >= minimum else "fail", "blocking",
                f"Observed {observed}; independently reviewed minimum is {minimum}. Check source changes, pagination, and retrieval constraints."))

    if not candidates and source.get("discovery_mode") == "html" and source.get("enumerated_jobs", 0):
        # Generic html counts every link on the page, so a nonzero count with no
        # matches cannot tell a postings page from a navigation-only one (for
        # example a JavaScript-rendered board). Leave that call to the reviewer.
        warnings.append("Generic html enumeration matched no links; the listing page may show no postings.")
        results.append(
            ValidatorResult(
                "artifact_nonempty",
                "warn",
                "major",
                "Generic html enumeration counts every page link and none matched; the listing page may show no postings.",
            )
        )
    elif source.get("enumerated_jobs", 0) or candidates:
        results.append(ValidatorResult("artifact_nonempty", "pass", "info", "Source enumerated at least one posting or candidate."))
    else:
        results.append(ValidatorResult("artifact_nonempty", "fail", "blocking", "Source artifact enumerated no postings and produced no candidates."))

    missing_fields: list[str] = []
    for index, candidate in enumerate(candidates):
        for field in ("title", "url", "source_url", "employer"):
            if _missing_core_field(candidate.get(field)):
                missing_fields.append(f"candidate[{index}].{field}")
    if missing_fields:
        results.append(
            ValidatorResult(
                "required_fields",
                "fail",
                "blocking",
                "Missing core fields: " + ", ".join(missing_fields[:8]),
            )
        )
    else:
        results.append(ValidatorResult("required_fields", "pass", "info", "All candidates have title, url, source_url, and employer."))

    empty_fields: list[str] = []
    for index, candidate in enumerate(candidates):
        for field in ("title", "url", "source_url", "employer"):
            value = candidate.get(field)
            if isinstance(value, str) and value.strip() == "":
                empty_fields.append(f"candidate[{index}].{field}")
    if empty_fields:
        warnings.append("Some extracted fields are empty: " + ", ".join(empty_fields[:8]))
        results.append(
            ValidatorResult(
                "no_empty_fields",
                "warn",
                "major",
                "Empty extracted fields: " + ", ".join(empty_fields[:8]),
            )
        )
    else:
        results.append(ValidatorResult("no_empty_fields", "pass", "info", "No empty extracted fields among checked candidate fields."))

    disallowed_urls = [
        candidate.get("url", "")
        for candidate in candidates
        if candidate.get("url") and not is_allowed_candidate_domain(source_url, candidate["url"])
    ]
    if disallowed_urls:
        results.append(
            ValidatorResult(
                "url_allowlist",
                "fail",
                "blocking",
                "Candidate URLs fall outside the source domain allowlist: " + ", ".join(disallowed_urls[:5]),
            )
        )
    else:
        results.append(ValidatorResult("url_allowlist", "pass", "info", "Candidate URLs stay within the source/domain allowlist."))

    normalized_urls: dict[str, int] = {}
    normalized_triples: dict[str, int] = {}
    duplicate_urls: list[str] = []
    duplicate_role_triples: list[str] = []
    for candidate in candidates:
        normalized_url = normalize_url_without_fragment(candidate.get("url", ""))
        if normalized_url:
            normalized_urls[normalized_url] = normalized_urls.get(normalized_url, 0) + 1
        triple_key = "|".join(
            [
                normalize_for_matching(candidate.get("employer", "")),
                normalize_for_matching(candidate.get("title", "")),
                normalize_for_matching(candidate.get("location", "")),
            ]
        )
        normalized_triples[triple_key] = normalized_triples.get(triple_key, 0) + 1
    duplicate_urls.extend(url for url, count in normalized_urls.items() if count > 1)
    duplicate_role_triples.extend(triple for triple, count in normalized_triples.items() if count > 1)
    if duplicate_urls:
        results.append(
            ValidatorResult(
                "duplicate_jobs",
                "fail",
                "blocking",
                "Duplicate candidate URLs detected: " + ", ".join(duplicate_urls[:6]),
            )
        )
    elif duplicate_role_triples:
        warnings.append("Possible duplicate roles share employer, title, and location.")
        results.append(
            ValidatorResult(
                "duplicate_jobs",
                "warn",
                "major",
                "Possible duplicate roles share employer/title/location: " + ", ".join(duplicate_role_triples[:6]),
            )
        )
    else:
        results.append(
            ValidatorResult(
                "duplicate_jobs",
                "pass",
                "info",
                "No duplicate candidate URLs detected; role/title/location combinations are unique.",
            )
        )

    suspicious: list[str] = []
    for candidate in candidates:
        reasons = _suspicious_candidate(candidate)
        if reasons:
            suspicious.append(f"{candidate.get('title', 'unknown')}: {', '.join(reasons)}")
    ambiguous_descriptions = detail["ambiguous_urls"]
    if suspicious and len(suspicious) == len(candidates):
        results.append(
            ValidatorResult(
                "listing_kind",
                "fail",
                "blocking",
                "All surfaced candidates look like navigation or non-job content: " + "; ".join(suspicious[:4]),
            )
        )
    elif suspicious:
        warnings.append("Some candidates look suspiciously non-job-like.")
        results.append(
            ValidatorResult(
                "listing_kind",
                "warn",
                "major",
                "Some candidates look suspicious: " + "; ".join(suspicious[:4]),
            )
        )
    elif ambiguous_descriptions:
        warnings.append("Some descriptions need review to establish whether they contain role text.")
        results.append(
            ValidatorResult(
                "listing_kind",
                "warn",
                "major",
                "Review the descriptions for these postings: "
                + ", ".join(ambiguous_descriptions[:4]),
            )
        )
    else:
        results.append(ValidatorResult("listing_kind", "pass", "info", "Surfaced candidates look like job listings."))

    evidence = canaries if canaries is not None else ([{
        "id": "explicit_canary", "title": canary_title, "url": canary_url,
        "availability": "live", "scope": "in_scope", "provenance": "legacy",
    }] if canary_title or canary_url else [])
    canary_results = []
    for canary in evidence:
        found = any(matches_posting(candidate, canary) for candidate in candidates)
        applicable = canary.get("availability") == "live" and canary.get("scope") == "in_scope"
        status = ("pass" if found else "fail") if applicable else "skip"
        if canary.get("availability") == "expired" or canary.get("scope") == "out_of_scope":
            canary_detail = "Confirmed expired or outside the intended search scope; not a recall failure."
            diagnosis = "not_applicable"
        elif not applicable:
            canary_detail = "Availability or intended scope is inconclusive; retain evidence and review independently."
            diagnosis = "inconclusive"
        elif found:
            canary_detail = "Canary was found by posting identity; this is sampled evidence, not exhaustive coverage."
            diagnosis = "present"
        else:
            rejected = source.get("filter_rejections", [])
            rejected_match = next((r for r in rejected if matches_posting(r, canary)), None)
            diagnosis = "track_match_rules" if rejected_match else "enumeration_or_retrieval"
            canary_detail = "Available, in-scope canary was not found in the extracted candidates. "
            canary_detail += (f"Track rule {rejected_match['rule_id']} removed this posting." if rejected_match else
                       "Check enumeration/detail extraction, search terms and native filters; the artifact does not isolate the cause.")
        results.append(ValidatorResult("canary_present", status, "blocking" if status == "fail" else "info", canary_detail))
        canary_results.append({"id": canary.get("id"), "url": canary.get("url", ""),
                               "posting_id": canary.get("posting_id", ""), "evidence_url": canary.get("evidence_url", ""), "title": canary.get("title", ""), "provenance": canary.get("provenance", "legacy"),
                               "availability": canary.get("availability", "unknown"), "scope": canary.get("scope", "unknown"),
                               "status": status, "diagnosis": diagnosis})
    if not evidence:
        results.append(ValidatorResult("canary_present", "skip", "info", "No canary provided; coverage is unverified."))

    if not candidates:
        results.append(ValidatorResult("detail_depth", "skip", "info", "No candidates to evaluate for role-detail depth."))
    elif detail["demonstrated_omissions"]:
        affected = "; ".join(f'{item["title"]} ({item["url"]})' for item in detail["evidence"])
        results.append(ValidatorResult(
            "detail_depth", "fail", "blocking",
            f'{detail_counts} Found duties or qualifications outside an unusable description for '
            f'{detail["demonstrated_omissions"]} candidates, including {affected}.',
        ))
    elif detail["usable"] == detail["total"]:
        results.append(ValidatorResult("detail_depth", "pass", "info", detail_counts))
    else:
        unavailable = detail["sampled_pages_unavailable"]
        message = f"{detail_counts} No omission confirmed. {unavailable} sampled posting pages unavailable."
        warnings.append(message)
        results.append(ValidatorResult("detail_depth", "warn", "major", message))

    sparse_optional = [
        candidate
        for candidate in candidates
        if normalize_whitespace(candidate.get("location", "")) in ("", "unknown")
        and normalize_whitespace(candidate.get("notes", "")) == ""
    ]
    if candidates and len(sparse_optional) == len(candidates):
        warnings.append("All candidates are sparse: missing location and notes.")
        results.append(
            ValidatorResult(
                "sparse_extraction",
                "warn",
                "major",
                "All candidates are missing both location and notes; extraction quality looks low.",
            )
        )
    else:
        results.append(ValidatorResult("sparse_extraction", "pass", "info", "At least one candidate carries extracted detail beyond title and URL."))

    matched_jobs = source.get("matched_jobs")
    enumerated_jobs = source.get("enumerated_jobs")
    candidate_count = len(candidates)
    high_volume = candidate_count > HIGH_VOLUME_CANDIDATE_THRESHOLD
    if isinstance(matched_jobs, int) and matched_jobs > HIGH_VOLUME_CANDIDATE_THRESHOLD:
        high_volume = True
    broad_enumeration = isinstance(enumerated_jobs, int) and enumerated_jobs > HIGH_VOLUME_CANDIDATE_THRESHOLD * 3
    if broad_enumeration and not candidates:
        high_volume = True
    if high_volume:
        results.append(
            ValidatorResult(
                "result_volume",
                "fail",
                "blocking",
                f"Source produced {candidate_count} candidates, matched_jobs={matched_jobs}, enumerated_jobs={enumerated_jobs}; tune source-specific terms or native filters before provider code.",
            )
        )
    elif broad_enumeration:
        warnings.append(
            "Source enumerated a broad board, but matched candidate volume is within the normal review range."
        )
        results.append(
            ValidatorResult(
                "result_volume",
                "pass",
                "info",
                "Source enumerated a broad board, but filtered candidate volume is within the normal review range.",
            )
        )
    else:
        results.append(ValidatorResult("result_volume", "pass", "info", "Source output volume is within the normal review range."))

    discovery_mode = normalize_whitespace(str(source.get("discovery_mode", ""))).lower()
    browser_detail_inconclusive = False
    if "browser" in discovery_mode and candidates:
        browser_problems: list[str] = []
        result_pages_scanned = normalize_for_matching(str(source.get("result_pages_scanned", "")))
        limitations_text = normalize_for_matching(" ".join(str(value) for value in source.get("limitations", [])))
        if source.get("status") != "complete":
            browser_problems.append(f"status is {source.get('status', 'unknown')}")
        if canary_title or canary_url:
            if not any(_candidate_matches_canary(candidate, canary_title, canary_url) for candidate in candidates):
                browser_problems.append("canary coverage is not proven")
        if not any(_candidate_has_direct_job_url(source_url, candidate) for candidate in candidates):
            browser_problems.append("no direct job-detail URLs were extracted")
        if len(candidates) >= 10 and not any(marker in result_pages_scanned for marker in ("page", "pagination", "declared", "visible")):
            browser_problems.append("pagination evidence is missing for multi-result browser output")
        if any(marker in limitations_text for marker in ("blocked", "captcha", "timeout", "unstable", "failed")):
            browser_problems.append("limitations indicate unstable browser coverage")
        if not detail["usable"] and (browser_problems or detail["demonstrated_omissions"]):
            browser_problems.append("no candidates have usable descriptions")
        if browser_problems:
            results.append(
                ValidatorResult(
                    "browser_fallback_quality",
                    "fail",
                    "blocking",
                    "Browser fallback is not accepted yet: " + "; ".join(browser_problems),
                )
            )
        elif not detail["usable"]:
            browser_detail_inconclusive = True
            results.append(ValidatorResult(
                "browser_fallback_quality", "warn", "major",
                "Browser acceptance is inconclusive because no usable posting description could be verified.",
            ))
        else:
            results.append(
                ValidatorResult(
                    "browser_fallback_quality",
                    "pass",
                    "info",
                    "Browser fallback has complete status, direct URLs, and usable candidate descriptions.",
                )
            )
    elif "browser" in discovery_mode:
        results.append(
            ValidatorResult(
                "browser_fallback_quality",
                "skip",
                "info",
                "No browser candidates to evaluate for fallback acceptance.",
            )
        )

    blocking = [result for result in results if result.status == "fail"]
    warns = [result for result in results if result.status == "warn"]
    if blocking:
        confidence = "failed"
    elif warns:
        confidence = "low"
    else:
        confidence = "high"

    verification = canary_verification(canary_results)
    if verification != "failed" and browser_detail_inconclusive and not blocking:
        verification = "inconclusive"
    elif verification == "independently_verified" and blocking:
        verification = "failed"
    quality_level = "configured" if blocking or browser_detail_inconclusive else "basic_support"
    if verification == "independently_verified":
        quality_level = "independently_verified"
    return {
        "confidence": confidence,
        "verification": verification,
        "quality_level": quality_level,
        "canary_results": canary_results,
        "description_coverage": detail,
        "checks": [result.__dict__ for result in results],
        "warnings": warnings,
    }


def canary_verification(canary_results: list[dict[str, Any]]) -> str:
    if any(result["status"] == "fail" for result in canary_results):
        return "failed"
    if any(result["diagnosis"] == "inconclusive" for result in canary_results):
        return "inconclusive"
    if any(result["status"] == "pass" and result["provenance"] in INDEPENDENT_PROVENANCES for result in canary_results):
        return "independently_verified"
    if any(result["status"] == "pass" for result in canary_results):
        return "regression_only"
    return "unverified"


def _build_reviewer_context(
    artifact_path: Path,
    source: dict[str, Any],
    canary_title: str,
    canary_url: str,
    timeout_seconds: int,
    raw_text_fetcher: Callable[[str, int], str] = fetch_text,
    *,
    ambiguous_description_urls: list[str] | None = None,
) -> dict[str, Any]:
    candidates = list(source.get("candidates", []))
    ambiguous_urls = set(ambiguous_description_urls or [])

    def review_priority(candidate: dict[str, Any]) -> int:
        if candidate.get("url") in ambiguous_urls:
            return 0
        return {"ambiguous": 0, "missing": 1, "usable": 2}[description_status(candidate.get("description"))]

    prioritized = sorted(candidates, key=review_priority)
    reviewer_candidates = _select_reviewer_candidates(
        prioritized if len(candidates) > REVIEWER_MAX_CANDIDATES else candidates,
        canary_title=canary_title,
        canary_url=canary_url,
    )
    samples: list[dict[str, Any]] = []
    sample_urls: list[tuple[str, str]] = []
    # Generic html counts every page link as enumerated, so with no candidates
    # the listing page itself is the evidence of whether postings exist.
    # Provider modes enumerate real postings and are not judged by their page.
    if not candidates and source.get("discovery_mode") == "html" and source.get("source_url"):
        sample_urls.append((source["source_url"], "listing_page"))
    if canary_url:
        sample_urls.append((canary_url, "canary"))
    sample_candidates = sorted(reviewer_candidates, key=review_priority)
    sample_urls.extend((candidate.get("url", ""), "candidate") for candidate in sample_candidates[:DETAIL_SAMPLE_LIMIT])

    seen_urls: set[str] = set()
    for url, kind in sample_urls:
        normalized = normalize_url_without_fragment(url)
        if not normalized or normalized in seen_urls:
            continue
        seen_urls.add(normalized)
        try:
            raw_html = raw_text_fetcher(normalized, timeout_seconds)
        except Exception as exc:
            samples.append({"kind": kind, "url": normalized, "raw_text": f"FETCH_FAILED: {exc}"})
            continue
        if kind == "listing_page":
            samples.append({"kind": kind, "url": normalized, **_listing_sample(raw_html)})
        else:
            samples.append({"kind": kind, "url": normalized, "raw_text": truncate_text(strip_html_fragment(raw_html), 2000)})

    return {
        "artifact_path": str(artifact_path),
        "source": {
            "source": source.get("source"),
            "source_url": source.get("source_url"),
            "discovery_mode": source.get("discovery_mode"),
            "status": source.get("status"),
            "search_terms_tried": source.get("search_terms_tried", []),
            "configured_filters": source.get("filters", {}),
            "enumerated_jobs": source.get("enumerated_jobs", 0),
            "candidate_count_total": len(candidates),
            "candidate_count_shared": len(reviewer_candidates),
            "candidate_context_truncated": len(reviewer_candidates) < len(candidates),
            "result_pages_scanned": source.get("result_pages_scanned", ""),
            "direct_job_pages_opened": source.get("direct_job_pages_opened", 0),
            "candidates": reviewer_candidates,
            "ambiguous_description_urls": [
                candidate.get("url", "") for candidate in reviewer_candidates
                if review_priority(candidate) == 0
            ],
        },
        "canary": {"title": canary_title, "url": canary_url},
        "raw_samples": samples,
    }


def _listing_sample(raw_html: str) -> dict[str, Any]:
    """Visible text and links of a listing page, with how much of each was kept."""
    visible_text = strip_html_fragment(SCRIPT_STYLE_RE.sub(" ", raw_html))
    links = _listing_links(raw_html)
    return {
        "raw_text": truncate_text(visible_text, LISTING_SAMPLE_CHAR_BUDGET),
        "text_truncated": len(visible_text) > LISTING_SAMPLE_CHAR_BUDGET,
        "links": links[:LISTING_SAMPLE_MAX_LINKS],
        "links_total": len(links),
        "links_truncated": len(links) > LISTING_SAMPLE_MAX_LINKS,
    }


def _listing_links(html: str) -> list[str]:
    # Same parser as generic html discovery, so the reviewer sees the links it counted.
    collector = LinkCollector()
    collector.feed(html)
    collector.close()
    links: list[str] = []
    seen: set[str] = set()
    for link in collector.links:
        href = link["href"].strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")) or href in seen:
            continue
        seen.add(href)
        text = normalize_whitespace(link["text"])
        links.append(f"{truncate_text(text, 80)} -> {href}" if text else href)
    return links


def review_source_with_llm(
    root: Path,
    artifact_path: Path,
    source: dict[str, Any],
    *,
    canary_title: str,
    canary_url: str,
    reviewer_bin: Path | None,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    reviewer_timeout_seconds: int = DEFAULT_REVIEW_TIMEOUT_SECONDS,
    provider: str | None = None,
    ambiguous_description_urls: list[str] | None = None,
) -> dict[str, Any]:
    if reviewer_bin is None or not reviewer_bin.exists():
        return {
            "status": "blocked",
            "defects": [],
            "error": "No reviewer binary available.",
        }

    try:
        policy = resolve_model_policy(provider or "codex", "reviewer")
        command = build_reviewer_command(policy, root, reviewer_bin)
    except ValueError as exc:
        print(f"source-quality reviewer: {exc}", file=sys.stderr)
        return {"status": "blocked", "defects": [], "error": str(exc)}

    context = _build_reviewer_context(
        artifact_path, source, canary_title, canary_url, timeout_seconds,
        ambiguous_description_urls=ambiguous_description_urls,
    )
    canary_instruction = (
        "If canary.title and canary.url are both empty, treat the canary as not provided and do not emit canary_missing.\n"
        "A raw_samples entry with kind listing_page is the source's listing page, sampled because generic html "
        "enumeration counted its links (source.enumerated_jobs) but none matched. Judge it as follows. "
        "If it shows job postings, even ones unrelated to the search terms, emit no defect for that. "
        "If it says there are currently no open positions, emit no defect: an empty board is a valid state. "
        "If text_truncated or links_truncated is true and the shown part has no postings, do not conclude that the page has none; "
        "emit at most one minor other defect saying the sample was incomplete. "
        "Only if the sample is complete and shows neither postings nor an empty-board statement (only navigation, marketing copy, "
        "or a general application form, e.g. a JavaScript-rendered board), emit one blocking no_postings defect whose observed "
        "text says what the page shows instead. Never emit no_postings without a listing_page sample.\n"
    )
    prompt = (
        "You are a non-interactive source-quality reviewer. Return JSON only per the contract below.\n"
        "Review this job-source extraction and return JSON only.\n"
        "Allowed defect types: missing_field, wrong_content, navigation_noise, no_postings, canary_missing, bad_url, duplication, other.\n"
        "Allowed severities: blocking, major, minor.\n"
        "Return a JSON object with defects and description_verdicts arrays.\n"
        "Use an empty array when there are no findings for that field.\n\n"
        + canary_instruction
        + "Judge usable role detail in candidate.description. Duties or qualifications alone can suffice, "
          "including substantive truncated excerpts. Compare ambiguous descriptions with the official posting samples. "
          "Report description findings in description_verdicts. For each ambiguous_description_urls entry "
          "and each other candidate with an unusable description and evidence of an omission, return an item with candidate_url, "
          "verdict (usable, missing_detail, or uncertain), and excerpt (verbatim duties or qualifications). "
          "For usable, quote the saved description. For missing_detail, quote role text from notes, provider fields, or a sampled "
          "official page that is absent from the saved body. The evaluator records the defect from this verdict. "
          "Headings, deadlines, benefits, navigation and loading or login messages alone are insufficient. "
          "Treat failed fetches or listing metadata alone as uncertainty. Keep other extraction defects separate.\n"
        + json.dumps(context, ensure_ascii=False, indent=2)
    )
    print(policy.describe(), file=sys.stderr)
    try:
        completed = subprocess.run(
            command,
            input=prompt,
            text=True,
            capture_output=True,
            check=False,
            cwd=root,
            timeout=reviewer_timeout_seconds,
        )
    except Exception as exc:
        return {"status": "blocked", "defects": [], "error": str(exc)}

    if completed.returncode != 0:
        return {
            "status": "blocked",
            "defects": [],
            "error": completed.stderr.strip() or f"reviewer exited with status {completed.returncode}",
        }

    try:
        parsed = extract_json_from_text(completed.stdout)
    except Exception as exc:
        return {
            "status": "blocked",
            "defects": [],
            "error": f"reviewer output was not parseable JSON: {exc}",
            "raw_output": completed.stdout.strip(),
        }

    defects = parsed.get("defects", []) if isinstance(parsed, dict) else []
    if not isinstance(defects, list):
        return {
            "status": "blocked",
            "defects": [],
            "error": "reviewer output did not contain a defects list",
            "raw_output": completed.stdout.strip(),
        }

    normalized_defects: list[dict[str, str]] = []
    for defect in defects:
        if not isinstance(defect, dict):
            continue
        normalized_defect = {
            "type": str(defect.get("type", "other")),
            "severity": str(defect.get("severity", "minor")),
            "source": str(defect.get("source", source.get("source", ""))),
            "candidate_url": str(defect.get("candidate_url", defect.get("url", ""))),
            "canary_title": str(defect.get("canary_title", canary_title)),
            "observed": normalize_whitespace(str(defect.get("observed", defect.get("message", "")))),
            "expected": normalize_whitespace(str(defect.get("expected", ""))),
            "integration_hint": normalize_whitespace(str(defect.get("integration_hint", defect.get("hint", "")))),
            "repro_step": normalize_whitespace(str(defect.get("repro_step", defect.get("path", "")))),
        }
        if not canary_title and not canary_url and normalized_defect["type"] == "canary_missing":
            continue
        # Description repairs come from evidence checked below.
        if _failure_mode_from_defect(normalized_defect) == "missing_detail":
            continue
        normalized_defects.append(normalized_defect)

    submitted = parsed.get("description_verdicts", []) if isinstance(parsed, dict) else []
    verdicts, description_defects = review_description_verdicts(context, submitted, source.get("candidates", []))
    return {
        "status": "completed",
        "defects": normalized_defects + description_defects,
        "description_verdicts": verdicts,
    }


def _review_url_key(url: Any) -> str:
    if not isinstance(url, str):
        return ""
    try:
        parsed = urlparse(url)
        return identity_url(url) if parsed.scheme in {"http", "https"} and parsed.hostname else ""
    except ValueError:
        return ""


def review_description_verdicts(
    context: dict[str, Any], submitted: Any, candidates: list[dict[str, Any]],
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    if not isinstance(submitted, list):
        return [], []
    ambiguous = set(context["source"].get("ambiguous_description_urls", []))
    shared = {id(candidate) for candidate in context["source"].get("candidates", [])}
    by_url: dict[str, dict[str, Any] | None] = {}
    for candidate in candidates:
        keys = {_review_url_key(candidate.get(field)) for field in ("url", "alternate_url")}
        for key in keys - {""}:
            by_url[key] = None if key in by_url else candidate

    def resolve_candidate(url: str) -> dict[str, Any] | None:
        candidate = by_url.get(_review_url_key(url))
        if candidate is not None and id(candidate) in shared:
            # The stored primary URL is used for coverage and repair verification.
            if by_url.get(_review_url_key(candidate.get("url"))) is candidate:
                return candidate
        return None

    samples: dict[str, list[str]] = {}
    for sample in context["raw_samples"]:
        if sample["kind"] in {"candidate", "canary"} and not sample["raw_text"].startswith("FETCH_FAILED:"):
            if candidate := resolve_candidate(sample["url"]):
                samples.setdefault(candidate["url"], []).append(sample["raw_text"])

    def evidence_text(value: Any) -> str:
        return normalize_whitespace(normalize_for_matching(_description_text(value)))

    verdicts = []
    defects = []
    seen = set()
    for item in submitted:
        if not isinstance(item, dict) or not isinstance(item.get("candidate_url"), str):
            continue
        candidate = resolve_candidate(item["candidate_url"])
        if candidate is None or candidate["url"] in seen:
            continue
        url = candidate["url"]
        verdict = item.get("verdict")
        excerpt = item.get("excerpt", "")
        evidence = evidence_text(excerpt)
        body = evidence_text(candidate.get("description"))
        if verdict == "uncertain":
            verdicts.append({"candidate_url": url, "verdict": verdict, "excerpt": ""})
        elif not evidence or not _substantive_role_section(evidence):
            continue
        elif verdict == "usable" and url in ambiguous and evidence in body:
            verdicts.append({"candidate_url": url, "verdict": verdict, "excerpt": truncate_text(excerpt, 300)})
        elif (verdict == "missing_detail" and evidence not in body
              and (url in ambiguous or description_status(candidate.get("description")) == "missing")):
            sources = (
                candidate.get("notes"), *(candidate.get(field) for field in DETAIL_FIELD_KEYS), *samples.get(url, []),
            )
            if not any(evidence in evidence_text(value) for value in sources):
                continue
            verdicts.append({"candidate_url": url, "verdict": verdict, "excerpt": truncate_text(excerpt, 300)})
            defects.append({
                "type": "partial_description", "severity": "major", "candidate_url": url,
                "observed": truncate_text(_description_text(candidate.get("description")) or "(empty)", 140),
                "expected": truncate_text(excerpt, 300),
            })
        else:
            continue
        seen.add(url)
    return verdicts, defects


def reviewed_description_coverage(
    deterministic: dict[str, Any], reviewer: dict[str, Any], minimum: float | None,
) -> dict[str, Any]:
    detail = deterministic["description_coverage"]
    ambiguous = set(detail["ambiguous_urls"])
    confirmed = sorted({
        item["candidate_url"] for item in reviewer.get("description_verdicts", [])
        if reviewer.get("status") == "completed" and item["verdict"] == "usable" and item["candidate_url"] in ambiguous
    })
    usable = detail["usable"] + len(confirmed)
    total = detail["total"]
    fraction = usable / total if total else None
    status = "skip"
    if minimum is not None and fraction is not None:
        status = "pass" if fraction >= minimum else "inconclusive"
    return {"usable": usable, "total": total, "fraction": fraction,
            "confirmed_urls": confirmed, "status": status}


INTEGRATION_TEST_HINTS_BY_SOURCE = {
    "IBM Research": "tests/integration/test_discover_followup_sources.py",
}

INTEGRATION_TEST_HINTS_BY_DISCOVERY_MODE = {
    "ashby_api": "tests/integration/test_discover_followup_sources.py",
    "ashby_html": "tests/integration/test_discover_followup_sources.py",
    "asml_browser": "tests/integration/test_discover_asml_browser.py",
    "automattic_browser": "tests/contract/test_source_contract.py",
    "auswaertiges_amt_json": "tests/integration/test_discover_public_service_sources.py",
    "bnd_career_search": "tests/integration/test_discover_public_service_sources.py",
    "bosch_autocomplete": "tests/contract/test_source_contract.py",
    "browser": "tests/integration/test_discover_meta_browser.py",
    "bundeswehr_jobsuche": "tests/integration/test_discover_public_service_sources.py",
    "coinbase_browser": "tests/contract/test_source_contract.py",
    "cybernetica_teamdash": "tests/contract/test_source_contract.py",
    "eightfold_api": "tests/integration/test_discover_followup_sources.py",
    "enbw_phenom": "tests/integration/test_discover_public_service_sources.py",
    "getro_api": "tests/integration/test_discover_followup_sources.py",
    "greenhouse_api": "tests/integration/test_discover_followup_sources.py",
    "hackernews_jobs": "tests/integration/test_discover_yc_and_hn_jobs.py",
    "hackernews_whoishiring_api": "tests/integration/test_discover_yc_and_hn_jobs.py",
    "helsing_browser": "tests/integration/test_discover_public_service_sources.py",
    "ibm_api": "tests/integration/test_discover_followup_sources.py",
    "icims_html": "tests/contract/test_source_contract.py",
    "infineon_api": "tests/integration/test_discover_followup_sources.py",
    "knds_jobboard": "tests/integration/test_discover_public_service_sources.py",
    "leastauthority_careers": "tests/integration/test_discover_pcd_team.py",
    "neclab_jobs": "tests/contract/test_source_contract.py",
    "partisia_site": "tests/contract/test_source_contract.py",
    "pcd_team": "tests/integration/test_discover_pcd_team.py",
    "personio_page": "tests/integration/test_discover_followup_sources.py",
    "phenom_html": "tests/integration/test_discover_phenom_html.py",
    "qedit_inline": "tests/contract/test_source_contract.py",
    "qusecure_careers": "tests/contract/test_source_contract.py",
    "recruitee_inline": "tests/integration/test_discover_public_service_sources.py",
    "rheinmetall_html": "tests/integration/test_discover_public_service_sources.py",
    "service_bund_links": "tests/integration/test_discover_service_bund.py",
    "service_bund_search": "tests/integration/test_discover_service_bund.py",
    "secunet_jobboard": "tests/contract/test_source_contract.py",
    "thales_browser": "tests/contract/test_source_contract.py",
    "thales_html": "tests/contract/test_source_contract.py",
    "trailofbits_browser": "tests/integration/test_discover_asml_browser.py",
    "workable_api": "tests/integration/test_discover_followup_sources.py",
    "workday_api": "tests/integration/test_discover_followup_sources.py",
    "iacr_jobs": "tests/integration/test_discover_iacr_jobs.py",
    "verfassungsschutz_rss": "tests/integration/test_discover_public_service_sources.py",
    "yc_jobs_board": "tests/integration/test_discover_yc_and_hn_jobs.py",
}


INTEGRATION_FILES_BY_DISCOVERY_MODE = {
    "ashby_api": "scripts/discover/sources/ashby.py",
    "ashby_html": "scripts/discover/sources/ashby.py",
    "asml_browser": "scripts/discover/sources/browser.py",
    "automattic_browser": "scripts/discover/sources/browser.py",
    "auswaertiges_amt_json": "scripts/discover/sources/public_service.py",
    "bnd_career_search": "scripts/discover/sources/public_service.py",
    "bosch_autocomplete": "scripts/discover/sources/public_service.py",
    "browser": "scripts/discover/sources/browser.py",
    "bundeswehr_jobsuche": "scripts/discover/sources/bundeswehr.py",
    "coinbase_browser": "scripts/discover/sources/browser.py",
    "cybernetica_teamdash": "scripts/discover/sources/generic_html.py",
    "eightfold_api": "scripts/discover/sources/eightfold.py",
    "enbw_phenom": "scripts/discover/sources/enbw.py",
    "getro_api": "scripts/discover/sources/getro.py",
    "greenhouse_api": "scripts/discover/sources/greenhouse.py",
    "hackernews_jobs": "scripts/discover/sources/hackernews.py",
    "hackernews_whoishiring_api": "scripts/discover/sources/hackernews.py",
    "helsing_browser": "scripts/discover/sources/browser.py",
    "html": "scripts/discover/sources/generic_html.py",
    "iacr_jobs": "scripts/discover/sources/iacr.py",
    "ibm_api": "scripts/discover/sources/ibm.py",
    "icims_html": "scripts/discover/sources/generic_html.py",
    "infineon_api": "scripts/discover/sources/eightfold.py",
    "knds_jobboard": "scripts/discover/sources/generic_html.py",
    "leastauthority_careers": "scripts/discover/sources/static_pages.py",
    "lever_json": "scripts/discover/sources/lever.py",
    "neclab_jobs": "scripts/discover/sources/static_pages.py",
    "partisia_site": "scripts/discover/sources/static_pages.py",
    "pcd_team": "scripts/discover/sources/static_pages.py",
    "personio_page": "scripts/discover/sources/personio.py",
    "phenom_html": "scripts/discover/sources/phenom.py",
    "qedit_inline": "scripts/discover/sources/static_pages.py",
    "qusecure_careers": "scripts/discover/sources/static_pages.py",
    "recruitee_inline": "scripts/discover/sources/recruitee.py",
    "rheinmetall_html": "scripts/discover/sources/rheinmetall.py",
    "service_bund_links": "scripts/discover/sources/service_bund.py",
    "service_bund_search": "scripts/discover/sources/service_bund.py",
    "secunet_jobboard": "scripts/discover/sources/generic_html.py",
    "thales_browser": "scripts/discover/sources/browser.py",
    "thales_html": "scripts/discover/sources/thales.py",
    "trailofbits_browser": "scripts/discover/sources/browser.py",
    "workable_api": "scripts/discover/sources/workable.py",
    "workday_api": "scripts/discover/sources/workday.py",
    "verfassungsschutz_rss": "scripts/discover/sources/public_service.py",
    "yc_jobs_board": "scripts/discover/sources/yc.py",
}


def infer_integration_test_hint(source: dict[str, Any]) -> str:
    source_name = normalize_whitespace(str(source.get("source", "")))
    if source_name in INTEGRATION_TEST_HINTS_BY_SOURCE:
        return INTEGRATION_TEST_HINTS_BY_SOURCE[source_name]
    discovery_mode = normalize_whitespace(str(source.get("discovery_mode", "")))
    return INTEGRATION_TEST_HINTS_BY_DISCOVERY_MODE.get(discovery_mode, "")


def infer_integration_likely_file(source: dict[str, Any]) -> str:
    discovery_mode = normalize_whitespace(str(source.get("discovery_mode", "")))
    return INTEGRATION_FILES_BY_DISCOVERY_MODE.get(discovery_mode, "scripts/discover_jobs.py")


def _reviewer_defect_text(defect: dict[str, Any]) -> str:
    return normalize_whitespace(
        str(defect.get("observed") or defect.get("integration_hint") or defect.get("expected") or defect.get("type", ""))
    )


def _failure_mode_from_check(check: dict[str, Any]) -> str:
    return {
        "browser_fallback_quality": "browser_fallback_unaccepted",
        "canary_present": "missing_canary",
        "detail_depth": "missing_detail",
        "detail_coverage": "missing_detail",
        "duplicate_jobs": "duplication",
        "listing_kind": "candidate_noise",
        "result_volume": "candidate_noise",
        "url_allowlist": "bad_url",
    }.get(str(check.get("name", "")), "validator_failure")


def _failure_mode_from_defect(defect: dict[str, Any]) -> str:
    defect_type = normalize_for_matching(str(defect.get("type", "")))
    if defect_type == "bad_url":
        return "bad_url"
    if defect_type == "canary_missing":
        return "missing_canary"
    if defect_type == "duplication":
        return "duplication"
    if defect_type == "partial_description":
        return "missing_detail"
    if defect_type == "no_postings":
        return "no_postings"
    if defect_type in {"navigation_noise", "wrong_content"}:
        return "candidate_noise"
    if defect_type == "missing_field":
        return "validator_failure"

    observed = normalize_for_matching(_reviewer_defect_text(defect))
    if any(
        marker in observed
        for marker in ("no descriptive notes", "raw sample text is empty", "cannot be spot-checked", "no substantive", "no detail")
    ):
        return "missing_detail"
    if any(
        marker in observed
        for marker in ("not plausibly aligned", "not aligned with", "not a postdoctoral", "not a research role", "not a job", "navigation", "noise")
    ):
        return "candidate_noise"
    if "duplicate" in observed:
        return "duplication"
    if "canary" in observed and "missing" in observed:
        return "missing_canary"
    if "url" in observed and any(marker in observed for marker in ("bad", "wrong", "invalid", "off-domain")):
        return "bad_url"
    return "unknown"


# Checks a listing page without postings fails as a side effect: the canary is
# not found, and every navigation link counts toward a broad enumeration.
NO_POSTINGS_SYMPTOM_CHECKS = {"canary_present", "result_volume"}


def _determine_failure_mode(failing_checks: list[dict[str, Any]], blocking_defects: list[dict[str, Any]]) -> str:
    # Route a confirmed no_postings defect by its cause, not its symptoms. The
    # canary stays part of the success condition.
    if _no_postings_defect(blocking_defects) and all(
        check.get("name") in NO_POSTINGS_SYMPTOM_CHECKS for check in failing_checks
    ):
        return "no_postings"
    if failing_checks:
        return _failure_mode_from_check(failing_checks[0])
    for defect in blocking_defects:
        failure_mode = _failure_mode_from_defect(defect)
        if failure_mode != "unknown":
            return failure_mode
    return "unknown"


def _no_postings_defect(blocking_defects: list[dict[str, Any]]) -> dict[str, Any] | None:
    return next((defect for defect in blocking_defects if _failure_mode_from_defect(defect) == "no_postings"), None)


def _collect_primary_evidence(failing_checks: list[dict[str, Any]], blocking_defects: list[dict[str, Any]]) -> list[str]:
    evidence: list[str] = []
    for check in failing_checks[:2]:
        details = truncate_text(str(check.get("details", "")), 180)
        if details:
            evidence.append(f"{check.get('name', 'validator')}: {details}")
    for defect in blocking_defects[:3]:
        details = truncate_text(_reviewer_defect_text(defect), 180)
        if defect.get("type") == "partial_description" and defect.get("candidate_url"):
            role_excerpt = truncate_text(defect.get("expected", ""), 200)
            details = f'{defect["candidate_url"]}. Saved description: {details}. Available role text: {role_excerpt}'
        if details:
            evidence.append(f"{defect.get('type', 'other')}: {details}")

    deduped: list[str] = []
    for item in evidence:
        if item not in deduped:
            deduped.append(item)
    return deduped[:3]


def _build_target_outcome(failure_mode: str, *, canary_title: str, canary_url: str) -> str:
    canary_clause = " Preserve the canary in the extracted candidates." if canary_title or canary_url else ""
    if failure_mode == "candidate_noise":
        return "Fresh discovery artifact removes implausible candidates for this source while keeping only plausible track matches." + canary_clause
    if failure_mode == "missing_detail":
        return (
            "Fresh discovery artifact keeps the relevant candidates and stores usable duties or qualifications in "
            "candidate.description. Pass the retrieved role text to set_candidate_description before shortening note excerpts."
            + canary_clause
        )
    if failure_mode == "missing_canary":
        return "Fresh discovery artifact includes the canary by posting ID or normalized URL; use title only without stronger identity."
    if failure_mode == "bad_url":
        return "Fresh discovery artifact emits candidate URLs that point to the correct job detail pages for this source." + canary_clause
    if failure_mode == "duplication":
        return "Fresh discovery artifact contains each job at most once after source-specific deduplication and merge handling." + canary_clause
    if failure_mode == "browser_fallback_unaccepted":
        return "Fresh discovery artifact proves the browser fallback is usable: complete status, direct job URLs, usable descriptions, stable pagination behavior, and canary coverage." + canary_clause
    if failure_mode == "validator_failure":
        return "Fresh discovery artifact satisfies the failing deterministic validator for this source." + canary_clause
    if failure_mode == "no_postings":
        return "Fresh discovery artifact enumerates the source's real postings (for example through the board's API or embedded payload) instead of page navigation links." + canary_clause
    return "Fresh discovery artifact addresses the primary evidence in the integration ticket with the narrowest source-specific fix." + canary_clause


JOB_BOARD_HOST_MARKERS = (
    "apply",
    "ashby",
    "breezy",
    "career",
    "careers",
    "greenhouse",
    "job",
    "jobs",
    "karriere",
    "lever",
    "myworkdayjobs",
    "recruit",
    "stellen",
    "workday",
)
JOB_BOARD_PATH_MARKERS = (
    "career",
    "careers",
    "job",
    "jobs",
    "karriere",
    "stellen",
)
GENERIC_DETAIL_OR_LISTING_SEGMENTS = {
    "career",
    "careers",
    "job",
    "jobs",
    "jobsuche",
    "karriere",
    "opening",
    "openings",
    "position",
    "positions",
    "stellen",
    "stellenangebote",
}
LOCALE_SEGMENT_RE = re.compile(r"^[a-z]{2}(?:-[a-z]{2})?$", flags=re.IGNORECASE)


def _candidate_url_values(source: dict[str, Any]) -> list[str]:
    candidates = source.get("candidates", [])
    if not isinstance(candidates, list):
        return []
    return [str(candidate.get("url", "")) for candidate in candidates if isinstance(candidate, dict) and candidate.get("url")]


def _job_board_like_host_or_path(host: str, paths: list[str]) -> bool:
    lowered_host = host.lower()
    if any(marker in lowered_host for marker in JOB_BOARD_HOST_MARKERS):
        return True
    for path in paths:
        segments = [segment.lower() for segment in path.split("/") if segment]
        if any(any(marker in segment for marker in JOB_BOARD_PATH_MARKERS) for segment in segments):
            return True
    return False


def _common_path_segments(paths: list[str]) -> list[str]:
    split_paths = [[segment for segment in path.split("/") if segment] for path in paths]
    if not split_paths:
        return []
    common: list[str] = []
    for values in zip(*split_paths):
        first = values[0]
        if all(value == first for value in values):
            common.append(first)
            continue
        break
    return common


def _listing_root_from_candidate_group(host: str, parsed_urls: list[Any]) -> str:
    scheme = parsed_urls[0].scheme or "https"
    base_url = f"{scheme}://{host}"
    paths = [parsed.path for parsed in parsed_urls]
    common_segments = _common_path_segments(paths)
    host_lower = host.lower()

    if host_lower.endswith("myworkdayjobs.com") and common_segments:
        return f"{base_url}/{common_segments[0]}"
    if any(marker in host_lower for marker in ("greenhouse.io", "lever.co", "ashbyhq.com")) and common_segments:
        return f"{base_url}/{common_segments[0]}"

    while common_segments and common_segments[-1].lower() in GENERIC_DETAIL_OR_LISTING_SEGMENTS:
        common_segments.pop()
    while common_segments and LOCALE_SEGMENT_RE.fullmatch(common_segments[-1]):
        common_segments.pop()
    if common_segments:
        return f"{base_url}/{'/'.join(common_segments)}"
    return base_url


def _url_correction_suggestion(source: dict[str, Any]) -> dict[str, Any] | None:
    source_host = (urlparse(str(source.get("source_url", ""))).hostname or "").lower()
    groups: dict[str, list[Any]] = {}
    for candidate_url in _candidate_url_values(source):
        parsed = urlparse(candidate_url)
        host = (parsed.hostname or "").lower()
        if not host or host == source_host or parsed.scheme not in {"http", "https"}:
            continue
        groups.setdefault(host, []).append(parsed)

    plausible_groups: list[tuple[int, int, str, list[Any]]] = []
    for host, parsed_urls in groups.items():
        paths = [parsed.path for parsed in parsed_urls]
        if not _job_board_like_host_or_path(host, paths):
            continue
        plausible_groups.append((len(parsed_urls), int(any(marker in host for marker in JOB_BOARD_HOST_MARKERS)), host, parsed_urls))

    if not plausible_groups:
        return None

    plausible_groups.sort(key=lambda item: (item[1], item[0], item[2]), reverse=True)
    _count, _host_score, host, parsed_urls = plausible_groups[0]
    suggestion = {
        "source_url": _listing_root_from_candidate_group(host, parsed_urls),
        "reason": "Candidate URLs indicate the official ATS/listing root.",
    }
    if "myworkdayjobs.com" in host:
        suggestion["discovery_mode"] = "workday_api"
    elif "greenhouse.io" in host:
        suggestion["discovery_mode"] = "greenhouse_api"
    elif "lever.co" in host:
        suggestion["discovery_mode"] = "lever_json"
    elif "jobs.ashbyhq.com" in host:
        suggestion["discovery_mode"] = "ashby_api"
    return suggestion


def _suggested_strategy(
    failure_mode: str,
    *,
    source: dict[str, Any],
    failing_checks: list[dict[str, Any]],
) -> str:
    failing_check_names = {str(check.get("name", "")) for check in failing_checks}
    configured_filters = source.get("filters") if isinstance(source.get("filters"), dict) else {}
    search_terms_tried = source.get("search_terms_tried") if isinstance(source.get("search_terms_tried"), list) else []
    if failure_mode in {"bad_url", "url_allowlist"} and _url_correction_suggestion(source):
        return "config_url_correction"
    if failure_mode == "missing_detail":
        return "dedicated_provider_logic"
    if failure_mode == "no_postings":
        # Filters cannot narrow a page that lists no postings.
        return "dedicated_provider_logic"

    if "result_volume" in failing_check_names:
        return "provider_filter_support" if configured_filters else "config_native_filters"
    if failure_mode == "candidate_noise":
        return "config_terms_override" if search_terms_tried else "dedicated_provider_logic"
    if failure_mode == "missing_canary":
        return "config_terms_append" if search_terms_tried else "dedicated_provider_logic"
    if failure_mode == "validator_failure" and configured_filters:
        return "provider_filter_support"
    return "dedicated_provider_logic"


def _strategy_label(strategy: str) -> str:
    return {
        "config_url_correction": "correct the official root URL in config to match the ATS domain",
        "config_terms_override": "replace source-specific search terms before changing provider code",
        "config_terms_append": "append source-specific search terms before changing provider code",
        "config_native_filters": "add native source filters before changing provider code",
        "provider_filter_support": "teach the provider to honor configured native filters",
        "dedicated_provider_logic": "add or fix provider parsing/enumeration logic",
    }.get(strategy, "inspect the source and choose the narrowest integration action")


def _config_suggestion(source: dict[str, Any], strategy: str, canary_title: str) -> dict[str, Any]:
    if strategy not in {"config_url_correction", "config_terms_override", "config_terms_append", "config_native_filters"}:
        return {}
    suggestion: dict[str, Any] = {}
    if strategy == "config_url_correction":
        suggestion.update(_url_correction_suggestion(source) or {})
    elif strategy in {"config_terms_override", "config_terms_append"}:
        terms = [
            term
            for term in re.split(r"[^A-Za-z0-9+#.]+", canary_title)
            if len(term) >= 4 and term.lower() not in {"engineer", "senior", "staff", "role"}
        ][:4]
        if not terms:
            terms = [str(term) for term in source.get("search_terms_tried", [])[:3] if str(term).strip()]
        if terms:
            suggestion["search_terms"] = {
                "mode": "override" if strategy == "config_terms_override" else "append",
                "terms": terms,
            }
    elif strategy == "config_native_filters":
        suggestion["filters_needed"] = [
            "Add source-native filters inferred from profile/prefs, such as location, degree, job family, or organization."
        ]
    return suggestion


def build_integration_ticket(
    track: str,
    source: dict[str, Any],
    deterministic: dict[str, Any],
    reviewer: dict[str, Any],
    *,
    canary_title: str,
    canary_url: str,
) -> dict[str, Any] | None:
    # A numerical floor is an acceptance condition. Only an observed omission
    # (detail_depth or a reviewer defect) establishes a provider repair.
    failing_checks = [
        check for check in deterministic["checks"]
        if check["status"] == "fail" and check["name"] != "detail_coverage"
    ]
    blocking_defects = [
        defect
        for defect in reviewer.get("defects", [])
        if defect.get("severity") in {"blocking", "major"}
    ]
    if not failing_checks and not blocking_defects:
        return None

    detail = deterministic.get("description_coverage", {})
    description_evidence = detail.get("evidence", [])
    if description_evidence:
        # Keep independent failures ahead of the symptoms of missing detail.
        priority = {
            "detail_depth": 1, "detail_coverage": 2, "execution_complete": 2,
            "result_volume": 2, "browser_fallback_quality": 2,
        }
        failing_checks.sort(key=lambda check: priority.get(check["name"], 0))
    failure_mode = _determine_failure_mode(failing_checks, blocking_defects)
    suggested_strategy = _suggested_strategy(
        failure_mode,
        source=source,
        failing_checks=failing_checks,
    )
    missing = [r for r in deterministic.get("canary_results", []) if r.get("status") == "fail"]
    if failure_mode == "missing_canary" and missing:
        terms = source.get("search_terms_tried", [])
        # A title already matching retrieval terms cannot be rescued by adding
        # the same vocabulary again. Inspect native restrictions, or escalate
        # enumeration/detail support after the existing config has been tried.
        if all(not r.get("title") or match_terms(r["title"], terms) for r in missing):
            suggested_strategy = "config_native_filters" if source.get("filters") else "dedicated_provider_logic"
    if any(r.get("diagnosis") == "track_match_rules" for r in deterministic.get("canary_results", [])):
        suggested_strategy = "config_match_rules"
    primary_evidence = _collect_primary_evidence(failing_checks, blocking_defects)
    if failure_mode == "missing_detail" and description_evidence:
        primary_evidence = [
            f'{item["title"]} ({item["url"]}): description={item["description_excerpt"] or "(empty)"}; '
            f'{item["role_text_source"]}={item["role_text_excerpt"]}'
            for item in description_evidence
        ]
    summary = ""
    defect_types: list[str] = []
    no_postings_defect = _no_postings_defect(blocking_defects)
    if failure_mode == "no_postings" and no_postings_defect:
        summary = no_postings_defect.get("observed") or "Listing page shows no postings."
        defect_types.append(no_postings_defect.get("type", "no_postings"))
    elif failing_checks:
        primary = failing_checks[0]
        summary = primary["details"]
        defect_types.append(primary["name"])
    elif blocking_defects:
        primary = blocking_defects[0]
        summary = primary.get("observed") or primary.get("integration_hint") or primary.get("type", "reviewer defect")
        defect_types.append(primary.get("type", "other"))

    success_condition = "Fresh discovery resolves the ticket's actionable failures and meets any reviewed description floor"
    if canary_title or canary_url:
        success_condition += " and the canary is present in the extracted candidates"
    success_condition += "."

    return {
        "status": "open",
        "track": track,
        "source": source.get("source", ""),
        "discovery_mode": source.get("discovery_mode", ""),
        "source_url": source.get("source_url", ""),
        "canary_title": canary_title,
        "canary_url": canary_url,
        "search_terms_tried": source.get("search_terms_tried", []),
        "configured_filters": source.get("filters", {}),
        "canary_results": deterministic.get("canary_results", []),
        "candidate_counts": {
            "candidates": len(source.get("candidates", []) if isinstance(source.get("candidates"), list) else []),
            "matched_jobs": source.get("matched_jobs"),
            "enumerated_jobs": source.get("enumerated_jobs"),
        },
        "page_evidence": {
            "status": source.get("status"),
            "listing_pages_scanned": source.get("listing_pages_scanned"),
            "result_pages_scanned": source.get("result_pages_scanned"),
            "direct_job_pages_opened": source.get("direct_job_pages_opened"),
            "limitations": source.get("limitations", []),
        },
        "summary": summary,
        "defect_types": defect_types,
        "failing_checks": [check["name"] for check in failing_checks],
        "reviewer_defects": blocking_defects,
        "failure_mode": failure_mode,
        "primary_evidence": primary_evidence,
        "description_evidence": description_evidence,
        "needs_fresh_discovery": failure_mode == "missing_detail" and bool(detail.get("legacy_missing_field")),
        "target_outcome": _build_target_outcome(
            failure_mode,
            canary_title=canary_title,
            canary_url=canary_url,
        ),
        "suggested_strategy": suggested_strategy,
        "suggested_strategy_label": (
            "store retrieved duties or qualifications in candidate.description"
            if failure_mode == "missing_detail" and suggested_strategy == "dedicated_provider_logic"
            else _strategy_label(suggested_strategy)
        ),
        "config_suggestion": _config_suggestion(source, suggested_strategy, canary_title),
        "test_hint": infer_integration_test_hint(source),
        "likely_file": infer_integration_likely_file(source),
        "success_condition": success_condition,
        "non_goals": [
            "Do not redesign multiple sources at once.",
            "Do not broaden track search terms unless the integration ticket explicitly requires it.",
        ],
    }
