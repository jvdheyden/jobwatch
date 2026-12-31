from __future__ import annotations

from pathlib import Path

import pytest

import source_quality


def test_validate_source_coverage_flags_duplicate_and_missing_canary():
    source = {
        "source": "Example Source",
        "source_url": "https://jobs.example.com/search",
        "discovery_mode": "html",
        "enumerated_jobs": 2,
        "candidates": [
            {
                "employer": "Example Source",
                "title": "Security Engineer",
                "url": "https://jobs.example.com/jobs/123",
                "source_url": "https://jobs.example.com/search",
                "location": "Berlin",
                "notes": "Role note",
            },
            {
                "employer": "Example Source",
                "title": "Security Engineer",
                "url": "https://jobs.example.com/jobs/123",
                "source_url": "https://jobs.example.com/search",
                "location": "Berlin",
                "notes": "Role note",
            },
        ],
    }

    result = source_quality.validate_source_coverage(
        source,
        canary_title="Privacy Engineer",
        canary_url="https://jobs.example.com/jobs/999",
    )

    check_by_name = {check["name"]: check for check in result["checks"]}
    assert result["confidence"] == "failed"
    assert check_by_name["duplicate_jobs"]["status"] == "fail"
    assert check_by_name["canary_present"]["status"] == "fail"


def test_validate_source_coverage_allows_same_title_for_different_locations():
    source = {
        "source": "Example Source",
        "source_url": "https://jobs.example.com/search",
        "discovery_mode": "html",
        "enumerated_jobs": 2,
        "candidates": [
            {
                "employer": "Example Source",
                "title": "Research Engineer",
                "url": "https://jobs.example.com/jobs/berlin",
                "source_url": "https://jobs.example.com/search",
                "location": "Berlin",
                "description": "Tasks: Build applied cryptography prototypes for privacy-preserving systems. Profile: Python and MPC research background.",
            },
            {
                "employer": "Example Source",
                "title": "Research Engineer",
                "url": "https://jobs.example.com/jobs/cologne",
                "source_url": "https://jobs.example.com/search",
                "location": "Cologne",
                "description": "Tasks: Build applied cryptography prototypes for privacy-preserving systems. Profile: Python and MPC research background.",
            },
        ],
    }

    result = source_quality.validate_source_coverage(source, canary_title="", canary_url="")
    check_by_name = {check["name"]: check for check in result["checks"]}

    assert check_by_name["duplicate_jobs"]["status"] == "pass"
    assert result["confidence"] == "high"


def test_validate_source_coverage_rejects_browser_fallback_when_only_card_level_metadata_is_present():
    source = {
        "source": "Example Source",
        "source_url": "https://jobs.example.com/search",
        "discovery_mode": "browser",
        "enumerated_jobs": 1,
        "candidates": [
            {
                "employer": "Example Source",
                "title": "Privacy Engineer",
                "url": "https://jobs.example.com/jobs/123",
                "source_url": "https://jobs.example.com/search",
                "location": "Menlo Park, CA",
                "notes": "Meta browser search q='privacy' page=1",
            }
        ],
    }

    result = source_quality.validate_source_coverage(
        source,
        canary_title="Privacy Engineer",
        canary_url="https://jobs.example.com/jobs/123",
        raw_text_fetcher=lambda _url, _timeout: "<html><body>Privacy Engineer</body></html>",
    )

    check_by_name = {check["name"]: check for check in result["checks"]}
    assert check_by_name["detail_depth"]["status"] == "warn"
    assert check_by_name["browser_fallback_quality"]["status"] == "fail"
    assert result["confidence"] == "failed"


def test_validate_source_coverage_fails_when_raw_pages_show_dropped_detail():
    source = {
        "source": "Example Source",
        "source_url": "https://jobs.example.com/search",
        "discovery_mode": "browser",
        "enumerated_jobs": 1,
        "candidates": [
            {
                "employer": "Example Source",
                "title": "Privacy Engineer",
                "url": "https://jobs.example.com/jobs/123",
                "source_url": "https://jobs.example.com/search",
                "location": "Menlo Park, CA",
                "notes": "Meta browser search q='privacy' page=1",
            }
        ],
    }

    result = source_quality.validate_source_coverage(
        source,
        canary_title="Privacy Engineer",
        canary_url="https://jobs.example.com/jobs/123",
        raw_text_fetcher=lambda _url, _timeout: """
        <html><body>
        <h2>Responsibilities</h2>
        <p>Build privacy-preserving systems.</p>
        <h2>Minimum Qualifications</h2>
        <p>Experience with applied cryptography.</p>
        </body></html>
        """,
    )

    check_by_name = {check["name"]: check for check in result["checks"]}
    assert check_by_name["detail_depth"]["status"] == "fail"
    assert result["confidence"] == "failed"
    [evidence] = result["description_coverage"]["evidence"]
    assert evidence["role_text_source"] == "official posting"
    assert "build privacy-preserving systems" in evidence["role_text_excerpt"]


def _feed_source(description: str) -> dict:
    # Mirrors a feed provider (e.g. kula_rss) that stores the posting body in
    # `description` and keeps provenance-only notes.
    return {
        "source": "Nothing",
        "source_url": "https://careers.kula.ai/nothing",
        "discovery_mode": "kula_rss",
        "enumerated_jobs": 19,
        "candidates": [
            {
                "employer": "Nothing",
                "title": "Product Manager, Subscription Products",
                "url": "https://careers.kula.ai/nothing/59045",
                "source_url": "https://careers.kula.ai/nothing",
                "location": "London, England, United Kingdom",
                "notes": "Enumerated through Kula job feed; Department: Labs",
                "description": description,
            }
        ],
    }


