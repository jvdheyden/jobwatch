from copy import deepcopy

import pytest

from discover.registry import load_registry
from source_config import SourceConfigError
from source_repair import decide_repair, propose_source_config


SOURCE = {
    "id": "example",
    "name": "Example",
    "url": "https://example.test/careers",
    "discovery_mode": "html",
    "cadence_group": "every_3_runs",
    "filters": {},
}


@pytest.mark.parametrize(("strategy", "values", "changes"), [
    ("config_url_correction", {"source_url": "https://jobs.example.test/careers/"},
     {"url": "https://jobs.example.test/careers/"}),
    ("config_url_correction", {
        "source_url": "https://jobs.lever.co/example", "discovery_mode": "lever_json",
    }, {"url": "https://jobs.lever.co/example", "discovery_mode": "lever_json"}),
    ("config_url_correction", {
        "source_url": "https://example.test/careers", "discovery_mode": "lever_json",
    }, {"discovery_mode": "lever_json"}),
    ("config_terms_append", {"search_terms": ["  security  ", "security"]},
     {"search_terms": {"mode": "append", "terms": ["security"]}}),
    ("config_terms_override", {"search_terms": {"mode": "override", "terms": ["systems research"]}},
     {"search_terms": {"mode": "override", "terms": ["systems research"]}}),
])
def test_config_proposals_return_complete_source_records(strategy, values, changes, tmp_path, monkeypatch):
    modes = load_registry()
    tmp_path = tmp_path / "workspace"
    tmp_path.mkdir()
    monkeypatch.chdir(tmp_path)
    (tmp_path / "sources.json").write_text("sentinel")
    inputs = deepcopy((SOURCE, values))

    proposal = propose_source_config(SOURCE, strategy, values, track_terms=["privacy"], supported_modes=modes)

    assert proposal == {**SOURCE, **changes}
    assert (SOURCE, values) == inputs
    assert {path.name: path.read_text() for path in tmp_path.iterdir()} == {"sources.json": "sentinel"}
    proposal["filters"]["location"] = ["Tokyo"]
    if "search_terms" in proposal:
        proposal["search_terms"]["terms"].append("different")
    assert (SOURCE, values) == inputs


@pytest.mark.parametrize("mode", ["append", "override"])
def test_append_retains_existing_terms_and_mode(mode):
    source = {**SOURCE, "search_terms": {"mode": mode, "terms": ["hardware security", "privacy"]}}
    before = deepcopy(source)
    proposal = propose_source_config(
        source, "config_terms_append", {"search_terms": {"mode": mode, "terms": ["privacy", "distributed systems"]}}, track_terms=["security"],
    )

    assert proposal["search_terms"] == {
        "mode": mode, "terms": ["hardware security", "privacy", "distributed systems"],
    }
    assert source == before
    proposal["search_terms"]["terms"].clear()
    assert source == before


def test_native_filters_merge_while_preserving_other_fields():
    source = {**SOURCE, "name": "Google", "discovery_mode": "browser",
              "filters": {"location": ["Berlin"]}, "search_terms": {"mode": "override", "terms": ["research"]}}
    before = deepcopy(source)
    values = {"filters": {"location": ["  Berlin ", "Munich"], "degree": ["Ph.D."]}}

    proposal = propose_source_config(source, "config_native_filters", values, track_terms=["privacy"])

    assert proposal == {**before, "filters": {"location": ["Berlin", "Munich"], "degree": ["Ph.D."]}}
    assert source == before
    assert values["filters"]["location"] == ["  Berlin ", "Munich"]
    proposal["filters"]["location"].clear()
    assert source == before


