from __future__ import annotations

import discover_jobs
from discover import helpers
from discover import http as discover_http
from discover.core import enrich_candidate_descriptions


def test_discover_lever_json_filters_and_deduplicates(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Example Lever",
        url="https://jobs.lever.co/example",
        discovery_mode="lever_json",
        last_checked=None,
        cadence_group="every_3_runs",
    )

    def fake_fetch_json(url: str, timeout_seconds: int):
        assert url == "https://api.lever.co/v0/postings/example?mode=json"
        assert timeout_seconds == 5
        return [
            {
                "text": "Security Engineer",
                "hostedUrl": "https://jobs.lever.co/example/security-engineer",
                "descriptionPlain": "Build security and applied cryptography systems.",
                "categories": {"team": "Engineering", "location": "Remote"},
            },
            {
                "text": "Security Engineer",
                "hostedUrl": "https://jobs.lever.co/example/security-engineer",
                "descriptionPlain": "Build protocol security systems.",
                "categories": {"team": "Engineering", "location": "Remote"},
            },
            {
                "text": "Product Marketing Manager",
                "hostedUrl": "https://jobs.lever.co/example/marketing",
                "descriptionPlain": "Campaign planning.",
                "categories": {"team": "Marketing", "location": "Remote"},
            },
        ]

    monkeypatch.setattr(discover_http, "fetch_json", fake_fetch_json)

    coverage = discover_jobs.discover_lever_json(source, ["security", "cryptography"], timeout_seconds=5)

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 3
    assert coverage.matched_jobs == 1
    candidate = coverage.candidates[0]
    assert candidate.title == "Security Engineer"
    assert candidate.url == "https://jobs.lever.co/example/security-engineer"
    assert candidate.location == "Remote"
    assert candidate.matched_terms == ["cryptography", "security"]
    assert candidate.notes == (
        "Description: Build security and applied cryptography systems.; "
        "Description: Build protocol security systems."
    )
    assert candidate.description == (
        "Build security and applied cryptography systems. "
        "Build protocol security systems."
    )
    assert candidate.description_truncated is False


def test_discover_lever_json_admits_configured_role_and_domain_terms(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Example Lever",
        url="https://jobs.lever.co/example",
        discovery_mode="lever_json",
        last_checked=None,
        cadence_group="every_3_runs",
    )

    monkeypatch.setattr(
        discover_http,
        "fetch_json",
        lambda url, timeout_seconds: [
            {
                "text": "Product Manager",
                "hostedUrl": "https://jobs.lever.co/example/product-manager",
                "descriptionPlain": "Own the roadmap and product strategy.",
                "categories": {"team": "Product", "location": "Remote"},
            },
            {
                "text": "Office Coordinator",
                "hostedUrl": "https://jobs.lever.co/example/office-coordinator",
                "descriptionPlain": "Support a team building applied cryptography systems.",
                "categories": {"team": "Operations", "location": "Remote"},
            },
            {
                "text": "Customer Support Associate",
                "hostedUrl": "https://jobs.lever.co/example/support",
                "descriptionPlain": "Help customers use the service.",
                "categories": {"team": "Support", "location": "Remote"},
            },
        ],
    )

    coverage = discover_jobs.discover_lever_json(
        source,
        ["product manager", "cryptography"],
        timeout_seconds=5,
    )

    assert {candidate.title for candidate in coverage.candidates} == {
        "Product Manager",
        "Office Coordinator",
    }
    by_title = {candidate.title: candidate for candidate in coverage.candidates}
    assert by_title["Product Manager"].matched_terms == ["product manager"]
    assert by_title["Office Coordinator"].matched_terms == ["cryptography"]


