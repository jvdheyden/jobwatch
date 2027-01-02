"""Local provider verification and activation contracts."""

import os

import pytest

import provider_repair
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


@pytest.mark.parametrize("response", [
    {"title": "Openings", "url": "/openings", "results": [
        {"title": "Product\nManager", "url": "/23", "job": {"department": {"id": "5", "name": "Engineering"}}}
    ]},
    {"data": [{"title": "Lead", "url": "/23", "duties": "<p>Work with the product<br>manager</p>"}]},
    {"data": [{"title": "Lead", "url": "/23", "team": {"role": "manager", "unit": "Product"}}]},
    '<a href="/23?utm_source=engineer">Lead</a>',
])
@pytest.mark.parametrize("phase", ["fresh", "frozen"])
def test_verify_matches_use_the_respective_response(tmp_path, phase, response):
    from source_config import write_json_atomic

    base = "https://example.test"
    inputs = {"terms": ["engineer", "product manager"]}
    jobs = {"candidates": [{"title": "Product Manager" if isinstance(response, dict) and "results" in response
                            else "Lead", "url": base + "/23"}]}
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
