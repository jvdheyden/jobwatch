import json
from dataclasses import asdict
import sys

import pytest

from candidate_reviews import assemble, commit, file_fingerprint, history_path, prepare, review_paths
from digest_email import render_digest_email
from digest_json import digest_artifact_path, render_digest_markdown
from discover import http
from discover.core import SourceConfig
from discover.sources.eightfold import discover_infineon_api
from discover.sources.lever import discover_lever_json
from discover.sources.thales import discover_thales_html
from source_config import write_json_atomic


DATE = "2030-01-15"
BOARD = "https://example.com/jobs"


def posting(url=f"{BOARD}?req=123", **changes):
    return {"employer": "Example Co", "title": "Engineer", "location": "Berlin", "remote": "hybrid",
            "description": "Build secure libraries.", "description_truncated": False, "url": url, **changes}


def source(source_id, candidates, **changes):
    return {
        "source_id": source_id, "source": source_id.title(), "source_url": BOARD,
        "due_today": True, "discovery_mode": "html", "status": "complete",
        "listing_pages_scanned": 2, "search_terms_tried": ["security"],
        "result_pages_scanned": "2 result pages", "direct_job_pages_opened": len(candidates),
        "limitations": [], "matched_jobs": len(candidates), "candidates": candidates, **changes,
    }


def prepare_review(root, candidates, *additional_sources):
    discovery = root / "discovery.json"
    write_json_atomic(discovery, {
        "schema_version": 1, "track": "demo", "today": DATE, "mode": "discover",
        "generated_at": f"{DATE}T08:30:00+00:00",
        "sources": [source("example", candidates), *additional_sources],
    })
    run_id, fingerprint = prepare(root, "demo", DATE, discovery)
    path, _ = review_paths(root, "demo", run_id)
    return json.loads(path.read_text()), fingerprint


def acknowledge(root, review, fingerprint, *, unchanged=False):
    run_id = review["run_id"]
    review_path, receipt_path = review_paths(root, "demo", run_id)
    if not unchanged:
        write_json_atomic(review_path.with_suffix(".digest.json"), {
            "schema_version": 1, "track": "demo", "date": DATE,
            "runs": [{"kind": "initial", "generated_at": f"{DATE}T00:00:00Z"}],
        })
    write_json_atomic(receipt_path, {"run_id": run_id, "digest_unchanged": unchanged,
                                    "batches": [{"source_id": "example", "complete": True}]})
    commit(root, "demo", DATE, run_id, fingerprint)


def queued(review):
    return review["sources"][0]["candidates"]


def test_tracking_variants_skip_but_distinct_requisitions_and_board_links_queue(tmp_path):
    first, fingerprint = prepare_review(tmp_path, [posting(f"{BOARD}?req=123&utm_source=first"), posting(BOARD)])
    acknowledge(tmp_path, first, fingerprint)

    another_requisition = f"{BOARD}?req=456"
    second, _ = prepare_review(tmp_path, [
        posting(f"{BOARD}?fbclid=1&req=123"), posting(another_requisition), posting(f"{BOARD}?gclid=2"),
    ])
    assert [c["url"] for c in queued(second)] == [another_requisition, f"{BOARD}?gclid=2"]
    assert queued(second)[0]["candidate_id"] != queued(first)[0]["candidate_id"]


def test_native_identity_survives_url_changes_and_colliding_identities_are_retried(tmp_path):
    first, fingerprint = prepare_review(tmp_path, [posting(posting_id="123"), posting(f"{BOARD}/shared")])
    acknowledge(tmp_path, first, fingerprint)
    first_shared_id = queued(first)[1]["candidate_id"]

    second, fingerprint = prepare_review(tmp_path, [
        posting(f"{BOARD}/renamed", posting_id="123"),
        posting(f"{BOARD}/shared?utm_source=abc"), posting(f"{BOARD}/shared?utm_source=def", title="Writer"),
    ])
    assert [c["title"] for c in queued(second)] == ["Engineer", "Writer"]
    ids = {c["candidate_id"] for c in queued(second)}
    assert len(ids) == 2
    assert first_shared_id not in ids
    assert second["review_order"] == [c["candidate_id"] for c in queued(second)]
    assert {c["review_reason"] for c in queued(second)} == {"new"}
    assert all(cid.startswith(f"run-{second['run_id']}-") for cid in ids)
    acknowledge(tmp_path, second, fingerprint, unchanged=True)
    third, _ = prepare_review(tmp_path, queued(second))
    assert len(third["review_order"]) == 2
    assert ids.isdisjoint(third["review_order"])
    assert {c["review_reason"] for c in queued(third)} == {"new"}


@pytest.mark.parametrize("changes", [
    {"employer": "Other Co"}, {"title": "Architect"}, {"location": "Paris"}, {"remote": "remote"},
    {"description": "Build secure applications."}, {"description_truncated": True},
])
def test_posting_evidence_changes_reopen_review(tmp_path, changes):
    first, fingerprint = prepare_review(tmp_path, [posting()])
    acknowledge(tmp_path, first, fingerprint)
    second, _ = prepare_review(tmp_path, [posting(**changes)])
    assert queued(second)[0]["candidate_id"] == queued(first)[0]["candidate_id"]
    assert queued(second)[0]["review_reason"] == "reviewed_evidence_changed"


def test_whitespace_and_diagnostics_do_not_reopen_review(tmp_path):
    first, fingerprint = prepare_review(tmp_path, [posting()])
    acknowledge(tmp_path, first, fingerprint)
    second, _ = prepare_review(tmp_path, [posting(description=" Build secure\n\tlibraries.  ", notes="New diagnostic",
                                                 matched_terms=["new term"], updated_at="2030-01-16")])
    assert queued(second) == []
    assert second["review_order"] == []
    assert second["review_counts"]["skipped"] == 1


