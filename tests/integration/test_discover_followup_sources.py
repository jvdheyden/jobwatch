from __future__ import annotations

import json
from urllib.parse import parse_qs, urlparse

import pytest

import discover_jobs
from discover import http as discover_http
from discover.registry import load_registry
from discover.sources import alphatheta as alphatheta_provider
from discover.sources import bamboohr as bamboohr_provider
from discover.sources import dover as dover_provider
from discover.sources import eightfold as eightfold_provider
from discover.sources import getro as getro_provider
from discover.sources import ibm as ibm_provider
from discover.sources import jobvite as jobvite_provider
from discover.sources import krisp as krisp_provider
from discover.sources import lifeatspotify as lifeatspotify_provider
from discover.sources import successfactors as successfactors_provider
from discover.sources import teamtailor as teamtailor_provider
from discover.sources import ultipro as ultipro_provider


def test_discover_greenhouse_api_filters_and_builds_urls(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Example Greenhouse",
        url="https://job-boards.greenhouse.io/example",
        discovery_mode="greenhouse_api",
        last_checked=None,
        cadence_group="every_3_runs",
    )
    matching_content = """
    <h2>About the Role</h2>
    <p>Build applied cryptography systems for privacy products.</p>
    <h2>Requirements</h2>
    <ul>
      <li>Security engineering experience with production cryptography.</li>
    </ul>
    <h2>Benefits</h2>
    <p>This complete benefits catalogue should not be copied into candidate notes.</p>
    """

    def fake_fetch_json(url: str, timeout_seconds: int):
        assert url == "https://boards-api.greenhouse.io/v1/boards/example/jobs?content=true"
        assert timeout_seconds == 5
        return {
            "jobs": [
                {
                    "title": "Security Engineer",
                    "absolute_url": "https://job-boards.greenhouse.io/example/jobs/1",
                    "location": {"name": "Remote"},
                    "content": matching_content,
                },
                {
                    "title": "Marketing Manager",
                    "absolute_url": "https://job-boards.greenhouse.io/example/jobs/2",
                    "location": {"name": "Remote"},
                    "content": "Campaign planning.",
                },
            ]
        }

    monkeypatch.setattr(discover_http, "fetch_json", fake_fetch_json)

    coverage = discover_jobs.discover_greenhouse_api(source, ["security", "cryptography"], timeout_seconds=5)

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 2
    assert coverage.matched_jobs == 1
    candidate = coverage.candidates[0]
    assert candidate.title == "Security Engineer"
    assert candidate.url == "https://job-boards.greenhouse.io/example/jobs/1"
    assert candidate.location == "Remote"
    assert candidate.matched_terms == ["security", "cryptography"]
    assert candidate.notes.startswith("Enumerated through Greenhouse board API; ")
    assert "Tasks: Build applied cryptography systems for privacy products." in candidate.notes
    assert "Qualifications: Security engineering experience with production cryptography." in candidate.notes
    assert "complete benefits catalogue" not in candidate.notes


def test_discover_greenhouse_api_builds_consensys_board_job_url(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Consensys",
        url="https://job-boards.greenhouse.io/consensys",
        discovery_mode="greenhouse_api",
        last_checked=None,
        cadence_group="every_3_runs",
    )

    def fake_fetch_json(url: str, timeout_seconds: int):
        assert url == "https://boards-api.greenhouse.io/v1/boards/consensys/jobs?content=true"
        return {
            "jobs": [
                {
                    "id": 7821125,
                    "title": "Application Security Engineer",
                    "absolute_url": "https://consensys.io/open-roles/7821125?gh_jid=7821125",
                    "location": {"name": "Remote"},
                    "content": "Build application security and wallet security systems.",
                }
            ]
        }

    monkeypatch.setattr(discover_http, "fetch_json", fake_fetch_json)

    coverage = discover_jobs.discover_greenhouse_api(source, ["application security"], timeout_seconds=5)

    assert coverage.candidates[0].url == "https://job-boards.greenhouse.io/consensys/jobs/7821125"


def test_discover_workday_api_lists_board_and_builds_detail_urls(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Example Workday",
        url="https://example.wd1.myworkdayjobs.com/Example",
        discovery_mode="workday_api",
        last_checked=None,
        cadence_group="every_3_runs",
    )

    def fake_post_json(url: str, payload: object, timeout_seconds: int, headers: dict[str, str] | None = None, **kwargs):
        assert url == "https://example.wd1.myworkdayjobs.com/wday/cxs/example/Example/jobs"
        assert payload == {"limit": 20, "offset": 0, "searchText": ""}
        assert headers == {"Referer": source.url}
        return {
            "total": 1,
            "jobPostings": [
                {
                    "title": "Security Engineer",
                    "externalPath": "/job/123",
                    "locationsText": "Remote",
                    "postedOn": "Posted Today",
                    "bulletFields": ["Security"],
                }
            ],
        }

    def fake_fetch_json(url: str, timeout_seconds: int):
        assert url == "https://example.wd1.myworkdayjobs.com/wday/cxs/example/Example/job/123"
        return {
            "jobPostingInfo": {
                "jobDescription": (
                    "<h2>Responsibilities</h2>"
                    "<ul><li>Design and ship security-critical services.</li></ul>"
                    "<h2>Qualifications</h2>"
                    "<ul><li>5+ years in production security engineering.</li></ul>"
                    "<h2>Pay Range</h2>"
                    "<p>$180,000 - $220,000 USD annually.</p>"
                )
            }
        }

    monkeypatch.setattr(discover_http, "post_json", fake_post_json)
    monkeypatch.setattr(discover_http, "fetch_json", fake_fetch_json)

    coverage = discover_jobs.discover_workday_api(source, ["security"], timeout_seconds=5)

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 1
    assert coverage.matched_jobs == 1
    assert coverage.direct_job_pages_opened == 1
    candidate = coverage.candidates[0]
    assert candidate.url == "https://example.wd1.myworkdayjobs.com/Example/job/123"
    assert candidate.location == "Remote"
    assert candidate.matched_terms == ["security"]
    assert "Tasks: Design and ship security-critical services." in candidate.notes
    assert "Qualifications: 5+ years in production security engineering." in candidate.notes
    assert "Compensation: $180,000 - $220,000 USD annually." in candidate.notes
    assert "Design and ship security-critical services." in candidate.description
    assert "5+ years in production security engineering." in candidate.description
    assert candidate.description_truncated is False


def test_discover_workday_api_keeps_candidate_when_detail_fetch_fails(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Example Workday",
        url="https://example.wd1.myworkdayjobs.com/Example",
        discovery_mode="workday_api",
        last_checked=None,
        cadence_group="every_3_runs",
    )

    def fake_post_json(url: str, payload: object, timeout_seconds: int, headers: dict[str, str] | None = None, **kwargs):
        return {
            "total": 1,
            "jobPostings": [
                {
                    "title": "Security Engineer",
                    "externalPath": "/job/123",
                    "locationsText": "Remote",
                    "postedOn": "Posted Today",
                    "bulletFields": ["Security"],
                }
            ],
        }

    def failing_fetch_json(url: str, timeout_seconds: int):
        raise RuntimeError("detail endpoint unavailable")

    monkeypatch.setattr(discover_http, "post_json", fake_post_json)
    monkeypatch.setattr(discover_http, "fetch_json", failing_fetch_json)

    coverage = discover_jobs.discover_workday_api(source, ["security"], timeout_seconds=5)

    assert coverage.matched_jobs == 1
    assert coverage.direct_job_pages_opened == 0
    assert coverage.status == "partial"
    assert any("Detail fetch failed" in limitation for limitation in coverage.limitations)


def test_discover_ashby_api_uses_non_user_graphql_payload(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Example Ashby",
        url="https://jobs.ashbyhq.com/example",
        discovery_mode="ashby_api",
        last_checked=None,
        cadence_group="every_3_runs",
    )

    def fake_post_json(url: str, payload: object, timeout_seconds: int, headers: dict[str, str] | None = None, **kwargs):
        assert headers == {"Referer": source.url}
        if payload["operationName"] == "ApiJobBoardWithTeams":
            assert url == "https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiJobBoardWithTeams"
            assert payload["variables"] == {"organizationHostedJobsPageName": "example"}
            return {
                "data": {
                    "jobBoard": {
                        "teams": [{"id": "eng", "externalName": "Engineering"}],
                        "jobPostings": [
                            {
                                "id": "job-1",
                                "title": "Security Engineer",
                                "teamId": "eng",
                                "locationName": "Remote",
                                "secondaryLocations": [],
                                "workplaceType": "Remote",
                                "employmentType": "Full-time",
                                "compensationTierSummary": "",
                            }
                        ],
                    }
                }
            }
        assert payload["operationName"] == "ApiJobPosting"
        assert url == "https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiJobPosting"
        assert payload["variables"] == {
            "organizationHostedJobsPageName": "example",
            "jobPostingId": "job-1",
        }
        return {"data": {"jobPosting": {"descriptionHtml": "", "compensationTierSummary": ""}}}

    monkeypatch.setattr(discover_http, "post_json", fake_post_json)

    coverage = discover_jobs.discover_ashby_api(source, ["security"], timeout_seconds=5)

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 1
    assert coverage.matched_jobs == 1
    candidate = coverage.candidates[0]
    assert candidate.url == "https://jobs.ashbyhq.com/example/job-1"
    assert candidate.location == "Remote"
    assert candidate.remote == "Remote"


def test_discover_ashby_api_decodes_percent_encoded_board_slug(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Tools for Humanity / World",
        url="https://jobs.ashbyhq.com/Tools%20for%20Humanity",
        discovery_mode="ashby_api",
        last_checked=None,
        cadence_group="every_3_runs",
    )

    def fake_post_json(url: str, payload: object, timeout_seconds: int, headers: dict[str, str] | None = None, **kwargs):
        assert headers == {"Referer": source.url}
        if payload["operationName"] == "ApiJobBoardWithTeams":
            assert url == "https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiJobBoardWithTeams"
            assert payload["variables"] == {"organizationHostedJobsPageName": "Tools for Humanity"}
            return {
                "data": {
                    "jobBoard": {
                        "teams": [{"id": "eng", "externalName": "Engineering"}],
                        "jobPostings": [
                            {
                                "id": "privacy-engineer",
                                "title": "Privacy Engineer",
                                "teamId": "eng",
                                "locationName": "San Francisco, CA",
                                "secondaryLocations": [{"locationName": "Munich, Germany"}],
                                "workplaceType": "Hybrid",
                                "employmentType": "Full-time",
                                "compensationTierSummary": "",
                            }
                        ],
                    }
                }
            }
        assert payload["operationName"] == "ApiJobPosting"
        assert payload["variables"] == {
            "organizationHostedJobsPageName": "Tools for Humanity",
            "jobPostingId": "privacy-engineer",
        }
        return {"data": {"jobPosting": {"descriptionHtml": "", "compensationTierSummary": ""}}}

    monkeypatch.setattr(discover_http, "post_json", fake_post_json)

    coverage = discover_jobs.discover_ashby_api(source, ["privacy"], timeout_seconds=5)

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 1
    assert coverage.matched_jobs == 1
    candidate = coverage.candidates[0]
    assert candidate.url == "https://jobs.ashbyhq.com/Tools%20for%20Humanity/privacy-engineer"
    assert candidate.location == "San Francisco, CA; Munich, Germany"


