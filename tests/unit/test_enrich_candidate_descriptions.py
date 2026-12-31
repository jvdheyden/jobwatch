from __future__ import annotations

import pytest

from discover import helpers, http
from discover.core import Candidate, Coverage, enrich_candidate_descriptions


def _coverage(candidates: list[Candidate]) -> Coverage:
    return Coverage(
        source="Example",
        source_url="https://example.com/jobs",
        discovery_mode="html",
        cadence_group="every_run",
        last_checked=None,
        due_today=True,
        status="complete",
        listing_pages_scanned=1,
        search_terms_tried=["security"],
        result_pages_scanned="local_filter=1",
        direct_job_pages_opened=0,
        enumerated_jobs=len(candidates),
        matched_jobs=len(candidates),
        limitations=[],
        candidates=candidates,
    )


def test_enrich_fills_description_from_fetched_html(monkeypatch):
    pages: dict[str, str] = {
        "https://example.com/jobs/security-engineer": (
            "<html><body><h1>Security Engineer</h1>"
            "<p>Build cryptography systems.</p></body></html>"
        ),
    }

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        return pages[url]

    monkeypatch.setattr(http, "fetch_text", fake_fetch_text)

    candidate = Candidate(
        employer="Example",
        title="Security Engineer",
        url="https://example.com/jobs/security-engineer",
        source_url="https://example.com/jobs",
    )
    coverage = _coverage([candidate])

    enrich_candidate_descriptions(coverage, timeout_seconds=5)

    assert "Security Engineer" in candidate.description
    assert "Build cryptography systems." in candidate.description
    assert candidate.description_truncated is False
    assert coverage.limitations == []


def test_enrich_skips_candidates_that_already_have_description(monkeypatch):
    def boom(url: str, timeout_seconds: int) -> str:
        raise AssertionError("fetch_text should not be called")

    monkeypatch.setattr(http, "fetch_text", boom)

    candidate = Candidate(
        employer="Example",
        title="Security Engineer",
        url="https://example.com/jobs/security-engineer",
        source_url="https://example.com/jobs",
        description="Already fetched JD body.",
    )
    coverage = _coverage([candidate])

    enrich_candidate_descriptions(coverage, timeout_seconds=5)

    assert candidate.description == "Already fetched JD body."


def test_eightfold_fallback_prefers_structured_job_text_over_page_template(monkeypatch):
    board = "https://jobs.example.com/careers"
    candidate = Candidate("Example", "Security Architect", f"{board}/job/123", board)
    coverage = _coverage([candidate])
    coverage.discovery_mode = "eightfold_api"
    html = '''
    <script type="application/ld+json">
    {"@type":"JobPosting","description":"<p>Design and review secure architectures.</p>"}
    </script>
    <div>{"themeOptions": "page configuration"}</div>
    '''
    monkeypatch.setattr(http, "fetch_text", lambda url, timeout: html)

    enrich_candidate_descriptions(coverage, 5)

    assert candidate.description == "Design and review secure architectures."
    assert not coverage.limitations


def test_thales_browser_detail_fallback_excludes_page_token(monkeypatch):
    html = ('<html><body><p>Build cryptography systems.</p></body></html>'
            '<div style="display:none" id="csrfToken">82d0493428bc47b08fcaa555de97c060</div>')
    monkeypatch.setattr(http, "fetch_text", lambda url, timeout_seconds: html)
    board_url = "https://careers.thalesgroup.com/global/en/search-results"
    candidate = Candidate("Thales", "Security Engineer", "https://careers.thalesgroup.com/global/en/job/123/Engineer",
                          board_url)
    coverage = _coverage([candidate])
    coverage.discovery_mode = "thales_browser"

    enrich_candidate_descriptions(coverage, timeout_seconds=5)

    assert candidate.description == "Build cryptography systems."