def test_thales_page_token_is_ignored_but_role_edits_reopen_review(tmp_path, monkeypatch, read_text_fixture):
    source = SourceConfig("Thales", "https://careers.thalesgroup.com/global/en/search-results", "thales_html",
                          None, "every_run")
    listing = read_text_fixture("sources/thales_html/response.html")
    legitimate_hex = "a13ef47d6df64c1ebae13efb26fc781b"

    def discover(description, token):
        def fetch(url, timeout_seconds):
            if "/search-results" in url:
                return listing
            return (f"<html><body><h2>Responsibilities</h2><p>{description}</p>"
                    f"<p>Project reference {legitimate_hex}</p></body></html>"
                    f"<div id='csrfToken' style='display:none'>{token}</div>")

        monkeypatch.setattr(http, "fetch_text", fetch)
        coverage = discover_thales_html(source, ["security"], timeout_seconds=5)
        [candidate] = coverage.candidates
        assert candidate.title == "Security Engineer"
        assert f"Project reference {legitimate_hex}" in candidate.description
        return asdict(candidate)

    first_token = "0e1c4f27f012441cbc64068c51ecf4bb"
    next_token = "82d0493428bc47b08fcaa555de97c060"
    first, fingerprint = prepare_review(tmp_path, [discover("Build secure libraries.", first_token)])
    acknowledge(tmp_path, first, fingerprint)

    second, _ = prepare_review(tmp_path, [discover("Build secure libraries.", next_token)])
    assert queued(second) == []

    third, _ = prepare_review(tmp_path, [discover("Build secure applications.", next_token)])
    [edited] = queued(third)
    assert edited["candidate_id"] == queued(first)[0]["candidate_id"]
    assert "Build secure applications." in edited["description"]
    assert next_token not in edited["description"]



def test_enbw_enriched_role_ignores_template_token_and_skips_closed_vacancy(tmp_path, monkeypatch):
    from discover.core import Candidate, Coverage, enrich_candidate_descriptions

    url = "https://careers.enbw.com/de/de/job/123/security-engineer"
    stable_reference = "a13ef47d6df64c1ebae13efb26fc781b"
    filled = "<h2>The job you are trying to apply for has been filled.</h2>"

    def discover(body, token, *, title="Security Engineer", location="Berlin"):
        candidate = Candidate("EnBW", title, url, BOARD, posting_id="123", location=location)
        coverage = Coverage("EnBW", BOARD, "enbw_phenom", "every_run", None, True, "complete",
                            1, ["security"], "security=1", 0, 1, 1, candidates=[candidate])
        html = filled + f'<div id="csrfToken">{token}</div>'
        if body:
            data = {"jobDetail": {"data": {"job": {"description": f"<p>{body}</p><p>{stable_reference}</p>"}}}}
            html += f"<script>phApp.ddo={json.dumps(data)};</script>"
        else:
            html += '<script>phApp.ddo={"jobDetail":{"status":200,"hits":0,"data":{}}};</script>'
        monkeypatch.setattr(http, "fetch_text", lambda *_: html)
        enrich_candidate_descriptions(coverage, 5)
        assert coverage.matched_jobs == len(coverage.candidates)
        return [asdict(c) for c in coverage.candidates]

    assert discover("", "a" * 32) == []
    first, fingerprint = prepare_review(tmp_path, discover("Build secure libraries.", "a" * 32))
    assert stable_reference in queued(first)[0]["description"]
    assert "has been filled" not in queued(first)[0]["description"]
    acknowledge(tmp_path, first, fingerprint)

    repeated, _ = prepare_review(tmp_path, discover("Build secure libraries.", "b" * 32))
    assert not queued(repeated)
    for body, changes in [
        ("Build secure applications.", {}),
        ("Build secure libraries.", {"title": "Security Architect"}),
        ("Build secure libraries.", {"location": "Munich"}),
    ]:
        edited, _ = prepare_review(tmp_path, discover(body, "b" * 32, **changes))
        assert queued(edited)[0]["candidate_id"] == queued(first)[0]["candidate_id"]


@pytest.mark.parametrize("changed_section", ["unstructured", "work_arrangement", "preferred_qualifications"])
def test_infineon_html_posting_changes_reopen_review(tmp_path, monkeypatch, changed_section):
    source = SourceConfig("Infineon", "https://jobs.infineon.com/careers", "infineon_api", None, "every_run")
    monkeypatch.setattr(http, "fetch_json", lambda *_: {"data": {"count": 1, "positions": [{
        "id": 123, "name": "Security Engineer", "positionUrl": "/careers/job/123",
    }]}})

    def discover(arrangement, preferred):
        body = f"<p>{arrangement}</p>"
        if changed_section != "unstructured":
            body += "<h2>Responsibilities</h2>"
        body += "<p>Design access controls and review design proposals.</p><h2>Qualifications</h2><p>German C1.</p>"
        if changed_section == "preferred_qualifications":
            body += f"<h2>Preferred Qualifications</h2><p>{preferred}</p>"
        monkeypatch.setattr(http, "fetch_text", lambda *_: body)
        coverage = discover_infineon_api(source, ["security"], timeout_seconds=5)
        [candidate] = coverage.candidates
        return asdict(candidate)

    initial = ("Work on site five days a week.", "Experience reviewing privacy policies.")
    first, fingerprint = prepare_review(tmp_path, [discover(*initial)])
    acknowledge(tmp_path, first, fingerprint)
    unchanged, _ = prepare_review(tmp_path, [discover(*initial)])
    assert queued(unchanged) == []

    if changed_section == "preferred_qualifications":
        updated_text = "Experience reviewing software architecture."
        updated = (initial[0], updated_text)
    else:
        updated_text = "This role is fully remote."
        updated = (updated_text, initial[1])
    second, _ = prepare_review(tmp_path, [discover(*updated)])
    [changed] = queued(second)
    assert changed["candidate_id"] == queued(first)[0]["candidate_id"]
    assert "Design access controls" in changed["description"]
    assert updated_text in changed["description"]
    assert "German C1." in changed["description"]


@pytest.mark.parametrize("context_path", [
    "tracks/demo/AGENTS.md", "tracks/demo/prefs.md", "tracks/demo/reference_jobs.json", "profile/prefs_global.md",
    "profile/cv.md", ".agents/skills/find-jobs/SKILL.md", ".agents/skills/rank-jobs/SKILL.md",
])
def test_criteria_changes_reopen_review(tmp_path, context_path):
    first, fingerprint = prepare_review(tmp_path, [posting()])
    acknowledge(tmp_path, first, fingerprint)
    context = tmp_path / context_path
    context.parent.mkdir(parents=True, exist_ok=True)
    context.write_text("changed criteria")
    second, _ = prepare_review(tmp_path, [posting()])
    assert queued(second)[0]["candidate_id"] == queued(first)[0]["candidate_id"]


@pytest.mark.parametrize("field", ["sources", "review_order"])
def test_tampering_with_review_artifact_prevents_acknowledgment(tmp_path, field):
    first, fingerprint = prepare_review(tmp_path, [posting()])
    review_path, _ = review_paths(tmp_path, "demo", first["run_id"])
    write_json_atomic(review_path, {**first, field: []})
    with pytest.raises(ValueError, match="artifact changed"):
        acknowledge(tmp_path, first, fingerprint)
    second, _ = prepare_review(tmp_path, [posting()])
    assert len(queued(second)) == 1


