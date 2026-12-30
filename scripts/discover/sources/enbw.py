"""EnBW Phenom embedded-search provider."""

from __future__ import annotations

from urllib.error import HTTPError
from urllib.parse import urlencode, urlparse

from discover import helpers, http
from discover.core import Candidate, Coverage, SourceConfig
from discover.registry import SourceAdapter
from discover.sources.phenom import read_phenom_job_detail, read_phenom_job_posting


ENBW_RESULTS_PAGE_SIZE = 10


def build_enbw_search_url(source_url: str, term: str, offset: int) -> str:
    parsed = urlparse(source_url)
    base = f"{parsed.scheme}://{parsed.netloc}"
    params = {"keywords": term}
    if offset:
        params["from"] = str(offset)
    return f"{base}/de/de/search-results?{urlencode(params)}"


def build_enbw_job_url(source_url: str, job_id: str, title: str) -> str:
    parsed = urlparse(source_url)
    base = f"{parsed.scheme}://{parsed.netloc}"
    slug = helpers.slugify_title(title)
    if slug:
        return helpers.normalize_url_without_fragment(f"{base}/de/de/job/{job_id}/{slug}")
    return helpers.normalize_url_without_fragment(f"{base}/de/de/job/{job_id}")


def build_enbw_apply_url(source_url: str, job_seq_no: str) -> str:
    parsed = urlparse(source_url)
    base = f"{parsed.scheme}://{parsed.netloc}"
    return helpers.normalize_url_without_fragment(f"{base}/de/de/apply?{urlencode({'jobSeqNo': job_seq_no})}")


def enbw_job_description(content: str) -> str | None:
    """Return a structured job body, or None for a confirmed filled posting."""
    embedded_job, confirmed_empty = read_phenom_job_detail(content)
    job_posting = read_phenom_job_posting(content)
    for job in (embedded_job, job_posting):
        description = job.get("description")
        if isinstance(description, str):
            text = helpers.visible_text_from_html(description)
            if text:
                return text
    if confirmed_empty and not job_posting:
        visible = helpers.visible_text_from_html(content).casefold()
        if "the job you are trying to apply for has been filled" in visible:
            return None
    return ""


def fetch_enbw_job_description(url: str, timeout_seconds: int) -> str | None:
    try:
        return enbw_job_description(http.fetch_text(url, timeout_seconds))
    except HTTPError as exc:
        if exc.code == 410:
            return None
        raise


def discover_enbw_phenom(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    candidates_by_url: dict[str, Candidate] = {}
    raw_seen_ids: set[str] = set()
    limitations: list[str] = []
    result_summaries: list[str] = []
    listing_pages_scanned = 0
    max_pages_per_term = 5
    listing_suspended = False

    for term in terms:
        offset = 0
        term_pages = 0
        term_seen = 0
        term_ids: set[str] = set()
        term_total: int | None = None
        while term_pages < max_pages_per_term:
            try:
                html = http.fetch_text(build_enbw_search_url(source.url, term, offset), timeout_seconds)
            except Exception as exc:
                if not listing_pages_scanned or not http.is_suspended(exc):
                    raise
                limitations.append(f"EnBW search for '{term}' at offset {offset} was suspended: {exc}")
                listing_suspended = True
                break
            ddo = helpers.extract_json_object_after_marker(html, "phApp.ddo = ")
            if not isinstance(ddo, dict):
                limitations.append(f"EnBW search payload for '{term}' was not found in the page HTML.")
                break
            payload = ddo.get("eagerLoadRefineSearch") or {}
            if not isinstance(payload.get("data"), dict) or not isinstance(payload["data"].get("jobs"), list):
                limitations.append(f"EnBW search payload for '{term}' is missing the jobs list")
                break
            jobs = payload["data"]["jobs"]
            hits = int(payload.get("hits") or len(jobs))
            term_total = int(payload.get("totalHits") or len(jobs))
            term_pages += 1
            listing_pages_scanned += 1
            previous_seen = term_seen

            for job in jobs:
                if not isinstance(job, dict):
                    continue
                job_id = helpers.normalize_whitespace(helpers.join_text(job.get("jobId") or job.get("reqId") or job.get("jobSeqNo")))
                if not job_id:
                    continue
                raw_seen_ids.add(job_id)
                term_ids.add(job_id)
                title = helpers.normalize_whitespace(helpers.join_text(job.get("title"))) or "unknown"
                employer = helpers.normalize_whitespace(helpers.join_text(job.get("company"))) or source.source
                location = helpers.normalize_whitespace(
                    helpers.join_text(job.get("cityStateCountry") or job.get("location") or job.get("city"))
                ) or "unknown"
                description = helpers.strip_html_fragment(helpers.join_text(job.get("descriptionTeaser")))
                category = helpers.normalize_whitespace(helpers.join_text(job.get("category")))
                remote = helpers.normalize_whitespace(helpers.join_text(job.get("remote"))) or "unknown"
                job_seq_no = helpers.normalize_whitespace(helpers.join_text(job.get("jobSeqNo")))
                job_url = build_enbw_job_url(source.url, job_id, title)
                apply_url = build_enbw_apply_url(source.url, job_seq_no) if job_seq_no else ""
                searchable_text = " ".join(
                    part for part in [title, employer, location, category, remote, description] if part
                )
                matched_terms = sorted(set(helpers.match_terms(searchable_text, terms)))
                if not matched_terms:
                    continue
                helpers.merge_candidate(
                    candidates_by_url,
                    Candidate(
                        employer=employer,
                        title=title,
                        url=job_url,
                        posting_id=job_id,
                        source_url=source.url,
                        alternate_url=apply_url if apply_url and apply_url != job_url else "",
                        location=location,
                        remote=remote,
                        matched_terms=matched_terms,
                        notes=f"EnBW Phenom search keyword='{term}'",
                    ),
                )

            term_seen = len(term_ids)
            if not jobs or term_seen == previous_seen or term_total is None or term_seen >= term_total:
                break
            offset += hits or ENBW_RESULTS_PAGE_SIZE

        total_label = term_total if term_total is not None else term_seen
        result_summaries.append(f"{term}:{term_pages}p/{term_seen}of{total_label}")
        if term_total is not None and term_seen < term_total:
            limitations.append(f"EnBW search for '{term}' surfaced {term_seen} of {term_total} results")
        if listing_suspended:
            break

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
        direct_job_pages_opened=0,
        enumerated_jobs=len(raw_seen_ids),
        matched_jobs=len(candidates_by_url),
        limitations=limitations,
        candidates=list(candidates_by_url.values()),
    )


SOURCE = SourceAdapter(modes=("enbw_phenom",), discover=discover_enbw_phenom)