def test_eightfold_domain_for_source_supports_existing_infineon_mode():
    source = discover_jobs.SourceConfig(
        source="Infineon",
        url="https://jobs.infineon.com/careers",
        discovery_mode="infineon_api",
        last_checked=None,
        cadence_group="every_3_runs",
    )

    assert discover_jobs.eightfold_domain_for_source(source) == "infineon.com"


def test_discover_infineon_api_enriches_kept_candidates_from_detail_pages(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Infineon",
        url="https://jobs.infineon.com/careers",
        discovery_mode="infineon_api",
        last_checked=None,
        cadence_group="every_3_runs",
    )
    postings = {
        101: (
            "Principal Security Architect",
            "Design identity security architecture for zero trust authentication. "
            "Work with application teams to review identity flows across internal services, document trust boundaries, "
            "and define requirements for authentication and authorization during the transition from legacy systems. "
            "Build a reference implementation for service identities.",
            "Experience with cryptography, secure hardware, and protocol design.",
        ),
        102: (
            "Hardware Security Engineer",
            "Build fault injection test rigs for secure microcontrollers.",
            "Experience with embedded C and differential power analysis.",
        ),
    }

    def fake_fetch_json(url: str, timeout_seconds: int, **kwargs):
        query = parse_qs(urlparse(url).query)
        assert query["domain"] == ["infineon.com"]
        if query["query"] != ["security"]:
            return {"data": {"count": 0, "positions": []}}
        return {
            "data": {
                "count": len(postings),
                "positions": [
                    {
                        "id": posting_id,
                        "displayJobId": 10000 + posting_id,
                        "name": title,
                        "locations": ["Munich (Germany)"],
                        "department": "Information Technology",
                        "workLocationOption": "Hybrid",
                        "positionUrl": f"/careers/job/{posting_id}",
                    }
                    for posting_id, (title, _, _) in postings.items()
                ],
            }
        }

    def fake_fetch_text(url: str, timeout_seconds: int):
        assert timeout_seconds == 5
        posting_id = int(url.rsplit("/", 1)[-1])
        assert url == f"https://jobs.infineon.com/careers/job/{posting_id}"
        _, tasks, qualifications = postings[posting_id]
        if posting_id == 102:
            payload = json.dumps({
                "@type": "JobPosting",
                "description": (
                    f"Are you in? Your role Key responsibilities in your new role {tasks} "
                    f"Your profile Qualifications and skills to help you succeed {qualifications} "
                    "#WeAreIn for driving decarbonization and digitalization."
                ),
            })
            return f'<script type="application/ld+json">{payload}</script>'
        return f"""
        <html><body>
          <h2>In your new role you will</h2>
          <ul>
            <li>{tasks}</li>
          </ul>
          <h2>You are best equipped for this task if you have</h2>
          <p>{qualifications}</p>
          <h2>Contact</h2>
          <p>Contact our recruitment team.</p>
        </body></html>
        """

    monkeypatch.setattr(discover_http, "fetch_json", fake_fetch_json)
    monkeypatch.setattr(discover_http, "fetch_text", fake_fetch_text)

    coverage = discover_jobs.discover_infineon_api(source, ["security", "cryptography"], timeout_seconds=5)

    assert coverage.status == "complete"
    assert coverage.direct_job_pages_opened == 2
    candidates = {job["posting_id"]: job for job in discover_jobs.coverage_to_dict(coverage)["candidates"]}
    assert set(candidates) == {"101", "102"}
    _, tasks, qualifications = postings[102]
    assert candidates["102"]["description"] == f"{tasks} {qualifications}"
    architect = candidates["101"]
    _, tasks, qualifications = postings[101]
    assert architect["description"] == (
        f"In your new role you will {tasks} You are best equipped for this task if you have {qualifications} "
        "Contact Contact our recruitment team."
    )
    assert architect["matched_terms"] == ["cryptography", "security"]
    assert "Enumerated through Eightfold PCSx search for 'security'" in architect["notes"]
    assert "Tasks: Design identity security architecture for zero trust authentication." in architect["notes"]
    assert "Qualifications: Experience with cryptography, secure hardware, and protocol design." in architect["notes"]
    assert "Build a reference implementation" not in architect["notes"]
    assert "recruitment team" not in architect["notes"]


@pytest.mark.parametrize("final_page", ["complete", "empty", "empty_zero_count", "repeated", "error"])
def test_infineon_checks_past_page_ten_and_reports_early_termination(monkeypatch, final_page):
    source = discover_jobs.SourceConfig(
        source="Infineon", url="https://jobs.infineon.com/careers",
        discovery_mode="infineon_api", cadence_group="daily", last_checked=None,
    )
    offsets = []
    detail_requests = []

    def search(url, timeout, **kwargs):
        offset = int(parse_qs(urlparse(url).query)["start"][0])
        offsets.append(offset)
        if offset == 100 and final_page == "error":
            raise TimeoutError
        if offset == 100 and final_page == "empty_zero_count":
            return {"data": {"count": 0, "positions": []}}
        ids = range(offset + 1, min(offset + 11, 103))
        if offset == 100 and final_page == "empty":
            ids = []
        if offset == 100 and final_page == "repeated":
            ids = range(91, 101)
        return {"data": {"count": 102, "positions": [
            {"id": job_id, "name": "Engineering Intern", "positionUrl": f"/careers/job/{job_id}"}
            for job_id in ids
        ]}}

    def detail(url, timeout):
        job_id = int(url.rsplit("/", 1)[-1])
        detail_requests.append(job_id)
        body = "Study cryptography for secure hardware." if job_id == 101 else "Maintain laboratory equipment."
        return f"<h2>Responsibilities</h2><p>{body}</p>"

    monkeypatch.setattr(discover_http, "fetch_json", search)
    monkeypatch.setattr(discover_http, "fetch_text", detail)
    coverage = discover_jobs.discover_infineon_api(source, ["cryptography"], timeout_seconds=5)

    assert offsets == list(range(0, 101, 10))
    expected_count = 102 if final_page == "complete" else 100
    assert detail_requests == list(range(1, expected_count + 1))
    assert f"{expected_count} of 102" in coverage.result_pages_scanned
    assert coverage.enumerated_jobs == expected_count
    if final_page == "complete":
        assert coverage.status == "complete"
        [job] = coverage.candidates
        assert job.posting_id == "101"
        assert "Study cryptography for secure hardware." in job.description
    else:
        assert coverage.status == "partial"
        assert not coverage.candidates
        reason = {
            "empty": "empty page", "empty_zero_count": "empty page",
            "repeated": "no progress", "error": "Errored terms",
        }[final_page]
        assert any(reason in limitation for limitation in coverage.limitations)


def test_infineon_admits_url_only_and_untruncated_detail_matches(monkeypatch):
    source = discover_jobs.SourceConfig("Infineon", "https://jobs.infineon.com/careers", "infineon_api", None, "every_run")
    fetched = []

    def search(url, timeout, **kwargs):
        term = parse_qs(urlparse(url).query)["query"][0]
        url_only = {"name": "Engineering Intern", "positionUrl": "/careers/job/451"}
        if term == "privacy":
            return {"data": {"count": 1, "positions": [{
                **url_only, "positionUrl": "https://jobs.infineon.com/careers/job/451/#details",
            }]}}
        return {"data": {"count": 2, "positions": [
            url_only, {"id": 452, "name": "Engineering Intern", "positionUrl": "/careers/job/452"},
        ]}}

    def detail(url, timeout):
        fetched.append(url)
        if url.endswith("/451"):
            return "<h2>Responsibilities</h2><p>Review privacy impact assessments.</p>"
        return (
            "<h2>Responsibilities</h2><p>" + "Maintain test fixtures and document results. " * 120
            + "Apply cryptography to embedded devices.</p>"
        )

    monkeypatch.setattr(discover_http, "fetch_json", search)
    monkeypatch.setattr(discover_http, "fetch_text", detail)
    coverage = discover_jobs.discover_infineon_api(source, ["Cryptography", "privacy"], timeout_seconds=5)

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 2
    assert fetched == [
        "https://jobs.infineon.com/careers/job/451", "https://jobs.infineon.com/careers/job/452",
    ]
    assert coverage.direct_job_pages_opened == 2
    url_only, late_match = coverage.candidates
    assert url_only.posting_id == ""
    assert url_only.matched_terms == ["privacy"]
    assert "Review privacy impact assessments." in url_only.description
    assert late_match.posting_id == "452"
    assert late_match.matched_terms == ["Cryptography"]
    assert late_match.description_truncated
    assert "cryptography" not in late_match.description


def test_extract_eightfold_detail_sections_prefers_jobposting_json_ld():
    html = """
    <html><head>
      <script type="application/ld+json">
        {
          "@context": "http://schema.org",
          "@type": "JobPosting",
          "description": "<p>Lead security architecture for zero trust authentication.</p>"
        }
      </script>
      <script>
        {"themeOptions": {"compensationColor": "#000000"}}
      </script>
    </head><body></body></html>
    """

    sections = eightfold_provider.extract_eightfold_detail_sections(html)

    assert sections["tasks"] == "Lead security architecture for zero trust authentication."
    assert sections["qualifications"] == ""
    assert sections["compensation"] == ""


def test_discover_eightfold_api_infers_microsoft_domain_and_filters_results(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Microsoft",
        url="https://apply.careers.microsoft.com/careers",
        discovery_mode="eightfold_api",
        last_checked=None,
        cadence_group="every_3_runs",
    )

    def fake_fetch_json(url: str, timeout_seconds: int, **kwargs):
        query = parse_qs(urlparse(url).query)
        assert query["domain"] == ["microsoft.com"]
        assert query["query"] == ["cryptography"]
        assert query["start"] == ["0"]
        return {
            "data": {
                "count": 2,
                "positions": [
                    {
                        "id": 1970393556857301,
                        "displayJobId": "200034351",
                        "name": "Cryptography Engineer",
                        "locations": ["Ireland, Dublin, Dublin"],
                        "standardizedLocations": ["Dublin, D, IE"],
                        "department": "Software Engineering",
                        "workLocationOption": "onsite",
                        "positionUrl": "/careers/job/1970393556857301",
                    },
                    {
                        "id": 1970393556856300,
                        "displayJobId": "200034056",
                        "name": "Product Marketing Manager - Confidentiality & Encryption",
                        "locations": ["United States, Washington, Redmond"],
                        "department": "Product Marketing",
                        "workLocationOption": "onsite",
                        "positionUrl": "/careers/job/1970393556856300",
                    },
                ],
            }
        }

    monkeypatch.setattr(discover_http, "fetch_json", fake_fetch_json)

    coverage = discover_jobs.discover_eightfold_api(source, ["cryptography"], timeout_seconds=5)

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 2
    assert coverage.matched_jobs == 1
    candidate = coverage.candidates[0]
    assert candidate.title == "Cryptography Engineer"
    assert candidate.url == "https://apply.careers.microsoft.com/careers/job/1970393556857301"
    assert candidate.location == "Ireland, Dublin, Dublin"
    assert candidate.matched_terms == ["cryptography"]


