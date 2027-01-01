"""An apparently better sample can be a regression in the jobs recovered."""

from copy import deepcopy

import pytest

from maintenance_evidence import check_strategy, verify
from source_quality import build_integration_ticket, validate_source_coverage
from source_repair import decide_repair


ROOT = "https://jobs.lever.co/example"
OLD = "https://example.test/work"
TERMS = ["analytics"]
DESCRIPTION = "Responsibilities: Develop analytics systems for retail customers."


def job(number, url=ROOT):
    return {"title": f"Analytics Specialist {number}", "employer": "Example", "url": f"{url}/{number}",
            "source_url": OLD, "posting_id": str(number), "matched_terms": TERMS, "description": DESCRIPTION}


def board_sample():
    original = {"url": OLD, "name": "Example", "discovery_mode": "html", "filters": {}}
    row = {"source": "Example", "source_url": OLD, "status": "complete", "discovery_mode": "html",
           "candidates": [job(1), job(2)], "search_terms_tried": TERMS, "matched_jobs": 2, "enumerated_jobs": 2}
    canary = {"id": "known", "url": f"{ROOT}/1", "posting_id": "1", "provenance": "user_supplied",
              "scope": "in_scope", "availability": "live"}
    evidence = validate_source_coverage(row, canaries=[canary])
    reviewer = {"status": "skipped", "defects": []}
    ticket = build_integration_ticket("sample", row, evidence, reviewer, canary_title="", canary_url=canary["url"])
    result = {"final_status": "integration_needed", "integration_ticket": ticket, "reviewer": reviewer}
    proposal = decide_repair(original, result, track_terms=TERMS, supported_modes={"lever_json"}).proposed_source
    assert proposal == {**original, "url": ROOT, "discovery_mode": "lever_json"}
    staged = dict(deepcopy(row), source_url=ROOT, discovery_mode="lever_json")
    for candidate in staged["candidates"]:
        candidate["source_url"] = ROOT
    verified = validate_source_coverage(staged, canaries=[canary])
    assert verified["verification"] == "independently_verified"
    return (row, result), (staged, {"final_status": "pass", "verification": "independently_verified",
                                     "deterministic": verified}), proposal


def test_url_and_mode_need_an_independent_affected_posting_on_that_board():
    before, after, proposal = board_sample()
    check_strategy({"terms": TERMS}, *before, proposal)
    assert verify(before, after, {"terms": TERMS})
    for url in ("https://jobs.lever.co", "https://jobs.lever.co/other", "https://jobs.lever.co/ex"):
        with pytest.raises(ValueError):
            check_strategy({"terms": TERMS}, *before, dict(proposal, url=url))
    before[1]["integration_ticket"]["canary_results"][0]["provenance"] = "discovery_output"
    with pytest.raises(ValueError):
        check_strategy({"terms": TERMS}, *before, proposal)


@pytest.mark.parametrize("defect", ["omitted", "ambiguous", "other_board", "lost_body", "narrower", "partial"])
def test_pass_and_independent_sample_alone_do_not_verify_url_change(defect):
    before, after, _ = board_sample()
    row = after[0]
    jobs = row["candidates"]
    if defect == "omitted":
        jobs.pop()
    elif defect == "ambiguous":
        jobs[1]["identity_ambiguous"] = True
    elif defect == "other_board":
        jobs[1]["url"] = "https://jobs.lever.co/other/2"
    elif defect == "lost_body":
        jobs[1]["description"] = ""
    elif defect == "narrower":
        row["search_terms_tried"] = []
    else:
        row["status"] = "partial"
    with pytest.raises(ValueError):
        verify(before, after, {"terms": row["search_terms_tried"]})


def test_noise_and_missing_filter_values_require_preference_review():
    before, _, proposal = board_sample()
    for strategy in ("config_terms_override", "config_native_filters"):
        before[1]["integration_ticket"]["suggested_strategy"] = strategy
        with pytest.raises(ValueError):
            check_strategy({"terms": TERMS}, *before, proposal)