DETAIL_PAGE = "<h3>What you'll do</h3><p>Own subscription pricing.</p><h3>Requirements</h3><p>5+ years in product.</p>"


def test_validate_source_coverage_counts_a_description_with_detail_sections():
    result = source_quality.validate_source_coverage(
        _feed_source("About Nothing. What you'll do: own subscription pricing. Requirements: 5+ years in product."),
        raw_text_fetcher=lambda _url, _timeout: DETAIL_PAGE,
    )

    check_by_name = {check["name"]: check for check in result["checks"]}
    assert check_by_name["detail_depth"]["status"] == "pass"


@pytest.mark.parametrize(
    "description",
    [
        "Careers Product Design Diversity, Equity & Inclusion Compensation calculator Contact",
        "About us. We offer a competitive salary and equity, plus flexible hours.",
    ],
    ids=["dei-navigation", "benefits-boilerplate"],
)
def test_validate_source_coverage_does_not_count_compensation_only_descriptions(description):
    result = source_quality.validate_source_coverage(
        _feed_source(description),
        raw_text_fetcher=lambda _url, _timeout: DETAIL_PAGE,
    )

    check_by_name = {check["name"]: check for check in result["checks"]}
    assert check_by_name["detail_depth"]["status"] == "fail"


@pytest.mark.parametrize("apostrophe", ["'", "\u2019", "\u2018", "\u02bc"])
def test_validate_source_coverage_counts_description_with_apostrophe_sections(apostrophe):
    result = source_quality.validate_source_coverage(
        _feed_source(f"About Nothing. What you{apostrophe}ll do: own subscription pricing."),
        raw_text_fetcher=lambda *_: pytest.fail("Stored detail should not need a refetch"),
    )

    check_by_name = {check["name"]: check for check in result["checks"]}
    assert check_by_name["detail_depth"]["status"] == "pass"


@pytest.mark.parametrize(
    "description",
    [
        "Requirements: five years in product.",
        "About Nothing. Responsibilities: own subscription pricing.",
        "Qualifications: experience with product launches.",
        "About Nothing. What you’ll do: own subscription pricing.",
        "About Nothing. What you'll need: five years in product.",
        "About Nothing. Minimum qualifications include product experience.",
        "Ihre Aufgaben: Produktentwicklung begleiten.",
        "Anforderungen: Erfahrung in der Produktentwicklung.",
        "You'll assess new designs for privacy and prototype safer alternatives.",
        "Develop firmware for secure network equipment.",
        "Sie entwickeln sichere Netzwerke für öffentliche Einrichtungen.",
        "Experience with public-key infrastructure.",
        "Qualifications: Doctorate in computer science and experience implementing secure...",
    ],
)
def test_validate_source_coverage_accepts_description_role_context(description):
    result = source_quality.validate_source_coverage(
        _feed_source(description),
        raw_text_fetcher=lambda *_: pytest.fail("Stored detail should not need a refetch"),
    )

    assert result["confidence"] == "high"


@pytest.mark.parametrize(
    "description",
    [
        "Security Policy. We comply with applicable security requirements to protect customer data.",
        "Security requirements: protect customer data.",
        "We take responsibility for protecting customer data.",
        "Our security responsibilities include protecting customer data.",
        "Professional qualifications of our security auditors are verified annually.",
        "About Nothing Requirements five years in product.",
    ],
)
def test_validate_source_coverage_reviews_ambiguous_description_keywords(description):
    source = _feed_source(description)
    result = source_quality.validate_source_coverage(
        source,
        raw_text_fetcher=lambda *_: pytest.fail("Ambiguous stored detail should not need a refetch"),
    )

    assert result["confidence"] == "low"
    assert not any(check["status"] == "fail" for check in result["checks"])
    # The reviewer should decide whether this is a job, not receive a false
    # missing-detail ticket when the body is already stored.
    assert source_quality.build_integration_ticket(
        "test", source, result, {"status": "completed", "defects": []}, canary_title="", canary_url=""
    ) is None


@pytest.mark.parametrize("discovery_mode", ["html", "browser"])
@pytest.mark.parametrize("include_real_job", [False, True])
def test_ambiguous_description_requires_review_even_with_other_job_detail(discovery_mode, include_real_job):
    source = _feed_source("We comply with security requirements to protect customer data.")
    source["discovery_mode"] = discovery_mode
    source["status"] = "complete"
    if include_real_job:
        real_job = _feed_source("What you’ll do: build secure software.")["candidates"][0]
        real_job.update(title="Security Engineer", url="https://careers.kula.ai/nothing/123")
        source["candidates"].append(real_job)

    result = source_quality.validate_source_coverage(source)

    assert result["confidence"] == "low"
    assert not any(check["status"] == "fail" for check in result["checks"])


@pytest.mark.parametrize("detail_field", ["tasks", "notes"])
def test_description_ambiguity_is_not_resolved_by_other_candidate_fields(detail_field):
    source = _feed_source("We comply with security requirements to protect customer data.")
    source["candidates"][0][detail_field] = "Responsibilities: build secure software."

    result = source_quality.validate_source_coverage(source)
    assert result["confidence"] == "low"
    detail = result["description_coverage"]
    assert detail["ambiguous"] == 1
    assert detail["usable"] == 0
    assert detail["ambiguous_urls"] == [source["candidates"][0]["url"]]