def test_discover_eightfold_api_reports_page_cap(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Microsoft",
        url="https://apply.careers.microsoft.com/careers",
        discovery_mode="eightfold_api",
        last_checked=None,
        cadence_group="every_3_runs",
    )

    def fake_fetch_json(url: str, timeout_seconds: int, **kwargs):
        start = int(parse_qs(urlparse(url).query)["start"][0])
        return {
            "data": {
                "count": 99,
                "positions": [
                    {
                        "id": start + index + 1,
                        "displayJobId": f"job-{start + index + 1}",
                        "name": f"Cryptography Engineer {start + index + 1}",
                        "locations": ["Remote"],
                        "department": "Software Engineering",
                        "positionUrl": f"/careers/job/{start + index + 1}",
                    }
                    for index in range(10)
                ],
            }
        }

    monkeypatch.setattr(discover_http, "fetch_json", fake_fetch_json)
    monkeypatch.setattr(eightfold_provider, "EIGHTFOLD_MAX_PAGES", 2)

    coverage = discover_jobs.discover_eightfold_api(source, ["cryptography"], timeout_seconds=5)

    assert coverage.status == "partial"
    assert coverage.listing_pages_scanned == 2
    assert coverage.enumerated_jobs == 20
    assert coverage.matched_jobs == 20
    assert coverage.limitations == ["Eightfold PCSx search for 'cryptography' hit the page cap (2)"]


def test_discover_workable_api_filters_and_builds_job_urls(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Waking Up",
        url="https://apply.workable.com/waking-up-1/",
        discovery_mode="workable_api",
        last_checked=None,
        cadence_group="every_month",
    )

    def fake_post_json(url: str, payload: object, timeout_seconds: int, headers: dict[str, str] | None = None, **kwargs):
        assert url == "https://apply.workable.com/api/v3/accounts/waking-up-1/jobs"
        assert payload == {"query": ""}
        assert headers == {"Referer": source.url, "X-Requested-With": "XMLHttpRequest"}
        return {
            "total": 2,
            "results": [
                {
                    "shortcode": "SEC123",
                    "title": "Security Engineer",
                    "location": "Remote",
                    "remote": True,
                    "department": "Engineering",
                    "workplace": "remote",
                    "type": "Full time",
                    "state": "published",
                },
                {
                    "shortcode": "DES456",
                    "title": "Product Designer",
                    "location": "Remote",
                    "remote": True,
                    "department": "Design",
                    "workplace": "remote",
                    "type": "Full time",
                    "state": "published",
                },
            ],
        }

    monkeypatch.setattr(discover_http, "post_json", fake_post_json)

    coverage = discover_jobs.discover_workable_api(
        source,
        ["security engineer", "software engineer", "programmer"],
        timeout_seconds=5,
    )

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 2
    assert coverage.matched_jobs == 1
    candidate = coverage.candidates[0]
    assert candidate.title == "Security Engineer"
    assert candidate.url == "https://apply.workable.com/waking-up-1/j/SEC123"
    assert candidate.location == "Remote"
    assert candidate.remote == "remote"
    assert candidate.matched_terms == ["security engineer"]


def _workable_job(shortcode: str, title: str) -> dict:
    return {"shortcode": shortcode, "title": title, "location": "London", "department": "Product"}


def test_discover_workable_api_follows_next_page_tokens_until_total(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Beyond",
        url="https://apply.workable.com/qodea/",
        discovery_mode="workable_api",
        last_checked=None,
        cadence_group="every_run",
    )
    # Mirrors the real v3 board: 10 jobs per page, and `nextPage` is still set
    # on the final page.
    pages = {
        None: {"total": 12, "nextPage": "tok-2", "results": [_workable_job(f"A{i}", f"Engineer {i}") for i in range(10)]},
        "tok-2": {
            "total": 12,
            "nextPage": "tok-3",
            "results": [_workable_job("B1", "Senior Product Manager"), _workable_job("B2", "Designer")],
        },
    }
    payloads: list[object] = []

    def fake_post_json(url: str, payload: dict, timeout_seconds: int, headers: dict[str, str] | None = None, **kwargs):
        del url, timeout_seconds, headers
        payloads.append(payload)
        return pages[payload.get("token")]

    monkeypatch.setattr(discover_http, "post_json", fake_post_json)

    coverage = discover_jobs.discover_workable_api(source, ["product manager"], timeout_seconds=5)

    assert payloads == [{"query": ""}, {"query": "", "token": "tok-2"}]
    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 12
    assert coverage.listing_pages_scanned == 2
    assert [candidate.title for candidate in coverage.candidates] == ["Senior Product Manager"]


def test_discover_workable_api_stops_when_a_page_repeats(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Beyond",
        url="https://apply.workable.com/qodea/",
        discovery_mode="workable_api",
        last_checked=None,
        cadence_group="every_run",
    )
    page = {"total": 30, "nextPage": "same", "results": [_workable_job(f"A{i}", f"Engineer {i}") for i in range(10)]}
    calls: list[object] = []

    def fake_post_json(url: str, payload: dict, timeout_seconds: int, headers: dict[str, str] | None = None, **kwargs):
        del url, timeout_seconds, headers
        calls.append(payload)
        return page

    monkeypatch.setattr(discover_http, "post_json", fake_post_json)

    coverage = discover_jobs.discover_workable_api(source, ["product manager"], timeout_seconds=5)

    assert len(calls) == 2
    assert coverage.status == "partial"
    assert coverage.enumerated_jobs == 10
    assert coverage.limitations == ["Workable reported 30 openings but 10 were enumerated within 2 page(s)."]


def test_discover_workable_api_raises_on_unexpected_response(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Beyond",
        url="https://apply.workable.com/qodea/",
        discovery_mode="workable_api",
        last_checked=None,
        cadence_group="every_run",
    )
    monkeypatch.setattr(discover_http, "post_json", lambda url, payload, timeout_seconds, headers=None, **kwargs: {"error": "x"})

    with pytest.raises(ValueError, match="results"):
        discover_jobs.discover_workable_api(source, ["product manager"], timeout_seconds=5)


def test_discover_workable_api_flags_jobs_without_shortcode(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Beyond",
        url="https://apply.workable.com/qodea/",
        discovery_mode="workable_api",
        last_checked=None,
        cadence_group="every_run",
    )
    page = {"total": 2, "results": [_workable_job("A1", "Product Manager"), _workable_job("", "Senior Product Manager")]}
    monkeypatch.setattr(discover_http, "post_json", lambda url, payload, timeout_seconds, headers=None, **kwargs: page)

    coverage = discover_jobs.discover_workable_api(source, ["product manager"], timeout_seconds=5)

    assert [candidate.url for candidate in coverage.candidates] == ["https://apply.workable.com/qodea/j/A1"]
    assert coverage.status == "partial"
    assert coverage.limitations == ["1 matching Workable job(s) had no shortcode and were skipped."]


def test_discover_getro_api_paginates_collection_results(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Spirit Tech Collective Jobs",
        url="https://jobs.spirit-tech-collective.com/jobs",
        discovery_mode="getro_api",
        last_checked=None,
        cadence_group="every_month",
    )

    html = """
    <html><body>
    <script id="__NEXT_DATA__" type="application/json">
    {"props":{"pageProps":{"network":{"id":"32465"}}}}
    </script>
    </body></html>
    """

    responses = {
        0: {
            "results": {
                "count": 3,
                "jobs": [
                    {
                        "id": 1,
                        "title": "Senior Software Engineer",
                        "url": "https://example.com/jobs/1",
                        "workMode": "remote",
                        "locations": ["Remote"],
                        "skills": ["Python", "Systems Design"],
                        "seniority": "senior",
                        "organization": {"name": "YouVersion", "topics": ["Learning"], "industryTags": ["Software"]},
                    },
                    {
                        "id": 2,
                        "title": "Security Engineer",
                        "url": "https://example.com/jobs/2",
                        "workMode": "on_site",
                        "locations": ["Chicago, IL, USA"],
                        "skills": ["Security", "Threat Modeling"],
                        "seniority": "mid_senior",
                        "organization": {"name": "Headspace", "topics": ["Wellness"], "industryTags": ["Software"]},
                    },
                ],
            }
        },
        1: {
            "results": {
                "count": 3,
                "jobs": [
                    {
                        "id": 3,
                        "title": "Brand Marketing Manager",
                        "url": "https://example.com/jobs/3",
                        "workMode": "remote",
                        "locations": ["Remote"],
                        "skills": ["Campaigns"],
                        "seniority": "mid_senior",
                        "organization": {"name": "Thatgamecompany", "topics": ["Media"], "industryTags": ["Entertainment"]},
                    }
                ],
            }
        },
    }

    def fake_post_json(url: str, payload: object, timeout_seconds: int, headers: dict[str, str] | None = None, **kwargs):
        assert url == "https://api.getro.com/api/v2/collections/32465/search/jobs"
        assert headers == {"Referer": source.url}
        assert isinstance(payload, dict)
        return responses[payload["page"]]

    monkeypatch.setattr(discover_http, "fetch_text", lambda url, timeout_seconds: html)
    monkeypatch.setattr(discover_http, "post_json", fake_post_json)
    monkeypatch.setattr(getro_provider, "GETRO_RESULTS_PAGE_SIZE", 2)
    monkeypatch.setattr(getro_provider, "MAX_GETRO_PAGES", 5)

    coverage = discover_jobs.discover_getro_api(
        source,
        ["software engineer", "security engineer", "programmer"],
        timeout_seconds=5,
    )

    assert coverage.status == "complete"
    assert coverage.listing_pages_scanned == 2
    assert coverage.enumerated_jobs == 3
    assert coverage.matched_jobs == 2
    employers = {candidate.employer for candidate in coverage.candidates}
    titles = {candidate.title for candidate in coverage.candidates}
    assert employers == {"YouVersion", "Headspace"}
    assert titles == {"Senior Software Engineer", "Security Engineer"}
    notes_by_employer = {candidate.employer: candidate.notes for candidate in coverage.candidates}
    assert "Topics: Learning" in notes_by_employer["YouVersion"]
    assert "Industries: Software" in notes_by_employer["YouVersion"]
    assert "Topics: Wellness" in notes_by_employer["Headspace"]


def test_discover_personio_page_parses_embedded_jobs_payload(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Albert Schweitzer Stiftung",
        url="https://albert-schweitzer-stiftung.jobs.personio.de/",
        discovery_mode="personio_page",
        last_checked=None,
        cadence_group="every_month",
    )

    decoded_chunk = (
        '[["$","$L13"],{"jobs":[{"title":"Software Engineer","location":"Berlin, Germany",'
        '"url":"https://albert.example/jobs/software-engineer","department":"Engineering"}],'
        '"subdomain":"albert-schweitzer-stiftung"}]'
    )
    html = f"<html><body><script>self.__next_f.push([1,{json.dumps(decoded_chunk)}])</script></body></html>"

    monkeypatch.setattr(discover_http, "fetch_text", lambda url, timeout_seconds: html)

    coverage = discover_jobs.discover_personio_page(
        source,
        ["software engineer", "security engineer"],
        timeout_seconds=5,
    )

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 1
    assert coverage.matched_jobs == 1
    candidate = coverage.candidates[0]
    assert candidate.title == "Software Engineer"
    assert candidate.url == "https://albert.example/jobs/software-engineer"
    assert candidate.location == "Berlin, Germany"
    assert candidate.matched_terms == ["software engineer"]