@pytest.mark.parametrize("role_markup", [
    '<script type = "application/ld+json">{"@type":"JobPosting",'
    '"description":"<p>Build and maintain security libraries.</p>"}</script>',
    '<script>phApp.ddo={"jobDetail":{"hits":1,"data":{"job":'
    '{"description":"<p>Build and maintain security libraries.</p>"}}}};</script>',
])
def test_thales_detail_uses_unstructured_jobposting_and_discards_confirmed_closed_page(monkeypatch, role_markup):
    from discover.sources.thales import enrich_thales_candidate_details

    board = "https://careers.thalesgroup.com/global/en/search-results"
    open_job = Candidate("Thales", "Security Engineer", f"{board}/active", board, matched_terms=["security"])
    uncertain = Candidate("Thales", "Security Engineer", f"{board}/uncertain", board)
    closed = Candidate("Thales", "Security Engineer", f"{board}/closed", board, matched_terms=["security"])
    errored = Candidate("Thales", "Security Engineer", f"{board}/error", board, matched_terms=["security"])
    closure = "<p>The job you are trying to apply for is no longer available.</p>"

    def fetch(url, timeout):
        if url == open_job.url:
            return closure + role_markup
        if url == closed.url:
            return closure + '<script>phApp.ddo = {"jobDetail":{"status":200,"hits":0,"data":{}}};</script>'
        if url == uncertain.url:
            return closure
        raise TimeoutError("detail unavailable")

    monkeypatch.setattr(http, "fetch_text", fetch)
    candidates = {c.url: c for c in (open_job, closed, uncertain, errored)}
    limitations = []
    opened = enrich_thales_candidate_details(candidates, ["security"], 5, limitations)
    assert opened == 3
    assert candidates == {open_job.url: open_job, uncertain.url: uncertain, errored.url: errored}
    assert open_job.description == "Build and maintain security libraries."
    assert open_job.matched_terms == ["security"]
    assert not errored.description
    assert not uncertain.description
    assert any("no substantive role detail" in note for note in limitations)
    assert any("detail page fetch errored" in note for note in limitations)

def test_thales_browser_keeps_uncertain_vacancy_and_marks_coverage_partial(monkeypatch):
    from dataclasses import asdict
    from update_source_state import complete_source_ids

    board_url = "https://careers.thalesgroup.com/global/en/search-results"
    candidate = Candidate("Thales", "Security Engineer", board_url + "/vacancy/123", board_url)
    coverage = _coverage([candidate])
    coverage.discovery_mode = "thales_browser"
    coverage.source_id = "thales"
    monkeypatch.setattr(
        http, "fetch_text", lambda *_: "<p>The job you are trying to apply for is no longer available.</p>",
    )

    enrich_candidate_descriptions(coverage, 5)
    assert coverage.candidates == [candidate]
    assert not candidate.description
    assert coverage.status == "partial"
    assert coverage.limitations
    assert complete_source_ids({"sources": [asdict(coverage)]}, {"thales"}) == set()


def test_enrich_removes_script_and_style_bodies_before_truncating(monkeypatch):
    script = 'const config = "<div>not a job</div>"; ' * 200
    stylesheet = '.hidden::before { content: "not a requirement"; } ' * 200
    html = (
        f'<html><head><SCRIPT>{script}</SCRIPT><style>{stylesheet}</style></head>'
        '<body><!-- Not part of the description -->'
        '<h1>Proof and Verification Engineer</h1>'
        '<p>Build <strong>Rust</strong> verification tools &amp; security proofs.</p>'
        '<p>Use &lt;script&gt; examples in documentation.</p>'
        '<script>window.tracking = true;</script>'
        '<p>Minimum qualifications:<br>Applied cryptography experience.</p>'
        '</body></html>'
    )
    monkeypatch.setattr(http, "fetch_text", lambda url, timeout_seconds: html)
    candidate = Candidate(
        employer="Example",
        title="Proof and Verification Engineer",
        url="https://example.com/jobs/proof-engineer",
        source_url="https://example.com/jobs",
    )
    coverage = _coverage([candidate])

    enrich_candidate_descriptions(coverage, timeout_seconds=5, char_budget=300)

    assert candidate.description == (
        "Proof and Verification Engineer Build Rust verification tools & security proofs. "
        "Use <script> examples in documentation. "
        "Minimum qualifications: Applied cryptography experience."
    )
    assert candidate.description_truncated is False
    assert coverage.limitations == []