def test_validate_source_coverage_still_fails_a_description_without_detail_sections():
    result = source_quality.validate_source_coverage(
        _feed_source("About Nothing. We build technology that feels exciting again."),
        raw_text_fetcher=lambda _url, _timeout: DETAIL_PAGE,
    )

    check_by_name = {check["name"]: check for check in result["checks"]}
    assert check_by_name["detail_depth"]["status"] == "fail"


def test_build_integration_ticket_prefers_blocking_deterministic_failure():
    source = {
        "source": "Example Source",
        "discovery_mode": "html",
    }
    deterministic = {
        "confidence": "failed",
        "checks": [
            {
                "name": "listing_kind",
                "status": "fail",
                "severity": "blocking",
                "details": "All surfaced candidates look like navigation or non-job content.",
            }
        ],
        "warnings": [],
    }
    reviewer = {
        "status": "completed",
        "defects": [
            {
                "type": "navigation_noise",
                "severity": "blocking",
                "observed": "The extracted titles are category links.",
                "integration_hint": "Parse job cards instead of footer links.",
            }
        ],
    }

    ticket = source_quality.build_integration_ticket(
        "public_service",
        source,
        deterministic,
        reviewer,
        canary_title="Canary Role",
        canary_url="https://example.com/jobs/1",
    )

    assert ticket is not None
    assert ticket["summary"] == "All surfaced candidates look like navigation or non-job content."
    assert ticket["defect_types"] == ["listing_kind"]
    assert ticket["failure_mode"] == "candidate_noise"
    assert ticket["primary_evidence"][0] == "listing_kind: All surfaced candidates look like navigation or non-job content."
    assert ticket["target_outcome"].startswith("Fresh discovery artifact removes implausible candidates")
    assert ticket["suggested_strategy"] == "dedicated_provider_logic"
    assert ticket["test_hint"] == ""
    assert ticket["likely_file"] == "scripts/discover/sources/generic_html.py"


def test_build_integration_ticket_maps_reviewer_only_other_noise_to_candidate_noise():
    source = {
        "source": "IBM Research",
        "discovery_mode": "ibm_api",
    }
    deterministic = {
        "confidence": "low",
        "checks": [],
        "warnings": [],
    }
    reviewer = {
        "status": "completed",
        "defects": [
            {
                "type": "other",
                "severity": "major",
                "observed": "Quantum hardware role is not plausibly aligned with the postdoc cryptography track terms.",
                "integration_hint": "",
            },
            {
                "type": "other",
                "severity": "major",
                "observed": "Intern role is not a postdoctoral/research role aligned with the target track.",
                "integration_hint": "",
            },
        ],
    }

    ticket = source_quality.build_integration_ticket(
        "postdoc_crypto",
        source,
        deterministic,
        reviewer,
        canary_title="Postdoctoral IT Research Scientist - IBM Research South Africa",
        canary_url="https://careers.ibm.com/careers/JobDetail?jobId=107245",
    )

    assert ticket is not None
    assert ticket["failure_mode"] == "candidate_noise"
    assert ticket["suggested_strategy"] == "dedicated_provider_logic"
    assert ticket["test_hint"] == "tests/integration/test_discover_followup_sources.py"
    assert any("not plausibly aligned" in evidence for evidence in ticket["primary_evidence"])
    assert "Preserve the canary" in ticket["target_outcome"]


def test_build_integration_ticket_suggests_config_url_correction():
    source = {
        "source": "Vonovia",
        "source_url": "https://www.vonovia.de/karriere",
        "discovery_mode": "html",
        "candidates": [
            {"url": "https://karriere.vonovia.de/job/example-1"},
            {"url": "https://karriere.vonovia.de/job/example-2"},
            {"url": "https://karriere.vonovia.de/job/example-3"},
        ]
    }
    deterministic = {
        "confidence": "failed",
        "checks": [
            {
                "name": "url_allowlist",
                "status": "fail",
                "severity": "major",
                "details": "URLs do not match the allowlist.",
            }
        ],
        "warnings": [],
    }
    reviewer = {}

    ticket = source_quality.build_integration_ticket(
        "test_track",
        source,
        deterministic,
        reviewer,
        canary_title="",
        canary_url="",
    )

    assert ticket is not None
    assert ticket["failure_mode"] == "bad_url"
    assert ticket["suggested_strategy"] == "config_url_correction"
    assert ticket["config_suggestion"]["source_url"] == "https://karriere.vonovia.de"
    assert ticket["config_suggestion"]["reason"] == "Candidate URLs indicate the official ATS/listing root."


def test_build_integration_ticket_url_correction_uses_winning_candidate_domain():
    source = {
        "source": "Vonovia",
        "source_url": "https://www.vonovia.com/karriere/",
        "discovery_mode": "html",
        "candidates": [
            {"url": "https://ir-api.eqs.com/media/document/file.pdf"},
            {"url": "https://jobs.vonovia.de/Vonovia"},
            {"url": "https://jobs.vonovia.de/Vonovia?currentPage=1&pageSize=12"},
        ],
    }
    deterministic = {
        "confidence": "failed",
        "checks": [
            {
                "name": "url_allowlist",
                "status": "fail",
                "severity": "blocking",
                "details": "URLs do not match the allowlist.",
            }
        ],
        "warnings": [],
    }

    ticket = source_quality.build_integration_ticket(
        "test_track",
        source,
        deterministic,
        {"status": "completed", "defects": []},
        canary_title="",
        canary_url="",
    )

    assert ticket is not None
    assert ticket["suggested_strategy"] == "config_url_correction"
    assert ticket["config_suggestion"]["source_url"] == "https://jobs.vonovia.de/Vonovia"


