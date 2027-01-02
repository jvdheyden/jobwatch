from __future__ import annotations

from copy import deepcopy

import pytest

from integrate_next_source import select_sources


def test_select_next_source_uses_priority_and_skips_attempted_today():
    config = {
        "sources": [
            {"id": "low", "name": "Low Priority"},
            {"id": "high", "name": "High Priority"},
            {"id": "attempted", "name": "Attempted Today"},
        ]
    }
    state = {
        "low": {"last_checked": None, "integration": {"status": "pending", "priority": 1}},
        "high": {"last_checked": None, "integration": {"status": "pending", "priority": 20}},
        "attempted": {
            "last_checked": None,
            "integration": {"status": "pending", "priority": 100, "last_attempted": "2026-04-21"},
        },
    }

    selected = select_sources(
        config,
        state,
        today="2026-04-21",
    )

    assert selected[0]["id"] == "high"


def test_select_next_source_force_allows_same_day_attempt():
    config = {"sources": [{"id": "attempted", "name": "Attempted Today"}]}
    state = {
        "attempted": {
            "last_checked": None,
            "integration": {"status": "pending", "priority": 100, "last_attempted": "2026-04-21"},
        }
    }

    selected = select_sources(
        config,
        state,
        today="2026-04-21",
        force=True,
    )

    assert selected[0]["id"] == "attempted"


def test_passed_source_with_unverified_canaries_still_gets_selected():
    config = {'sources': [{'id': 'example', 'name': 'Example'}]}
    state = {'example': {'integration': {'status': 'pass', 'canary': {'title': 'Known vacancy', 'url': 'https://jobs.example.test/42'}}}}
    selected = select_sources(config, state, today='2026-11-17')
    assert selected[0]['id'] == 'example'


def test_independently_verified_source_stays_out_of_the_default_queue():
    config = {"sources": [{"id": "example", "name": "Example"}]}
    state = {"example": {"integration": {
        "status": "pass",
        "verification": "independently_verified",
        "canaries": [{
            "id": "known_role", "source_id": "example", "title": "Known role",
            "url": "https://jobs.example.test/42", "provenance": "user_supplied",
            "availability": "live", "scope": "in_scope", "checked_on": "2026-11-17",
            "expires_on": "2026-12-01", "evidence_url": "https://jobs.example.test/42",
            "evidence_note": "User confirmed the posting on the official board.",
        }],
    }}}

    selected = select_sources(config, state, today="2026-11-18")
    assert selected == []

    selected = select_sources(
        config, state, today="2026-11-18", requested="example",
    )
    assert selected[0]["id"] == "example"

def test_ties_and_aliases_are_deterministic_without_initializing_state():
    config = {"sources": [{"id": sid, "name": name} for sid, name in
                          (("x", "Same"), ("a", "same"), ("third", "Alpha"), ("new", "New"))]}
    state = {sid: {"integration": {"status": "pending"}} for sid in ("x", "a", "third")}
    original = deepcopy(state)
    assert [s["id"] for s in select_sources(config, state, today="2026-04-20")] == ["third", "a", "x"]
    assert select_sources(config, state, requested="New", today="2026-04-20")[0]["id"] == "new"
    for query in ("SAME", "unknown", ""):
        with pytest.raises(ValueError):
            select_sources(config, state, requested=query, today="2026-04-20")
    assert state == original
