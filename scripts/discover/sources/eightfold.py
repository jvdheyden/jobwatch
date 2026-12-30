"""Eightfold PCSx search provider.

Supported discovery modes:
- `eightfold_api`
- `infineon_api`

Expected source URL shape:
- `https://<host>/careers` pages exposing `/api/pcsx/search`.
"""

from __future__ import annotations

import json
import re
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass, field
from urllib.error import HTTPError
from urllib.parse import urlencode, urljoin, urlparse

from discover import helpers, http
from discover.core import Candidate, Coverage, Enumeration, EnumerationOutcome, SourceConfig
from discover.registry import SourceAdapter
from discover.pacing import RequestDeferred, RequestLimitReached, RouteDenied, policy_context, request_budget
from discover.progress import MAX_POSITION, active_progress, digest


INFINEON_RESULTS_PAGE_SIZE = 10
EIGHTFOLD_MAX_PAGES = 10
INFINEON_MAX_PAGES = 100
INFINEON_DETAIL_SEARCH_TERM = "cryptography"
EIGHTFOLD_DOMAINS_BY_HOST = {
    "apply.careers.microsoft.com": "microsoft.com",
    "jobs.infineon.com": "infineon.com",
}
EIGHTFOLD_JSON_LD_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(?P<payload>.*?)</script>',
    flags=re.IGNORECASE | re.DOTALL,
)
INFINEON_ROLE_SECTIONS_RE = re.compile(
    r"\bYour role\s+(?P<tasks>.*?)\s+Your profile\s+Qualifications and skills to help you succeed\s+"
    r"(?P<qualifications>.*?)(?=\s+(?:#WeAreIn\b|Contact:|We are on a journey\b)|\Z)",
    flags=re.IGNORECASE | re.DOTALL,
)
THALES_PAYLOAD_TERM_ALIASES = {
    "cryptography": (
        "kryptographie",
        "kryptografie",
    ),
    "multi-party computation": (
        "mehrparteienberechnung",
        "mehrparteien-berechnung",
        "sichere mehrparteienberechnung",
    ),
    "homomorphic encryption": (
        "homomorphe verschlüsselung",
        "homomorphe verschluesselung",
        "homomorpher verschlüsselung",
        "homomorpher verschluesselung",
    ),
}
EIGHTFOLD_TASK_HEADINGS = (
    "Responsibilities",
    "Responsibility",
    "Tasks",
    "Your Tasks",
    "Ihre Aufgaben",
    "Job Description",
    "What You'll Do",
    "What You Will Do",
    "In Your New Role You Will",
    "In your new role you will",
)
EIGHTFOLD_QUALIFICATION_HEADINGS = (
    "Qualifications",
    "Requirements",
    "Required Qualifications",
    "Minimum Qualifications",
    "Preferred Qualifications",
    "Your Profile",
    "Ihr Profil",
    "Anforderungen",
    "What You Bring",
    "What You'll Need",
    "What You Need",
    "You are best equipped for this task if you have",
    "You are best equipped for this position if you have",
)
EIGHTFOLD_COMPENSATION_HEADINGS = (
    "Compensation",
    "Salary",
    "Salary Range",
    "Pay Range",
    "Benefits",
    "What we offer you",
    "Was wir Ihnen bieten",
)
EIGHTFOLD_DETAIL_STOP_HEADINGS = (
    *EIGHTFOLD_TASK_HEADINGS,
    *EIGHTFOLD_QUALIFICATION_HEADINGS,
    *EIGHTFOLD_COMPENSATION_HEADINGS,
    "About Us",
    "About Infineon",
    "Company Description",
    "Contact",
    "Further Information",
    "Further information",
    "Apply",
    "Apply Now",
    "Share",
    "Find similar jobs",
)
EIGHTFOLD_DETAIL_IGNORED_LINES = {
    "Apply",
    "Apply Now",
    "Share",
    "Find similar jobs",
}
EIGHTFOLD_TASK_MARKERS = (
    "responsibilities",
    "responsibility",
    "job description",
    "what you'll do",
    "what you will do",
    "your tasks",
    "in your new role you will",
)
EIGHTFOLD_QUALIFICATION_MARKERS = (
    "qualifications",
    "requirements",
    "your profile",
    "what you'll need",
    "what you need",
    "you are best equipped",
)
EIGHTFOLD_COMPENSATION_MARKERS = (
    "salary",
    "compensation",
    "pay range",
    "salary range",
    "benefits",
)


