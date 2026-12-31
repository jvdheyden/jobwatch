from datetime import date
from urllib.error import HTTPError, URLError

import pytest

import source_quality
from candidate_reviews import evidence_fingerprint, project_source, stable_candidate_id
from discover import helpers, http
from discover.core import Candidate, SourceConfig, enrich_candidate_descriptions, failed_coverage
from discover.pacing import RequestDeferred, RequestLimitReached, RouteDenied
from discover.runner import coverage_to_dict, source_due_today
from update_source_state import complete_source_ids


BOARD = "https://example.com/careers"
SOURCE = SourceConfig("Example", BOARD, "html", "2030-01-01", "every_3_runs", source_id="example")


def posting(slug="1", **fields):
    return Candidate("Example", "Systems Engineer", f"{BOARD}/{slug}", BOARD, **fields)


def coverage(*candidates, status="complete", mode="html"):
    result = failed_coverage(SOURCE, ["systems"], "fixture")
    result.candidates = list(candidates)
    result.matched_jobs = len(candidates)
    result.discovery_mode = mode
    result.status = status
    return result


@pytest.mark.parametrize(("description", "expected"), [
    ("", "missing"),
    ("   \t\n", "missing"),
    ("<script>Build secure systems.</script><div>Enable JavaScript to apply</div>", "missing"),
    ("Onlinebewerbung Das Bewerbungsportal wird geladen", "missing"),
    ("Home | Menu | Current vacancies | Apply now", "missing"),
    ("About us. We are a global company with offices on three continents.", "missing"),
    ("Responsibilities: n/a", "missing"),
    ("Security engineering for a new research group.", "ambiguous"),
    ("What you’ll do: Maintain audit tooling for production services.", "usable"),
    ("<h2>Responsibilities</h2><ul><li>Incident investigation and follow-up.</li></ul>", "usable"),
    ("<h2>Qualifications</h2><p>Professional experience with Linux.</p>", "usable"),
    ("<h2>Ihre Aufgaben</h2><p>Entwicklung und Pflege von Prüfsystemen.</p>", "usable"),
    ("Ihr Profil: Abgeschlossene Ausbildung als Fachinformatiker.", "usable"),
])
def test_snapshot_and_source_evaluator_classify_stored_text(description, expected):
    candidate = coverage_to_dict(coverage(posting(description=description)))["candidates"][0]
    assert candidate["description"] == description
    assert candidate["description_quality"] == expected
    assert candidate["description_source"] == "unknown"
    assert candidate["description_failure_reason"] is None
    assert source_quality.description_status(description) == expected


@pytest.mark.parametrize("status", ["complete", "partial", "failed"])
def test_quality_totals_are_independent_of_discovery_execution_and_cadence(status):
    result = coverage(
        posting(description="Requirements: Experience with Linux...", description_truncated=True),
        posting("2", description="A team in Berlin working on systems."),
        posting("3", description_failure_reason="access_denied"),
        posting("4", description_failure_reason="unknown"),
        status=status,
    )
    result.due_today = source_due_today(SOURCE, date(2030, 1, 4))
    payload = coverage_to_dict(result)
    assert payload["description_coverage"] == {
        "total": 4, "usable": 1, "ambiguous": 1, "missing": 2, "truncated": 1,
        "usable_fraction": 0.25, "failure_reasons": {"access_denied": 1},
    }
    assert payload["status"] == status
    assert payload["last_checked"] == "2030-01-01"
    assert payload["due_today"] is True
    expected_completed = {"example"} if status == "complete" else set()
    assert complete_source_ids({"sources": [payload]}, {"example"}) == expected_completed


def test_empty_source_distinguishes_undefined_from_zero_usable_fraction():
    assert coverage_to_dict(coverage())["description_coverage"] == {
        "total": 0, "usable": 0, "ambiguous": 0, "missing": 0, "truncated": 0,
        "usable_fraction": None, "failure_reasons": {},
    }
    assert coverage_to_dict(coverage(posting()))["description_coverage"]["usable_fraction"] == 0


@pytest.mark.parametrize(("error", "reason"), [
    (HTTPError(BOARD, 429, "response", {}, None), "rate_limited"),
    (HTTPError(BOARD, 403, "response", {}, None), "access_denied"),
    (RouteDenied("internal path"), "access_denied"),
    (URLError(TimeoutError("timeout details")), "timeout"),
    (RequestLimitReached("internal budget"), "budget_exhausted"),
    (RequestDeferred("internal wait"), "request_deferred"),
    (RuntimeError("private response details"), "unknown"),
])
def test_request_failure_and_unattempted_budget_backlog(monkeypatch, error, reason):
    calls = []

    def fetch(url, timeout):
        calls.append(url)
        raise error

    monkeypatch.setattr(http, "fetch_text", fetch)
    attempted = posting("attempted")
    pending = posting("pending")
    no_url = posting("invalid")
    no_url.url = ""
    supplied = posting("provider", description="Design Linux services.", description_source="listing_api")
    result = coverage(attempted, pending, no_url, supplied)
    enrich_candidate_descriptions(result, 5, max_fetches=1)
    payload = coverage_to_dict(result)
    assert calls == [attempted.url]
    assert [candidate["description_failure_reason"] for candidate in payload["candidates"]] == [
        reason, "budget_exhausted", None, None,
    ]
    assert [candidate["description_source"] for candidate in payload["candidates"]] == [
        "unknown", "unknown", "unknown", "listing_api",
    ]
    assert payload["status"] == "complete"


