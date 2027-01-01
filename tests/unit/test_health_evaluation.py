from __future__ import annotations

import pytest

from health.evaluation import assess


BOARD = {
    "source": "Board", "source_id": "board", "source_key": "board-key", "provider_id": "feed",
    "subscription_id": "one-board", "config_fingerprint": "A", "cadence_group": "every_run",
}


def check(day, status="complete", *, hour=8, jobs=0, descriptions=None, config=BOARD, **fields):
    date = day if isinstance(day, str) else f"2026-01-{day:02d}"
    coverage = None
    if descriptions is not None:
        total, usable, missing = descriptions
        coverage = {"total": total, "usable": usable, "missing": missing, "ambiguous": total - usable - missing}
        jobs = max(jobs, total)
    source = {
        **config, "execution_status": status, "enumerated_jobs": jobs,
        "matched_jobs": coverage["total"] if coverage else 0,
        "description_coverage": coverage, "reasons": [], "inferred_reasons": [], **fields,
    }
    return {
        "track": "one", "schema_version": 1, "origin": "live", "date": date,
        "run_id": f"{date}-{hour}", "generated_at": f"{date}T{hour:02d}:00:00Z", "sources": [source],
    }


def current(*checks, as_of=None):
    return assess("one", [BOARD], list(checks), as_of or checks[-1]["date"])


def test_current_uses_only_configured_subscriptions_and_comparable_observations():
    other = {**BOARD, "source_id": "other", "subscription_id": "one-other"}
    runs = [
        check(1, "failed"), {**check(2, "failed"), "track": "another"},
        {**check(2, "failed"), "schema_version": 2}, check(3, "failed"), check(2, config=other),
    ]
    assert current(*runs)["sources"][0]["checks"] == 1
    empty = current(as_of="2026-01-02")
    assert empty["run_id"] is None and empty["changes"] == []
    source, = empty["sources"]
    assert source["overall"] == "unknown" and source["last_checked"] is None
    assert source["evidence"] is None and source["checks"] == 0


@pytest.mark.parametrize("changed", [{"provider_id": "html"}, {"source_key": "different"}, {"config_fingerprint": "B"}])
def test_configuration_boundaries_reset_even_when_returning_to_prior_scope(changed):
    first, middle = check(1, "failed"), check(2, "failed", **changed)
    assert current(first, middle)["sources"][0]["action_code"] == "configuration_changed"
    for day in (2, 3):
        last = check(day, "failed", hour=11)
        result = current(middle, first, last)
        source, = result["sources"]
        assert source["overall"] == "degraded" and source["checks"] == 1
        assert source["last_complete"] is None and result["changes"] == []


def test_retries_replace_the_same_date_per_subscription_without_repeating_warnings():
    first = check(1, "failed")
    second = check(2, "failed")
    repeated = check(2, "failed", hour=10, review={"untouched": 12})
    repeated["run_id"] = "000"  # Earlier lexical ID, later discovery time.
    assert current(first, second)["changes"][0]["kind"] == "new"
    result = current(repeated, second, first, as_of=second["date"])
    source, = result["sources"]
    assert source["checks"] == 2 and source["streaks"]["failed"] == 2
    assert source["evidence"]["review"] == {"untouched": 12}
    assert result["run_id"] == repeated["run_id"] and result["changes"] == []

    empty = {**check(2, hour=12), "sources": []}
    skipped = current(first, second, empty)
    assert skipped["run_id"] == empty["run_id"] and skipped["changes"] == []
    assert skipped["sources"][0]["evidence"]["run_id"] == second["run_id"]

    corrected = current(first, second, check(2, hour=11))
    assert corrected["sources"][0]["overall"] == "healthy" and corrected["changes"] == []
    changed = current(first, second, check(2, "partial", hour=11))
    assert changed["changes"][0]["action_code"] == "partial_no_results"