def test_build_integration_ticket_distinguishes_config_native_filters_for_high_volume():
    source = {
        "source": "Example Browser",
        "source_url": "https://jobs.example.com/search",
        "discovery_mode": "browser",
        "status": "complete",
        "search_terms_tried": ["security"],
        "enumerated_jobs": 250,
        "matched_jobs": 80,
        "result_pages_scanned": "page=1",
        "direct_job_pages_opened": 1,
        "candidates": [
            {
                "employer": "Example",
                "title": f"Role {index}",
                "url": f"https://jobs.example.com/jobs/{index}",
                "source_url": "https://jobs.example.com/search",
                "location": "Berlin",
                "description": "Tasks: Build applied privacy systems. Profile: security engineering.",
            }
            for index in range(source_quality.HIGH_VOLUME_CANDIDATE_THRESHOLD + 1)
        ],
    }
    deterministic = source_quality.validate_source_coverage(source)

    ticket = source_quality.build_integration_ticket(
        "demo",
        source,
        deterministic,
        {"status": "skipped", "defects": []},
        canary_title="",
        canary_url="",
    )

    assert ticket is not None
    assert ticket["failing_checks"] == ["result_volume"]
    assert ticket["suggested_strategy"] == "config_native_filters"
    assert ticket["candidate_counts"]["candidates"] == source_quality.HIGH_VOLUME_CANDIDATE_THRESHOLD + 1


def test_validate_source_coverage_allows_broad_api_enumeration_when_matches_are_filtered():
    source = {
        "source": "Example Lever",
        "source_url": "https://jobs.lever.co/example",
        "discovery_mode": "lever_json",
        "status": "complete",
        "search_terms_tried": ["security engineer"],
        "enumerated_jobs": source_quality.HIGH_VOLUME_CANDIDATE_THRESHOLD * 4,
        "matched_jobs": 2,
        "result_pages_scanned": "local_filter=1",
        "direct_job_pages_opened": 0,
        "candidates": [
            {
                "employer": "Example Lever",
                "title": "Security Engineer",
                "url": "https://jobs.lever.co/example/security-engineer-berlin",
                "source_url": "https://jobs.lever.co/example",
                "location": "Berlin",
                "description": "Responsibilities include building security review automation. Qualifications include Python and applied security experience.",
            },
            {
                "employer": "Example Lever",
                "title": "Security Engineer",
                "url": "https://jobs.lever.co/example/security-engineer-london",
                "source_url": "https://jobs.lever.co/example",
                "location": "London",
                "description": "Responsibilities include hardening production systems. Qualifications include infrastructure security experience.",
            },
        ],
    }

    deterministic = source_quality.validate_source_coverage(source)
    check_by_name = {check["name"]: check for check in deterministic["checks"]}

    assert check_by_name["result_volume"]["status"] == "pass"
    assert deterministic["confidence"] == "high"
    assert source_quality.build_integration_ticket(
        "demo",
        source,
        deterministic,
        {"status": "skipped", "defects": []},
        canary_title="",
        canary_url="",
    ) is None


def test_build_integration_ticket_distinguishes_provider_filter_support_when_filters_exist():
    source = {
        "source": "Example Browser",
        "source_url": "https://jobs.example.com/search",
        "discovery_mode": "browser",
        "status": "complete",
        "search_terms_tried": ["security"],
        "filters": {"location": ["Berlin, Germany"]},
        "enumerated_jobs": 250,
        "matched_jobs": 80,
        "result_pages_scanned": "page=1",
        "direct_job_pages_opened": 1,
        "candidates": [
            {
                "employer": "Example",
                "title": f"Role {index}",
                "url": f"https://jobs.example.com/jobs/{index}",
                "source_url": "https://jobs.example.com/search",
                "location": "Berlin",
                "description": "Tasks: Build applied privacy systems. Profile: security engineering.",
            }
            for index in range(source_quality.HIGH_VOLUME_CANDIDATE_THRESHOLD + 1)
        ],
    }
    deterministic = source_quality.validate_source_coverage(source)

    ticket = source_quality.build_integration_ticket(
        "demo",
        source,
        deterministic,
        {"status": "skipped", "defects": []},
        canary_title="",
        canary_url="",
    )

    assert ticket is not None
    assert ticket["suggested_strategy"] == "provider_filter_support"
    assert ticket["configured_filters"] == {"location": ["Berlin, Germany"]}


