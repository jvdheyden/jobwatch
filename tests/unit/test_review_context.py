"""Prepared context uses canonical criteria and projects recorded source work."""

import pytest

from candidate_reviews import prepare, review_paths
from review_context import build_review_context, extract_skill
from source_config import write_json_atomic


DATE = "2030-01-15"


def configured(source_id, **options):
    return {
        "id": source_id, "name": source_id.title(), "url": f"https://example.com/{source_id}",
        "discovery_mode": "greenhouse_api", "cadence_group": "every_run", **options,
    }


def coverage(source_id, **recorded):
    return {
        "source_id": source_id, "source": source_id.title(), "discovery_mode": "greenhouse_api",
        "status": "complete", "listing_pages_scanned": 1, "search_terms_tried": ["Platform", "Infrastructure"],
        "result_pages_scanned": "local_filter=1", "direct_job_pages_opened": 0, "enumerated_jobs": 19,
        "matched_jobs": 0, "limitations": [], "candidates": [], "filters": {}, **recorded,
    }


def test_context_composes_canonical_inputs_without_candidate_bodies(tmp_path, repo_root):
    texts = {
        "tracks/demo/AGENTS.md": b"# Track\n\n## Custom requirements\n\nCheck weekend hours.\n",
        "profile/cv.md": b"# CV\r\n\r\nBuilt and maintained  systems.\r\n",
        "profile/prefs_global.md": b"# Global\n\nPrefer flexible hours.",
        "tracks/demo/prefs.md": b"# Track preferences\n\nPrefer operations roles.\n",
    }
    omitted = {
        "tracks/demo/sources.md": "Generated source notes marker",
        "shared/digest_schema.md": "Public schema marker",
        "tracks/demo/seen_jobs.json": "Seen job marker",
        "artifacts/digests/demo/2030-01-15.json": "Earlier reported job marker",
    }
    for path, content in (texts | {path: value.encode() for path, value in omitted.items()}).items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    for name in ("find-jobs", "rank-jobs"):
        path = f".agents/skills/{name}/SKILL.md"
        (tmp_path / path).parent.mkdir(parents=True)
        (tmp_path / path).write_bytes((repo_root / path).read_bytes())
    write_json_atomic(tmp_path / "tracks/demo/sources.json", {
        "schema_version": 1, "track": "demo", "track_terms": [" Platform ", "platform", "Infrastructure"],
        "sources": [
            configured("local", cadence_group="every_3_runs"),
            configured("partial", discovery_mode="eightfold_api", filters={"country": ["DE"]},
                       search_terms={"mode": "append", "terms": ["platform", "Reliability"]}),
            configured("failed", search_terms={"mode": "override", "terms": ["Operations"]}),
            configured("static", discovery_mode="leastauthority_careers",
                       search_terms={"mode": "override", "terms": []}),
            configured("unclear", name="failed"),
            configured("missing"),
            configured("monthly", cadence_group="every_month"),
        ],
    })
    write_json_atomic(tmp_path / "tracks/demo/source_state.json", {
        "schema_version": 1, "track": "demo",
        "sources": {"local": {"last_checked": "2030-01-12"}, "monthly": {"last_checked": "2030-01-01"}},
    })
    listing = "Unique candidate body kept in the artifact."
    discovery = tmp_path / "discovery.json"
    write_json_atomic(discovery, {
        "schema_version": 1, "mode": "discover", "track": "demo", "today": DATE,
        "sources": [
            coverage("local"),
            coverage("partial", source="Previous Source Name", discovery_mode="eightfold_api", status="partial",
                     filters={"country": ["DE"]}, result_pages_scanned="Platform=1p/1",
                     direct_job_pages_opened=1, matched_jobs=2, limitations=["Pagination stopped early."],
                     candidates=[{"title": "Engineer", "description": listing}, {"title": "Unknown Posting"}]),
            coverage("failed", status="failed", search_terms_tried=["Operations"], listing_pages_scanned="unknown",
                     result_pages_scanned="unknown", enumerated_jobs=0, limitations=["Board unavailable."]),
            coverage("static", discovery_mode="leastauthority_careers", search_terms_tried=[],
                     result_pages_scanned="career_page=1"),
            coverage("unclear", search_terms_tried=[], result_pages_scanned="unknown"),
            coverage("removed"),
        ],
    })
    run_id, fingerprint = prepare(tmp_path, "demo", DATE, discovery)
    args = (tmp_path, "demo", DATE, run_id, fingerprint)
    path, _ = review_paths(tmp_path, "demo", run_id)
    original = path.read_bytes()
    context = build_review_context(*args)

    assert all(text.decode() in context for text in texts.values())
    assert all(text not in context for text in [*omitted.values(), listing])
    assert "For each plausible role in the artifact, extract" in context
    assert "before deciding fit" not in context  # In the excluded orchestration section.
    assert "before scoring" in context and "before reading their\ndescriptions" in context
    assert "Search-quality observation:" in context and "## Output format" not in context
    assert "Common configured terms: [\"Platform\", \"Infrastructure\"]" in context
    assert "Local (`local`) — due" in context and "local_filter=1" in context
    assert "Reported status: complete. Matches: 0." in context
    assert "Partial (`partial`) — due" in context and "Previous Source Name" not in context
    assert 'common plus ["Reliability"]' in context and 'Native filters: {"country": ["DE"]}' in context
    assert "Reported status: partial. Matches: 2." in context and "2 queued" in context
    assert 'reported term list: ["Reliability"]' in context and "Pagination stopped early." in context
    assert "Candidate evidence gap: 1 queued without a description." in context
    assert "Unknown Posting" not in context
    assert "Lookup unavailable (history or lookup error)" in context
    assert 'override with ["Operations"]' in context and "Board unavailable." in context
    assert "Reported status: failed. Matches: 0." in context
    static_section, unclear_section = context.split("### Static")[1].split("### failed (`unclear`)")
    assert "override with []" in static_section and "terms tried=[]" in static_section
    assert "Missing coverage" not in static_section and "No terms reported" not in static_section
    assert 'override with ["Operations"]' in unclear_section.split("### Missing")[0]
    assert context.count("No terms reported. Check whether") == 1
    assert "Due source missing from the prepared artifact" in context
    assert "no corresponding decision source ID" in context
    assert "Not due and absent from the artifact: Monthly (`monthly`)" in context
    assert "Removed (`removed`) — no current configuration" in context
    assert build_review_context(*args) == context
    assert path.read_bytes() == original

    path.write_bytes(original + b"\n")
    with pytest.raises(ValueError, match="changed after preparation"):
        build_review_context(*args)