@pytest.mark.parametrize("status", ["failed", "partial"])
def test_failed_or_unproductive_checks_escalate_then_need_two_independent_successes(status):
    runs = [check(day, status) for day in (1, 2, 3)]
    first = current(runs[0])
    assert first["sources"][0]["overall"] == "degraded" and first["changes"] == []
    assert current(*runs[:2])["changes"][0]["overall"] == "failing"
    assert current(*runs)["changes"] == []
    recovering = current(*runs, check(4), check(4, hour=12))
    assert recovering["sources"][0]["overall"] == "recovering" and recovering["changes"] == []
    result = current(*runs, check(4), check(5))
    source, = result["sources"]
    assert source["overall"] == source["availability"] == source["enumeration"] == "healthy"
    assert source["descriptions"] == "unknown" and not source["persistent"]
    assert source["last_recovered"] == source["last_complete"] == "2026-01-05"
    recovery, = result["changes"]
    assert recovery["kind"] == "recovered"
    assert recovery["detected_after_days"] == 1 and recovery["recovered_after_days"] == 3


def test_partial_results_without_matches_are_not_failed_enumeration():
    runs = [check(day, "partial", jobs=20) for day in (1, 2, 3)]
    assert current(*runs[:2])["changes"] == []
    result = current(*runs)
    assert result["changes"][0]["action_code"] == "partial"
    source, = result["sources"]
    assert source["overall"] == "degraded" and source["enumeration"] == "unknown"
    assert source["persistent"] and source["streaks"]["no_results"] == 0
    assert current(check(1, "partial", jobs=None), check(2, "partial", jobs=None))["changes"] == []
    pagination = check(4, "partial", reasons=["pagination"], inferred_reasons=["pagination"])
    assert current(*runs, pagination)["sources"][0]["enumeration"] == "degraded"
    worsened = current(*runs, pagination, check(5, "partial"))
    assert worsened["changes"][0]["kind"] == "worsened"
    assert worsened["changes"][0]["overall"] == "failing"


def test_persistent_incident_advice_describes_current_results():
    empty = [check(day, "partial") for day in (1, 2)]
    result = current(*empty, check(3, "partial", jobs=100, descriptions=(20, 20, 0)))
    assert not result["changes"]
    source, = result["sources"]
    assert source["persistent"]
    assert source["action_code"] == "partial"
    assert "no listings" not in source["impact"]


def test_alternating_failures_and_empty_partials_do_not_hide_persistent_gaps():
    failed, empty = check(1, "failed"), check(2, "partial")
    assert current(failed, empty)["changes"][0]["overall"] == "failing"
    assert current(empty, check(3, "failed"))["changes"][0]["overall"] == "failing"
    mixed = current(check(1, "partial", jobs=5), empty, check(3, "partial", jobs=4))
    assert mixed["changes"][0]["overall"] == "degraded"
    assert mixed["sources"][0]["streaks"]["no_results"] == 0


def test_description_checks_need_adequate_samples_for_escalation_and_recovery():
    weak = [check(day, descriptions=(10, 1, 9)) for day in (1, 3)]
    small = check(2, descriptions=(4, 0, 4))
    assert current(weak[0], small)["changes"] == []
    incident = current(weak[0], small, weak[1])
    source, = incident["sources"]
    assert source["descriptions"] == source["overall"] == "failing"
    assert source["availability"] == source["enumeration"] == "healthy"
    assert incident["changes"][0]["detected_after_days"] == 2
    runs = [*weak, check(4, descriptions=(0, 0, 0)), check(5, descriptions=(4, 4, 0))]
    assert current(*runs)["sources"][0]["descriptions"] == "failing"
    runs += [check(6, descriptions=(10, 7, 0)), check(7, review={"untouched": 99})]
    assert current(*runs)["sources"][0]["overall"] == "recovering"
    assert current(*runs, check(8, descriptions=(5, 5, 0)))["changes"][0]["kind"] == "recovered"


