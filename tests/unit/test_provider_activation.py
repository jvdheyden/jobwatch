"""Local provider verification and activation contracts."""

import os

import pytest

import provider_repair
from source_config import write_json_atomic
from discover.descriptions import original_role_excerpt


@pytest.mark.parametrize("interrupt", ["before", "after"])
def test_interrupted_activation_never_leaves_partial_source(tmp_path, monkeypatch, interrupt):
    path = tmp_path / "provider.py"
    path.write_bytes(b"old")
    path.chmod(0o640)
    replace = os.replace

    def stop(source, dest):
        if interrupt == "after":
            replace(source, dest)
        raise KeyboardInterrupt

    monkeypatch.setattr(os, "replace", stop)
    with pytest.raises(KeyboardInterrupt):
        provider_repair.activate(path, b"old", b"new")
    assert path.read_bytes() == (b"old" if interrupt == "before" else b"new")
    assert path.stat().st_mode & 0o777 == 0o640
    assert [p for p in tmp_path.iterdir() if p.is_file()] == [path]


@pytest.mark.parametrize("heading", ["What you’ll do", "Responsibilities", "Ihre Aufgaben"])
def test_official_excerpt_includes_characters_lost_by_classifier_folding(heading):
    duty = f"{heading}: Build software for München and 東京"
    page = f"Über uns. {duty}. Requirements: Experience in Python."
    assert original_role_excerpt(page) == duty
    assert not original_role_excerpt(page + " " + page)


@pytest.mark.parametrize("title, response", [
    ("Product Manager", {"title": "Openings", "url": "/openings", "results": [
        {"title": "Product\nManager", "url": "/23", "job": {"department": {"id": "5", "name": "Engineering"}}}
    ]}),
    ("Lead", {"data": [{"title": "Lead", "url": "/23", "duties": "<p>Work with the product<br>manager</p>"}]}),
    ("Lead", {"data": [{"title": "Lead", "url": "/23", "team": {"role": "manager", "unit": "Product"},
                        "attachments": [{"title": "Job profile", "url": "/profile.pdf"}]}]}),
    ("Lead", {"results": [{"title": "Lead", "url": "/23", "skills": "Engineering", "sections": [{"title": "Office"}]}]}),
    ("Lead", '<a href="/23?utm_source=engineer">Lead</a>'),
])
@pytest.mark.parametrize("phase", ["fresh", "frozen"])
def test_verify_matches_use_the_respective_response(tmp_path, phase, title, response):
    base = "https://example.test"
    inputs = {"terms": ["engineer", "product manager"]}
    jobs = {"candidates": [{"title": title, "url": base + "/23"}]}
    samples = {"fresh": {"candidates": []}, "frozen": {"candidates": []}}
    for name in samples:
        write_json_atomic(tmp_path / name / "feed.json", {"calls": [{
            "key": "catalog", "url": base + "/openings", "response": response if name == phase else {"data": []},
        }]})

    def verify():
        provider_repair.verify_listing(tmp_path / "frozen", tmp_path / "fresh", inputs, [],
                                       samples["fresh"], samples["frozen"])

    with pytest.raises(ValueError, match="Missing or conflicting matching job"):
        verify()
    samples[phase] = jobs
    verify()


@pytest.mark.parametrize("phase", ["fresh", "frozen"])
@pytest.mark.parametrize("unresolved", [
    {"id": "3", "name": "Product Manager"},
    {"id": "3", "text": "Product Manager"},
    {"url": "/3", "duties": "Work with our product manager."},
])
def test_feed_heading_cannot_hide_a_matching_unresolved_row(tmp_path, phase, unresolved):
    base = "https://example.test"
    known = {"title": "Engineer", "url": base + "/23"}
    sample = {"candidates": [known]}
    for name in ("fresh", "frozen"):
        results = [known, unresolved] if name == phase else [known]
        write_json_atomic(tmp_path / name / "feed.json", {"calls": [{
            "key": "catalog", "url": base + "/openings",
            "response": {"title": "Openings", "url": "/openings", "results": results},
        }]})
    with pytest.raises(ValueError, match="identity"):
        provider_repair.verify_listing(tmp_path / "frozen", tmp_path / "fresh",
                                       {"terms": ["engineer", "product manager"]}, [], sample, sample)
