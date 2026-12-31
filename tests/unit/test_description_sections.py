import pytest

from discover import helpers
from discover.core import Candidate
from discover.descriptions import description_status


@pytest.fixture
def job():
    return Candidate("Example", "Engineer", "https://example.org/1", "https://example.org")


def test_sections_keep_the_first_heading_and_only_distinct_bodies(job):
    job.description_failure_reason = "timeout"
    expected = "Ihre Aufgaben: Geräte prüfen. Ihr Profil: Erfahrung im Labor. Flexible Arbeitszeiten."
    helpers.set_candidate_description_sections(
        job,
        [
            (" Ihre  Aufgaben: ", " Geräte\nprüfen. "),
            ("Tätigkeiten", "Geräte prüfen."),
            ("Standort", "  "),
            ("Ihr Profil", "Erfahrung im Labor."),
        ],
        extra_sections=[("Überblick", "Erfahrung  im Labor."), ("", "Flexible Arbeitszeiten.")],
        char_budget=len(expected),
        source="structured_data",
    )
    assert job.description == expected
    assert job.description_truncated is False
    assert job.description_source == "structured_data"
    assert job.description_failure_reason is None


def test_unpunctuated_text_keeps_the_next_role_heading_recognizable(job):
    helpers.set_candidate_description_sections(job, [
        ("", "Standort Berlin"),
        ("Anforderungen", "Fachkenntnisse in der Messtechnik"),
    ])
    assert description_status(job.description) == "usable"


def test_long_duties_leave_room_for_qualifications_before_extras(job):
    helpers.set_candidate_description_sections(
        job,
        [
            ("Responsibilities", "Develop sensors. " * 400),
            ("Minimum Qualifications", "Degree in physics."),
            ("Preferred Qualifications", "Experience with radar."),
        ],
        extra_sections=[("Benefits", "Free lunches.")],
        source="listing_api",
    )
    assert job.description.startswith("Responsibilities: Develop sensors.")
    assert "Minimum Qualifications: Degree in physics." in job.description
    assert "Preferred Qualifications: Experience with radar." in job.description
    assert "Benefits" not in job.description
    assert 3900 < len(job.description) <= 4000
    assert job.description_truncated is True
    assert job.description_source == "listing_api"


def test_two_long_role_sections_retain_evidence_from_both(job):
    helpers.set_candidate_description_sections(
        job, [("Tasks", "Build interfaces. " * 50), ("Requirements", "Strong C++ skills. " * 50)],
        char_budget=130,
    )
    assert job.description.startswith("Tasks: Build interfaces.")
    assert "Requirements: Strong C++ skills." in job.description
    assert len(job.description) <= 130
    assert job.description_truncated is True


def test_omitting_only_optional_content_counts_as_truncation(job):
    expected = "Tasks: Repair equipment."
    helpers.set_candidate_description_sections(
        job, [("Tasks", "Repair equipment.")], extra_sections=[("About us", "Our company.")],
        char_budget=len(expected),
    )
    assert job.description == expected
    assert job.description_truncated is True


def test_optional_sections_use_only_space_left_after_the_role(job):
    helpers.set_candidate_description_sections(
        job, [("Tasks", "Repair equipment.")],
        extra_sections=[("Overview", "We design medical devices. " * 10), ("Benefits", "Free lunches.")],
        char_budget=90,
    )
    assert job.description.startswith("Tasks: Repair equipment. Overview: We design medical devices.")
    assert "Benefits" not in job.description
    assert len(job.description) <= 90
    assert job.description_truncated is True


def test_extra_sections_can_supply_a_fallback_and_keep_a_prior_truncation(job):
    job.description_truncated = True
    helpers.set_candidate_description_sections(job, [], extra_sections=[("", "Studio in Berlin.")])
    assert job.description == "Studio in Berlin."
    assert job.description_truncated is True


@pytest.mark.parametrize("budget", [1, 2, 3])
def test_tiny_budgets_retain_body_text_instead_of_a_heading_or_ellipsis(job, budget):
    helpers.set_candidate_description_sections(
        job, [("Responsibilities", "Design optics."), ("Qualifications", "Lab experience.")],
        char_budget=budget,
    )
    assert job.description == "Design"[:budget]
    assert job.description_truncated is True


@pytest.mark.parametrize(("sections", "budget"), [
    ([("Tasks", " ")], 100),
    ([("Tasks", "Maintain equipment.")], 0),
    ([("Tasks", "Maintain equipment.")], -1),
])
def test_empty_writes_leave_the_existing_description_and_diagnostics_alone(job, sections, budget):
    job.description = "Existing summary."
    job.description_source = "html"
    job.description_failure_reason = "timeout"
    helpers.set_candidate_description_sections(job, sections, source="detail_api", char_budget=budget)
    assert job.description == "Existing summary."
    assert job.description_source == "html"
    assert job.description_failure_reason == "timeout"
    assert job.description_truncated is False