def test_visible_text_does_not_treat_scripts_as_description_evidence():
    assert helpers.visible_text_from_html(
        '<script type="application/ld+json">{"description": "Cryptography role"}</script>'
        '<style>.cryptography { display: none; }</style><!-- Security role -->'
    ) == ""


def test_enrich_records_failures_in_limitations(monkeypatch):
    def fail(url: str, timeout_seconds: int) -> str:
        raise RuntimeError("network down")

    monkeypatch.setattr(http, "fetch_text", fail)

    candidate = Candidate(
        employer="Example",
        title="Security Engineer",
        url="https://example.com/jobs/security-engineer",
        source_url="https://example.com/jobs",
    )
    coverage = _coverage([candidate])

    enrich_candidate_descriptions(coverage, timeout_seconds=5)

    assert candidate.description == ""
    assert coverage.limitations == ["JD fetch failed for 1 candidate(s)"]


def test_enrich_caps_fetches_at_hard_ceiling(monkeypatch):
    fetched_urls: list[str] = []

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        fetched_urls.append(url)
        return f"<p>JD for {url}</p>"

    monkeypatch.setattr(http, "fetch_text", fake_fetch_text)

    candidates = [
        Candidate(
            employer="Example",
            title=f"Role {idx}",
            url=f"https://example.com/jobs/{idx}",
            source_url="https://example.com/jobs",
        )
        for idx in range(5)
    ]
    coverage = _coverage(candidates)

    enrich_candidate_descriptions(coverage, timeout_seconds=5, max_fetches=2)

    assert len(fetched_urls) == 2
    assert candidates[0].description != ""
    assert candidates[1].description != ""
    assert candidates[2].description == ""
    assert candidates[3].description == ""
    assert candidates[4].description == ""
    assert any("budget exhausted" in lim for lim in coverage.limitations)


def test_enrich_stops_when_wall_clock_budget_exhausted(monkeypatch):
    fetched_urls: list[str] = []
    fake_now = [0.0]

    def fake_monotonic() -> float:
        return fake_now[0]

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        fetched_urls.append(url)
        # Each fetch advances the wall clock by 0.4 seconds.
        fake_now[0] += 0.4
        return f"<p>JD for {url}</p>"

    monkeypatch.setattr(http, "fetch_text", fake_fetch_text)
    monkeypatch.setattr("time.monotonic", fake_monotonic)

    candidates = [
        Candidate(
            employer="Example",
            title=f"Role {idx}",
            url=f"https://example.com/jobs/{idx}",
            source_url="https://example.com/jobs",
        )
        for idx in range(20)
    ]
    coverage = _coverage(candidates)

    enrich_candidate_descriptions(coverage, timeout_seconds=5, max_seconds=1.0)

    # Budget = 1.0s, each fetch advances 0.4s. The loop checks the clock BEFORE
    # the fetch, so fetches happen at t=0.0, 0.4, 0.8; the next check at t=1.2
    # exits the loop. Expect exactly 3 fetches before exhaustion.
    assert len(fetched_urls) == 3
    assert any("budget exhausted" in lim for lim in coverage.limitations)
    unfilled = sum(1 for c in candidates if not c.description)
    assert unfilled == len(candidates) - 3