def test_build_reviewer_context_shares_all_candidates_when_under_cap():
    source = {
        "source": "Example Source",
        "source_url": "https://jobs.example.com/search",
        "discovery_mode": "html",
        "status": "complete",
        "search_terms_tried": ["security"],
        "candidates": [
            {
                "employer": "Example Source",
                "title": f"Role {index}",
                "url": f"https://jobs.example.com/jobs/{index}",
                "source_url": "https://jobs.example.com/search",
                "location": "Berlin",
                "notes": f"Tasks: Example role {index}.",
            }
            for index in range(3)
        ],
    }

    context = source_quality._build_reviewer_context(
        Path("artifacts/discovery/public_service/2026-04-02.json"),
        source,
        canary_title="",
        canary_url="",
        timeout_seconds=5,
        raw_text_fetcher=lambda url, _timeout: f"<html><body>{url}</body></html>",
    )

    assert context["source"]["candidate_count_total"] == 3
    assert context["source"]["candidate_count_shared"] == 3
    assert context["source"]["candidate_context_truncated"] is False
    assert [candidate["title"] for candidate in context["source"]["candidates"]] == ["Role 0", "Role 1", "Role 2"]
    assert [sample["url"] for sample in context["raw_samples"]] == [
        "https://jobs.example.com/jobs/0",
        "https://jobs.example.com/jobs/1",
        "https://jobs.example.com/jobs/2",
    ]


def test_build_reviewer_context_caps_candidates_and_marks_truncation():
    source = {
        "source": "Example Source",
        "source_url": "https://jobs.example.com/search",
        "discovery_mode": "html",
        "status": "complete",
        "search_terms_tried": ["security"],
        "candidates": [
            {
                "employer": "Example Source",
                "title": f"Role {index}",
                "url": f"https://jobs.example.com/jobs/{index}",
                "source_url": "https://jobs.example.com/search",
                "location": "Berlin",
                "notes": f"Tasks: Example role {index}.",
            }
            for index in range(source_quality.REVIEWER_MAX_CANDIDATES + 2)
        ],
    }

    context = source_quality._build_reviewer_context(
        Path("artifacts/discovery/public_service/2026-04-02.json"),
        source,
        canary_title="",
        canary_url="",
        timeout_seconds=5,
        raw_text_fetcher=lambda url, _timeout: f"<html><body>{url}</body></html>",
    )

    assert context["source"]["candidate_count_total"] == source_quality.REVIEWER_MAX_CANDIDATES + 2
    assert context["source"]["candidate_count_shared"] == source_quality.REVIEWER_MAX_CANDIDATES
    assert context["source"]["candidate_context_truncated"] is True
    assert [candidate["title"] for candidate in context["source"]["candidates"]] == [
        f"Role {index}" for index in range(source_quality.REVIEWER_MAX_CANDIDATES)
    ]


def test_build_reviewer_context_includes_canary_candidate_outside_cap():
    canary_index = source_quality.REVIEWER_MAX_CANDIDATES + 1
    source = {
        "source": "Example Source",
        "source_url": "https://jobs.example.com/search",
        "discovery_mode": "html",
        "status": "complete",
        "search_terms_tried": ["security"],
        "candidates": [
            {
                "employer": "Example Source",
                "title": f"Role {index}",
                "url": f"https://jobs.example.com/jobs/{index}",
                "source_url": "https://jobs.example.com/search",
                "location": "Berlin",
                "notes": f"Tasks: Example role {index}.",
            }
            for index in range(source_quality.REVIEWER_MAX_CANDIDATES + 2)
        ],
    }

    context = source_quality._build_reviewer_context(
        Path("artifacts/discovery/public_service/2026-04-02.json"),
        source,
        canary_title=f"Role {canary_index}",
        canary_url=f"https://jobs.example.com/jobs/{canary_index}",
        timeout_seconds=5,
        raw_text_fetcher=lambda url, _timeout: f"<html><body>{url}</body></html>",
    )

    titles = [candidate["title"] for candidate in context["source"]["candidates"]]
    raw_sample_urls = [sample["url"] for sample in context["raw_samples"]]

    assert len(titles) == source_quality.REVIEWER_MAX_CANDIDATES
    assert f"Role {canary_index}" in titles
    assert f"Role {source_quality.REVIEWER_MAX_CANDIDATES - 1}" not in titles
    assert raw_sample_urls[0] == f"https://jobs.example.com/jobs/{canary_index}"


@pytest.mark.parametrize(
    ("provider", "expected_args"),
    [
        ("codex", ["--search", "-a", "never", "exec", "-m", "gpt-6.3-astra",
                   "-c", 'model_reasoning_effort="high"', "-C", "/tmp/jobwatch", "-s", "read-only", "-"]),
        ("claude", ["-p", "--no-session-persistence", "--model", "opus", "--effort", "high",
                    "--output-format", "text", "--permission-mode", "acceptEdits",
                    "--allowedTools", "Read,Glob,Grep,LS"]),
        ("gemini", ["--skip-trust", "--model", "pro", "--output-format", "text"]),
    ],
)
def test_reviewer_invocation_preserves_permissions_and_validates_defects(monkeypatch, capsys, provider, expected_args):
    source = {
        "source": "Example Source",
        "source_url": "https://jobs.example.com/search",
        "discovery_mode": "html",
        "status": "complete",
        "search_terms_tried": ["security"],
        "candidates": [],
    }

    monkeypatch.setattr(
        source_quality,
        "_build_reviewer_context",
        lambda *_args, **_kwargs: {
            "source": {"source": "Example Source", "candidates": []},
            "canary": {"title": "", "url": ""},
            "raw_samples": [],
        },
    )

    class Completed:
        returncode = 0
        stdout = """
{"defects":[
  {"type":"canary_missing","severity":"blocking","message":"ignore this"},
  {"type":"partial_description","severity":"major","message":"No descriptive notes were extracted.","path":"raw_samples"},
  {"type":"duplication","severity":"major","message":"A posting was repeated."}
]}
"""
        stderr = ""

    def fake_reviewer(command, **kwargs):
        assert command[1:] == expected_args
        return Completed()

    monkeypatch.setattr(source_quality.subprocess, "run", fake_reviewer)

    reviewer = source_quality.review_source_with_llm(
        Path("/tmp/jobwatch"),
        Path("artifacts/discovery/public_service/2026-04-02.json"),
        source,
        canary_title="",
        canary_url="",
        reviewer_bin=Path("/bin/bash"),
        timeout_seconds=5,
        provider=provider,
    )

    assert reviewer["status"] == "completed"
    assert "tier=frontier-latest" in capsys.readouterr().err
    assert reviewer["defects"] == [
        {
            "type": "duplication",
            "severity": "major",
            "source": "Example Source",
            "candidate_url": "",
            "canary_title": "",
            "observed": "A posting was repeated.",
            "expected": "",
            "integration_hint": "",
            "repro_step": "",
        }
    ]


