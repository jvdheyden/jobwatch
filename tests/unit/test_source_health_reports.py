from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from health import observations
from health.reports import inspect_source, render, report


def _source(source_id, **kwargs):
    return {
        "source": source_id.title(),
        "source_id": source_id,
        "source_key": "a" * 64,
        "provider_id": "test-provider",
        "config_fingerprint": "b" * 64,
        "subscription_id": "c" * 64,
        "overall": "healthy",
        "availability": "healthy",
        "enumeration": "healthy",
        "descriptions": "unknown",
        "last_checked": "2026-12-30",
        "last_complete": "2026-12-30",
        **kwargs,
    }


def _assessment(track, *sources):
    return {"schema_version": 1, "track": track, "date": "2026-12-30", "sources": list(sources), "changes": []}


def _register(root, track):
    path = root / "tracks" / track
    path.mkdir(parents=True, exist_ok=True)
    (path / "sources.json").write_text("{}", encoding="utf-8")
    return path


def _write(root, current):
    _register(root, current["track"])
    path = root / "artifacts/source-health/current" / f"{current['track']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(current), encoding="utf-8")
    return path


def _evidence(source, **kwargs):
    return {
        **{field: source[field] for field in ("source_id", "source_key", "provider_id",
                                             "subscription_id", "config_fingerprint")},
        "date": "2026-12-30",
        "origin": "live",
        "execution_status": "failed",
        "reasons": ["access_denied"],
        "inferred_reasons": ["access_denied"],
        **kwargs,
    }


def test_subscriber_renders_dimensions_advice_and_recoveries_in_isolation(tmp_path):
    failure = _source(
        "localized",
        source="München | [Board](invalid-target) <script>\n# Équipe",
        overall="failing",
        availability="failing",
        enumeration="unknown",
        persistent=True,
        since="2026-12-28",
        action_code="execution_failed",
        action="OPEN https://example.invalid/?query=PRIVATE_ACTION",
        description_coverage={"total": 9, "usable": 6, "ambiguous": 1, "missing": 2},
    )
    recovered = _source("recovered", last_recovered="2026-12-29")
    unknown = _source("new", overall="unknown", availability="unknown", enumeration="unknown", last_checked=None)
    stale = _source("stale", overall="unknown", stale=True, action_code="stale", last_checked="2026-09-01")
    current = _assessment("one", recovered, failure, stale, unknown, _source("which", source="Which?"))
    _write(tmp_path, current)
    _write(tmp_path, _assessment("two", _source("other", source="Another private track's board")))

    render(tmp_path, current)
    published = (tmp_path / "tracks/one/source_health.md").read_text(encoding="utf-8")
    assert published == report(tmp_path, "one")
    assert "München" in published and "Équipe" in published
    assert "Which?" in published
    assert r"\| \[Board\]\(invalid-target\)" in published
    assert "&lt;script&gt;" in published and "<script>" not in published
    assert "# Job site status" in published and "2026-12-28" in published
    assert "| Unable to check | Unable to check | Unknown | Unknown |" in published
    assert "6/9 usable (1 ambiguous, 2 missing)" in published
    assert "We couldn't check this site" in published
    assert "Out of date" in published
    assert "Recovered** on 2026-12-29" in published
    assert "PRIVATE_ACTION" not in published
    assert "Another private track" not in published
    filtered = report(tmp_path, "one", unhealthy=True)
    assert "1 unknown" in filtered and "1 out of date" in filtered
    assert "Recovered" not in filtered and "| New |" not in filtered


def test_empty_and_healthy_assessments_are_distinct_from_missing_assessment(tmp_path):
    _write(tmp_path, _assessment("empty"))
    _write(tmp_path, _assessment(
        "healthy", _source("empty_board", description_coverage={"total": 0, "usable": 0, "ambiguous": 0, "missing": 0}),
    ))
    _register(tmp_path, "unchecked")
    _write(tmp_path, _assessment("unknown", _source("no_data", overall="unknown")))

    assert "No job sites configured." in report(tmp_path, "empty")
    assert "No sample" in report(tmp_path, "healthy")
    assert "No sites currently need follow-up." in report(tmp_path, "healthy", unhealthy=True)
    with pytest.raises(ValueError, match="No current"):
        report(tmp_path, "unchecked")

    overview = report(tmp_path)
    assert "Warning for `unchecked`" in overview
    assert "`empty` assessed" in overview
    assert "`healthy` assessed" in overview
    assert "`healthy` assessed" not in report(tmp_path, unhealthy=True)
    assert "`unknown` assessed" not in report(tmp_path, unhealthy=True)
    assert "1 unknown" in report(tmp_path, unhealthy=True)
    assert "No active issues in the available assessments." in overview