def test_enrich_truncates_to_char_budget_and_sets_flag(monkeypatch):
    long_paragraph = "lorem " * 2000

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        return f"<p>{long_paragraph}</p>"

    monkeypatch.setattr(http, "fetch_text", fake_fetch_text)

    candidate = Candidate(
        employer="Example",
        title="Long JD",
        url="https://example.com/jobs/long",
        source_url="https://example.com/jobs",
    )
    coverage = _coverage([candidate])

    enrich_candidate_descriptions(coverage, timeout_seconds=5, char_budget=200)

    assert candidate.description != ""
    assert len(candidate.description) <= 200
    assert candidate.description_truncated is True


def test_enrich_skips_candidates_with_no_url(monkeypatch):
    def boom(url: str, timeout_seconds: int) -> str:
        raise AssertionError("fetch_text should not be called")

    monkeypatch.setattr(http, "fetch_text", boom)

    candidate = Candidate(
        employer="Example",
        title="No URL",
        url="",
        source_url="https://example.com/jobs",
    )
    coverage = _coverage([candidate])

    enrich_candidate_descriptions(coverage, timeout_seconds=5)

    assert candidate.description == ""
    assert coverage.limitations == []


def test_enrich_counts_failed_fetches_toward_hard_ceiling(monkeypatch):
    attempted_urls: list[str] = []

    def failing_fetch_text(url: str, timeout_seconds: int) -> str:
        attempted_urls.append(url)
        raise RuntimeError("dead link")

    monkeypatch.setattr(http, "fetch_text", failing_fetch_text)

    candidates = [
        Candidate(
            employer="Example",
            title=f"Role {idx}",
            url=f"https://example.com/jobs/{idx}",
            source_url="https://example.com/jobs",
        )
        for idx in range(5)
    ]
    coverage = _coverage(candidates)

    enrich_candidate_descriptions(coverage, timeout_seconds=5, max_fetches=2)

    # Failures consume the ceiling too; a source full of dead links cannot
    # spin through unbounded fetch attempts.
    assert len(attempted_urls) == 2
    assert any("JD fetch failed for 2 candidate(s)" in lim for lim in coverage.limitations)
    assert any("budget exhausted" in lim for lim in coverage.limitations)


def test_runner_enriches_descriptions_only_after_track_filtering(tmp_path, monkeypatch):
    import json

    from discover import runner
    from discover.core import SourceConfig

    source = SourceConfig(
        source="Example",
        url="https://example.com/jobs",
        discovery_mode="html",
        last_checked=None,
        cadence_group="every_run",
    )
    kept = Candidate(
        employer="Example",
        title="Security Engineer",
        url="https://example.com/jobs/keep",
        source_url="https://example.com/jobs",
        matched_terms=["security"],
    )
    dropped = Candidate(
        employer="Example",
        title="Security Engineer, Filtered Team",
        url="https://example.com/jobs/drop",
        source_url="https://example.com/jobs",
        matched_terms=["security"],
    )

    def fake_load(track):
        return [source], ["security"], {}

    def fake_discover(src, terms, timeout_seconds):
        return _coverage([dropped, kept])

    def fake_filter(track, coverage):
        coverage.candidates = [c for c in coverage.candidates if c.url.endswith("/keep")]
        coverage.matched_jobs = len(coverage.candidates)
        return coverage

    fetched_urls: list[str] = []

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        fetched_urls.append(url)
        return "<p>JD body for the kept security engineer role.</p>"

    monkeypatch.setattr(http, "fetch_text", fake_fetch_text)

    output = tmp_path / "artifact.json"
    rc = runner.main(
        ["--track", "demo", "--today", "2026-07-06", "--output", str(output)],
        load_track_config_func=fake_load,
        discover_source_func=fake_discover,
        filter_coverage_func=fake_filter,
    )

    assert rc == 0
    # The filtered-out candidate's URL is never fetched: enrichment runs after
    # track filtering, not inside discover_source.
    assert fetched_urls == ["https://example.com/jobs/keep"]
    payload = json.loads(output.read_text())
    candidates = payload["sources"][0]["candidates"]
    assert len(candidates) == 1
    assert candidates[0]["url"] == "https://example.com/jobs/keep"
    assert "JD body for the kept security engineer role." in candidates[0]["description"]
    assert candidates[0]["description_source"] == "html"
    assert payload["sources"][0]["description_coverage"] == {
        "total": 1, "usable": 0, "ambiguous": 1, "missing": 0, "truncated": 0,
        "usable_fraction": 0.0, "failure_reasons": {},
    }