def _navigation_only_html_source() -> dict:
    # Mirrors a JavaScript-rendered Pinpoint board scanned in generic html mode:
    # every page link is counted as enumerated, but none is a posting.
    return {
        "source": "inMusic",
        "source_url": "https://inmusicbrands.pinpointhq.com/",
        "discovery_mode": "html",
        "status": "complete",
        "search_terms_tried": ["product manager"],
        "enumerated_jobs": 13,
        "matched_jobs": 0,
        "candidates": [],
    }


def test_validate_source_coverage_does_not_trust_html_link_count_without_candidates():
    result = source_quality.validate_source_coverage(_navigation_only_html_source())

    check = next(check for check in result["checks"] if check["name"] == "artifact_nonempty")
    assert check["status"] == "warn"
    assert result["confidence"] == "low"


def test_validate_source_coverage_keeps_trusting_api_enumeration_without_candidates():
    source = _navigation_only_html_source() | {"discovery_mode": "pinpoint_api"}

    result = source_quality.validate_source_coverage(source)

    check = next(check for check in result["checks"] if check["name"] == "artifact_nonempty")
    assert check["status"] == "pass"


def _listing_context(source: dict, html: str, *, canary_url: str = "") -> tuple[dict, list[str]]:
    fetched: list[str] = []

    def fetch(url: str, _timeout: int) -> str:
        fetched.append(url)
        return html if url == source["source_url"] else "<p>Canary posting page</p>"

    context = source_quality._build_reviewer_context(
        Path("artifacts/discovery/music_audio_pm/2026-10-10.json"),
        source,
        canary_title="",
        canary_url=canary_url,
        timeout_seconds=5,
        raw_text_fetcher=fetch,
    )
    return context, fetched


def test_build_reviewer_context_samples_listing_page_without_scripts_when_no_candidates():
    html = (
        "<html><head><script>window.app = {big: 'bundle'}</script></head><body>"
        '<a href="#main">Skip</a><a href="/register-your-interest/new">Join <b>us</b></a>'
        '<a href="/register-your-interest/new">Again</a></body></html>'
    )

    context, fetched = _listing_context(_navigation_only_html_source(), html)

    assert fetched == ["https://inmusicbrands.pinpointhq.com/"]
    assert context["source"]["enumerated_jobs"] == 13
    assert context["raw_samples"] == [
        {
            "kind": "listing_page",
            "url": "https://inmusicbrands.pinpointhq.com/",
            "raw_text": "Skip Join us Again",
            "text_truncated": False,
            "links": ["Join us -> /register-your-interest/new"],
            "links_total": 1,
            "links_truncated": False,
        }
    ]


def test_listing_sample_keeps_links_that_discovery_parses():
    html = (
        '<a href = "/jobs/accountant">Accountant</a>'
        "<a href=/jobs/designer>Designer</a>"
        "<a href='/jobs/editor?a=1&amp;b=2'>Editor</a>"
    )

    context, _ = _listing_context(_navigation_only_html_source(), html)

    assert context["raw_samples"][0]["links"] == [
        "Accountant -> /jobs/accountant",
        "Designer -> /jobs/designer",
        "Editor -> /jobs/editor?a=1&b=2",
    ]


def test_listing_sample_reaches_a_posting_after_many_navigation_links():
    # The maintainer's repro: cookie text, 120 navigation links, then one posting.
    navigation = "".join(f'<a href="/nav/{index}">Nav {index}</a>' for index in range(120))
    html = f"<p>{'We use cookies. ' * 600}</p>{navigation}<a href=\"/jobs/accountant\">Accountant</a>"

    context, _ = _listing_context(_navigation_only_html_source() | {"enumerated_jobs": 121}, html)

    [sample] = context["raw_samples"]
    assert sample["text_truncated"] is True
    assert sample["links_total"] == 121
    assert sample["links_truncated"] is False
    assert sample["links"][-1] == "Accountant -> /jobs/accountant"


def test_listing_sample_reports_when_links_are_cut():
    html = "".join(f'<a href="/nav/{index}">Nav {index}</a>' for index in range(source_quality.LISTING_SAMPLE_MAX_LINKS + 5))

    context, _ = _listing_context(_navigation_only_html_source(), html)

    [sample] = context["raw_samples"]
    assert len(sample["links"]) == source_quality.LISTING_SAMPLE_MAX_LINKS
    assert sample["links_total"] == source_quality.LISTING_SAMPLE_MAX_LINKS + 5
    assert sample["links_truncated"] is True


