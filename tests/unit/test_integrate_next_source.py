from __future__ import annotations

import integrate_next_source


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

    selected, reason = integrate_next_source.select_next_source(
        config,
        state,
        today="2026-04-21",
    )

    assert reason == "selected"
    assert selected["id"] == "high"


def test_select_next_source_force_allows_same_day_attempt():
    config = {"sources": [{"id": "attempted", "name": "Attempted Today"}]}
    state = {
        "attempted": {
            "last_checked": None,
            "integration": {"status": "pending", "priority": 100, "last_attempted": "2026-04-21"},
        }
    }

    selected, _reason = integrate_next_source.select_next_source(
        config,
        state,
        today="2026-04-21",
        force=True,
    )

    assert selected["id"] == "attempted"


def test_update_integration_state_clears_stale_ticket_fields_on_pass():
    state_entry = {
        "last_checked": None,
        "integration": {
            "status": "deferred",
            "next_action": "config_native_filters",
            "last_ticket_summary": "old ticket",
            "last_note": "old note",
        },
    }

    integrate_next_source.update_integration_state(
        state_entry,
        today="2026-05-05",
        status="pass",
    )

    integration = state_entry["integration"]
    assert integration["status"] == "pass"
    assert integration["last_attempted"] == "2026-05-05"
    assert "next_action" not in integration
    assert "last_ticket_summary" not in integration
    assert "last_note" not in integration


def test_passed_source_with_unverified_canaries_still_gets_selected():
    config = {'sources': [{'id': 'example', 'name': 'Example'}]}
    state = {'example': {'integration': {'status': 'pass', 'canary': {'title': 'Known vacancy', 'url': 'https://jobs.example.test/42'}}}}
    selected, _ = integrate_next_source.select_next_source(config, state, today='2026-11-17')
    assert selected['id'] == 'example'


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

    selected, _ = integrate_next_source.select_next_source(config, state, today="2026-11-18")
    assert selected is None

    selected, _ = integrate_next_source.select_next_source(
        config, state, today="2026-11-18", requested_source="example",
    )
    assert selected["id"] == "example"