def test_enrich_rejects_bundeswehr_loading_shell(monkeypatch):
    monkeypatch.setattr(
        http, "fetch_text", lambda *_: "<title>Onlinebewerbung</title><p>Das Bewerbungsportal wird geladen...</p>",
    )
    candidate = Candidate(
        employer="Bundeswehr", title="IT Systems Engineer",
        url="https://example.com/jobs?id=123", source_url="https://example.com/jobs",
    )
    coverage = _coverage([candidate])
    coverage.discovery_mode = "bundeswehr_jobsuche"

    enrich_candidate_descriptions(coverage, timeout_seconds=5)

    assert coverage.candidates == [candidate]
    assert candidate.description == ""
    assert coverage.limitations == ["JD fetch failed for 1 candidate(s)"]


def test_workday_fallback_reads_job_posting_and_rejects_loading_shell(monkeypatch):
    board = "https://example.wd1.myworkdayjobs.com/External"
    active = Candidate("Example", "Security Engineer", f"{board}/job/active", board)
    unavailable = Candidate("Example", "Security Architect", f"{board}/job/unavailable", board)
    pages = {
        active.url: '''<script type="application/ld+json">
        {"@type":"JobPosting","description":"<p>Build and maintain security services.</p>"}
        </script>''',
        unavailable.url: "<main>Loading Workday. Please enable JavaScript.</main>",
    }
    monkeypatch.setattr(http, "fetch_text", lambda url, timeout: pages[url])
    coverage = _coverage([active, unavailable])
    coverage.discovery_mode = "workday_api"

    enrich_candidate_descriptions(coverage, 5)

    assert active.description == "Build and maintain security services."
    assert unavailable.description == ""
    assert coverage.limitations == ["JD fetch failed for 1 candidate(s)"]


def test_enbw_requires_positive_closure_evidence_and_recovers_both_structured_formats(monkeypatch):
    from urllib.error import HTTPError

    board = "https://careers.enbw.com/de/de/search-results"
    notice = "<h2>The job you are trying to apply for has been filled.</h2>"
    cases = {
        "native": notice + '<script>phApp.ddo={"jobDetail":{"hits":1,"data":{"job":'
                         '{"description":"<p>Develop access controls.</p>"}}}};</script>',
        "jsonld": notice + '<script type = "application/ld+json">{"@type":"JobPosting",'
                         '"description":"<p>Audit secure services.</p>"}</script>',
        "uncertain": notice + '<script>phApp.ddo={"jobDetail":{"status":503,"hits":0,"data":{}}};</script>',
        "closed": notice + '<script>phApp.ddo = {"jobDetail":{"status":200,"hits":0,"data":{}}};</script>',
    }

    def fetch(url, timeout):
        key = url.rsplit("/", 1)[-1]
        if key == "gone":
            raise HTTPError(url, 410, "Gone", {}, None)
        return cases[key]

    candidates = [Candidate("EnBW", "Security Engineer", f"{board}/{key}", board) for key in (*cases, "gone")]
    coverage = _coverage(candidates)
    coverage.discovery_mode = "enbw_phenom"
    monkeypatch.setattr(http, "fetch_text", fetch)
    enrich_candidate_descriptions(coverage, 5)
    assert coverage.status == "partial"
    assert coverage.matched_jobs == 3
    assert [(job.url.rsplit("/", 1)[-1], job.description) for job in coverage.candidates] == [
        ("native", "Develop access controls."),
        ("jsonld", "Audit secure services."),
        ("uncertain", ""),
    ]
    assert any("JD fetch failed for 1" in note for note in coverage.limitations)