def test_build_reviewer_context_does_not_sample_listing_page_for_api_sources():
    source = _navigation_only_html_source() | {"discovery_mode": "pinpoint_api"}

    context, fetched = _listing_context(source, "<a href='/x'>x</a>")

    assert fetched == []
    assert context["raw_samples"] == []


def test_build_reviewer_context_samples_listing_page_alongside_canary():
    context, _ = _listing_context(
        _navigation_only_html_source(),
        "<a href='/register'>Register</a>",
        canary_url="https://inmusicbrands.pinpointhq.com/postings/123",
    )

    assert [sample["kind"] for sample in context["raw_samples"]] == ["listing_page", "canary"]


def test_build_integration_ticket_routes_reviewer_no_postings_to_provider_logic():
    deterministic = source_quality.validate_source_coverage(_navigation_only_html_source())
    reviewer = {
        "status": "completed",
        "defects": [
            {
                "type": "no_postings",
                "severity": "blocking",
                "observed": "Listing page shows only navigation and a register-your-interest link; jobs render client-side.",
            }
        ],
    }

    ticket = source_quality.build_integration_ticket(
        "music_audio_pm",
        _navigation_only_html_source(),
        deterministic,
        reviewer,
        canary_title="",
        canary_url="",
    )

    assert ticket is not None
    assert ticket["failure_mode"] == "no_postings"
    assert ticket["suggested_strategy"] == "dedicated_provider_logic"
    assert "real postings" in ticket["target_outcome"]


def test_build_integration_ticket_routes_no_postings_ahead_of_missing_canary():
    source = _navigation_only_html_source()
    canary_title = "Product Manager, Instruments"
    canary_url = "https://inmusicbrands.pinpointhq.com/postings/123"
    deterministic = source_quality.validate_source_coverage(source, canary_title=canary_title, canary_url=canary_url)
    assert [check["name"] for check in deterministic["checks"] if check["status"] == "fail"] == ["canary_present"]
    reviewer = {
        "status": "completed",
        "defects": [
            {
                "type": "no_postings",
                "severity": "blocking",
                "observed": "Listing page shows only navigation; jobs render client-side.",
            }
        ],
    }

    ticket = source_quality.build_integration_ticket(
        "music_audio_pm", source, deterministic, reviewer, canary_title=canary_title, canary_url=canary_url
    )

    assert ticket is not None
    assert ticket["failure_mode"] == "no_postings"
    assert ticket["suggested_strategy"] == "dedicated_provider_logic"
    assert ticket["summary"] == "Listing page shows only navigation; jobs render client-side."
    assert ticket["failing_checks"] == ["canary_present"]
    assert "canary is present" in ticket["success_condition"]


def test_build_integration_ticket_keeps_missing_canary_routing_without_no_postings():
    source = _navigation_only_html_source()
    canary_url = "https://inmusicbrands.pinpointhq.com/postings/123"
    deterministic = source_quality.validate_source_coverage(source, canary_title="PM", canary_url=canary_url)

    ticket = source_quality.build_integration_ticket(
        "music_audio_pm", source, deterministic, {"status": "completed", "defects": []}, canary_title="PM", canary_url=canary_url
    )

    assert ticket is not None
    assert ticket["failure_mode"] == "missing_canary"
    assert ticket["suggested_strategy"] == "config_terms_append"


def test_build_integration_ticket_routes_no_postings_ahead_of_navigation_link_volume():
    # The maintainer's repro: 121 navigation links counted as enumerated, no candidates.
    source = _navigation_only_html_source() | {"enumerated_jobs": 121}
    canary_url = "https://inmusicbrands.pinpointhq.com/postings/123"
    deterministic = source_quality.validate_source_coverage(source, canary_title="PM", canary_url=canary_url)
    assert {check["name"] for check in deterministic["checks"] if check["status"] == "fail"} == {
        "canary_present",
        "result_volume",
    }
    reviewer = {
        "status": "completed",
        "defects": [{"type": "no_postings", "severity": "blocking", "observed": "Only navigation links."}],
    }

    ticket = source_quality.build_integration_ticket(
        "music_audio_pm", source, deterministic, reviewer, canary_title="PM", canary_url=canary_url
    )

    assert ticket is not None
    assert ticket["failure_mode"] == "no_postings"
    assert ticket["suggested_strategy"] == "dedicated_provider_logic"
    assert set(ticket["failing_checks"]) == {"canary_present", "result_volume"}


def test_build_integration_ticket_keeps_volume_routing_without_no_postings():
    source = _navigation_only_html_source() | {"enumerated_jobs": 121}
    deterministic = source_quality.validate_source_coverage(source)

    ticket = source_quality.build_integration_ticket(
        "music_audio_pm", source, deterministic, {"status": "completed", "defects": []}, canary_title="", canary_url=""
    )

    assert ticket is not None
    assert ticket["failure_mode"] == "candidate_noise"
    assert ticket["suggested_strategy"] == "config_native_filters"


@pytest.mark.parametrize("description", [
    "", "Please log in to view this posting.", "Responsibilities: Qualifications: Deadline: 2027-01-29",
    "Responsibilities. Requirements. Our benefits include paid leave and healthcare.",
    "Careers Departments Locations Menu Apply Now",
])
def test_unavailable_posting_with_no_role_evidence_warns_without_detail_defect(description):
    source = _feed_source(description)
    source["candidates"][0]["notes"] = "Deadline: 29.01.2027; Requirements: unknown"
    fetched = []

    def unavailable(url, _timeout):
        fetched.append(url)
        raise OSError("page unavailable")

    result = source_quality.validate_source_coverage(source, raw_text_fetcher=unavailable)
    detail = result["description_coverage"]
    assert (detail["usable"], detail["missing"], detail["ambiguous"]) == (0, 1, 0)
    assert result["confidence"] == "low"
    assert detail["sampled_pages_unavailable"] == len(fetched) == 1
    assert not detail["evidence"]