@pytest.mark.parametrize(("strategy", "values"), [
    ("config_url_correction", {}),
    ("config_url_correction", {"source_url": "relative/boards"}),
    ("config_url_correction", {"source_url": "https://bad host.example/jobs"}),
    ("config_url_correction", {"source_url": "https://user:pass@example.test/jobs"}),
    ("config_url_correction", {"source_url": "https://jobs.example.test/", "discovery_mode": "not_registered"}),
    ("config_url_correction", {"source_url": "https://jobs.example.test/", "discovery_mode": []}),
    ("config_terms_override", None),
    ("config_terms_append", {}),
    ("config_terms_append", {"search_terms": ["security", 1]}),
    ("config_terms_override", {"search_terms": {"mode": "append", "terms": ["security"]}}),
    ("config_terms_append", {"search_terms": {"mode": "override", "terms": ["security"]}}),
    ("config_terms_override", {"search_terms": ["  "]}),
    ("config_native_filters", {"filters_needed": ["location"]}),
    ("config_native_filters", {"filters": {"location": ["Berlin"], "degree": ["Ph.D."]}}),
    ("config_match_rules", {"match_rules": [{"keep_if_any_text_term": ["research"]}]}),
])
def test_invalid_or_unsupported_proposals_do_not_change_source(strategy, values):
    before = deepcopy(SOURCE)
    with pytest.raises(SourceConfigError):
        propose_source_config(SOURCE, strategy, values, track_terms=["privacy"], supported_modes=load_registry())
    assert SOURCE == before


def test_filter_key_validation_rejects_mixed_supported_and_unsupported_values():
    source = {**SOURCE, "discovery_mode": "softgarden_html"}
    before = deepcopy(source)
    with pytest.raises(SourceConfigError, match="degree"):
        propose_source_config(
            source, "config_native_filters", {"filters": {"location": ["Berlin"], "degree": ["Ph.D."]}}, track_terms=[],
        )
    assert source == before
    assert propose_source_config(
        source, "config_native_filters", {"filters": {"location": ["Berlin"], "company": ["Research GmbH"]}}, track_terms=[],
    ) == {**source, "filters": {"location": ["Berlin"], "company": ["Research GmbH"]}}


@pytest.mark.parametrize(("source", "strategy", "values"), [
    (SOURCE, "config_url_correction", {"source_url": "https://example.test/careers"}),
    (SOURCE, "config_terms_append", {"search_terms": ["PRIVACY"]}),
    (SOURCE, "config_terms_override", {"search_terms": ["privacy"]}),
    ({**SOURCE, "discovery_mode": "softgarden_html", "filters": {"location": ["Berlin"]}},
     "config_native_filters", {"filters": {"location": ["Berlin"]}}),
])
def test_ineffective_proposals_return_no_candidate(source, strategy, values):
    assert propose_source_config(source, strategy, values, track_terms=["privacy"]) is None


def evaluation(
    strategy, *, suggestion=None, status="integration_needed", checks=(), defects=(),
    mode="html", candidate_count=0,
):
    return {
        "final_status": status,
        "integration_ticket": {
            "suggested_strategy": strategy, "config_suggestion": suggestion or {},
            "failing_checks": list(checks), "reviewer_defects": list(defects),
            "discovery_mode": mode, "candidate_counts": {"candidates": candidate_count},
            "primary_evidence": ["Observed outcome from the evaluation."],
        },
    }


@pytest.mark.parametrize(("strategy", "values", "changes"), [
    ("config_url_correction", {"source_url": "https://jobs.example.test/careers"},
     {"url": "https://jobs.example.test/careers"}),
    ("config_terms_override", {"search_terms": ["embedded systems"]},
     {"search_terms": {"mode": "override", "terms": ["embedded systems"]}}),
    ("config_terms_append", {"search_terms": ["distributed systems"]},
     {"search_terms": {"mode": "append", "terms": ["distributed systems"]}}),
    ("config_native_filters", {"filters": {"location": ["Berlin"]}}, {"filters": {"location": ["Berlin"]}}),
])
def test_reviewed_values_produce_actionable_config_for_current_workflow(strategy, values, changes):
    source = {**SOURCE, "discovery_mode": "softgarden_html"}
    result = evaluation(strategy, suggestion=values)
    before = deepcopy((source, result, values))

    unreviewed = decide_repair(source, result, track_terms=["privacy"])
    reviewed = decide_repair(source, result, track_terms=["privacy"], reviewed_values=values)

    assert unreviewed.kind == "review"
    assert unreviewed.proposed_source == reviewed.proposed_source == {**source, **changes}
    assert reviewed.kind == "config"
    assert (source, result, values) == before