def eightfold_domain_for_source(source: SourceConfig) -> str:
    host = urlparse(source.url).netloc.lower()
    if host in EIGHTFOLD_DOMAINS_BY_HOST:
        return EIGHTFOLD_DOMAINS_BY_HOST[host]
    if host.startswith("jobs.") and len(host.split(".")) > 2:
        return host.removeprefix("jobs.")
    raise ValueError(f"Could not infer Eightfold domain for {source.url}")


def iter_json_objects(value: object) -> Iterator[dict[str, object]]:
    if isinstance(value, dict):
        yield value
        for nested in value.values():
            yield from iter_json_objects(nested)
    elif isinstance(value, list):
        for item in value:
            yield from iter_json_objects(item)


def extract_eightfold_json_ld_description(content: str) -> str:
    for match in EIGHTFOLD_JSON_LD_RE.finditer(content or ""):
        try:
            payload = json.loads(match.group("payload").strip())
        except json.JSONDecodeError:
            continue
        for item in iter_json_objects(payload):
            item_type = item.get("@type")
            item_types = item_type if isinstance(item_type, list) else [item_type]
            if "JobPosting" not in item_types:
                continue
            description = item.get("description")
            if isinstance(description, str) and description.strip():
                return description
    return ""


def eightfold_detail_text(content: str) -> tuple[str, bool]:
    json_ld_description = extract_eightfold_json_ld_description(content)
    if json_ld_description:
        return "\n".join(helpers.extract_visible_text_lines_from_html(json_ld_description)), True
    return "\n".join(helpers.extract_visible_text_lines_from_html(content)), False


def extract_eightfold_detail_sections(content: str) -> dict[str, str]:
    detail_text, from_json_ld = eightfold_detail_text(content)
    if from_json_ld and (role_sections := INFINEON_ROLE_SECTIONS_RE.search(detail_text)):
        tasks = re.sub(r"(?i)\bKey responsibilities in your new role\s*", "", role_sections["tasks"], count=1)
        detail_text = f"Responsibilities\n{tasks}\nQualifications\n{role_sections['qualifications']}"

    tasks = helpers.extract_visible_text_section(
        detail_text,
        EIGHTFOLD_TASK_HEADINGS,
        EIGHTFOLD_DETAIL_STOP_HEADINGS,
        ignored_lines=EIGHTFOLD_DETAIL_IGNORED_LINES,
    )
    qualifications = helpers.extract_visible_text_section(
        detail_text,
        EIGHTFOLD_QUALIFICATION_HEADINGS,
        EIGHTFOLD_DETAIL_STOP_HEADINGS,
        ignored_lines=EIGHTFOLD_DETAIL_IGNORED_LINES,
    )
    compensation = helpers.extract_visible_text_section(
        detail_text,
        EIGHTFOLD_COMPENSATION_HEADINGS,
        EIGHTFOLD_DETAIL_STOP_HEADINGS,
        ignored_lines=EIGHTFOLD_DETAIL_IGNORED_LINES,
    )
    # Keep unstructured JobPosting text when the section parser cannot split it.
    description = detail_text if not (tasks and qualifications) else ""
    if not tasks:
        tasks = helpers.extract_visible_text_marker_snippet(
            detail_text,
            EIGHTFOLD_TASK_MARKERS,
            EIGHTFOLD_DETAIL_STOP_HEADINGS,
            max_lines=4,
        )
    if not qualifications:
        qualifications = helpers.extract_visible_text_marker_snippet(
            detail_text,
            EIGHTFOLD_QUALIFICATION_MARKERS,
            EIGHTFOLD_DETAIL_STOP_HEADINGS,
            max_lines=4,
        )
    if not compensation:
        compensation = helpers.extract_visible_text_marker_snippet(
            detail_text,
            EIGHTFOLD_COMPENSATION_MARKERS,
            EIGHTFOLD_DETAIL_STOP_HEADINGS,
            max_lines=4,
        )
    if from_json_ld and not any((tasks, qualifications, compensation)):
        tasks = helpers.normalize_whitespace(detail_text)
    sections = {
        "tasks": tasks,
        "qualifications": qualifications,
        "compensation": compensation,
    }
    if from_json_ld:
        sections["description"] = description or " ".join(part for part in sections.values() if part)
    else:
        # Section headings do not delimit all relevant HTML posting text.
        sections["description"] = helpers.visible_text_from_html(content)
    return sections