def test_incident_dispositions_survive_reports_without_promoting_muted_sources(tmp_path):
    def affected(name, key, status, until=None):
        return _source(
            name, overall="failing", availability="failing", persistent=True, action_code="execution_failed",
            incident={"id": key * 32, "status": status, "detected": "2026-12-29", "snoozed_until": until,
                      "comment": "PRIVATE_NOTE"},
        )

    current = _assessment(
        "one", affected("open", "1", "attention_required"), affected("muted", "2", "acknowledged"),
        affected("later", "3", "snoozed", "2027-01-03"), _source("back", since="2026-12-30"),
    )
    _write(tmp_path, current)
    _write(tmp_path, _assessment("two", affected("other", "4", "attention_required")))
    render(tmp_path, current)
    subscriber = (tmp_path / "tracks/one/source_health.md").read_text()
    priority = subscriber.split("## Needs attention")[1].split("##")[0]
    assert "Open" in priority and "Muted" not in priority and "Later" not in priority
    assert "4" * 32 not in subscriber and "4" * 32 not in report(tmp_path, "one", unhealthy=True)
    assert "Current issue" not in inspect_source(tmp_path, "one", "back")

    overview = (tmp_path / "artifacts/source-health/overview.md").read_text()
    machine = (tmp_path / "artifacts/source-health/overview.json").read_text()
    assert "PRIVATE" not in machine
    issues = {entry["source_id"]: entry for entry in json.loads(machine)["issues"]}
    assert set(list(issues)[:2]) == {"open", "other"}
    assert issues["open"]["priority"] == "High"
    assert issues["muted"]["priority"] == issues["later"]["priority"] == "Monitor"
    assert issues["later"]["incident"] == {
        "id": "3" * 32, "status": "snoozed", "detected": "2026-12-29", "snoozed_until": "2027-01-03",
    }
    for source, key, status in (
        ("open", "1", "Attention required"), ("muted", "2", "Acknowledged"), ("later", "3", "Snoozed until 2027-01-03"),
    ):
        label = {"open": "Needs attention", "muted": "Marked as seen"}.get(source, status)
        assert label in subscriber and f"Issue `{key * 32}` since 2026-12-29" in subscriber
        assert "PRIVATE" not in subscriber
        for text in (overview, inspect_source(tmp_path, "one", source)):
            assert status in text and key * 32 in text and "2026-12-29" in text
            assert "PRIVATE" not in text


def test_operator_correlates_same_board_signal_without_merging_subscriptions(tmp_path):
    board_a = _source("a", source="Board", overall="failing", availability="failing", persistent=True)
    board_b = _source("b", source="Same board renamed", overall="degraded", availability="degraded",
                      config_fingerprint="e" * 64, subscription_id="d" * 64)
    different_board = _source("c", source="Board", source_key="e" * 64,
                              overall="failing", availability="failing")
    other_date = _source("d", overall="degraded", availability="degraded", last_checked="2026-12-29")
    retrieval_scope = _source("e", overall="degraded", enumeration="degraded", availability="healthy")
    states = {"one": board_a, "two": board_b, "three": different_board, "four": other_date, "five": retrieval_scope}
    for track, board in states.items():
        board["evidence"] = _evidence(board, date=board["last_checked"])
        _write(tmp_path, _assessment(track, board))

    corrupted = _write(tmp_path, _assessment("broken"))
    corrupted.write_text('{"exception":"PRIVATE_ERROR",', encoding="utf-8")
    _register(tmp_path, "pending")
    _write(tmp_path, _assessment("wrong"))
    wrong_path = tmp_path / "artifacts/source-health/current/wrong.json"
    wrong_path.write_text(json.dumps(_assessment("two", board_b)), encoding="utf-8")

    render(tmp_path, _assessment("one", board_a))
    path = tmp_path / "artifacts/source-health/overview.json"
    persisted = path.read_bytes()
    overview = json.loads(persisted)
    assert {issue["track"]: issue["categories"] for issue in overview["issues"]} == {
        "one": ["availability"], "two": ["availability"], "three": ["availability"],
        "four": ["availability"], "five": ["enumeration"],
    }
    assert overview["issues"][0]["priority"] == "High"
    assert overview["shared_evidence"] == [{
        "source_key": board_a["source_key"], "provider_id": "test-provider", "date": "2026-12-30",
        "signal": "access_denied", "provenance": "inferred", "tracks": ["one", "two"],
    }]
    assert {warning["track"] for warning in overview["warnings"]} == {"broken", "pending", "wrong"}
    assert "PRIVATE_ERROR" not in persisted.decode()
    assert "provider-wide outage" in report(tmp_path)
    assert "`two`" not in report(tmp_path, "one")
    render(tmp_path, _assessment("one", board_a))
    assert path.read_bytes() == persisted