def test_discover_personio_page_enriches_embedded_jobs_from_xml_feed(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="STARK",
        url="https://stark.jobs.personio.com/",
        discovery_mode="personio_page",
        last_checked=None,
        cadence_group="every_run",
    )
    decoded_chunk = (
        '[["$","$L13"],{"jobs":[{"title":"Flight Test Engineer / UAV Pilot (All Genders)"}],'
        '"subdomain":"stark"}]'
    )
    html = f"<html><body><script>self.__next_f.push([1,{json.dumps(decoded_chunk)}])</script></body></html>"
    xml_feed = """<?xml version="1.0" encoding="UTF-8"?>
<workzag-jobs>
  <position>
    <id>4242</id>
    <name>Flight Test Engineer / UAV Pilot (All Genders)</name>
    <office>Munich</office>
    <department>Engineering</department>
    <employmentType>permanent</employmentType>
    <jobDescriptions>
      <jobDescription>
        <name>Your mission</name>
        <value><![CDATA[<p>Plan and execute flight tests for autonomous UAV systems.</p>]]></value>
      </jobDescription>
      <jobDescription>
        <name>Your profile</name>
        <value><![CDATA[<p>Professional UAV flight-test and systems engineering experience.</p>]]></value>
      </jobDescription>
    </jobDescriptions>
  </position>
</workzag-jobs>
"""

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        if url == source.url:
            return html
        if url == "https://stark.jobs.personio.com/xml":
            return xml_feed
        raise AssertionError(f"unexpected fetch_text({url})")

    monkeypatch.setattr(discover_http, "fetch_text", fake_fetch_text)

    coverage = discover_jobs.discover_personio_page(source, ["UAV"], timeout_seconds=5)

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 1
    assert coverage.matched_jobs == 1
    candidate = coverage.candidates[0]
    assert candidate.url == "https://stark.jobs.personio.com/job/4242"
    assert candidate.location == "Munich"
    assert "Tasks: Plan and execute flight tests for autonomous UAV systems." in candidate.notes
    assert "Qualifications: Professional UAV flight-test and systems engineering experience." in candidate.notes


def test_ibm_title_search_uses_supported_query_and_keeps_later_jobs(monkeypatch):
    from urllib.error import HTTPError

    source = discover_jobs.SourceConfig(
        "IBM", "https://www.ibm.com/careers/search", "ibm_api", None, "every_run",
    )
    terms = ["post-quantum", "security architect"]
    monkeypatch.setattr(ibm_provider, "IBM_RESULTS_PAGE_SIZE", 2)
    offsets = []
    first = {
        "_id": "one",
        "_source": {
            "title": "Post-quantum Security Engineer",
            "url": "https://careers.ibm.com/careers/JobDetail?jobId=1",
            "description": "Work with industry partners to develop...",
        },
    }
    second = {
        "_id": "two",
        "_source": {
            "title": "Security Architect",
            "url": "https://careers.ibm.com/careers/JobDetail?jobId=2",
        },
    }
    reject_offset = None

    def post(url, payload, timeout, headers=None, **kwargs):
        assert payload["query"] == {
            "bool": {"must": [{
                "simple_query_string": {
                    "query": r'"post\-quantum" | "security architect"',
                    "fields": ["title"],
                },
            }]},
        }
        offset = payload["from"]
        offsets.append(offset)
        if offset == reject_offset:
            raise HTTPError(url, 400, "Bad Request", {}, None)
        hits = [first, first] if offset == 0 else [second]
        return {"hits": {"total": {"value": 3}, "hits": hits}}

    monkeypatch.setattr(discover_http, "post_json", post)
    coverage = discover_jobs.discover_ibm_api(source, terms, 5)
    assert offsets == [0, 2]
    assert coverage.enumerated_jobs == 2
    assert coverage.result_pages_scanned == "full_index=2p/2of3"
    assert coverage.status == "partial"
    assert [job.url for job in coverage.candidates] == [
        "https://careers.ibm.com/careers/JobDetail?jobId=1",
        "https://careers.ibm.com/careers/JobDetail?jobId=2",
    ]
    assert not coverage.candidates[0].description

    reject_offset = 2
    partial = discover_jobs.discover_ibm_api(source, terms, 5)
    assert partial.status == "partial"
    assert [job.title for job in partial.candidates] == ["Post-quantum Security Engineer"]
    assert "offset 2: HTTP 400" in partial.limitations[0]

    reject_offset = 0
    failed = discover_jobs.discover_ibm_api(source, terms, 5)
    assert failed.status == "failed"
    assert failed.enumerated_jobs == 0



def test_ibm_research_keeps_evidence_from_a_later_duplicate(monkeypatch):
    source = discover_jobs.SourceConfig(
        "IBM Research", "https://www.ibm.com/careers/search", "ibm_api", None, "every_run",
    )
    monkeypatch.setattr(ibm_provider, "IBM_RESULTS_PAGE_SIZE", 2)
    offsets = []

    def hit(job_id, summary):
        return {
            "_id": str(job_id),
            "_source": {
                "title": f"Research Scientist {job_id}",
                "url": f"https://careers.ibm.com/careers/JobDetail?jobId={job_id}",
                "description": summary,
            },
        }

    def post(url, payload, timeout, headers=None, **kwargs):
        offset = payload["from"]
        offsets.append(offset)
        page = [hit(1, "Develop statistical models."), hit(2, "Investigate robotics.")] if offset == 0 else [
            hit(1, "Study applied cryptography."), hit(3, "Research computer vision."),
        ]
        return {"hits": {"total": {"value": 3}, "hits": page}}

    monkeypatch.setattr(discover_http, "post_json", post)
    coverage = discover_jobs.discover_ibm_api(source, ["research scientist", "cryptography"], 5)

    assert offsets == [0, 2]
    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 3
    assert [job.url for job in coverage.candidates] == ["https://careers.ibm.com/careers/JobDetail?jobId=1"]
    assert coverage.candidates[0].matched_terms == ["cryptography", "research scientist"]
    assert "Study applied cryptography." in coverage.candidates[0].notes


def test_ibm_explicit_empty_search_is_complete(monkeypatch):
    source = discover_jobs.SourceConfig(
        "IBM Research", "https://www.ibm.com/careers/search", "ibm_api", None, "every_run",
    )
    monkeypatch.setattr(
        discover_http, "post_json", lambda *a, **k: {"hits": {"total": {"value": 0}, "hits": []}},
    )
    coverage = discover_jobs.discover_ibm_api(source, ["postdoctoral"], 5)
    assert coverage.status == "complete"
    assert coverage.result_pages_scanned == "full_index=0p/0of0"
    assert coverage.candidates == []


def test_discover_ibm_api_filters_ibm_research_generic_noise_and_keeps_canary_detail(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="IBM Research",
        url="https://www.ibm.com/careers/search",
        discovery_mode="ibm_api",
        last_checked=None,
        cadence_group="every_month",
    )

    def fake_post_json(url: str, payload: object, timeout_seconds: int, headers: dict[str, str] | None = None, **kwargs):
        assert url == ibm_provider.IBM_SEARCH_API_URL
        assert headers == {"Referer": "https://www.ibm.com/"}
        return {
            "hits": {
                "total": {"value": 4},
                "hits": [
                    {
                        "_id": "107245",
                        "_source": {
                            "title": "Postdoctoral IT Research Scientist - IBM Research South Africa",
                            "url": "https://careers.ibm.com/careers/JobDetail?jobId=107245",
                            "description": (
                                "Join us for a unique 24-month paid internship at the IBM Research Africa lab "
                                "in Johannesburg, South Africa."
                            ),
                            "field_keyword_19": "JOHANNESBURG, ZA",
                            "field_keyword_17": "Hybrid",
                            "field_keyword_08": "Cloud",
                            "field_keyword_18": "Internship",
                        },
                    },
                    {
                        "_id": "88976",
                        "_source": {
                            "title": "Quantum Hardware Research Scientist",
                            "url": "https://careers.ibm.com/careers/JobDetail?jobId=88976",
                            "description": "Quantum hardware role for scalable fault tolerant systems.",
                            "field_keyword_19": "Yorktown Heights, US",
                            "field_keyword_17": "",
                            "field_keyword_08": "Research",
                            "field_keyword_18": "Professional",
                        },
                    },
                    {
                        "_id": "60324",
                        "_source": {
                            "title": "Research Scientist—AI & Algorithmic Innovations Intern: 2026",
                            "url": "https://careers.ibm.com/careers/JobDetail?jobId=60324",
                            "description": "Research internship in AI systems.",
                            "field_keyword_19": "Warrington, GB",
                            "field_keyword_17": "Hybrid",
                            "field_keyword_08": "Research",
                            "field_keyword_18": "Internship",
                        },
                    },
                    {
                        "_id": "85519",
                        "_source": {
                            "title": "Backend Engineer (Cryptography Team) - Hashicorp Vault",
                            "url": "https://careers.ibm.com/careers/JobDetail?jobId=85519",
                            "description": "Backend engineer on the cryptography team.",
                            "field_keyword_19": "Multiple Cities",
                            "field_keyword_17": "Hybrid",
                            "field_keyword_08": "Software Engineering",
                            "field_keyword_18": "Professional",
                        },
                    },
                ],
            }
        }

    monkeypatch.setattr(discover_http, "post_json", fake_post_json)
    monkeypatch.setattr(ibm_provider, "IBM_RESULTS_PAGE_SIZE", 25)

    coverage = discover_jobs.discover_ibm_api(
        source,
        [
            "multi-party computation",
            "MPC",
            "garbled circuits",
            "isogenies",
            "isogeny-based cryptography",
            "real-world cryptography",
            "real-world protocols",
            "privacy-enhancing applications",
            "privacy-preserving applications",
            "research scientist",
            "postdoctoral",
            "postdoc",
            "cryptography",
        ],
        timeout_seconds=5,
    )

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 4
    assert coverage.matched_jobs == 1
    candidate = coverage.candidates[0]
    assert candidate.title == "Postdoctoral IT Research Scientist - IBM Research South Africa"
    assert candidate.matched_terms == ["postdoc", "postdoctoral", "research scientist"]
    assert "Summary: Join us for a unique 24-month paid internship" in candidate.notes


def test_discover_jobvite_enriches_candidates_with_detail_sections(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Example Jobvite",
        url="https://jobs.jobvite.com/example/jobs",
        discovery_mode="jobvite_html",
        last_checked=None,
        cadence_group="every_3_runs",
    )
    listing_html = (
        '<a href="/example/job/abc123" class="jv-job-list-link">'
        '<div class="jv-job-list-name">Senior Security Engineer</div>'
        '<div class="jv-job-id">REQ-42</div>'
        '<div class="jv-job-list-location">Remote, USA</div>'
        '</a>'
        '<a href="/example/job/def456" class="jv-job-list-link">'
        '<div class="jv-job-list-name">Marketing Coordinator</div>'
        '<div class="jv-job-id">REQ-99</div>'
        '<div class="jv-job-list-location">Remote, USA</div>'
        '</a>'
    )
    detail_html = (
        "<h2>Responsibilities</h2>"
        "<ul><li>Own the music discovery product roadmap.</li></ul>"
        "<h2>Qualifications</h2>"
        "<ul><li>7+ years of product management experience.</li></ul>"
        "<h2>Pay Range</h2>"
        "<p>$190,000 - $230,000 USD annually.</p>"
    )

    fetched_urls: list[str] = []

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        fetched_urls.append(url)
        if url == source.url:
            return listing_html
        return detail_html

    monkeypatch.setattr(discover_http, "fetch_text", fake_fetch_text)

    coverage = jobvite_provider.discover_jobvite_jobs(source, ["security"], timeout_seconds=5)

    assert coverage.enumerated_jobs == 2
    assert coverage.matched_jobs == 1
    assert coverage.direct_job_pages_opened == 1
    assert coverage.status == "complete"
    candidate = coverage.candidates[0]
    assert candidate.url == "https://jobs.jobvite.com/example/job/abc123"
    assert candidate.location == "Remote, USA"
    assert "REQ-42" in candidate.notes
    assert "Tasks: Own the music discovery product roadmap." in candidate.notes
    assert "Qualifications: 7+ years of product management experience." in candidate.notes
    assert "Compensation: $190,000 - $230,000 USD annually." in candidate.notes
    assert fetched_urls == [source.url, candidate.url]