def test_low_usable_is_distinct_from_missing_and_cannot_escalate_on_one_sample():
    weak = [check(day, descriptions=(5, 3, 0)) for day in (1, 2, 3)]
    assert current(*weak[:2])["changes"] == []
    event, = current(*weak)["changes"]
    assert event["overall"] == "degraded" and event["action_code"] == "low_usable"
    more = [check(day, descriptions=(10, 1, 9)) for day in (4, 5)]
    event, = current(*weak, *more)["changes"]
    assert event["kind"] == "worsened" and event["action_code"] == "missing_descriptions"


def test_competing_issues_report_the_new_problem_and_require_both_to_clear():
    missing = (10, 0, 10)
    bad = [check(day, descriptions=missing) for day in (1, 2)]
    failed = [check(day, "failed") for day in (3, 4)]
    change, = current(*bad, *failed)["changes"]
    assert change["kind"] == "worsened" and change["action_code"] == "execution_failed"
    assert current(*bad, *failed, check(5), check(6))["sources"][0]["overall"] == "failing"
    good = [check(day, descriptions=(10, 9, 0)) for day in (7, 8)]
    assert current(*bad, *failed, *good)["changes"][0]["kind"] == "recovered"
    failed_first = [check(day, "failed") for day in (1, 2)]
    partial = [check(day, "partial", descriptions=missing) for day in (3, 4)]
    change, = current(*failed_first, *partial)["changes"]
    assert change["kind"] == "worsened" and change["action_code"] == "missing_descriptions"
    assert change["started"] == "2026-01-03" and change["detected"] == "2026-01-04"


def test_description_recovery_waits_until_execution_is_also_healthy():
    runs = [check(day, descriptions=(5, 0, 5)) for day in (1, 2)]
    runs += [check(3, descriptions=(5, 5, 0)), check(4, "partial", descriptions=(5, 5, 0))]
    assert current(*runs)["changes"] == []
    assert current(*runs, check(5))["changes"][0]["kind"] == "recovered"


def test_sparse_monthly_evidence_expires_without_manufacturing_an_incident():
    runs = [check(day, "failed", cadence_group="every_month") for day in ("2026-01-01", "2026-02-01")]
    assert current(*runs)["sources"][0]["overall"] == "failing"
    after = current(*runs, as_of="2026-04-05")
    source, = after["sources"]
    assert source["stale"] and source["overall"] == "unknown" and not after["changes"]
    assert source["last_checked"] == "2026-02-01" and after["run_id"] is None
    assert current(*runs, check("2026-04-06", "failed"))["sources"][0]["checks"] == 1


def test_incident_identity_survives_escalation_partial_recovery_and_an_empty_issue_set():
    weak = [check(day, descriptions=(5, 3, 0)) for day in (1, 2, 3)]
    advisory = current(*weak)["sources"][0]["incident"]
    assert advisory["status"] == "monitoring" and advisory["detected"] == "2026-01-03"
    missing = [check(day, descriptions=(5, 0, 5)) for day in (4, 5)]
    active = current(*weak, *missing)["sources"][0]["incident"]
    assert active == {**advisory, "status": "attention_required"}
    good = check(6, descriptions=(5, 5, 0))
    assert current(*weak, *missing, good)["sources"][0]["incident"] == {**active, "status": "recovering"}
    cleared = check(7, "partial", descriptions=(5, 5, 0))
    waiting = current(*weak, *missing, good, cleared)
    assert waiting["sources"][0]["incident"] == advisory and not waiting["changes"]
    healthy = current(*weak, *missing, good, cleared, check(8))
    assert "incident" not in healthy["sources"][0] and healthy["changes"][0]["kind"] == "recovered"


def test_archived_and_unverified_attempts_cannot_open_an_incident_or_extend_a_live_streak():
    for fields, origin in [({}, "backfill"), ({"config_fingerprint": None}, "live")]:
        past = [{**check(day, "failed", **fields), "origin": origin} for day in (1, 2)]
        for attempts in (past, [*past, check(3, "failed")]):
            result = current(*attempts)
            assert "incident" not in result["sources"][0] and not result["changes"]
        assert current(*past, check(3, "failed"), check(4, "failed"))["sources"][0]["incident"]["detected"] == "2026-01-04"