def test_lever_assembles_available_list_sections(monkeypatch, load_json_fixture):
    source = discover_jobs.SourceConfig(
        source="Example Lever",
        url="https://jobs.lever.co/example",
        discovery_mode="lever_json",
        last_checked=None,
        cadence_group="every_3_runs",
    )
    postings = load_json_fixture("sources/lever_json/structured-postings.json")
    requests = []
    parse_fragment = helpers.visible_text_from_html

    def fetch(url, timeout_seconds):
        requests.append((url, timeout_seconds))
        return postings

    def parse_with_legacy_declaration_handling(fragment):
        if fragment == "<![bogus]>":
            raise AssertionError("unknown status keyword in marked section")
        return parse_fragment(fragment)

    monkeypatch.setattr(discover_http, "fetch_json", fetch)
    monkeypatch.setattr(helpers, "visible_text_from_html", parse_with_legacy_declaration_handling)

    coverage = discover_jobs.discover_lever_json(source, ["security"], timeout_seconds=5)

    assert requests == [("https://api.lever.co/v0/postings/example?mode=json", 5)]
    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 3
    assert coverage.direct_job_pages_opened == 0
    assert [candidate.title for candidate in coverage.candidates] == ["Security Engineer", "Security Lead"]
    engineer, lead = coverage.candidates
    assert engineer.posting_id == "example-security-engineer"
    assert engineer.matched_terms == ["security"]
    assert engineer.notes == (
        "Description: Our team builds tools for observatories. The team works from Berlin twice a week."
    )
    assert engineer.description == (
        "Core Responsibilities: Maintain access controls. Improve logging & monitoring. "
        "YOU MUST HAVE: Experience reviewing access controls. "
        "Nice to have: Familiarity with observatory operations. "
        "Your first month: Pair with the observatory maintenance team. "
        "Regular travel to observatories. Our team builds tools for observatories. "
        "Benefits & Perks: Annual learning allowance. The team works from Berlin twice a week."
    )
    assert engineer.description_source == "listing_api"
    assert engineer.description_truncated is False
    assert lead.description == "Run the monitoring rotation. Work with the team in Berlin."
    assert lead.description_source == "listing_api"
    assert lead.description_truncated is False


def test_lever_preserves_duties_and_qualifications_with_long_overview(monkeypatch, load_json_fixture):
    source = discover_jobs.SourceConfig(
        source="Example Lever",
        url="https://jobs.lever.co/example",
        discovery_mode="lever_json",
        last_checked=None,
        cadence_group="every_3_runs",
    )
    engineer, *_ = load_json_fixture("sources/lever_json/structured-postings.json")
    engineer["descriptionPlain"] = " ".join([engineer["descriptionPlain"]] * 130)
    monkeypatch.setattr(discover_http, "fetch_json", lambda url, timeout_seconds: [engineer])

    coverage = discover_jobs.discover_lever_json(source, ["security"], timeout_seconds=5)

    candidate, = coverage.candidates
    assert "Core Responsibilities: Maintain access controls." in candidate.description
    assert "YOU MUST HAVE: Experience reviewing access controls." in candidate.description
    assert "Nice to have: Familiarity with observatory operations." in candidate.description
    assert "Your first month: Pair with the observatory maintenance team." in candidate.description
    assert "Our team builds tools for observatories." in candidate.description
    assert "Annual learning allowance." not in candidate.description
    assert len(candidate.description) <= 4000
    assert candidate.description_truncated is True


def test_lever_context_only_listing_keeps_detail_enrichment(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Example Lever",
        url="https://jobs.lever.co/example",
        discovery_mode="lever_json",
        last_checked=None,
        cadence_group="every_3_runs",
    )
    url = "https://jobs.lever.co/example/security-engineer"
    posting = {
        "text": "Security Engineer",
        "hostedUrl": url,
        "descriptionPlain": {},
        "lists": [{"text": "Benefits", "content": "<li>Annual learning allowance.</li>"}],
    }

    def fetch_detail(request_url, timeout_seconds):
        assert request_url == url
        return "<section><p>Review access control policies for observatory systems.</p></section>"

    monkeypatch.setattr(discover_http, "fetch_json", lambda url, timeout_seconds: [posting])
    monkeypatch.setattr(discover_http, "fetch_text", fetch_detail)

    coverage = discover_jobs.discover_lever_json(source, ["security"], timeout_seconds=5)
    enrich_candidate_descriptions(coverage, timeout_seconds=5)

    candidate, = coverage.candidates
    assert candidate.description == "Review access control policies for observatory systems."
    assert candidate.description_source == "html"


def test_lever_keeps_preferred_skills_after_long_responsibilities(monkeypatch, load_json_fixture):
    source = discover_jobs.SourceConfig("Example", "https://jobs.lever.co/example", "lever_json", None, "every_run")
    posting, *_ = load_json_fixture("sources/lever_json/structured-postings.json")
    posting["lists"] = [
        {"text": "Key Responsibilities", "content": "<li>Maintain observatory systems.</li>" * 200},
        {"text": "YOU MUST HAVE:", "content": "<li>Experience operating telescopes.</li>"},
        {"text": "WE VALUE:", "content": "<li>Knowledge of adaptive optics.</li>"},
    ]
    monkeypatch.setattr(discover_http, "fetch_json", lambda url, timeout_seconds: [posting])

    candidate, = discover_jobs.discover_lever_json(source, ["security"], timeout_seconds=5).candidates

    assert "Key Responsibilities: Maintain observatory systems." in candidate.description
    assert "YOU MUST HAVE: Experience operating telescopes." in candidate.description
    assert "WE VALUE: Knowledge of adaptive optics." in candidate.description
    assert candidate.description_truncated