def test_discover_jobvite_marks_partial_when_detail_fetch_fails(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Example Jobvite",
        url="https://jobs.jobvite.com/example/jobs",
        discovery_mode="jobvite_html",
        last_checked=None,
        cadence_group="every_3_runs",
    )
    listing_html = (
        '<a href="/example/job/abc123" class="jv-job-list-link">'
        '<div class="jv-job-list-name">Senior Security Engineer</div>'
        '<div class="jv-job-id">REQ-42</div>'
        '<div class="jv-job-list-location">Remote, USA</div>'
        '</a>'
    )

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        if url == source.url:
            return listing_html
        raise RuntimeError("detail endpoint unavailable")

    monkeypatch.setattr(discover_http, "fetch_text", fake_fetch_text)

    coverage = jobvite_provider.discover_jobvite_jobs(source, ["security"], timeout_seconds=5)

    assert coverage.matched_jobs == 1
    assert coverage.direct_job_pages_opened == 0
    assert coverage.status == "partial"
    assert any("Detail fetch failed" in limitation for limitation in coverage.limitations)


def test_discover_krisp_jobs_extracts_role_detail_sections_from_detail_pages(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Krisp",
        url="https://krisp.ai/careers/",
        discovery_mode="krisp_html",
        last_checked=None,
        cadence_group="every_month",
    )

    careers_html = """
    <html><body>
      <a href="https://krisp.ai/jobs/senior-security-engineer-cx/">Senior Security Engineer, CX Armenia Hybrid</a>
      <a href="https://krisp.ai/jobs/senior-security-engineer-growth/">Senior Security Engineer, Growth US Remote</a>
      <a href="https://krisp.ai/security">Security</a>
      <a href="https://krisp.ai/careers/">Back to Careers</a>
    </body></html>
    """
    detail_pages = {
        "https://krisp.ai/jobs/senior-security-engineer-cx": """
        <html><head><title>Senior Security Engineer, CX | Krisp</title></head><body>
          <h1>Senior Security Engineer, CX</h1>
          <p>Armenia</p>
          <p>Hybrid</p>
          <p>About Krisp’s CX portfolio.</p>
          <h2>What you'll do</h2>
          <ul>
            <li>Define product strategy for Krisp’s CX portfolio.</li>
            <li>Collaborate with engineering, design, and data teams.</li>
          </ul>
          <h2>What we are looking for</h2>
          <ul>
            <li>5+ years of product management experience in B2B SaaS.</li>
            <li>Strong analytical skills and data-driven decision-making.</li>
          </ul>
          <h2>How to apply</h2>
          <p>Submit through this form.</p>
          <h2>Benefits</h2>
          <p>These benefits should not appear in tasks or qualifications notes.</p>
        </body></html>
        """,
        "https://krisp.ai/jobs/senior-security-engineer-growth": """
        <html><head><title>Senior Security Engineer, Growth | Krisp</title></head><body>
          <h1>Senior Security Engineer, Growth</h1>
          <p>US</p>
          <p>Remote</p>
          <h2>Responsibilities</h2>
          <ul><li>Own the growth funnel for Krisp’s self-serve plans.</li></ul>
          <h2>Requirements</h2>
          <ul><li>5+ years of growth product management experience.</li></ul>
        </body></html>
        """,
    }

    def fake_fetch_text(url, timeout_seconds):
        if url == source.url:
            return careers_html
        if url in detail_pages:
            return detail_pages[url]
        raise AssertionError(f"unexpected fetch_text({url})")

    monkeypatch.setattr(discover_http, "fetch_text", fake_fetch_text)

    coverage = krisp_provider.discover_krisp_jobs(
        source,
        ["security", "security engineer"],
        timeout_seconds=5,
    )

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 2
    assert coverage.matched_jobs == 2
    assert coverage.direct_job_pages_opened == 2

    by_url = {c.url: c for c in coverage.candidates}
    pm = by_url["https://krisp.ai/jobs/senior-security-engineer-cx"]
    assert pm.title == "Senior Security Engineer, CX"
    assert pm.location == "Armenia"
    assert pm.remote == "Hybrid"
    assert pm.matched_terms == ["security", "security engineer"]
    assert "Tasks: Define product strategy" in pm.notes
    assert "Qualifications: 5+ years of product management experience" in pm.notes
    assert "Benefits" not in pm.notes
    assert "should not appear" not in pm.notes

    growth = by_url["https://krisp.ai/jobs/senior-security-engineer-growth"]
    assert growth.title == "Senior Security Engineer, Growth"
    assert growth.location == "US"
    assert growth.remote == "Remote"
    assert growth.matched_terms == ["security", "security engineer"]
    assert "Tasks: Own the growth funnel for Krisp’s self-serve plans." in growth.notes
    assert "Qualifications: 5+ years of growth product management experience." in growth.notes

    assert "https://krisp.ai/security" not in by_url


def test_discover_dover_jobs_filters_unpublished_and_builds_detail_urls(monkeypatch):
    careers_id = "123e4567-e89b-12d3-a456-426614174000"
    source = discover_jobs.SourceConfig(
        source="Example Dover",
        url=f"https://app.dover.com/acme/careers/{careers_id}",
        discovery_mode="dover_api",
        last_checked=None,
        cadence_group="every_3_runs",
    )

    def fake_fetch_json(url: str, timeout_seconds: int):
        assert url == f"https://app.dover.com/api/v1/careers-page/{careers_id}/jobs"
        return {
            "results": [
                {
                    "id": "job-1",
                    "title": "Senior Security Engineer",
                    "is_published": True,
                    "locations": [{"name": "Remote"}],
                },
                {
                    "id": "job-2",
                    "title": "Security Engineer",
                    "is_published": False,
                    "locations": [{"name": "Remote"}],
                },
                {
                    "id": "job-3",
                    "title": "Security Engineer (Sample)",
                    "is_published": True,
                    "is_sample": True,
                },
                {
                    "id": "job-4",
                    "title": "Marketing Manager",
                    "is_published": True,
                    "locations": [{"name": "Remote"}],
                },
            ]
        }

    monkeypatch.setattr(discover_http, "fetch_json", fake_fetch_json)

    coverage = dover_provider.discover_dover_jobs(source, ["security"], timeout_seconds=5)

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 4
    assert coverage.matched_jobs == 1
    candidate = coverage.candidates[0]
    assert candidate.title == "Senior Security Engineer"
    assert candidate.url == f"https://app.dover.com/dover/careers/{careers_id}/job-1"
    assert candidate.location == "Remote"
    assert candidate.notes == "Enumerated through Dover careers-page API"


def test_discover_dover_jobs_fails_without_careers_id():
    source = discover_jobs.SourceConfig(
        source="Example Dover",
        url="https://app.dover.com/acme/jobs",
        discovery_mode="dover_api",
        last_checked=None,
        cadence_group="every_3_runs",
    )

    coverage = dover_provider.discover_dover_jobs(source, ["security"], timeout_seconds=5)

    assert coverage.status == "failed"
    assert any("Dover careers id" in limitation for limitation in coverage.limitations)


def test_discover_teamtailor_jobs_reads_feed_and_locations(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Example Teamtailor",
        url="https://www.rolandcareers.com/",
        discovery_mode="teamtailor_api",
        last_checked=None,
        cadence_group="every_3_runs",
    )

    def fake_fetch_json(url: str, timeout_seconds: int):
        assert url == "https://www.rolandcareers.com/jobs.json"
        return {
            "items": [
                {
                    "url": "https://www.rolandcareers.com/jobs/123-senior-security-engineer",
                    "title": "Senior Security Engineer",
                    "content_html": "<p>Own the device security roadmap.</p>",
                    "_jobposting": {
                        "jobLocation": {
                            "address": {
                                "addressLocality": "Hamamatsu",
                                "addressCountry": "JP",
                            }
                        }
                    },
                },
                {
                    "url": "https://www.rolandcareers.com/jobs/456-sales-lead",
                    "title": "Sales Lead",
                    "content_html": "<p>Grow retail partnerships.</p>",
                },
            ]
        }

    monkeypatch.setattr(discover_http, "fetch_json", fake_fetch_json)

    coverage = teamtailor_provider.discover_teamtailor_jobs(source, ["security"], timeout_seconds=5)

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 2
    assert coverage.matched_jobs == 1
    candidate = coverage.candidates[0]
    assert candidate.url == "https://www.rolandcareers.com/jobs/123-senior-security-engineer"
    assert candidate.location == "Hamamatsu, JP"
    assert "Description: Own the device security roadmap." in candidate.notes


def test_discover_ultipro_jobs_pages_search_results_and_builds_detail_urls(monkeypatch):
    tenant = "STA1000SWHM"
    board = "d439f0a5-6c1e-4f81-b0c8-85f0f0bb0e10"
    source = discover_jobs.SourceConfig(
        source="Example UltiPro",
        url=f"https://recruiting2.ultipro.com/{tenant}/JobBoard/{board}/?q=&o=postedDateDesc",
        discovery_mode="ultipro_api",
        last_checked=None,
        cadence_group="every_3_runs",
    )
    posted_payloads: list[object] = []

    def fake_post_json(url: str, payload: object, timeout_seconds: int, headers: dict[str, str] | None = None, **kwargs):
        assert url == f"https://recruiting2.ultipro.com/{tenant}/JobBoard/{board}/JobBoardView/LoadSearchResults"
        posted_payloads.append(payload)
        return {
            "totalCount": 2,
            "opportunities": [
                {
                    "Id": "op-1",
                    "Title": "Senior Security Engineer",
                    "RequisitionNumber": "R-100",
                    "JobCategoryName": "Engineering",
                    "FullTime": True,
                    "PostedDate": "2026-06-30",
                    "BriefDescription": "Lead embedded security work.",
                    "Locations": [
                        {
                            "LocalizedName": "Headquarters",
                            "Address": {
                                "City": "Eden Prairie",
                                "State": {"Code": "MN"},
                                "Country": {"Code": "US"},
                            },
                        }
                    ],
                },
                {
                    "Id": "op-2",
                    "Title": "Regional Sales Representative",
                    "BriefDescription": "Own the retail channel.",
                },
            ],
        }

    monkeypatch.setattr(discover_http, "post_json", fake_post_json)

    coverage = ultipro_provider.discover_ultipro_jobs(source, ["security"], timeout_seconds=5)

    assert coverage.status == "complete"
    assert len(posted_payloads) == 1
    assert posted_payloads[0]["opportunitySearch"]["Skip"] == 0
    assert coverage.enumerated_jobs == 2
    assert coverage.matched_jobs == 1
    candidate = coverage.candidates[0]
    assert candidate.url == (
        f"https://recruiting2.ultipro.com/{tenant}/JobBoard/{board}/OpportunityDetail?opportunityId=op-1"
    )
    assert candidate.location == "Headquarters (Eden Prairie, MN, US)"
    assert "Requisition: R-100" in candidate.notes
    assert "Category: Engineering" in candidate.notes
    assert "Employment type: Full-time" in candidate.notes
    assert "Description: Lead embedded security work." in candidate.notes