def test_missing_legacy_body_can_point_to_structured_role_evidence():
    source = _feed_source("")
    [candidate] = source["candidates"]
    del candidate["description"]
    candidate["qualifications"] = ["Experience building production databases"]
    result = source_quality.validate_source_coverage(source)
    ticket = source_quality.build_integration_ticket(
        "test", source, result, {"status": "skipped"}, canary_title="", canary_url="",
    )
    assert ticket["needs_fresh_discovery"]
    assert ticket["description_evidence"][0]["role_text_source"] == "qualifications"


def test_zero_candidates_offer_no_description_coverage_even_with_floor():
    source = _feed_source("")
    source["candidates"] = []
    result = source_quality.validate_source_coverage(source, minimum_detail_fraction=1)
    checks = {check["name"]: check["status"] for check in result["checks"]}
    assert checks["detail_depth"] == checks["detail_coverage"] == "skip"
    assert result["description_coverage"]["fraction"] is None
    assert result["confidence"] == "high"


def test_missing_page_sampling_is_bounded_even_on_fetch_failures():
    source = _feed_source("")
    prototype = source["candidates"][0]
    source["candidates"] = [
        {**prototype, "title": f"Engineer {index}", "url": f"https://careers.kula.ai/jobs/{index}"}
        for index in range(8)
    ]

    def unavailable(*_):
        raise OSError("page unavailable")

    result = source_quality.validate_source_coverage(source, raw_text_fetcher=unavailable)
    assert result["description_coverage"]["sampled_pages_unavailable"] == 3
    assert result["description_coverage"]["missing"] == 8


@pytest.mark.parametrize(
    "opening,notes",
    [
        ("", "Tasks: Coordinate security reviews with the engineering team."),
        (
            "About Example. ",
            "Description: The role includes direct ownership of the authorization process...",
        ),
    ],
    ids=["unrecognized-role-prose", "excerpt-already-in-saved-body"],
)
def test_uncertain_saved_prose_is_reviewed_without_an_omission(opening, notes):
    source = _feed_source(
        opening + "The role includes direct ownership of the authorization process. "
        "What you need. Paid time off is offered to all employees."
    )
    [candidate] = source["candidates"]
    candidate["notes"] = notes
    result = source_quality.validate_source_coverage(
        source, raw_text_fetcher=lambda *_: pytest.fail("Review should see the saved prose first"),
    )
    detail = result["description_coverage"]
    assert detail["demonstrated_omissions"] == 0
    assert detail["ambiguous_urls"] == [candidate["url"]]
    assert detail["evidence"] == []
    context = source_quality._build_reviewer_context(
        Path("discovery.json"), source, "", "", 1, raw_text_fetcher=lambda *_: "",
        ambiguous_description_urls=detail["ambiguous_urls"],
    )
    assert context["source"]["ambiguous_description_urls"] == [candidate["url"]]
@pytest.mark.parametrize(
    "verdict, excerpt, expected",
    [
        ("usable", "Advise department heads on privacy governance", "usable"),
        ("usable", "Lead the incident response team", None),
        ("missing_detail", "Advise department heads on privacy governance", None),
        ("missing_detail", "Maintain a register of processing activities", "missing_detail"),
        ("missing_detail", "Write reports for the board", None),
        ("uncertain", "", "uncertain"),
    ],
)
def test_review_description_verdicts_checks_quoted_evidence(verdict, excerpt, expected):
    url = "https://jobs.example.com/careers/1"
    context = {
        "source": {
            "ambiguous_description_urls": [url],
            "candidates": [{
                "url": url, "description": "Advise department heads on privacy governance.",
                "notes": "Tasks: Maintain a register of processing activities.",
            }],
        },
        "raw_samples": [],
    }
    verdicts, defects = source_quality.review_description_verdicts(context, [
        {"candidate_url": f"{url}/unsampled", "verdict": verdict, "excerpt": excerpt},
        {"candidate_url": url, "verdict": verdict, "excerpt": excerpt},
    ], context["source"]["candidates"])
    assert [item["verdict"] for item in verdicts] == ([expected] if expected else [])
    assert [item["candidate_url"] for item in defects] == ([url] if expected == "missing_detail" else [])


def test_review_description_verdicts_rejects_shared_alias_and_its_samples():
    url = "https://jobs.example.com/careers?job=1"
    other_url = "https://jobs.example.com/careers?job=2"
    alias = "https://jobs.example.com/apply"
    candidate = {"url": url, "alternate_url": alias, "description": "Advise department heads on privacy governance."}
    excerpt = "Maintain a register of processing activities."
    context = {
        "source": {"ambiguous_description_urls": [url], "candidates": [candidate]},
        "raw_samples": [{"kind": "canary", "url": alias, "raw_text": excerpt}],
    }
    candidates = [candidate, {"url": other_url, "alternate_url": alias}]
    submitted = [
        {"candidate_url": value, "verdict": "missing_detail", "excerpt": excerpt}
        for value in (alias, other_url, url)
    ]

    assert source_quality.review_description_verdicts(context, submitted, candidates) == ([], [])
