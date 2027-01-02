"""Independent, fixture-specified evidence for repair verification."""

from copy import deepcopy
import json

import pytest

from discover import core, http, runner
from provider_repair import compare
from repair_review import observations


BOARD = "https://example.test"
INPUTS = {"terms": ["engineer", "product manager"], "source": {"url": BOARD}}
POSTING = {"title": "Engineer", "url": "/jobs/1"}
FIELDS = {"title": ["title"], "url": ["url"], "id": None, "search": [], "role": ""}


@pytest.mark.parametrize("keyed", [False, True])
@pytest.mark.parametrize("wrapped", [False, True])
def test_whole_collection_is_accounted_for_even_with_unfamiliar_identity_fields(keyed, wrapped):
    vacancy = {"id": 3, "name": "Product\nManager", "href": "/jobs/3"}
    prefix = ["node"] if wrapped else []
    entry = {"node": vacancy} if wrapped else vacancy
    collection = {"a": POSTING, "b": entry} if keyed else [POSTING, entry]
    page = {"url": BOARD, "json": {"title": "Openings", "results": collection}}
    index = "b" if keyed else "1"
    rows = {"a" if keyed else "0": FIELDS}
    report = {"collection": ["results"], "rows": rows, "next": None}
    with pytest.raises(ValueError):
        observations(page, report, INPUTS, {})
    rows[index] = dict(FIELDS, title=prefix + ["name"], url=prefix + ["href"], id=prefix + ["id"])
    jobs = observations(page, report, INPUTS, {})["jobs"]
    assert [(j["url"], j["title"], j["posting_id"]) for j in jobs] == [
        (BOARD + "/jobs/1", "Engineer", ""), (BOARD + "/jobs/3", "Product\nManager", "3"),
    ]
    del vacancy["href"]
    with pytest.raises((KeyError, ValueError)):
        observations(page, report, INPUTS, {})


@pytest.mark.parametrize("fields", [
    {"url": ["missing"]}, {"title": ["other", -1]}, {"id": []}, {"role": "Responsibilities: Write software."},
    {"search": [["other", True]]}, {"confidence": 1}, {"search": "description"},
])
def test_unsupported_claims_do_not_prove_a_repair(fields):
    page = {"url": BOARD, "json": [dict(POSTING, other=["a", "b"])]}
    report = {"collection": [], "rows": {"0": {**FIELDS, **fields}}, "next": None}
    with pytest.raises((KeyError, ValueError)):
        observations(page, report, INPUTS, {})


def test_lever_section_is_searchable_evidence_for_one_real_posting(repo_root, monkeypatch):
    item = json.loads((repo_root / "tests/fixtures/sources/lever_json/structured-postings.json").read_text())[0]
    item["lists"] = [{"text": "Responsibilities", "content": "<li>Maintain security controls.</li>"}]
    board = "https://jobs.lever.co/example"
    source = core.SourceConfig("Lever", board, "lever_json", None, "every_run")
    monkeypatch.setattr(http, "fetch_json", lambda *args: [deepcopy(item)])
    result = runner.coverage_to_dict(core.discover_source(source, ["security"], 10))
    page = {"url": "https://api.lever.co/v0/postings/example", "json": [item]}
    fields = dict(FIELDS, title=["text"], url=["hostedUrl"], id=["id"], search=[["lists", 0, "content"]])
    report = {"collection": [], "rows": {"0": fields}, "next": None}
    expected = observations(page, report, {"terms": ["security"], "source": {"url": board}}, {})
    posting, = expected["jobs"]
    assert posting["url"] == board + "/structured-engineer"
    assert not compare({"jobs": {posting["url"]: posting}, "unread": []}, result)["omissions"]


@pytest.mark.parametrize("value", ["Work with the product\n   manager", "Work with the product<br>manager"])
def test_match_evidence_is_resolved_inside_the_identified_entry(value):
    row = dict(POSTING, title="Team Lead", details={"text": value}, attachments=[POSTING])
    fields = dict(FIELDS, search=[["details", "text"]])
    report = {"collection": [], "rows": {"0": fields}, "next": None}
    page = {"url": BOARD, "json": [row]}
    posting, = observations(page, report, INPUTS, {})["jobs"]
    assert posting["terms"] == ["product manager"] and posting["title"] == "Team Lead"


@pytest.mark.parametrize("citation", [["html"], ["links", 0, "text"], "/admin"])
def test_html_attributes_and_labels_cannot_authorize_reads(citation):
    page = {"url": BOARD, "html": '<a href="/1" title="/admin">/admin</a>',
            "links": [{"href": "/1", "text": "/admin"}]}
    report = {"collection": ["links"], "rows": {"0": None}, "next": citation}
    with pytest.raises(ValueError):
        observations(page, report, INPUTS, {})


def test_vacancy_detail_only_term_remains_visible_without_assuming_retrieval_scope():
    vacancy = BOARD + "/jobs/1"
    duty = "Responsibilities: Lead a team of engineers to improve privacy."
    page = {"url": BOARD, "json": [dict(POSTING, title="Platform Lead")]}
    report = {"collection": [], "rows": {"0": dict(FIELDS, role=duty)}, "next": None}
    posting, = observations(page, report, INPUTS, {vacancy: duty})["jobs"]
    assert posting["url"] == vacancy and posting["terms"] == ["engineer"]
    inventory = {"jobs": {vacancy: posting}, "unread": []}
    with pytest.raises(ValueError, match="detail match"):
        compare(inventory, {"candidates": []}, enriched=True)
    job = dict(url=vacancy, title="Platform Lead", matched_terms=["engineer"], description=duty)
    assert not compare(inventory, {"candidates": [job]}, enriched=True)["omissions"]
    assert not compare(inventory, {"candidates": [dict(job, description="")]})["omissions"]


@pytest.mark.parametrize("separator", ["\n", "   ", "<br>"])
@pytest.mark.parametrize("from_listing", [True, False])
def test_wrapped_duty_keeps_its_match_and_provenance(separator, from_listing):
    duty = f"Responsibilities: Maintain security{separator}controls."
    vacancy = BOARD + "/jobs/1"
    item = {"title": "Analyst", "url": vacancy, "duties": duty if from_listing else ""}
    inputs = dict(INPUTS, terms=["security controls"])
    fields = dict(FIELDS, role=duty, search=[["duties"]] if from_listing else [])
    report = {"collection": [], "rows": {"0": fields}, "next": None}
    expected = observations({"url": BOARD, "json": [item]}, report, inputs, {vacancy: duty})
    posting, = expected["jobs"]
    assert posting["terms"] == ["security controls"] and posting["role"] == duty
    inventory = {"jobs": {vacancy: dict(posting, response="sample")}, "unread": []}
    job = dict(title="Analyst", url=vacancy, matched_terms=["security controls"], description="Apply now")
    assert bool(compare(inventory, {"candidates": [job]})["omissions"]) == from_listing
    assert compare(inventory, {"candidates": [job]}, enriched=True)["omissions"]
    job["description"] = "Responsibilities: Maintain security controls."
    assert not compare(inventory, {"candidates": [job]}, enriched=True)["omissions"]