def test_late_receipt_keeps_newer_evidence_and_merges_other_acknowledgments(tmp_path):
    old_only = posting(f"{BOARD}?req=old-only")
    new_only = posting(f"{BOARD}?req=new-only")
    revised = posting(location="Munich")
    older, old_fingerprint = prepare_review(tmp_path, [posting(), old_only])
    newer, new_fingerprint = prepare_review(tmp_path, [revised, new_only])
    acknowledge(tmp_path, newer, new_fingerprint)
    acknowledge(tmp_path, older, old_fingerprint)

    following, _ = prepare_review(tmp_path, [revised, new_only, old_only])
    assert following["review_counts"] == {"queued": 0, "skipped": 3, "deferred": 0}


def test_repair_cannot_overwrite_a_digest_changed_after_preparation(tmp_path):
    daily_digest = digest_artifact_path("demo", DATE, tmp_path)
    daily_digest.parent.mkdir(parents=True)
    daily_digest.write_text("{first failed write")
    review, fingerprint = prepare_review(tmp_path, [posting()])

    daily_digest.write_text("{later failed write")
    with pytest.raises(ValueError, match="Daily digest changed"):
        acknowledge(tmp_path, review, fingerprint)
    assert daily_digest.read_text() == "{later failed write"
    retry, _ = prepare_review(tmp_path, [posting()])
    assert retry["review_counts"] == {"queued": 1, "skipped": 0, "deferred": 0}


