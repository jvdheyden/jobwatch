"""Local classification and metadata vocabulary for stored job descriptions."""

from __future__ import annotations

import re
import unicodedata
from html import unescape
from typing import Any, Literal


DescriptionSource = Literal["listing_api", "detail_api", "structured_data", "html", "browser", "feed", "unknown"]
DescriptionFailure = Literal[
    "rate_limited", "access_denied", "timeout", "budget_exhausted", "request_deferred",
    "empty_response", "application_shell", "extraction_failed", "unknown",
]
CANDIDATE_DESCRIPTION_DIAGNOSTICS = (
    "description_quality", "description_source", "description_failure_reason",
)

HTML_TAG_RE = re.compile(r"<[^>]+>")
SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1\s*>", flags=re.IGNORECASE | re.DOTALL)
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
ROLE_WORD_RE = re.compile(r"\b[a-z0-9]{2,}\b")
HTML_BLOCK_RE = re.compile(r"</?(?:h[1-6]|p|div|li|ul|ol|section|br)\b[^>]*>", re.IGNORECASE)


def normalize_whitespace(value: str) -> str:
    return " ".join((value or "").split())


# Typographic apostrophes would be dropped by the ASCII step below, turning
# "What you’ll do" into "what youll do", which no marker matches.
APOSTROPHE_TRANSLATION = str.maketrans({"\u2019": "'", "\u2018": "'", "\u02bc": "'"})


def normalize_for_matching(value: str) -> str:
    value = value or ""
    if value.isascii():
        return value.lower()
    normalized = unicodedata.normalize("NFKD", value.translate(APOSTROPHE_TRANSLATION))
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii")
    return ascii_text.lower()


def is_bundeswehr_loading_shell(text: str) -> bool:
    body = normalize_whitespace(text).casefold().removeprefix("onlinebewerbung").lstrip()
    return body.startswith(("das bewerbungsportal wird geladen", "bewerbungsportal wird geladen"))


def description_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    if "<" in value:
        value = SCRIPT_STYLE_RE.sub(" ", value)
        value = HTML_BLOCK_RE.sub("\n", value)
        value = HTML_TAG_RE.sub(" ", value)
    return "\n".join(line for part in unescape(value).splitlines() if (line := normalize_whitespace(part)))


def substantive_role_section(text: str) -> bool:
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
    first_word = ROLE_WORD_RE.search(text)
    return bool(first_word and ROLE_WORD_RE.search(text, first_word.end()) and not NON_ROLE_TEXT_RE.match(text))


def role_excerpt(text: str) -> str:
    headings = DESCRIPTION_ROLE_CONTEXT_RE.finditer(text)
    heading = next(headings, None)
    while heading is not None:
        following = next(headings, None)
        end = following.start() if following is not None else len(text)
        if substantive_role_section(text[heading.end():end]):
            return text[heading.start():end].lstrip(" .;!?:")
        heading = following
    for match in ROLE_PROSE_RE.finditer(text):
        if substantive_role_section(text[match.end():]):
            return text[match.start():].lstrip(" .;!?:")
    return ""


def original_role_excerpt(text: str) -> str:
    """Recover the classifier's exact section before folding it for matching.

    A second heading search on the original text may select a different
    section. Map the boundaries of the unique folded match back instead.
    Include characters omitted by folding just before the next heading.
    """
    folded = normalize_for_matching(text)
    excerpt = role_excerpt(folded)
    if not excerpt or folded.count(excerpt) != 1:
        return ""
    start = folded.index(excerpt)
    end = start + len(excerpt)
    if text.isascii():
        return text[start:end]
    offset = 0
    left, right = None, len(text)
    for index, character in enumerate(text):
        width = len(normalize_for_matching(character))
        if not width:
            continue
        if offset == start:
            left = index
        if offset >= end:
            right = index
            break
        offset += width
    if left is None:
        return ""
    original = text[left:right]
    return original if normalize_for_matching(original) == excerpt else ""


def description_status(value: Any) -> str:
    text = normalize_for_matching(description_text(value))
    if text in {"", "unknown", "n/a", "none"} or NO_BODY_RE.match(text) or is_bundeswehr_loading_shell(text):
        return "missing"
    if role_excerpt(text):
        return "usable"
    if DESCRIPTION_ROLE_CONTEXT_RE.match(text) or NON_ROLE_TEXT_RE.match(text):
        return "missing"
    return "ambiguous"