def test_discover_bamboohr_jobs_enriches_from_detail_endpoint(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Example BambooHR",
        url="https://moises.bamboohr.com/careers",
        discovery_mode="bamboohr_api",
        last_checked=None,
        cadence_group="every_3_runs",
    )
    description_html = (
        "<h2>Responsibilities</h2>"
        "<ul><li>Harden the audio pipeline security.</li></ul>"
        "<h2>Requirements</h2>"
        "<ul><li>5+ years of security engineering experience.</li></ul>"
    )

    def fake_fetch_json(url: str, timeout_seconds: int):
        if url == "https://moises.bamboohr.com/careers/list":
            return {
                "result": [
                    {
                        "id": 42,
                        "jobOpeningName": "Senior Security Engineer",
                        "departmentLabel": "Engineering",
                        "employmentStatusLabel": "Full-Time",
                        "atsLocation": {"city": "Remote", "country": "Brazil"},
                    },
                    {
                        "id": 43,
                        "jobOpeningName": "Sales Lead",
                        "departmentLabel": "Sales",
                    },
                ]
            }
        if url == "https://moises.bamboohr.com/careers/42/detail":
            return {"result": {"jobOpening": {"description": description_html}}}
        if url == "https://moises.bamboohr.com/careers/43/detail":
            return {"result": {"jobOpening": {"description": "<p>Sell more.</p>"}}}
        raise AssertionError(f"unexpected fetch_json({url})")

    monkeypatch.setattr(discover_http, "fetch_json", fake_fetch_json)

    coverage = bamboohr_provider.discover_bamboohr_jobs(source, ["security"], timeout_seconds=5)

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 2
    assert coverage.direct_job_pages_opened == 2
    assert coverage.matched_jobs == 1
    candidate = coverage.candidates[0]
    assert candidate.url == "https://moises.bamboohr.com/careers/42"
    assert candidate.location == "Remote, Brazil"
    assert "Department: Engineering" in candidate.notes
    assert "Employment: Full-Time" in candidate.notes
    assert "Tasks: Harden the audio pipeline security." in candidate.notes
    assert "Qualifications: 5+ years of security engineering experience." in candidate.notes


def test_discover_lifeatspotify_jobs_enriches_matched_candidates_only(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Spotify",
        url="https://www.lifeatspotify.com/jobs",
        discovery_mode="lifeatspotify_api",
        last_checked=None,
        cadence_group="every_3_runs",
    )
    fetched_urls: list[str] = []

    def fake_fetch_json(url: str, timeout_seconds: int):
        fetched_urls.append(url)
        if url == "https://api.lifeatspotify.com/wp-json/animal/v1/job/search":
            return {
                "result": [
                    {
                        "id": "sec-eng",
                        "text": "Senior Security Engineer",
                        "main_category": {"name": "Engineering"},
                        "locations": [{"location": "Stockholm"}],
                    },
                    {
                        "id": "sales-lead",
                        "text": "Sales Lead",
                        "main_category": {"name": "Sales"},
                        "locations": [{"location": "New York"}],
                    },
                ]
            }
        if url == "https://api.lifeatspotify.com/wp-json/animal/v1/job/single/sec-eng":
            return {
                "data": {
                    "content": {
                        "descriptionHtml": "<p>Protect the creator platform.</p>",
                        "lists": [
                            {
                                "text": "What you'll do",
                                "content": "<ul><li>Ship security features.</li></ul>",
                            }
                        ],
                    }
                }
            }
        raise AssertionError(f"unexpected fetch_json({url})")

    monkeypatch.setattr(discover_http, "fetch_json", fake_fetch_json)

    coverage = lifeatspotify_provider.discover_lifeatspotify_jobs(source, ["security"], timeout_seconds=5)

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 2
    assert coverage.matched_jobs == 1
    assert coverage.direct_job_pages_opened == 1
    candidate = coverage.candidates[0]
    assert candidate.url == "https://www.lifeatspotify.com/jobs/sec-eng"
    assert candidate.location == "Stockholm"
    assert "Description: Protect the creator platform." in candidate.notes
    assert "What you'll do: Ship security features." in candidate.notes
    assert "sales-lead" not in " ".join(fetched_urls)


def test_discover_demant_rss_searches_terms_and_splits_title_location(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Demant",
        url="https://www.demant.com/careers",
        discovery_mode="demant_rss",
        last_checked=None,
        cadence_group="every_3_runs",
    )
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>Senior Security Engineer (Copenhagen, DK)</title>
        <link>https://careers.demant.com/job/copenhagen/senior-security-engineer/1</link>
        <description>&lt;p&gt;Embedded security for hearing aids.&lt;/p&gt;</description>
      </item>
      <item>
        <title>Sales Consultant (Berlin, DE)</title>
        <link>https://careers.demant.com/job/berlin/sales-consultant/2</link>
        <description>&lt;p&gt;Retail sales.&lt;/p&gt;</description>
      </item>
    </channel></rss>
    """
    fetched_urls: list[str] = []

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        fetched_urls.append(url)
        return rss_xml

    monkeypatch.setattr(discover_http, "fetch_text", fake_fetch_text)

    coverage = successfactors_provider.discover_demant_successfactors(source, ["security"], timeout_seconds=5)

    assert len(fetched_urls) == 1
    query = parse_qs(urlparse(fetched_urls[0]).query)
    assert query["locale"] == ["en_GB"]
    assert query["keywords"] == ["security"]
    assert coverage.status == "complete"
    assert coverage.result_pages_scanned == "rss_search=1"
    assert coverage.enumerated_jobs == 2
    assert coverage.matched_jobs == 1
    candidate = coverage.candidates[0]
    assert candidate.title == "Senior Security Engineer"
    assert candidate.location == "Copenhagen, DK"
    assert candidate.notes == "Enumerated through Demant SAP SuccessFactors RSS search"


def test_discover_sennheiser_rss_reads_full_feed(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Sennheiser",
        url="https://jobs.sennheiser.com/",
        discovery_mode="sennheiser_rss",
        last_checked=None,
        cadence_group="every_3_runs",
    )
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>Security Engineer, Audio Products (Wedemark, DE)</title>
        <link>https://jobs.sennheiser.com/job/wedemark/security-engineer/9</link>
        <description>&lt;p&gt;Secure connected audio devices.&lt;/p&gt;</description>
      </item>
    </channel></rss>
    """
    fetched_urls: list[str] = []

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        fetched_urls.append(url)
        return rss_xml

    monkeypatch.setattr(discover_http, "fetch_text", fake_fetch_text)

    coverage = successfactors_provider.discover_sennheiser_jobs(source, ["security"], timeout_seconds=5)

    assert len(fetched_urls) == 1
    assert fetched_urls[0].startswith("https://jobs.sennheiser.com/services/rss/job/")
    assert parse_qs(urlparse(fetched_urls[0]).query)["locale"] == ["en_US"]
    assert coverage.status == "complete"
    assert coverage.result_pages_scanned == "rss_feed=1"
    assert coverage.matched_jobs == 1
    candidate = coverage.candidates[0]
    assert candidate.title == "Security Engineer, Audio Products"
    assert candidate.location == "Wedemark, DE"
    assert candidate.notes == "Enumerated through Sennheiser SAP/Jobs2Web RSS feed"


def _harman_card(job_id: int, title: str, location: str) -> str:
    url = f"https://jobsearch.harman.com/en_US/careers/JobDetail/{title.replace(' ', '-')}/{job_id}"
    share = url.replace(":", "%3A").replace("/", "%2F")
    return f"""
    <article class="article article--result">
      <h3 class="article__header__text__title"><a class="link" href="{url}">
        {title}
      </a></h3>
      <div class="article__header__text__subtitle">
        <span class="list-item-location"><strong> Location:</strong> {location}</span>
        <span class="list-item-ref"><strong> Ref #</strong> R-{job_id}-2026</span>
      </div>
      <a class="button" href="https://jobsearch.harman.com/en_US/careers/ApplicationMethods?jobId={job_id}">Apply</a>
      <a class="shareButton" href="https://www.facebook.com/sharer/sharer.php?u={share}">Facebook</a>
    </article>
    """


def test_discover_harman_html_pages_through_avature_listing(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Harman",
        url="https://jobsearch.harman.com/en_US/careers/SearchJobs",
        discovery_mode="harman_html",
        last_checked=None,
        cadence_group="every_3_runs",
    )
    pages = {
        0: [_harman_card(12345, "Senior Security Engineer", "Munich - Bavaria, Germany"), _harman_card(12346, "Accounting Specialist", "Amsterdam - Amsterdam, Netherlands")],
        2: [_harman_card(12347, "Automotive Security Architect", "Bangalore - Karnataka, India")],
    }
    fetched_offsets: list[int] = []

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        offset = int(parse_qs(urlparse(url).query).get("jobOffset", ["0"])[0])
        fetched_offsets.append(offset)
        return f'<html><body><div aria-label="3 results">3 results</div>{"".join(pages[offset])}</body></html>'

    monkeypatch.setattr(discover_http, "fetch_text", fake_fetch_text)

    coverage = load_registry()["harman_html"].discover(source, ["security"], timeout_seconds=5)

    assert fetched_offsets == [0, 2]
    assert coverage.status == "complete"
    assert coverage.listing_pages_scanned == 2
    assert coverage.enumerated_jobs == 3
    assert [candidate.title for candidate in coverage.candidates] == [
        "Senior Security Engineer",
        "Automotive Security Architect",
    ]
    candidate = coverage.candidates[0]
    assert candidate.url == "https://jobsearch.harman.com/en_US/careers/JobDetail/Senior-Security-Engineer/12345"
    assert candidate.location == "Munich - Bavaria, Germany"


def test_discover_alphatheta_recognizes_no_openings_marker(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="AlphaTheta",
        url="https://alphatheta.com/careers/",
        discovery_mode="alphatheta_html",
        last_checked=None,
        cadence_group="every_month",
    )
    empty_page = """
    <html><body>
      <p>There are currently no open positions available.</p>
      <a href="https://alphatheta.com/">Home</a>
    </body></html>
    """

    monkeypatch.setattr(discover_http, "fetch_text", lambda url, timeout_seconds: empty_page)

    coverage = alphatheta_provider.discover_alphatheta_jobs(source, ["security"], timeout_seconds=5)

    assert coverage.status == "complete"
    assert coverage.matched_jobs == 0
    assert coverage.candidates == []
    assert coverage.limitations == ["AlphaTheta career page reports no open positions"]