def test_empty_review_needs_no_context_files(tmp_path):
    discovery = tmp_path / "discovery.json"
    write_json_atomic(discovery, {
        "schema_version": 1, "mode": "discover", "track": "demo", "today": DATE,
        "sources": [coverage("local")],
    })
    run_id, fingerprint = prepare(tmp_path, "demo", DATE, discovery)
    assert build_review_context(tmp_path, "demo", DATE, run_id, fingerprint) is None


def test_extract_skill_preserves_intro_and_subsections_in_document_order():
    markdown = """---
name: fixture
---
# Skill

Introductory requirement.

## Orchestration

```md
## Admission
```

## Evidence

Use the body.

### Unavailable body

Record uncertainty.

## Output

Write a digest.

## Admission ##

Check hard constraints.
"""
    assert extract_skill(markdown, ("Admission", "Evidence")) == """# Skill

Introductory requirement.

## Evidence

Use the body.

### Unavailable body

Record uncertainty.

## Admission ##

Check hard constraints."""


@pytest.mark.parametrize("markdown", ["### Admission\n", "## Admission\n\n## Admission ##\n"])
def test_missing_or_ambiguous_level_two_skill_heading_fails(markdown):
    with pytest.raises(ValueError, match="exactly once"):
        extract_skill(markdown, ("Admission",))