@pytest.mark.parametrize(("eval_payload", "expected"), [
    (evaluation("config_match_rules"), "review"),
    (evaluation("config_terms_append"), "review"),
    (evaluation("config_native_filters", suggestion={"filters_needed": ["location"]}), "review"),
    (evaluation("config_native_filters", suggestion={"filters": {"location": ["Berlin"]}}), "review"),
    (evaluation("config_url_correction", suggestion={"source_url": "/jobs"}), "review"),
    (evaluation("config_unknown"), "review"),
    (evaluation("provider_filter_support", checks=["result_volume"]), "review"),
    (evaluation("dedicated_provider_logic", checks=["duplicate_jobs"]), "provider"),
    (evaluation("dedicated_provider_logic", checks=["detail_depth", "execution_complete"]), "provider"),
    (evaluation("dedicated_provider_logic", defects=[{
        "type": "no_postings", "severity": "major", "observed": "The sampled landing page only contains navigation.",
    }]), "provider"),
    (evaluation("dedicated_provider_logic", defects=[{
        "type": "other", "severity": "major", "observed": "The result count is zero.",
    }]), "insufficient"),
    (evaluation("dedicated_provider_logic", defects=[{"type": "no_postings", "severity": "major"}]), "insufficient"),
    (evaluation("dedicated_provider_logic", mode="kula_rss", defects=[{
        "type": "no_postings", "severity": "major", "observed": "No in-scope jobs were found in the feed.",
    }]), "insufficient"),
    (evaluation("dedicated_provider_logic", candidate_count=1, defects=[{
        "type": "missing_field", "severity": "major", "observed": "The job card has no employer.",
    }]), "provider"),
    (evaluation("dedicated_provider_logic", defects=[{
        "type": "missing_field", "severity": "major", "observed": "A job card has no employer.",
    }]), "insufficient"),
    (evaluation("dedicated_provider_logic", checks=["execution_complete", "canary_present"]), "insufficient"),
    (evaluation("dedicated_provider_logic", checks=["artifact_nonempty"]), "insufficient"),
    (evaluation("dedicated_provider_logic", checks=["execution_complete", "artifact_nonempty"]), "insufficient"),
    (evaluation("dedicated_provider_logic", checks=["canary_present"]), "insufficient"),
    (evaluation("dedicated_provider_logic", checks=["unrecognized_check"]), "insufficient"),
    (evaluation("dedicated_provider_logic", defects=[{
        "type": "canary_missing", "severity": "major", "observed": "The expected posting was absent.",
    }]), "insufficient"),
    (evaluation("dedicated_provider_logic", checks=["source_coverage_present"]), "insufficient"),
    (evaluation("dedicated_provider_logic", checks=["detail_coverage"]), "insufficient"),
    (evaluation("dedicated_provider_logic", status="inconclusive", checks=["detail_depth"]), "insufficient"),
    (evaluation("dedicated_provider_logic", status="blocked", checks=["duplicate_jobs"]), "insufficient"),
    (evaluation("dedicated_provider_logic"), "insufficient"),
    ({"final_status": "integration_needed", "integration_ticket": None}, "insufficient"),
])
def test_repair_classification_uses_existing_evaluator_evidence(eval_payload, expected):
    reviewed_values = {"search_terms": ["new"]} if expected == "provider" else None
    decision = decide_repair(SOURCE, eval_payload, track_terms=["privacy"], reviewed_values=reviewed_values)
    assert decision.kind == expected
    assert decision.proposed_source is None


def test_supported_filters_with_no_demonstrated_provider_defect_remain_inconclusive():
    source = {**SOURCE, "discovery_mode": "softgarden_html", "filters": {"location": ["Berlin"]}}
    decision = decide_repair(
        source, evaluation("provider_filter_support", checks=["result_volume"]), track_terms=["privacy"],
    )
    assert decision.kind == "insufficient"
    assert decision.proposed_source is None