def test_discover_alphatheta_falls_back_to_generic_enumeration(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="AlphaTheta",
        url="https://alphatheta.com/careers/",
        discovery_mode="alphatheta_html",
        last_checked=None,
        cadence_group="every_month",
    )
    listing_page = """
    <html><body>
      <a href="/careers/security-engineer/">Security Engineer</a>
      <a href="/company/">Company</a>
    </body></html>
    """

    monkeypatch.setattr(discover_http, "fetch_text", lambda url, timeout_seconds: listing_page)

    coverage = alphatheta_provider.discover_alphatheta_jobs(source, ["security"], timeout_seconds=5)

    assert coverage.status == "complete"
    assert coverage.matched_jobs == 1
    candidate = coverage.candidates[0]
    assert candidate.title == "Security Engineer"
    assert candidate.url == "https://alphatheta.com/careers/security-engineer"


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        ({"data": None}, "data object"),
        ({"data": {"jobBoard": None}}, "no jobBoard"),
        ({"data": {"jobBoard": {"teams": []}}}, "jobPostings list"),
        ({"data": {"jobBoard": {"jobPostings": {}}}}, "jobPostings list"),
        ({"data": None, "errors": [{"message": "raw upstream diagnostic"}]}, "GraphQL errors"),
    ],
)
def test_ashby_invalid_board_is_failed_not_empty(monkeypatch, response, reason):
    source = discover_jobs.SourceConfig("Ashby", "https://jobs.ashbyhq.com/example", "ashby_api", None, "every_run")
    monkeypatch.setattr(discover_http, "post_json", lambda *args, **kwargs: response)
    coverage = discover_jobs.discover_ashby_api(source, ["security"], 5)
    assert coverage.status == "failed"
    assert reason in coverage.limitations[0]
    assert "raw upstream diagnostic" not in coverage.limitations[0]


def test_ashby_null_detail_preserves_other_roles_and_explicit_empty_board(monkeypatch):
    source = discover_jobs.SourceConfig(
        "Ashby", "https://jobs.ashbyhq.com/Example%20Org", "ashby_api", None, "every_run",
    )
    postings = [
        {"id": "missing", "title": "Security Engineer"},
        {"id": "healthy", "title": "Security Architect"},
    ]

    def post(url, payload, timeout, headers=None, **kwargs):
        variables = payload["variables"]
        assert variables["organizationHostedJobsPageName"] == "Example Org"
        if payload["operationName"] == "ApiJobBoardWithTeams":
            return {"data": {"jobBoard": {"teams": None, "jobPostings": postings}}}
        if variables["jobPostingId"] == "missing":
            return {"data": {"jobPosting": None}}
        return {"data": {"jobPosting": {"descriptionHtml": "<p>Conduct secure design reviews.</p>"}}}

    monkeypatch.setattr(discover_http, "post_json", post)
    coverage = discover_jobs.discover_ashby_api(source, ["security"], 5)
    assert coverage.status == "partial"
    assert coverage.direct_job_pages_opened == 1
    assert "no jobPosting record" in coverage.limitations[0]
    assert [(job.url, job.description) for job in coverage.candidates] == [
        ("https://jobs.ashbyhq.com/Example%20Org/missing", ""),
        ("https://jobs.ashbyhq.com/Example%20Org/healthy", "Conduct secure design reviews."),
    ]

    postings.clear()
    verified_empty = discover_jobs.discover_ashby_api(source, ["security"], 5)
    assert verified_empty.status == "complete"
    assert verified_empty.enumerated_jobs == 0



@pytest.mark.parametrize("error_stage", ["board", "detail"])
def test_ashby_keeps_usable_graphql_data_alongside_field_errors(monkeypatch, error_stage):
    source = discover_jobs.SourceConfig(
        "Ashby", "https://jobs.ashbyhq.com/example", "ashby_api", None, "every_run",
    )
    board = {"jobBoard": {"teams": [], "jobPostings": [
        {"id": "job-1", "title": "Security Engineer", "compensationTierSummary": None},
    ]}}
    detail = {"jobPosting": {
        "descriptionHtml": "<p>Perform security design reviews.</p>",
        "compensationTierSummary": None,
    }}

    def post(url, payload, timeout, headers=None, **kwargs):
        stage = "board" if payload["operationName"] == "ApiJobBoardWithTeams" else "detail"
        response = {"data": board if stage == "board" else detail}
        if stage == error_stage:
            path = ["jobBoard", "jobPostings", 0] if stage == "board" else ["jobPosting"]
            response["errors"] = [{"message": "upstream internal diagnostic", "path": [*path, "compensationTierSummary"]}]
        return response

    monkeypatch.setattr(discover_http, "post_json", post)
    coverage = discover_jobs.discover_ashby_api(source, ["security"], 5)

    assert coverage.status == "partial"
    assert coverage.enumerated_jobs == coverage.direct_job_pages_opened == 1
    assert [(job.url, job.description) for job in coverage.candidates] == [
        ("https://jobs.ashbyhq.com/example/job-1", "Perform security design reviews."),
    ]
    assert any(error_stage in note.lower() and "GraphQL" in note for note in coverage.limitations)
    assert all("upstream internal diagnostic" not in note for note in coverage.limitations)


def test_discover_ashby_api_enriches_candidates_with_detail_sections(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Example Ashby",
        url="https://jobs.ashbyhq.com/example",
        discovery_mode="ashby_api",
        last_checked=None,
        cadence_group="every_3_runs",
    )
    description_html = (
        "<h2>What You'll Do</h2>"
        "<ul><li>Own the platform security roadmap.</li></ul>"
        "<h2>Who You Are</h2>"
        "<ul><li>7+ years of security engineering experience.</li></ul>"
        "<h2>Compensation:</h2>"
        "<p>$280,000 to $340,000 base salary (before equity)</p>"
        "<h2>Perks &amp; Benefits</h2>"
        "<p>Catalogue of benefits that should not appear in tasks or qualifications.</p>"
    )

    def fake_post_json(url: str, payload: object, timeout_seconds: int, headers: dict[str, str] | None = None, **kwargs):
        if payload["operationName"] == "ApiJobBoardWithTeams":
            return {
                "data": {
                    "jobBoard": {
                        "teams": [{"id": "sec", "externalName": "Security"}],
                        "jobPostings": [
                            {
                                "id": "staff-security-engineer",
                                "title": "Staff Security Engineer",
                                "teamId": "sec",
                                "locationName": "New York, NY",
                                "secondaryLocations": [],
                                "workplaceType": "On-site",
                                "employmentType": "Full-time",
                                "compensationTierSummary": "$280K – $340K",
                            }
                        ],
                    }
                }
            }
        assert payload["operationName"] == "ApiJobPosting"
        assert payload["variables"]["jobPostingId"] == "staff-security-engineer"
        return {
            "data": {
                "jobPosting": {
                    "descriptionHtml": description_html,
                    "compensationTierSummary": "$280K – $340K",
                }
            }
        }

    monkeypatch.setattr(discover_http, "post_json", fake_post_json)

    coverage = discover_jobs.discover_ashby_api(source, ["security"], timeout_seconds=5)

    assert coverage.status == "complete"
    assert coverage.matched_jobs == 1
    assert coverage.direct_job_pages_opened == 1
    candidate = coverage.candidates[0]
    assert "Tasks: Own the platform security roadmap." in candidate.notes
    assert "Qualifications: 7+ years of security engineering experience." in candidate.notes
    assert "Compensation: $280,000 to $340,000 base salary (before equity)" in candidate.notes
    assert "Catalogue of benefits" not in candidate.notes
    assert "Own the platform security roadmap." in candidate.description
    assert "7+ years of security engineering experience." in candidate.description
    assert candidate.description_truncated is False


def test_discover_ashby_api_falls_back_to_compensation_summary_when_section_missing(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Example Ashby",
        url="https://jobs.ashbyhq.com/example",
        discovery_mode="ashby_api",
        last_checked=None,
        cadence_group="every_3_runs",
    )

    def fake_post_json(url: str, payload: object, timeout_seconds: int, headers: dict[str, str] | None = None, **kwargs):
        if payload["operationName"] == "ApiJobBoardWithTeams":
            return {
                "data": {
                    "jobBoard": {
                        "teams": [{"id": "sec", "externalName": "Security"}],
                        "jobPostings": [
                            {
                                "id": "lead-security-engineer",
                                "title": "Lead Security Engineer",
                                "teamId": "sec",
                                "locationName": "Remote",
                                "secondaryLocations": [],
                                "workplaceType": "Remote",
                                "employmentType": "Full-time",
                                "compensationTierSummary": "$180K – $280K • Offers Equity",
                            }
                        ],
                    }
                }
            }
        return {
            "data": {
                "jobPosting": {
                    "descriptionHtml": (
                        "<h2>Who You Are</h2>"
                        "<ul><li>6+ years of security engineering experience.</li></ul>"
                    ),
                    "compensationTierSummary": "$180K – $280K • Offers Equity",
                }
            }
        }

    monkeypatch.setattr(discover_http, "post_json", fake_post_json)

    coverage = discover_jobs.discover_ashby_api(source, ["security"], timeout_seconds=5)

    assert coverage.matched_jobs == 1
    candidate = coverage.candidates[0]
    assert "Qualifications: 6+ years of security engineering experience." in candidate.notes
    assert "Compensation: $180K – $280K" in candidate.notes


def test_discover_ashby_api_marks_partial_when_detail_fetch_fails(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Example Ashby",
        url="https://jobs.ashbyhq.com/example",
        discovery_mode="ashby_api",
        last_checked=None,
        cadence_group="every_3_runs",
    )

    def fake_post_json(url: str, payload: object, timeout_seconds: int, headers: dict[str, str] | None = None, **kwargs):
        if payload["operationName"] == "ApiJobBoardWithTeams":
            return {
                "data": {
                    "jobBoard": {
                        "teams": [{"id": "sec", "externalName": "Security"}],
                        "jobPostings": [
                            {
                                "id": "lead-security-engineer",
                                "title": "Lead Security Engineer",
                                "teamId": "sec",
                                "locationName": "Remote",
                                "secondaryLocations": [],
                                "workplaceType": "Remote",
                                "employmentType": "Full-time",
                                "compensationTierSummary": "",
                            }
                        ],
                    }
                }
            }
        raise RuntimeError("detail endpoint unavailable")

    monkeypatch.setattr(discover_http, "post_json", fake_post_json)

    coverage = discover_jobs.discover_ashby_api(source, ["security"], timeout_seconds=5)

    assert coverage.matched_jobs == 1
    assert coverage.direct_job_pages_opened == 0
    assert coverage.status == "partial"
    assert any("Detail fetch failed" in limitation for limitation in coverage.limitations)


def test_discover_personio_page_falls_back_to_xml_feed(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Example Personio",
        url="https://example.jobs.personio.de/",
        discovery_mode="personio_page",
        last_checked=None,
        cadence_group="every_3_runs",
    )
    xml_feed = """<?xml version="1.0" encoding="UTF-8"?>
<workzag-jobs>
  <position>
    <id>4242</id>
    <name>Senior Security Engineer</name>
    <office>Berlin</office>
    <department>Engineering</department>
    <employmentType>permanent</employmentType>
    <jobDescriptions><jobDescription><name>About</name><value>ignored</value></jobDescription></jobDescriptions>
  </position>
  <position>
    <id>4243</id>
    <name>Sales Lead</name>
    <office>Berlin</office>
  </position>
</workzag-jobs>
"""

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        if url == source.url:
            return "<html><body><p>Careers page rendered without an embedded jobs payload.</p></body></html>"
        if url == "https://example.jobs.personio.de/xml":
            return xml_feed
        raise AssertionError(f"unexpected fetch_text({url})")

    monkeypatch.setattr(discover_http, "fetch_text", fake_fetch_text)

    coverage = discover_jobs.discover_personio_page(source, ["security"], timeout_seconds=5)

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 2
    assert coverage.matched_jobs == 1
    assert any("used XML feed" in limitation for limitation in coverage.limitations)
    candidate = coverage.candidates[0]
    assert candidate.title == "Senior Security Engineer"
    assert candidate.url == "https://example.jobs.personio.de/job/4242"
    assert candidate.location == "Berlin"