def apply_eightfold_detail_text(candidate: Candidate, content: str, terms: list[str]) -> bool:
    sections = extract_eightfold_detail_sections(content)
    description = sections["description"]
    original_notes = candidate.notes
    original_terms = list(candidate.matched_terms)
    if description:
        candidate.matched_terms = sorted(
            set(candidate.matched_terms + helpers.match_terms_with_aliases(description, terms, THALES_PAYLOAD_TERM_ALIASES))
        )
        helpers.set_candidate_description(candidate, description)

    note_parts = [candidate.notes] if candidate.notes else []
    if sections["tasks"]:
        note_parts.append(f"Tasks: {helpers.truncate_text(sections['tasks'], 260)}")
    if sections["qualifications"]:
        note_parts.append(f"Qualifications: {helpers.truncate_text(sections['qualifications'], 260)}")
    if sections["compensation"]:
        note_parts.append(f"Compensation: {helpers.truncate_text(sections['compensation'], 220)}")

    candidate.notes = "; ".join(dict.fromkeys(part for part in note_parts if part))
    return candidate.notes != original_notes or candidate.matched_terms != original_terms


def enrich_infineon_candidate_details(
    source: SourceConfig,
    candidates_by_url: dict[str, Candidate],
    terms: list[str],
    timeout_seconds: int,
    limitations: list[str],
    detail_only: dict[str, Candidate],
) -> int:
    direct_job_pages_opened = 0
    failed_urls: list[str] = []
    missing_detail_urls: list[str] = []
    source_url = source.url.rstrip("/")
    matched_keys = {candidate.posting_id or candidate.url for candidate in candidates_by_url.values()}
    pending = list(candidates_by_url.values())
    pending += [
        candidate for key, candidate in detail_only.items()
        if key not in matched_keys and candidate.url not in candidates_by_url
    ]
    for candidate in pending:
        needs_match = not candidate.matched_terms
        if candidate.url.rstrip("/") == source_url:
            continue
        try:
            detail_html = http.fetch_text(candidate.url, timeout_seconds)
        except Exception:
            failed_urls.append(candidate.url)
            continue
        direct_job_pages_opened += 1
        apply_eightfold_detail_text(candidate, detail_html, terms)
        if not candidate.description:
            missing_detail_urls.append(candidate.url)
        elif needs_match and candidate.matched_terms:
            helpers.merge_candidate(candidates_by_url, candidate)

    if failed_urls:
        limitations.append(f"Infineon detail page fetch errored for {len(failed_urls)} postings")
    if missing_detail_urls:
        limitations.append(
            "Infineon detail page enrichment yielded no substantive role detail for "
            f"{len(missing_detail_urls)} of {len(pending)} postings checked for detail"
        )
    return direct_job_pages_opened


# Keep Microsoft listing recovery within the existing per-term page cap.
MICROSOFT_LISTING_INTERVAL = 1.0
MICROSOFT_THROTTLE_WAIT_BUDGET = 30.0
MICROSOFT_MAX_DEFERRALS = 8
MICROSOFT_MAX_OFFSET_DEFERRALS = 2
MICROSOFT_MAX_CONSECUTIVE_THROTTLES = 3