def test_empty_review_preserves_reported_coverage_and_recovers_invalid_digest(tmp_path):
    from candidate_reviews import write_empty_review

    discovery = tmp_path / "discovery.json"
    write_json_atomic(discovery, {
        "schema_version": 1, "track": "demo", "today": DATE, "mode": "discover",
        "generated_at": f"{DATE}T12:31:00+00:00",
        "sources": [
            {"source_id": key, "source": name, "discovery_mode": "html", "due_today": True,
             "status": status, "listing_pages_scanned": pages, "search_terms_tried": ["security"],
             "result_pages_scanned": result, "direct_job_pages_opened": 0, "limitations": [reason],
             "matched_jobs": 0, "candidates": []}
            for key, name, status, pages, result, reason in [
                ("first", "First", "partial", 1, "1 of 2 pages", "Second page unavailable."),
                ("second", "Second", "failed", "unknown", "unknown", "Connection failed."),
            ]
        ],
    })
    path = digest_artifact_path("demo", DATE, tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text("{invalid previous file")
    run_id, fingerprint = prepare(tmp_path, "demo", DATE, discovery)

    assert write_empty_review(tmp_path, "demo", DATE, run_id, fingerprint, discovery)
    assert path.read_text() == "{invalid previous file"
    commit(tmp_path, "demo", DATE, run_id, fingerprint)
    [initial] = json.loads(path.read_text())["runs"]
    assert initial["generated_at"] == f"{DATE}T12:31:00+00:00"
    assert [(n["status"], n["result_pages_summary"], n["limitations"]) for n in initial["source_notes"]] == [
        ("partial", "1 of 2 pages", ["Second page unavailable."]),
        ("failed", "unknown", ["Connection failed."]),
    ]
    assert not (tmp_path / "tracks/demo/candidate_review_history.json").exists()


def test_empty_review_does_not_overwrite_a_concurrently_created_digest(tmp_path):
    from candidate_reviews import write_empty_review

    discovery = tmp_path / "discovery.json"
    write_json_atomic(discovery, {
        "schema_version": 1, "track": "demo", "today": DATE, "mode": "discover",
        "generated_at": f"{DATE}T12:31:00+00:00", "sources": [],
    })
    run_id, fingerprint = prepare(tmp_path, "demo", DATE, discovery)
    assert write_empty_review(tmp_path, "demo", DATE, run_id, fingerprint, discovery)
    path = digest_artifact_path("demo", DATE, tmp_path)
    new_digest = {
        "schema_version": 1, "track": "demo", "date": DATE,
        "runs": [{"kind": "initial", "generated_at": f"{DATE}T13:00:00+00:00"}],
    }
    write_json_atomic(path, new_digest)

    with pytest.raises(ValueError, match="Daily digest changed"):
        commit(tmp_path, "demo", DATE, run_id, fingerprint)
    assert json.loads(path.read_text()) == new_digest
    assert not (tmp_path / "tracks/demo/candidate_review_history.json").exists()


def decisions_for(review, **changes):
    return {
        "schema_version": 1, "run_id": review["run_id"],
        "batches": [{"source_id": "example", "complete": True}],
        "executive_summary": "Review finished with no new recommendations.",
        "top_matches": [], "other_new_roles": [], **changes,
    }


def stage_decisions(root, review, fingerprint, decisions):
    path, receipt = review_paths(root, "demo", review["run_id"])
    path.with_suffix(".decisions.json").write_text(json.dumps(decisions, separators=(",", ":")))
    assemble(root, "demo", DATE, review["run_id"], fingerprint)
    return path.with_suffix(".digest.json"), receipt


def top_match(candidate_id, **changes):
    return {
        "candidate_id": candidate_id, "fit_score": 8.5, "recommendation": "apply_now",
        "why_match": ["Direct experience with the work."], **changes,
    }


def decision_cli(run_cmd, repo_root, root, command, review, fingerprint):
    return run_cmd(
        sys.executable, "-B", str(repo_root / "scripts/candidate_reviews.py"),
        "--root", ".", "--track", "demo", "--date", DATE, command,
        "--run-id", review["run_id"], "--fingerprint", fingerprint, cwd=root,
    )


def workspace_snapshot(root):
    return {
        path.relative_to(root): (path.read_bytes(), path.stat().st_mtime_ns) if path.is_file() else None
        for path in root.rglob("*")
    }


@pytest.mark.parametrize("legacy_input", [False, True])
def test_documented_example_checks_and_assembles_without_optional_arrays(tmp_path, repo_root, run_cmd, legacy_input):
    evidence = "Two office days per week."
    board = source("board", [
        posting(f"{BOARD}?req=board", title="Adjacent Role"),
        posting(f"{BOARD}?req=deferred", title="Missing Board Description", description=""),
        posting(f"{BOARD}?req=untouched", title="Untouched Role"),
    ], status="partial", limitations=["Page unavailable."])
    archive = source("archive", [posting(title="Missing Archive Description", description="")])
    review, fingerprint = prepare_review(tmp_path, [posting(remote="remote", description=evidence)], board, archive)
    [top] = [candidate["candidate_id"] for candidate in queued(review)]
    other, deferred, untouched = [candidate["candidate_id"] for candidate in review["sources"][1]["candidates"]]
    archive_id = review["sources"][2]["candidates"][0]["candidate_id"]
    contract = (repo_root / "docs/scheduled_review_decisions.md").read_text()
    example = contract.split("```json\n", 1)[1].split("```", 1)[0]
    for placeholder, actual in (
        ("example-run", review["run_id"]), ("lab", "example"),
        ("c_a", top), ("c_b", other), ("c_c", deferred),
    ):
        example = example.replace(json.dumps(placeholder), json.dumps(actual))
    path, receipt = review_paths(tmp_path, "demo", review["run_id"])
    if legacy_input:
        del review["review_order"]
        for prepared_source in review["sources"]:
            for candidate in prepared_source["candidates"]:
                del candidate["review_reason"]
        write_json_atomic(path, review)
        fingerprint = file_fingerprint(path)
    path.with_suffix(".decisions.json").write_text(example)
    before = workspace_snapshot(tmp_path)
    result = decision_cli(run_cmd, repo_root, tmp_path, "check-decisions", review, fingerprint)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "Decisions are valid.\n"
    assert workspace_snapshot(tmp_path) == before

    assemble(tmp_path, "demo", DATE, review["run_id"], fingerprint)
    assert json.loads(receipt.read_text())["batches"] == [
        {"source_id": "example", "complete": True},
        {"source_id": "board", "complete": False, "reviewed": [other], "deferred": [deferred]},
        {"source_id": "archive", "complete": False, "deferred": [archive_id]},
    ]
    commit(tmp_path, "demo", DATE, review["run_id"], fingerprint)
    digest = json.loads(digest_artifact_path("demo", DATE, tmp_path).read_text())
    rendered = render_digest_markdown(digest)
    assert "Remote: hybrid" in rendered
    assert f"Work arrangement evidence: {evidence}" in rendered
    [run] = digest["runs"]
    assert [row["title"] for row in run["other_new_roles"]] == ["Adjacent Role"]
    _, board_note, archive_note = run["source_notes"]
    assert board_note["status"] == "partial"
    assert "1 reviewed this run. 1 newly deferred. 1 left untouched." in board_note["note"]
    assert board_note["limitations"] == [
        "Page unavailable.", "Deferred for unusable descriptions: Missing Board Description.",
        "Left unreviewed: Untouched Role.", "Missing descriptions: Missing Board Description.",
    ]
    assert archive_note["limitations"] == [
        "Deferred for unusable descriptions: Missing Archive Description.",
        "Missing descriptions: Missing Archive Description.",
    ]
    assert untouched not in json.loads(history_path(tmp_path, "demo").read_text())["candidates"]


@pytest.mark.parametrize(("batch_extra", "top_extra", "other_extra", "diagnostic"), [
    ({}, {"remote_override": "hybrid", "evidence": "Quote"}, {}, ("top_matches[0]", "unexpected", "evidence",
                                                               "remote_override.value", "remote_override.evidence")),
    ({}, {"remote_override_evidence": "Quote"}, {"why_match": ["Extra"]},
     ("top_matches[0]", "unexpected", "remote_override_evidence", "remote_override.evidence")),
    ({}, {"remote_override": "hybrid"}, {}, ("top_matches[0].remote_override", "expected an object", "evidence", "value")),
    ({}, {"remote_override": {"value": "hybrid"}}, {}, ("top_matches[0].remote_override", "missing evidence")),
    ({"inspected": []}, {}, {}, ("batches[0]", "unexpected", "inspected", "complete", "reviewed", "deferred")),
    ({}, {}, {"team_or_domain": "Extra", "concerns": ["Extra"]},
     ("other_new_roles[0]", "unexpected", "team_or_domain", "concerns", "candidate_id, fit_score, recommendation, short_note")),
])
def test_check_and_assemble_reject_malformed_decisions_without_writes(
    tmp_path, repo_root, run_cmd, batch_extra, top_extra, other_extra, diagnostic,
):
    description = "Private posting body"
    review, fingerprint = prepare_review(tmp_path, [
        posting(description=description), posting(f"{BOARD}?req=other"),
    ])
    top, other = [candidate["candidate_id"] for candidate in queued(review)]
    decisions = decisions_for(
        review, batches=[{"source_id": "example", "complete": True, **batch_extra}],
        top_matches=[top_match(top, **top_extra)],
        other_new_roles=[{"candidate_id": other, "fit_score": 6, "recommendation": "watch",
                          "short_note": "Adjacent role.", **other_extra}],
    )
    path, _ = review_paths(tmp_path, "demo", review["run_id"])
    path.with_suffix(".decisions.json").write_text(json.dumps(decisions))
    before = workspace_snapshot(tmp_path)
    checked = decision_cli(run_cmd, repo_root, tmp_path, "check-decisions", review, fingerprint)
    assert workspace_snapshot(tmp_path) == before
    assembled = decision_cli(run_cmd, repo_root, tmp_path, "assemble", review, fingerprint)
    assert workspace_snapshot(tmp_path) == before
    assert checked.returncode == assembled.returncode == 1
    assert not checked.stdout
    assert checked.stderr == assembled.stderr
    assert all(fragment in checked.stderr for fragment in diagnostic), checked.stderr
    assert description not in checked.stderr


@pytest.mark.parametrize(("invalid", "diagnostic"), [
    ("unicode", "Digest draft contains invalid Unicode text"),
    ("key", "unexpected <non-field key>"),
    ("duplicate_key", "Duplicate JSON key in decisions: <non-field key>"),
])
def test_invalid_text_fails_validation_without_echoing_posting_body(tmp_path, repo_root, run_cmd, invalid, diagnostic):
    description = "Private posting details that should not appear in the diagnostic."
    review, fingerprint = prepare_review(tmp_path, [posting(description=description)])
    decisions = decisions_for(review)
    if invalid == "unicode":
        decisions["executive_summary"] = "One malformed character: \ud800"
    elif invalid == "key":
        decisions[description] = True
    raw = json.dumps(decisions)
    if invalid == "duplicate_key":
        key = json.dumps(description)
        raw = raw[:-1] + f", {key}: true, {key}: false}}"
    path, _ = review_paths(tmp_path, "demo", review["run_id"])
    path.with_suffix(".decisions.json").write_text(raw)
    before = workspace_snapshot(tmp_path)
    for command in ("check-decisions", "assemble"):
        result = decision_cli(run_cmd, repo_root, tmp_path, command, review, fingerprint)
        assert result.returncode == 1
        assert diagnostic in result.stderr
        assert description not in result.stderr
        assert workspace_snapshot(tmp_path) == before


def test_assembly_joins_rankings_and_preserves_partial_review_and_source_failure(tmp_path):
    examples = [
        posting(f"{BOARD}?req=first", title="First Engineer", alternate_url="  ", team_or_domain="Platforms"),
        posting(f"{BOARD}?req=second", title="Second Engineer"),
        posting(BOARD, title="Ambiguous Engineer"),
    ]
    board = source("board", [
        posting(f"{BOARD}?req=filtered", title="Filtered Role"),
        posting(f"{BOARD}?req=deferred", title="Missing JD", description=""),
        posting(f"{BOARD}?req=untouched", title="Untouched Role"),
    ], status="partial", limitations=["Page three unavailable."])
    offline = source("offline", [], status="failed", limitations=["Connection failed."])
    unattempted = source("unattempted", [posting(f"{BOARD}?req=unattempted", title="Other Role")])
    review, fingerprint = prepare_review(tmp_path, examples, board, offline, unattempted)
    first, second, ambiguous = [c["candidate_id"] for c in queued(review)]
    filtered, deferred, untouched = [c["candidate_id"] for c in review["sources"][1]["candidates"]]
    batches = [
        {"source_id": "example", "complete": True},
        {"source_id": "board", "complete": False, "reviewed": [filtered], "deferred": [deferred]},
    ]
    decisions = decisions_for(
        review, batches=batches, executive_summary="Three new roles worth a closer look.",
        recommended_actions=["Read the postings."],
        top_matches=[
            top_match(ambiguous, fit_score=9, concerns=["Travel is unclear."]),
            top_match(first, team_or_domain="Inferred", posted_date=DATE),
        ],
        other_new_roles=[{"candidate_id": second, "fit_score": 6, "recommendation": "watch",
                          "short_note": "Related work with a broader remit."}],
        filtered_roles=[{"candidate_id": filtered, "reason_filtered_out": "Outside the desired role family."}],
        source_observations=[{"source_id": "unattempted", "limitations": [
            "Search-quality observation: Configured terms may miss platform roles.",
        ]}],
    )
    draft_path, receipt_path = stage_decisions(tmp_path, review, fingerprint, decisions)
    daily = digest_artifact_path("demo", DATE, tmp_path)
    history = history_path(tmp_path, "demo")
    assert not daily.exists()
    assert not history.exists()
    assert json.loads(receipt_path.read_text()) == {
        "run_id": review["run_id"], "digest_unchanged": False, "batches": batches,
    }
    commit(tmp_path, "demo", DATE, review["run_id"], fingerprint)
    digest = json.loads(daily.read_text())
    assert digest == json.loads(draft_path.read_text())
    [run] = digest["runs"]
    assert run["kind"] == "initial"
    assert run["generated_at"] == f"{DATE}T08:30:00+00:00"
    assert run["discovery_artifacts"] == [f'artifacts/reviews/demo/{review["run_id"]}.json']
    assert [r["title"] for r in run["top_matches"]] == ["Ambiguous Engineer", "First Engineer"]
    assert run["top_matches"][1] == {
        "company": "Example Co", "title": "First Engineer", "listing_url": f"{BOARD}?req=first",
        "alternate_url": None, "location": "Berlin", "remote": "hybrid", "source": "Example", "source_url": BOARD,
        "fit_score": 8.5, "recommendation": "apply_now", "why_match": ["Direct experience with the work."],
        "concerns": [], "team_or_domain": "Platforms", "posted_date": DATE, "updated_date": None,
    }
    assert run["other_new_roles"][0]["short_note"] == "Related work with a broader remit."
    assert run["filtered_roles"][0]["reason_filtered_out"] == "Outside the desired role family."

    coverage = run["source_notes"]
    assert [(n["source"], n["status"]) for n in coverage] == [
        ("Example", "complete"), ("Board", "partial"), ("Offline", "failed"), ("Unattempted", "complete"),
    ]
    assert coverage[1]["result_pages_summary"] == "2 result pages"
    assert coverage[1]["search_terms_tried"] == ["security"]
    assert coverage[1]["note"] == (
        "3 matches. 0 previously reviewed. 0 previously deferred. 1 reviewed this run. "
        "1 newly deferred. 1 left untouched."
    )
    assert coverage[1]["limitations"] == [
        "Page three unavailable.",
        "Deferred for unusable descriptions: Missing JD.", "Left unreviewed: Untouched Role.",
        "Missing descriptions: Missing JD.",
    ]
    assert coverage[2]["limitations"] == ["Connection failed."]
    assert coverage[3]["limitations"] == [
        "Search-quality observation: Configured terms may miss platform roles.",
        "Left unreviewed: Other Role.",
    ]
    markdown = render_digest_markdown(digest)
    assert "Three new roles worth a closer look." in markdown
    assert "Connection failed." in markdown
    assert "1 left untouched." in markdown
    assert "2 complete, 1 partial, 1 failed." in render_digest_email(digest).body
    assert {cid: entry["status"] for cid, entry in json.loads(history.read_text())["candidates"].items()} == {
        first: "reviewed", second: "reviewed", filtered: "reviewed", deferred: "deferred",
    }
    next_review, _ = prepare_review(tmp_path, examples, board, offline, unattempted)
    assert next_review["review_counts"] == {"queued": 3, "skipped": 3, "deferred": 1}
    assert [c["candidate_id"] for c in next_review["sources"][1]["candidates"]] == [untouched]


def test_preparation_prioritizes_across_sources_and_partial_review_preserves_history(tmp_path):
    early = [
        posting(f"{BOARD}?req=first", title="Early criteria"),
        posting(f"{BOARD}?req=second", title="Early reviewed"),
        posting(f"{BOARD}?req=third", title="Early deferred", description=""),
        posting(f"{BOARD}?req=fourth", title="Unchanged deferred", description=""),
    ]
    later = [
        posting(f"{BOARD}?req=fifth", title="Later criteria"),
        posting(f"{BOARD}?req=sixth", title="Later reviewed"),
        posting(f"{BOARD}?req=seventh", title="Later deferred", description=""),
    ]
    empty = source("empty", [], status="failed", limitations=["Connection failed."])
    initial, checksum = prepare_review(tmp_path, early, source("later", later), empty)
    (criteria, reviewed, deferred, unchanged_deferred), (later_criteria, later_reviewed, later_deferred), () = [
        [c["candidate_id"] for c in s["candidates"]] for s in initial["sources"]
    ]
    stage_decisions(tmp_path, initial, checksum, decisions_for(initial, batches=[
        {"source_id": "example", "complete": True, "deferred": [deferred, unchanged_deferred]},
        {"source_id": "later", "complete": True, "deferred": [later_deferred]},
    ]))
    commit(tmp_path, "demo", DATE, initial["run_id"], checksum)

    (tmp_path / "tracks/demo/prefs.md").write_text("Prefer systems engineering.")
    early[1] = {**early[1], "location": "Paris"}
    early[2] = {**early[2], "title": "Changed deferred"}
    later[1] = {**later[1], "description": "Build storage libraries."}
    later[2] = {**later[2], "description": "Build networking libraries."}
    # The same URL on a different board has its own identity. Ignore discovery's reason.
    later.append({**early[0], "title": "Later new", "review_reason": "criteria_only"})
    review, checksum = prepare_review(tmp_path, early, source("later", later), empty)
    later_candidates = review["sources"][1]["candidates"]
    new = later_candidates[-1]["candidate_id"]
    assert new != criteria
    assert [(c["candidate_id"], c["review_reason"]) for c in queued(review)] == [
        (criteria, "criteria_only"), (reviewed, "reviewed_evidence_changed"),
        (deferred, "deferred_evidence_changed"), (unchanged_deferred, "criteria_only"),
    ]
    assert [(c["candidate_id"], c["review_reason"]) for c in later_candidates] == [
        (later_criteria, "criteria_only"), (later_reviewed, "reviewed_evidence_changed"),
        (later_deferred, "deferred_evidence_changed"), (new, "new"),
    ]
    assert review["review_order"] == [
        new, deferred, later_deferred, reviewed, later_reviewed, criteria, unchanged_deferred, later_criteria,
    ]
    assert review["sources"][2] == {**empty, "review_counts": {"queued": 0, "skipped": 0, "deferred": 0}}
    assert [s["review_counts"] for s in review["sources"][:2]] == [
        {"queued": 4, "skipped": 0, "deferred": 0}, {"queued": 4, "skipped": 0, "deferred": 0},
    ]
    assert review["review_counts"] == {"queued": 8, "skipped": 0, "deferred": 0}

    # Decisions remain valid when a partial review handled candidates out of order.
    draft, receipt = stage_decisions(tmp_path, review, checksum, decisions_for(
        review, batches=[
            {"source_id": "example", "complete": False, "reviewed": [criteria], "deferred": [deferred]},
            {"source_id": "later", "complete": False, "reviewed": [later_deferred]},
        ],
        top_matches=[top_match(criteria, fit_score=10), top_match(later_deferred, fit_score=7)],
    ))
    assert [role["title"] for role in json.loads(draft.read_text())["runs"][-1]["top_matches"]] == [
        "Early criteria", "Later deferred",
    ]
    assert json.loads(receipt.read_text())["batches"] == [
        {"source_id": "example", "complete": False, "reviewed": [criteria], "deferred": [deferred]},
        {"source_id": "later", "complete": False, "reviewed": [later_deferred]},
    ]
    commit(tmp_path, "demo", DATE, review["run_id"], checksum)
    entries = json.loads(history_path(tmp_path, "demo").read_text())["candidates"]
    assert new not in entries
    assert {cid for cid, entry in entries.items() if entry["prepared_at_ns"] == review["prepared_at_ns"]} == {
        criteria, deferred, later_deferred,
    }

    retry, _ = prepare_review(tmp_path, early, source("later", later), empty)
    assert retry["review_order"] == [new, reviewed, later_reviewed, unchanged_deferred, later_criteria]
    assert retry["review_counts"] == {"queued": 5, "skipped": 2, "deferred": 1}
    early[2] = {**early[2], "description": "Build server libraries."}
    reopened, _ = prepare_review(tmp_path, early, source("later", later), empty)
    assert reopened["review_order"] == [new, deferred, reviewed, later_reviewed, unchanged_deferred, later_criteria]
    assert queued(reopened)[1]["review_reason"] == "deferred_evidence_changed"


def test_untitled_lever_deferral_preserves_ranked_job_and_history(tmp_path, monkeypatch):
    board = SourceConfig("Lever Board", "https://jobs.lever.co/example", "lever_json", None, "every_run")
    ranked_url = f"{board.url}/ranked"
    untitled_url = f"{board.url}/untitled"
    # Real Lever discovery can match the team even when the title is null.
    monkeypatch.setattr(http, "fetch_json", lambda *_: [
        {"id": "ranked", "text": "Security Engineer", "hostedUrl": ranked_url,
         "descriptionPlain": "Build security libraries."},
        {"id": "untitled", "text": None, "hostedUrl": untitled_url, "categories": {"team": "Security"}},
    ])
    coverage = discover_lever_json(board, ["security"], 5)
    candidates = [asdict(candidate) for candidate in coverage.candidates]
    review, fingerprint = prepare_review(tmp_path, candidates)
    ranked, deferred = [c["candidate_id"] for c in queued(review)]
    decisions = decisions_for(
        review, top_matches=[top_match(ranked)],
        batches=[{"source_id": "example", "complete": True, "deferred": [deferred]}],
    )
    stage_decisions(tmp_path, review, fingerprint, decisions)
    commit(tmp_path, "demo", DATE, review["run_id"], fingerprint)
    digest = json.loads(digest_artifact_path("demo", DATE, tmp_path).read_text())
    [run] = digest["runs"]
    assert [role["title"] for role in run["top_matches"]] == ["Security Engineer"]
    assert run["source_notes"][0]["limitations"] == [
        f"Deferred for unusable descriptions: {untitled_url}.",
        f"Missing descriptions: {untitled_url}.",
    ]
    next_review, _ = prepare_review(tmp_path, candidates)
    assert next_review["review_counts"] == {"queued": 0, "skipped": 1, "deferred": 1}


@pytest.mark.parametrize(("title", "category", "judgment"), [
    (None, "filtered_roles", {"reason_filtered_out": "Sales role."}),
    ("  ", "filtered_roles", {"reason_filtered_out": "Sales role."}),
    (None, "top_matches", {"fit_score": 7, "recommendation": "watch", "why_match": ["Relevant work."]}),
    ("  ", "other_new_roles", {"fit_score": 6, "recommendation": "watch", "short_note": "Related work."}),
])
def test_untitled_lever_role_preserves_ranked_job(tmp_path, monkeypatch, title, category, judgment):
    board = SourceConfig("Lever Board", "https://jobs.lever.co/example", "lever_json", None, "every_run")
    ranked_url = f"{board.url}/ranked"
    untitled_url = f"{board.url}/untitled"
    monkeypatch.setattr(http, "fetch_json", lambda *_: [
        {"id": "ranked", "text": "Security Engineer", "hostedUrl": ranked_url,
         "descriptionPlain": "Build security libraries."},
        {"id": "untitled", "text": title, "hostedUrl": untitled_url, "categories": {"team": "Security"},
         "descriptionPlain": "Manage customer accounts."},
    ])
    coverage = discover_lever_json(board, ["security"], 5)
    candidates = [asdict(candidate) for candidate in coverage.candidates]
    review, fingerprint = prepare_review(tmp_path, candidates)
    ranked, untitled = [c["candidate_id"] for c in queued(review)]
    decisions = decisions_for(review, top_matches=[top_match(ranked)])
    decisions.setdefault(category, []).append({"candidate_id": untitled, **judgment})
    stage_decisions(tmp_path, review, fingerprint, decisions)
    commit(tmp_path, "demo", DATE, review["run_id"], fingerprint)

    digest = json.loads(digest_artifact_path("demo", DATE, tmp_path).read_text())
    [run] = digest["runs"]
    assert run["top_matches"][0]["title"] == "Security Engineer"
    assert run["top_matches"][0]["listing_url"] == ranked_url
    assert run[category][-1]["title"] == untitled_url
    assert run[category][-1]["listing_url"] == untitled_url
    next_review, _ = prepare_review(tmp_path, candidates)
    assert next_review["review_counts"] == {"queued": 0, "skipped": 2, "deferred": 0}


@pytest.mark.parametrize(("value", "evidence"), [
    ("on-site", "On-site only. No remote work is possible."),
    ("unknown", "Remote meetings are mentioned, but the posting gives no work arrangement."),
])
def test_work_arrangement_override_reaches_markdown_and_email(tmp_path, value, evidence):
    review, fingerprint = prepare_review(tmp_path, [posting(remote="remote", description=evidence)])
    cid = queued(review)[0]["candidate_id"]
    draft, _ = stage_decisions(tmp_path, review, fingerprint, decisions_for(
        review, top_matches=[top_match(cid, remote_override={"value": value, "evidence": evidence})],
    ))
    digest = json.loads(draft.read_text())
    [role] = digest["runs"][0]["top_matches"]
    assert role["remote"] == value
    markdown = render_digest_markdown(digest)
    assert f"Remote: {value}" in markdown
    assert evidence in markdown
    assert f"Remote: {value}" in render_digest_email(digest).body


@pytest.mark.parametrize("fully_deferred", [False, True])
def test_large_source_uses_one_batch_and_no_role_rows(tmp_path, fully_deferred):
    candidates = [
        posting(f"{BOARD}?req={i}", title=f"Engineer {i}", description="" if fully_deferred else "Build libraries.")
        for i in range(100)
    ]
    review, fingerprint = prepare_review(tmp_path, candidates)
    batch = {"source_id": "example", "complete": not fully_deferred}
    if fully_deferred:
        batch["defer_all"] = True
    decisions = decisions_for(review, batches=[batch])
    _, receipt_path = stage_decisions(tmp_path, review, fingerprint, decisions)
    path, _ = review_paths(tmp_path, "demo", review["run_id"])
    assert path.with_suffix(".decisions.json").stat().st_size < 300
    receipt = json.loads(receipt_path.read_text())
    if fully_deferred:
        assert receipt["batches"] == [{
            "source_id": "example", "complete": False, "deferred": [c["candidate_id"] for c in queued(review)],
        }]
    else:
        assert receipt["batches"] == [batch]
    commit(tmp_path, "demo", DATE, review["run_id"], fingerprint)
    next_review, _ = prepare_review(tmp_path, candidates)
    assert next_review["review_counts"] == {
        "queued": 0, "skipped": 0 if fully_deferred else 100, "deferred": 100 if fully_deferred else 0,
    }


@pytest.mark.parametrize("invalid", [
    "missing_required", "version", "run_id", "wrong_array", "history", "commit_flag", "artifact_path",
    "unknown_id", "duplicate_id", "cross_source", "deferred_role", "unattempted_role",
    "invalid_score", "invalid_recommendation", "wrong_bullets", "copied_metadata", "duplicate_observation",
    "unsupported_remote_override", "missing_remote_evidence",
    "overlapping_acknowledgments", "complete_with_reviewed", "ambiguous_deferral", "duplicate_batch",
])
def test_invalid_decisions_cannot_stage_outputs(tmp_path, invalid):
    review, fingerprint = prepare_review(tmp_path, [posting()], source("other", [posting()]))
    cid = queued(review)[0]["candidate_id"]
    other = review["sources"][1]["candidates"][0]["candidate_id"]
    decision = decisions_for(review, top_matches=[top_match(cid)])
    batch = decision["batches"][0]
    match = decision["top_matches"][0]
    if invalid == "missing_required":
        del decision["other_new_roles"]
    elif invalid == "version":
        decision["schema_version"] = True
    elif invalid == "run_id":
        decision["run_id"] = "previous-attempt"
    elif invalid == "wrong_array":
        decision["top_matches"] = {}
    elif invalid == "history":
        decision["runs"] = []
    elif invalid == "commit_flag":
        decision["digest_unchanged"] = True
    elif invalid == "artifact_path":
        decision["discovery_artifacts"] = ["other.json"]
    elif invalid == "unknown_id":
        match["candidate_id"] = "c_unknown"
    elif invalid == "duplicate_id":
        decision["filtered_roles"] = [{"candidate_id": cid, "reason_filtered_out": "Duplicate classification"}]
    elif invalid == "cross_source":
        batch["deferred"] = [other]
    elif invalid == "deferred_role":
        batch["deferred"] = [cid]
    elif invalid == "unattempted_role":
        match["candidate_id"] = other
    elif invalid == "invalid_score":
        match["fit_score"] = "8.5"
    elif invalid == "invalid_recommendation":
        match["recommendation"] = "maybe"
    elif invalid == "wrong_bullets":
        match["concerns"] = "Not an array"
    elif invalid == "copied_metadata":
        match["company"] = "Invented"
    elif invalid == "unsupported_remote_override":
        match["remote_override"] = {"value": "maybe remote", "evidence": "Discuss travel."}
    elif invalid == "missing_remote_evidence":
        match["remote_override"] = {"value": "on-site", "evidence": " "}
    elif invalid == "duplicate_observation":
        decision["source_observations"] = [{"source_id": "example", "limitations": ["Observation"]}] * 2
    elif invalid == "overlapping_acknowledgments":
        batch.update(complete=False, reviewed=[cid], deferred=[cid])
    elif invalid == "complete_with_reviewed":
        batch["reviewed"] = [cid]
    elif invalid == "ambiguous_deferral":
        batch.update(complete=False, defer_all=True, deferred=[cid])
    elif invalid == "duplicate_batch":
        decision["batches"].append(batch.copy())

    with pytest.raises(ValueError):
        stage_decisions(tmp_path, review, fingerprint, decision)
    path, receipt_path = review_paths(tmp_path, "demo", review["run_id"])
    assert not receipt_path.exists()
    assert not path.with_suffix(".digest.json").exists()
    assert not digest_artifact_path("demo", DATE, tmp_path).exists()
    assert not history_path(tmp_path, "demo").exists()


def test_filtered_examples_alone_commit_without_changing_valid_digest(tmp_path, repo_root, run_cmd):
    daily = digest_artifact_path("demo", DATE, tmp_path)
    write_json_atomic(daily, {
        "schema_version": 1, "track": "demo", "date": DATE,
        "runs": [{"kind": "initial", "generated_at": f"{DATE}T00:00:00Z", "legacy_field": "keep"}],
    })
    original = daily.read_bytes()
    review, fingerprint = prepare_review(tmp_path, [posting()])
    cid = queued(review)[0]["candidate_id"]
    decisions = decisions_for(
        review, filtered_roles=[{"candidate_id": cid, "reason_filtered_out": "Outside scope"}],
    )
    path, receipt = review_paths(tmp_path, "demo", review["run_id"])
    decision_path = path.with_suffix(".decisions.json")
    decision_path.write_text(json.dumps(decisions))
    before = workspace_snapshot(tmp_path)
    checked = decision_cli(run_cmd, repo_root, tmp_path, "check-decisions", review, fingerprint)
    assert checked.returncode == 0, checked.stderr
    assert workspace_snapshot(tmp_path) == before

    # Changing a checked file still fails both validators, even when only
    # acknowledgments would be committed.
    decisions["filtered_roles"][0]["reason_filtered_out"] = []
    decision_path.write_text(json.dumps(decisions))
    before = workspace_snapshot(tmp_path)
    checked = decision_cli(run_cmd, repo_root, tmp_path, "check-decisions", review, fingerprint)
    assert checked.returncode == 1
    assert "filtered_roles[0].reason_filtered_out" in checked.stderr
    assert workspace_snapshot(tmp_path) == before
    with pytest.raises(ValueError, match="reason_filtered_out"):
        assemble(tmp_path, "demo", DATE, review["run_id"], fingerprint)
    assert workspace_snapshot(tmp_path) == before

    decisions["filtered_roles"][0]["reason_filtered_out"] = "Outside scope"
    draft, receipt = stage_decisions(tmp_path, review, fingerprint, decisions)
    assert not draft.exists()
    assert json.loads(receipt.read_text())["digest_unchanged"] is True
    commit(tmp_path, "demo", DATE, review["run_id"], fingerprint)
    assert daily.read_bytes() == original
    assert json.loads(history_path(tmp_path, "demo").read_text())["candidates"][cid]["status"] == "reviewed"


@pytest.mark.parametrize("change", ["input", "criteria", "digest_before_assemble", "digest_before_commit", "receipt", "draft"])
def test_changed_inputs_and_tampered_staged_outputs_do_not_advance_history(tmp_path, repo_root, run_cmd, change):
    daily = digest_artifact_path("demo", DATE, tmp_path)
    original_run = {"kind": "initial", "generated_at": f"{DATE}T00:00:00Z", "legacy_field": "keep"}
    existing = {"schema_version": 1, "track": "demo", "date": DATE, "runs": [original_run]}
    write_json_atomic(daily, existing)
    review, fingerprint = prepare_review(tmp_path, [posting()])
    decisions = decisions_for(review, top_matches=[top_match(queued(review)[0]["candidate_id"])])
    run_id = review["run_id"]
    if change == "input":
        path, _ = review_paths(tmp_path, "demo", run_id)
        write_json_atomic(path, {**review, "sources": []})
    elif change == "digest_before_assemble":
        existing["runs"][0]["legacy_field"] = "edited elsewhere"
        write_json_atomic(daily, existing)
    before = daily.read_bytes()
    if change in {"input", "digest_before_assemble"}:
        path, _ = review_paths(tmp_path, "demo", run_id)
        path.with_suffix(".decisions.json").write_text(json.dumps(decisions))
        snapshot = workspace_snapshot(tmp_path)
        checked = decision_cli(run_cmd, repo_root, tmp_path, "check-decisions", review, fingerprint)
        assert checked.returncode == 1
        assert "changed" in checked.stderr
        assert workspace_snapshot(tmp_path) == snapshot
        with pytest.raises(ValueError, match="changed"):
            assemble(tmp_path, "demo", DATE, run_id, fingerprint)
    else:
        draft, receipt = stage_decisions(tmp_path, review, fingerprint, decisions)
        assert json.loads(draft.read_text())["runs"][0] == original_run
        if change == "criteria":
            prefs = tmp_path / "tracks/demo/prefs.md"
            prefs.parent.mkdir(parents=True)
            prefs.write_text("New criteria")
        elif change == "digest_before_commit":
            existing["runs"][0]["legacy_field"] = "edited elsewhere"
            write_json_atomic(daily, existing)
            before = daily.read_bytes()
        elif change == "receipt":
            payload = json.loads(receipt.read_text())
            payload["batches"][0]["reviewed"] = ["wrong"]
            write_json_atomic(receipt, payload)
        else:
            payload = json.loads(draft.read_text())
            payload["runs"][0]["legacy_field"] = "rewritten"
            write_json_atomic(draft, payload)
        with pytest.raises(ValueError):
            commit(tmp_path, "demo", DATE, run_id, fingerprint)
    assert daily.read_bytes() == before
    assert not history_path(tmp_path, "demo").exists()


def test_staged_same_day_update_can_be_committed_twice(tmp_path):
    daily = digest_artifact_path("demo", DATE, tmp_path)
    original_run = {"kind": "initial", "generated_at": f"{DATE}T00:00:00Z", "legacy_field": "keep"}
    write_json_atomic(daily, {"schema_version": 1, "track": "demo", "date": DATE, "runs": [original_run]})
    review, fingerprint = prepare_review(tmp_path, [posting()])
    stage_decisions(tmp_path, review, fingerprint, decisions_for(
        review, top_matches=[top_match(queued(review)[0]["candidate_id"])],
    ))
    commit(tmp_path, "demo", DATE, review["run_id"], fingerprint)
    initial, update = json.loads(daily.read_text())["runs"]
    assert initial == original_run
    assert update["kind"] == "update"
    assert [r["title"] for r in update["top_matches"]] == ["Engineer"]
    installed = daily.read_bytes()
    history = history_path(tmp_path, "demo").read_bytes()
    commit(tmp_path, "demo", DATE, review["run_id"], fingerprint)
    assert daily.read_bytes() == installed
    assert history_path(tmp_path, "demo").read_bytes() == history