def test_workday_counts_valid_empty_responses_and_reports_listing_failures(monkeypatch):
    source = discover_jobs.SourceConfig(
        "Workday", "https://example.wd1.myworkdayjobs.com/Example", "workday_api", None, "every_run",
    )
    terms = ["empty", "malformed", "timeout"]
    attempted = []

    def post(url, payload, timeout, headers=None, **kwargs):
        term = payload["searchText"]
        attempted.append(term)
        if term == "timeout":
            raise TimeoutError("internal detail must not reach coverage")
        if term == "malformed":
            return {"total": "bad", "jobPostings": []}
        return {"total": 0, "jobPostings": []}

    monkeypatch.setattr(discover_http, "post_json", post)
    coverage = discover_jobs.discover_workday_api(source, terms, 5)
    # The timeout gets three first-pass attempts and one later recovery probe.
    assert attempted == ["", *terms, "timeout", "timeout", "malformed", "timeout"]
    assert coverage.search_terms_tried == terms
    assert coverage.status == "partial"
    assert coverage.listing_pages_scanned == 0
    assert "empty=0p/0" in coverage.result_pages_scanned
    assert any("TimeoutError" in note for note in coverage.limitations)
    assert not any("internal detail" in note for note in coverage.limitations)

    failed = discover_jobs.discover_workday_api(source, ["malformed", "timeout"], 5)
    assert failed.status == "failed"
    recovered = discover_jobs.discover_workday_api(source, ["empty"], 5)
    assert recovered.status == "complete"



@pytest.mark.parametrize(
    ("retry_after", "sustained", "expected_requests", "expected_waits"),
    [
        # A refused term gets three attempts, never hides later terms, and is tried again at the end.
        ("2", False, "- privacy privacy privacy security architect privacy privacy privacy", [2] * 5),
        ("Sat, 26 Dec 2026 12:00:02 GMT", False,
         "- privacy privacy privacy security architect privacy privacy privacy", [2] * 5),
        ("invalid", False, "- privacy privacy privacy security architect privacy privacy privacy", [1] * 5),
        # After a failed page the next ones are single probes; five failures in a row earn a pause.
        ("2", True, "- - - - privacy security architect privacy privacy privacy security architect",
         [2] * 6 + [30] + [2] * 4),
        # The scan ends when a cooldown does not fit in the 120 seconds it may wait in total.
        ("12", True, "- - - - privacy security architect privacy privacy", [12] * 6 + [30, 12]),
        ("31", True, "- - - -", [31] * 3),
        ("121", True, "-", []),
    ],
)
def test_workday_listing_throttle_honors_retry_after_within_the_wait_budget(
    monkeypatch, retry_after, sustained, expected_requests, expected_waits,
):
    from datetime import UTC, datetime
    from io import BytesIO
    from types import SimpleNamespace
    from urllib.error import HTTPError

    source = discover_jobs.SourceConfig(
        "Workday", "https://example.wd1.myworkdayjobs.com/Example", "workday_api", None, "every_run",
    )
    attempted = []
    waits = []

    class Response(BytesIO):
        headers = SimpleNamespace(get_content_charset=lambda: "utf-8", get=lambda *a: None)

    def urlopen(request, **kwargs):
        term = json.loads(request.data)["searchText"]
        attempted.append(term)
        if term == "privacy" or sustained:
            raise HTTPError(request.full_url, 429, "Too Many Requests", {"Retry-After": retry_after}, None)
        jobs = [{"title": "Security Architect", "externalPath": "/job/123"}] if term == "security" else []
        return Response(json.dumps({"total": len(jobs), "jobPostings": jobs}).encode())

    monkeypatch.setattr(discover_http, "urlopen", urlopen)
    monkeypatch.setattr(discover_http.time, "sleep", waits.append)
    monkeypatch.setattr(discover_http.time, "time", lambda: datetime(2026, 12, 26, 12, tzinfo=UTC).timestamp() + sum(waits))
    monkeypatch.setattr(discover_http.time, "monotonic", lambda: sum(waits))
    monkeypatch.setattr("discover.pacing.random.uniform", lambda *a: 1.0)
    monkeypatch.setattr(discover_http, "fetch_json", lambda *_: {
        "jobPostingInfo": {"jobDescription": "<p>Review secure system designs.</p>"},
    })

    coverage = discover_jobs.discover_workday_api(source, ["privacy", "security", "architect"], 5)

    terms = ["privacy", "security", "architect"]
    assert [term or "-" for term in attempted] == expected_requests.split()
    if retry_after.isdecimal():
        assert [wait for wait in waits if wait >= 1] == pytest.approx(expected_waits)
    else:
        assert sum(waits) < 30
    assert coverage.search_terms_tried == [term for term in terms if term in attempted]
    assert coverage.status == ("failed" if sustained else "partial")
    assert any("HTTP 429" in note or "cooldown" in note for note in coverage.limitations)
    assert any("terms skipped" in note for note in coverage.limitations) is ("architect" not in attempted)
    if sustained:
        assert coverage.candidates == []
    else:
        assert [(job.url, job.description) for job in coverage.candidates] == [
            (f"{source.url}/job/123", "Review secure system designs."),
        ]


def test_workday_preserves_first_page_when_later_offset_fails(monkeypatch):
    from discover.sources import workday

    monkeypatch.setattr(workday, "WORKDAY_RESULTS_PAGE_SIZE", 2)
    source = discover_jobs.SourceConfig(
        "Workday", "https://example.wd1.myworkdayjobs.com/Example", "workday_api", None, "every_run",
    )
    offsets = []
    detail_calls = []

    def post(url, payload, timeout, headers=None, **kwargs):
        offset = payload["offset"]
        offsets.append(offset)
        if offset:
            raise TimeoutError()
        job = {"externalPath": "/job/Security-Engineer_R-123", "title": "Security Engineer"}
        return {"total": 3, "jobPostings": [job, job]}

    def detail(url, timeout):
        detail_calls.append(url)
        return {"jobPostingInfo": {"jobReqId": "R-123", "jobDescription": "<p>Perform security reviews.</p>"}}

    monkeypatch.setattr(discover_http, "post_json", post)
    monkeypatch.setattr(discover_http, "fetch_json", detail)
    coverage = discover_jobs.discover_workday_api(source, ["security"], 5)
    assert coverage.status == "partial"
    # The board page, bounded recovery of the second page, and the term's own first page.
    assert offsets == [0, 2, 2, 2, 2, 0]
    assert coverage.listing_pages_scanned == 2
    assert coverage.enumerated_jobs == 1
    assert len(detail_calls) == 1
    assert [(job.posting_id, job.description) for job in coverage.candidates] == [
        ("R-123", "Perform security reviews."),
    ]


@pytest.mark.parametrize("failure", ["http", "shape", "empty", "repeated", None])
def test_microsoft_pagination_keeps_distinct_jobs_and_reports_incomplete_terms(monkeypatch, failure):
    from urllib.error import HTTPError

    source = discover_jobs.SourceConfig("Microsoft", "https://apply.careers.microsoft.com/careers",
                                       "eightfold_api", None, "every_run")
    offsets = []

    def row(posting):
        return {"id": posting, "name": f"Security Engineer {posting}", "positionUrl": f"/careers/job/{posting}"}

    def fetch(url, timeout, **kwargs):
        start = int(parse_qs(urlparse(url).query)["start"][0])
        offsets.append(start)
        if start == 0:
            return {"data": {"count": 3, "positions": [row(1), row(2)]}}
        if failure == "http":
            raise HTTPError(url, 503, "Service Unavailable", {}, None)
        if failure == "shape":
            return {"data": {"positions": {"reason": "unavailable"}}}
        if failure == "empty":
            return {"data": {"count": 2, "positions": []}}
        if failure == "repeated":
            return {"data": {"count": 3, "positions": [row(2), row(1)]}}
        return {"data": {"count": 2, "positions": [row(2), row(3)]}}

    monkeypatch.setattr(discover_http, "fetch_json", fetch)
    coverage = discover_jobs.discover_eightfold_api(source, ["security"], timeout_seconds=5)
    assert offsets == [0, 2]
    assert coverage.enumerated_jobs == (2 if failure else 3)
    assert {c.posting_id for c in coverage.candidates} == ({"1", "2"} if failure else {"1", "2", "3"})
    assert coverage.status == ("partial" if failure else "complete")
    if failure:
        assert any("offset 2" in note for note in coverage.limitations)
    if failure == "http":
        assert any("HTTP 503" in note for note in coverage.limitations)


@pytest.mark.parametrize("bad_row", [{"id": 2, "locations": [None]}, None])
def test_eightfold_skips_bad_rows_at_a_later_offset(monkeypatch, bad_row):
    source = discover_jobs.SourceConfig("Microsoft", "https://apply.careers.microsoft.com/careers",
                                       "eightfold_api", None, "every_run")
    offsets = []

    def fetch(url, timeout, **kwargs):
        offset = int(parse_qs(urlparse(url).query)["start"][0])
        offsets.append(offset)
        rows = {
            0: [{"id": 1, "name": "Security Engineer", "positionUrl": "/careers/job/1"}],
            1: [bad_row, {"id": 3, "name": "Security Architect", "positionUrl": "/careers/job/3"}],
            3: [],
        }
        return {"data": {"count": 3, "positions": rows[offset]}}

    monkeypatch.setattr(discover_http, "fetch_json", fetch)
    coverage = discover_jobs.discover_source(source, ["security"], timeout_seconds=5)
    assert offsets == [0, 1, 3]
    assert coverage.status == "partial"
    assert coverage.enumerated_jobs == 2
    assert {job.posting_id for job in coverage.candidates} == {"1", "3"}
    assert any("malformed" in warning and "offset 1" in warning for warning in coverage.limitations)

@pytest.mark.parametrize("failure", ["503", "408", "truncated-json", "tls-eof"])
def test_read_only_workable_search_retries_a_transient_later_page(monkeypatch, failure):
    import ssl
    from email.message import Message
    from io import BytesIO
    from urllib.error import HTTPError, URLError

    from discover import http
    from discover.core import SourceConfig, discover_source

    source = SourceConfig("Example", "https://apply.workable.com/example/", "workable_api", None, "every_run")
    requests = []
    clock = [1800000000.0]

    def transport(request, **kwargs):
        token = json.loads(request.data).get("token")
        requests.append(token)
        if requests == [None, "second-page"]:
            if failure in {"408", "503"}:
                raise HTTPError(request.full_url, int(failure), "Try again", Message(), None)
            if failure == "tls-eof":
                raise URLError(ssl.SSLEOFError(ssl.SSL_ERROR_EOF, "Peer closed the handshake"))
            body = b'{"total": 2, "results": [{"title": "Engineer'
        else:
            page = {"total": 2, "results": [{"title": "Engineer 2", "shortcode": "2"}]}
            if token is None:
                page = {"total": 2, "results": [{"title": "Engineer 1", "shortcode": "1"}], "nextPage": "second-page"}
            body = json.dumps(page).encode()
        response = BytesIO(body)
        response.headers = Message()
        return response

    monkeypatch.setattr(http, "urlopen", transport)
    monkeypatch.setattr(http.time, "time", lambda: clock[0])
    monkeypatch.setattr(http.time, "sleep", lambda delay: clock.__setitem__(0, clock[0] + delay))

    coverage = discover_source(source, ["engineer"], 5)

    assert requests == [None, "second-page", "second-page"]
    assert {candidate.posting_id for candidate in coverage.candidates} == {"1", "2"}
    assert coverage.status == "complete"