@pytest.mark.parametrize(("mode", "html", "quality", "source", "failure"), [
    ("html", "<p>Design secure Linux services.</p>", "usable", "html", None),
    ("html", "   ", "missing", "unknown", "empty_response"),
    ("html", "<script>loading();</script>", "missing", "unknown", "extraction_failed"),
    ("html", "<main>Access denied</main>", "missing", "html", None),
    ("bundeswehr_jobsuche", "<main>Das Bewerbungsportal wird geladen</main>", "missing", "unknown", "application_shell"),
    ("eightfold_api", '<script type="application/ld+json">{"@type":"JobPosting","description":"Build secure APIs."}</script>',
     "usable", "structured_data", None),
    ("eightfold_api", "<p>Develop access control systems.</p>", "usable", "html", None),
])
def test_enrichment_identifies_observed_acquisition(monkeypatch, mode, html, quality, source, failure):
    monkeypatch.setattr(http, "fetch_text", lambda *args: html)
    result = coverage(posting(), mode=mode)
    enrich_candidate_descriptions(result, 5)
    candidate = coverage_to_dict(result)["candidates"][0]
    assert (candidate["description_quality"], candidate["description_source"],
            candidate["description_failure_reason"]) == (quality, source, failure)


def test_merge_keeps_diagnostics_for_contributing_description():
    base = posting()
    candidates = {base.url: base}
    helpers.merge_candidate(candidates, posting(description_failure_reason="timeout"))
    assert base.description_failure_reason == "timeout"
    stored = "Requirements: experience with Python."
    helpers.merge_candidate(candidates, posting(description=stored, description_source="detail_api",
                                                description_truncated=True))
    helpers.merge_candidate(candidates, posting(description="experience with Python.", description_source="html"))
    assert base.description == stored
    assert base.description_source == "detail_api"
    assert base.description_failure_reason is None

    additional = "Build secure services."
    helpers.merge_candidate(candidates, posting(description=additional, description_source="detail_api"))
    assert base.description == f"{stored} {additional}"
    assert base.description_source == "detail_api"

    helpers.merge_candidate(candidates, posting(description="Operate cloud systems.", description_source="html"))
    assert list(candidates) == [base.url]
    candidate = coverage_to_dict(coverage(base))["candidates"][0]
    assert candidate["description"] == f"{stored} {additional} Operate cloud systems."
    assert candidate["description_source"] == "unknown"
    assert candidate["description_quality"] == "usable"
    assert candidate["description_truncated"] is True

    helpers.set_candidate_description(base, "Develop infrastructure tools.", source="html")
    helpers.set_candidate_description(base, "  ", source="browser")
    assert base.description_source == "html"
    helpers.set_candidate_description(base, "Develop network tools.")
    assert base.description_source == "unknown"


def test_new_and_legacy_snapshots_have_identical_review_projection_and_eligibility():
    original = coverage_to_dict(coverage(
        posting("1", description="Design Linux servers.", description_truncated=True),
        posting("2", description_failure_reason="access_denied"),
        posting("3", description="Build network systems.", description_source="listing_api"),
    ))
    legacy = {key: value for key, value in original.items() if key != "description_coverage"}
    legacy["candidates"] = [
        {key: value for key, value in candidate.items()
         if key not in {"description_quality", "description_source", "description_failure_reason"}}
        for candidate in original["candidates"]
    ]
    history = {}
    for candidate, enriched, status in zip(legacy["candidates"], original["candidates"], ("reviewed", "deferred", None)):
        candidate_id = stable_candidate_id(legacy, candidate)
        assert candidate_id == stable_candidate_id(original, enriched)
        fingerprint = evidence_fingerprint(candidate)
        assert fingerprint == evidence_fingerprint(enriched)
        if status:
            history[candidate_id] = {"status": status, "criteria": "criteria", "evidence": fingerprint}

    projected = project_source(original, history, "criteria", "run")
    assert projected == project_source(legacy, history, "criteria", "run")
    assert projected["review_counts"] == {"queued": 1, "skipped": 1, "deferred": 1}
    assert projected["candidates"][0]["description"] == "Build network systems."
    assert original["description_coverage"]["total"] == 3