@dataclass
class EightfoldSearch:
    term: str
    start: int = 0
    pages: int = 0
    total: int = 0
    ids: set[str] = field(default_factory=set)
    error: str = ""
    deferrals_at_offset: int = 0
    requests: int = 0
    holes: set[int] = field(default_factory=set)
    resume_targets: deque[int] = field(default_factory=deque)
    visited: dict[int, int] = field(default_factory=dict)
    continued: bool = False
    reached_end: bool = False
    frontier: int = 0
    outcome: EnumerationOutcome = EnumerationOutcome.SKIPPED


def discover_eightfold_api(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    with request_budget(MICROSOFT_THROTTLE_WAIT_BUDGET):
        return _discover_eightfold(source, terms, timeout_seconds)


def _discover_eightfold(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    candidates_by_url: dict[str, Candidate] = {}
    raw_seen_ids: set[str] = set()
    limitations: list[str] = []
    policy = policy_context.get()
    successful_responses = 0
    total_pages_scanned = 0
    parsed_source = urlparse(source.url)
    base_url = f"{parsed_source.scheme}://{parsed_source.netloc}"
    domain = eightfold_domain_for_source(source)
    infineon = source.discovery_mode == "infineon_api"
    page_limit = INFINEON_MAX_PAGES if infineon else EIGHTFOLD_MAX_PAGES
    detail_only: dict[str, Candidate] = {}
    queries_by_key: dict[str, list[str]] = {}

    microsoft = not infineon and parsed_source.hostname == "apply.careers.microsoft.com"
    progress = active_progress.get()
    search_order = progress.prioritize(terms) if progress else terms
    searches = [EightfoldSearch(term) for term in search_order]
    pending = deque(searches)
    attempted_terms: list[str] = []
    consecutive_throttles = 0
    deferrals = 0
    throttle_stop = ""

    while pending and not throttle_stop:
        search = pending.popleft()
        term = search.term
        hint = progress.hint(term) if progress else None
        if hint and not search.requests:
            search.holes.update(hint.holes)
        while True:
            requests_left = page_limit + MICROSOFT_MAX_OFFSET_DEFERRALS - search.requests
            if requests_left <= 0:
                search.outcome = EnumerationOutcome.INTERRUPTED
                limitations.append(f"Eightfold PCSx search for '{term}' hit its listing request ceiling")
                break
            start = search.start
            query = urlencode(
                {
                    "domain": domain,
                    "query": term,
                    "location": "",
                    "start": start,
                    "sort_by": "timestamp",
                }
            )
            endpoint = f"{base_url}/api/pcsx/search?{query}&"
            requests_before = policy.requests
            try:
                with request_budget(requests=requests_left):
                    if microsoft:
                        payload = http.fetch_json(endpoint, timeout_seconds, raise_on_rate_limit=True,
                                                  interval=MICROSOFT_LISTING_INTERVAL)
                    elif infineon:
                        payload = http.fetch_json(endpoint, timeout_seconds, raise_on_rate_limit=True)
                    else:
                        payload = http.fetch_json(endpoint, timeout_seconds)
                if term not in attempted_terms:
                    attempted_terms.append(term)
                data = payload.get("data") if isinstance(payload, dict) else None
                positions = data.get("positions") if isinstance(data, dict) else None
                if not isinstance(positions, list):
                    raise ValueError("invalid Eightfold listings response")
                reported_count = data.get("count")
                if isinstance(reported_count, str) and reported_count.isascii() and reported_count.isdecimal():
                    reported_count = int(reported_count)
                reported_total = search.total if reported_count is None else reported_count
                if type(reported_total) is not int or not 0 <= reported_total <= MAX_POSITION:
                    raise ValueError("invalid Eightfold result count")
            except Exception as exc:
                deferred = isinstance(exc, (RequestDeferred, RouteDenied))
                if not deferred or policy.requests > requests_before:
                    if term not in attempted_terms:
                        attempted_terms.append(term)
                    cause = str(exc) if deferred else type(exc).__name__
                    if isinstance(exc, HTTPError):
                        cause = f"HTTP {exc.code}"
                    search.error = f"{term} (offset {start}: {cause})"
                    search.outcome = EnumerationOutcome.INTERRUPTED if deferred else EnumerationOutcome.MISSING_PAGE
                    search.holes.add(start)
                if isinstance(exc, RequestLimitReached):
                    search.outcome = EnumerationOutcome.INTERRUPTED
                    limitations.append(f"Eightfold PCSx search for '{term}' hit its listing request ceiling")
                elif deferred or http.is_denied(exc):
                    throttle_stop = str(exc)
                elif (microsoft or infineon) and isinstance(exc, HTTPError) and exc.code == 429:
                    consecutive_throttles += 1
                    if consecutive_throttles >= MICROSOFT_MAX_CONSECUTIVE_THROTTLES:
                        throttle_stop = "three consecutive listing requests returned HTTP 429"
                    elif deferrals >= MICROSOFT_MAX_DEFERRALS:
                        throttle_stop = "the deferred listing request budget was exhausted"
                    else:
                        if search.deferrals_at_offset < MICROSOFT_MAX_OFFSET_DEFERRALS:
                            # Keep offset and IDs intact and let the next configured term go first.
                            search.deferrals_at_offset += 1
                            deferrals += 1
                            pending.append(search)
                else:
                    consecutive_throttles = 0
                    if hint and start == hint.overlap and search.resume_targets:
                        limitations.append(search.error)
                        search.start = search.resume_targets.popleft()
                        continue
                break
            finally:
                dispatched = policy.requests - requests_before
                search.requests += max(1, dispatched)
                if start and progress and dispatched:
                    progress.page_attempted()

            search.error = ""
            search.deferrals_at_offset = 0
            consecutive_throttles = 0
            successful_responses += 1
            search.total = max(search.total, reported_total)
            if not positions:
                prior = progress.hint(term) if progress else None
                if not start and reported_count is not None and not search.total and not (prior and prior.next_position):
                    search.outcome = EnumerationOutcome.EMPTY
                    search.holes.discard(start)
                    break
                search.outcome = EnumerationOutcome.UNVERIFIED
                search.holes.add(start)
                if len(search.ids) < search.total:
                    limitations.append(
                        f"{source.source} search for '{term}' returned an empty page at offset {start} before its reported total"
                    )
                else:
                    limitations.append(f"{source.source} search for '{term}' returned an unverified empty page at offset {start}")
                if hint and start == hint.overlap and search.resume_targets:
                    search.start = search.resume_targets.popleft()
                    continue
                break
            search.visited[start] = start + len(positions)
            previous_term_count = len(search.ids)
            malformed_rows = 0
            page_ids: list[str] = []
            for position in positions:
                if not isinstance(position, dict):
                    malformed_rows += 1
                    continue
                try:
                    job_id = str(position.get("id") or position.get("atsJobId") or "")
                    position_url = position.get("positionUrl")
                    url = helpers.normalize_url_without_fragment(urljoin(source.url, position_url)) if position_url else ""
                    key = job_id or url
                    if not key:
                        raise ValueError("missing position identity")
                    title = position.get("name") or "unknown"
                    locations = position.get("locations") or position.get("standardizedLocations") or []
                    workplace_values = position.get("efcustomTextWorkplaceType") or []
                    if not isinstance(locations, list) or not isinstance(workplace_values, list):
                        raise ValueError("invalid position metadata list")
                    location = "; ".join(locations) or "unknown"
                    remote = workplace_values[0] if workplace_values else (position.get("workLocationOption") or "unknown")
                    department = position.get("department") or ""
                    display_job_id = str(position.get("displayJobId") or "")
                    searchable_text = " ".join(
                        part for part in [title, location, remote, department, display_job_id] if part
                    )
                    if not isinstance(remote, str):
                        raise ValueError("invalid workplace type")
                except (TypeError, ValueError):
                    malformed_rows += 1
                    continue
                raw_seen_ids.add(key)
                search.ids.add(key)
                page_ids.append(key)
                if infineon:
                    matched_queries = queries_by_key.setdefault(key, [])
                    if term not in matched_queries:
                        matched_queries.append(term)
                matched_terms = sorted(
                    set(helpers.match_terms_with_aliases(searchable_text, terms, THALES_PAYLOAD_TERM_ALIASES))
                )
                check_detail = infineon and term.casefold() == INFINEON_DETAIL_SEARCH_TERM and url
                if not matched_terms and not check_detail:
                    continue
                candidate = Candidate(
                    employer=source.source,
                    title=title,
                    url=url or source.url,
                    posting_id=job_id,
                    source_url=source.url,
                    location=location,
                    remote=remote,
                    matched_terms=matched_terms,
                    notes=f"Enumerated through Eightfold PCSx search for '{term}'",
                )
                if matched_terms:
                    helpers.merge_candidate(candidates_by_url, candidate)
                else:
                    detail_only.setdefault(key, candidate)

            following = start + len(positions)
            moved_boundary = hint and start > 0 and start == hint.overlap and digest(page_ids) != hint.boundary
            if moved_boundary:
                limitations.append(f"{source.source} search for '{term}' moved at the saved boundary")
                rewind = max(start - len(positions), 0)
                if rewind and rewind not in search.visited and search.pages + 1 < page_limit:
                    if len(search.ids) == previous_term_count:
                        search.resume_targets.appendleft(rewind)
                    else:
                        # Keep a usable overlap's successor ahead of the rewind.
                        search.resume_targets.append(rewind)
            if len(search.ids) == previous_term_count:
                limitations.append(f"{source.source} search for '{term}' made no progress at offset {start}")
                search.outcome = EnumerationOutcome.MISSING_PAGE
                search.holes.add(start)
                if search.resume_targets:
                    search.start = search.resume_targets.popleft()
                    continue
                break
            search.pages += 1
            total_pages_scanned += 1
            valid_page = not malformed_rows and len(set(page_ids)) == len(page_ids) and (
                search.continued or len(search.ids) - previous_term_count == len(page_ids)
            )
            if not valid_page:
                search.holes.add(start)
                if malformed_rows:
                    limitations.append(
                        f"{source.source} search for '{term}' skipped {malformed_rows} malformed positions at offset {start}"
                    )
            else:
                search.holes.discard(start)
                search.frontier = max(search.frontier, following)
                if start == 0 and reported_total:
                    search.holes.intersection_update(offset for offset in search.holes if offset < reported_total)
                    if hint and hint.next_position >= reported_total:
                        progress.restart(term)
                        hint = None
                if progress:
                    progress.observe(term, start, following, page_ids, search.total or None, first_page=start == 0)
            if hint and start == 0 and valid_page:
                upper_bound = search.total or MAX_POSITION
                forward = [hint.next_position]
                if not hint.successor_first(page_ids, search.total or None):
                    forward.insert(0, hint.overlap)
                holes = [offset for offset in hint.holes if offset < hint.next_position][:4]
                search.resume_targets.extend(dict.fromkeys(
                    offset for offset in [*forward, *holes] if following <= offset < upper_bound
                ))
                search.continued = bool(search.resume_targets and search.resume_targets[0] > following)
                if hint.total and search.total and hint.total != search.total:
                    search.continued |= bool(search.resume_targets)
            if (hint and valid_page and start == hint.overlap and search.resume_targets
                    and search.resume_targets[0] == hint.next_position):
                search.resume_targets[0] = following
            if following >= MAX_POSITION:
                search.outcome = EnumerationOutcome.UNVERIFIED
                limitations.append(f"Eightfold PCSx search for '{term}' reached the supported offset limit")
                break
            # Reaching the end closes a sweep. Current coverage still
            # depends on the pages accepted in this invocation.
            extent = following if valid_page or search.continued else len(search.ids)
            if (
                (search.total and extent >= search.total)
                or (len(positions) < INFINEON_RESULTS_PAGE_SIZE and not search.total)
            ):
                search.reached_end = valid_page
                search.outcome = EnumerationOutcome.EXHAUSTED
                if (search.continued or search.holes or len(search.ids) < search.total
                        or reported_count is None and not search.total):
                    search.outcome = EnumerationOutcome.UNVERIFIED
                break
            search.start = search.resume_targets.popleft() if search.resume_targets else max(following, search.frontier)
            while search.start in search.visited:
                search.start = search.visited[search.start]
            if search.pages >= page_limit:
                search.outcome = EnumerationOutcome.INTERRUPTED
                limitations.append(f"Eightfold PCSx search for '{term}' hit the page cap ({page_limit})")
                break
            # Refresh all heads first. Once we validate an overlap, give its
            # immediately following unseen page the same turn before yielding.
            paired = (
                hint and start > 0 and start == hint.overlap
                and start not in search.holes and search.start == following
            )
            if progress and pending and not paired:
                search.outcome = EnumerationOutcome.INTERRUPTED
                pending.append(search)
                break

    enumeration = []
    for search in searches:
        outcome = search.outcome
        if outcome == EnumerationOutcome.SKIPPED and search.term in attempted_terms:
            outcome = EnumerationOutcome.INTERRUPTED
        if outcome in {EnumerationOutcome.UNVERIFIED, EnumerationOutcome.MISSING_PAGE} and not search.error:
            limitations.append(f"Eightfold enumeration remains unverified for '{search.term}'")
        if outcome == EnumerationOutcome.UNVERIFIED and search.continued:
            limitations.append(f"Eightfold search for '{search.term}' needs a fresh scan of the earlier pages")
        outstanding = sorted(search.holes | set(search.resume_targets))
        if outcome in {EnumerationOutcome.INTERRUPTED, EnumerationOutcome.SKIPPED}:
            outstanding = sorted(set(outstanding + [search.start]))
        if len(enumeration) < 64:
            enumeration.append(Enumeration(search.term, outcome, outstanding[:64]))
        if progress:
            progress.finish(search.term, outcome, sorted(search.holes), reached_end=search.reached_end)

    if throttle_stop:
        limitations.append(f"{source.source} stopped listing recovery because {throttle_stop}")
        skipped = [search.term for search in pending if search.term not in attempted_terms]
        if skipped:
            limitations.append(f"{source.source} terms skipped after suspension: " + ", ".join(skipped))

    errored_terms = [search.error for search in searches if search.error]
    if errored_terms:
        limitations.append("Errored terms: " + ", ".join(sorted(set(errored_terms))))

    direct_job_pages_opened = 0
    if infineon:
        for key, candidate in detail_only.items():
            candidate.notes = f"Enumerated through Eightfold PCSx searches: {', '.join(queries_by_key[key])}"
        direct_job_pages_opened = enrich_infineon_candidate_details(
            source,
            candidates_by_url,
            terms,
            timeout_seconds,
            limitations,
            detail_only,
        )

    return Coverage(
        source=source.source,
        source_url=source.url,
        discovery_mode=source.discovery_mode,
        cadence_group=source.cadence_group,
        last_checked=source.last_checked,
        due_today=False,
        status=("partial" if successful_responses else "failed") if limitations else "complete",
        listing_pages_scanned=total_pages_scanned,
        search_terms_tried=attempted_terms,
        result_pages_scanned=", ".join(
            f"{search.term}={search.pages}p/{len(search.ids)} of {search.total}"
            for search in searches if search.term in attempted_terms
        ) or "none",
        direct_job_pages_opened=direct_job_pages_opened,
        enumerated_jobs=len(raw_seen_ids),
        matched_jobs=len(candidates_by_url),
        limitations=limitations,
        candidates=list(candidates_by_url.values()),
        enumeration=enumeration,
    )


discover_infineon_api = discover_eightfold_api

SOURCE = SourceAdapter(modes=("eightfold_api", "infineon_api"), discover=discover_eightfold_api)