def test_inspect_bounds_and_filters_attempts_and_omits_raw_text(tmp_path, monkeypatch):
    source = _source("board", action_code="missing_descriptions", overall="degraded",
                     descriptions="degraded", checks=3, streaks={"missing": 2})
    source["evidence"] = _evidence(
        source, reasons=["access_denied", "timeout", "PRIVATE_CODE"],
        limitation="PRIVATE_LIMITATION", exception="PRIVATE_EXCEPTION", enumerated_jobs=6,
        review={"queued": 2, "reviewed": 1, "query": "PRIVATE_QUERY"},
        description_coverage={"total": 6, "usable": 1, "missing": 4, "ambiguous": 1},
    )
    _write(tmp_path, _assessment("one", source))
    history = [
        {"track": "one", "date": f"2026-12-{day}", "run_id": f"{day:032x}", "origin": "live",
         "sources": [
             _evidence(source, listing_pages_scanned=day),
             _evidence(source, subscription_id="d" * 64, listing_pages_scanned=700),
             _evidence(source, config_fingerprint="d" * 64, listing_pages_scanned=999),
         ]}
        for day in range(22, 32)
    ]
    history.append({**history[-2], "track": "two", "run_id": "a" * 32})
    monkeypatch.setattr(observations, "read_observations", lambda _root, _track: history)

    before = sorted(path.relative_to(tmp_path) for path in tmp_path.rglob("*"))
    text = inspect_source(tmp_path, "one", "board")
    assert "Latest assessment evidence" in text
    assert "Observed reasons from description checks: timeout" in text and "Inferred reasons for the incomplete search: access_denied" in text
    assert "1/6 usable (1 ambiguous, 4 missing)" in text
    assert "2 queued, 1 reviewed" in text
    assert "Current streaks (2 missing)" in text
    assert text.count("### 2026-12-") == 5
    assert text.index("### 2026-12-30") < text.index("### 2026-12-26")
    assert "### 2026-12-31" not in text and "### 2026-12-25" not in text
    assert "700" not in text and "999" not in text and "PRIVATE" not in text
    assert "a" * 32 not in text
    assert sorted(path.relative_to(tmp_path) for path in tmp_path.rglob("*")) == before


def test_path_traversal_and_cross_track_symlinks_are_rejected(tmp_path):
    real_track = _write(tmp_path, _assessment("one", _source("board")))
    _register(tmp_path, "two")
    real_track.with_name("two.json").symlink_to(real_track)
    with pytest.raises(ValueError, match="Invalid.*slug"):
        report(tmp_path, "../one")
    with pytest.raises(ValueError, match="symbolic link"):
        report(tmp_path, "two")
    with pytest.raises(ValueError, match="Invalid.*source ID"):
        inspect_source(tmp_path, "one", "../../board")
    report_file = tmp_path / "tracks/one/source_health.md"
    target = tmp_path / "tracks/two/private.md"
    target.write_text("unchanged", encoding="utf-8")
    report_file.symlink_to(target)
    with pytest.raises(ValueError, match="symbolic link"):
        render(tmp_path, _assessment("one", _source("board")))
    assert target.read_text(encoding="utf-8") == "unchanged"


def test_concurrent_reports_use_canonical_current_without_losing_other_tracks(tmp_path):
    stale_caller = _assessment("one", _source("board_old", overall="failing"))
    updated_caller = _assessment("one", _source("board_new", overall="failing", availability="failing"))
    second_track = _assessment("two", _source("other_board", overall="degraded", descriptions="degraded"))
    _write(tmp_path, updated_caller)
    _write(tmp_path, second_track)

    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(render, tmp_path, stale_caller)
        second = workers.submit(render, tmp_path, second_track)
        first.result()
        second.result()

    overview = json.loads((tmp_path / "artifacts/source-health/overview.json").read_text(encoding="utf-8"))
    assert [issue["source_id"] for issue in overview["issues"]] == ["board_new", "other_board"]
    subscriber = (tmp_path / "tracks/one/source_health.md").read_text(encoding="utf-8")
    assert "board_new" in subscriber and "board_old" not in subscriber
    assert (tmp_path / "tracks/two/source_health.md").is_file()
