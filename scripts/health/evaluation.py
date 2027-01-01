"""Rebuild source assessments and replay the same policy on recorded checks."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from itertools import groupby
from pathlib import Path

from source_config import write_json_atomic


POLICY_VERSION = 1
STALE_DAYS = 62  # Allow two monthly intervals, even on a sparsely scheduled track.
ADVICE = {
    "healthy": ("No persistent issue detected.", "Continue regular checks."),
    "no_observations": ("No checks recorded.", "Wait for the next scheduled check."),
    "configuration_changed": ("No check with the current settings.", "Check the next run with these settings."),
    "unverified_configuration": ("Historical settings are unknown.", "Replay historical checks and verify current coverage."),
    "stale": ("Evidence is out of date.", "Check the track schedule and recent run logs."),
    "execution_failed": ("Discovery failed.", "Check access to the board and inspect the failed run."),
    "partial_no_results": ("Incomplete check with no listings.", "Verify board access and listing extraction."),
    "partial": ("Discovery may have missed jobs.", "Compare listing pages and search coverage with the official board."),
    "missing_descriptions": ("Most descriptions are missing.", "Check description acquisition on a sample of listings."),
    "low_usable": ("Many descriptions lack clear role details.", "Compare stored descriptions with the original listings."),
    "recovering": ("Coverage is improving.", "Confirm with another comparable check."),
    "recovered": ("Comparable checks confirm recovery.", "Continue regular checks."),
}
_FAILING = {"execution_failed", "partial_no_results", "missing_descriptions"}
_TRIGGER_STREAK = {
    "execution_failed": "no_results", "partial_no_results": "no_results", "partial": "partial",
    "missing_descriptions": "missing", "low_usable": "low_usable",
}
_SEVERITY = ("unknown", "healthy", "recovering", "degraded", "failing")


def _days(start: str, end: str) -> int:
    return (date.fromisoformat(end) - date.fromisoformat(start)).days


def _scope(source: dict) -> tuple:
    return source["source_key"], source["provider_id"], source["config_fingerprint"]


@dataclass
class _State:
    """One subscription's current stretch of comparable, independent dates."""

    evidence: dict | None = None
    checks: int = 0
    streaks: dict = field(default_factory=dict)
    starts: dict = field(default_factory=dict)
    issues: dict = field(default_factory=dict)
    overall: str = "unknown"
    availability: str = "unknown"
    enumeration: str = "unknown"
    descriptions: str = "unknown"
    code: str = "no_observations"
    since: str | None = None
    last_complete: str | None = None
    last_recovered: str | None = None
    started: str | None = None
    detected: str | None = None


def _advance(old: _State, evidence: dict, extra: int) -> _State:
    day = evidence["date"]
    status = evidence["execution_status"]
    partial = status == "partial"
    failed = status == "failed"
    complete = status == "complete"
    empty = partial and evidence["enumerated_jobs"] == evidence["matched_jobs"] == 0
    coverage = evidence["description_coverage"]
    enough = coverage and coverage["total"] >= 5
    usable = 10 * coverage["usable"] >= 7 * coverage["total"] if enough else None
    readings = {
        "failed": failed,
        "no_results": failed or empty,
        "partial": partial,
        "complete": complete,
        "missing": 10 * coverage["missing"] >= 9 * coverage["total"] if enough else None,
        "low_usable": not usable if enough else None,
        "usable": usable,
    }
    state = _State(evidence, old.checks + 1, old.streaks.copy(), old.starts.copy(), old.issues.copy())
    for name, qualifies in readings.items():
        # An absent denominator neither confirms nor refutes a description issue.
        if qualifies is None:
            state.streaks.setdefault(name, 0)
            continue
        if qualifies:
            state.starts.setdefault(name, day)
            state.streaks[name] = state.streaks.get(name, 0) + 1
        else:
            state.starts.pop(name, None)
            state.streaks[name] = 0

    streak = state.streaks
    execution = "execution_failed" if failed else "partial_no_results" if empty else "partial"
    triggered = {}
    if streak["no_results"] >= 2 + extra:
        triggered["availability"] = execution
    elif streak["partial"] >= 3 + extra:
        triggered["availability"] = "partial"
    if streak["missing"] >= 2 + extra:
        triggered["descriptions"] = "missing_descriptions"
    elif streak["low_usable"] >= 3 + extra:
        triggered["descriptions"] = "low_usable"

    def dimension(name: str, successes: int, baseline: str) -> str:
        if successes >= 2:
            state.issues.pop(name, None)
        if name in triggered and state.issues.get(name) not in _FAILING:
            state.issues[name] = triggered[name]
        if name not in state.issues:
            return baseline
        if successes:
            return "recovering"
        return "failing" if state.issues[name] in _FAILING else "degraded"

    state.availability = dimension("availability", streak["complete"], "healthy" if complete else "degraded")
    state.descriptions = dimension("descriptions", streak["usable"], "healthy" if readings["usable"] else "unknown")
    # Partial execution alone cannot distinguish missing pages from incomplete matching.
    if complete and evidence["enumerated_jobs"] is not None:
        state.enumeration = "healthy"
    elif "pagination" in evidence["reasons"]:
        state.enumeration = "degraded"

    state.overall = max(state.availability, state.descriptions, key=_SEVERITY.index)
    state.code = state.overall
    if state.overall in {"degraded", "failing"}:
        if state.descriptions == state.overall and (
            state.availability != state.overall or "availability" not in state.issues
        ):
            state.code = "low_usable" if readings["missing"] is False else state.issues["descriptions"]
        else:
            # Retain the incident's severity until recovery, but describe the latest check.
            state.code = execution
    state.since = old.since if state.overall == old.overall else day
    state.last_complete = day if complete else old.last_complete
    state.last_recovered = old.last_recovered
    # A description issue may clear on an otherwise incomplete scan. Hold
    # the episode open until the source as a whole is healthy again.
    if state.issues or (old.detected and state.overall != "healthy"):
        state.started = old.started or min(state.starts[_TRIGGER_STREAK[code]] for code in triggered.values())
        state.detected = old.detected or day
    elif old.detected:
        state.last_recovered = day
    return state


def escalations(before: dict, after: dict) -> list[str]:
    return [
        code for key, code in after.items()
        if key not in before or (code in _FAILING and before[key] not in _FAILING)
    ]


def _change(old: _State, state: _State) -> dict | None:
    if worse := escalations(old.issues, state.issues):
        kind = "worsened" if old.detected else "new"
        # A long-standing failure can still dominate the overall severity.
        # Name the dimension that actually changed in this attempt.
        code = max(worse, key=lambda value: value in _FAILING)
    elif old.detected and not state.detected:
        kind, code = "recovered", "recovered"
    else:
        return None

    # Recovery closes the whole episode. Each escalation has its own onset.
    started = old.started if kind == "recovered" else state.starts[_TRIGGER_STREAK[code]]
    detected = old.detected if kind == "recovered" else state.evidence["date"]
    return _event(state, kind, code, started, detected)


def _event(state: _State, kind: str, code: str, started: str, detected: str) -> dict:
    source = state.evidence
    reason, action = ADVICE[code]
    return {
        "source_id": source["source_id"], "source": source["source"], "subscription_id": source["subscription_id"],
        "date": source["date"], "run_id": source["run_id"], "configuration_verified": source["config_fingerprint"] is not None,
        "kind": kind, "overall": state.overall, "action_code": code, "reason": reason, "action": action,
        "started": started, "detected": detected,
        "detected_after_days": _days(started, detected),
        "recovered_after_days": _days(detected, source["date"]) if kind == "recovered" else None,
    }


def _history(
    track: str, runs: list[dict], since: str, as_of: str, extra: int = 0,
    *, ledger=None,
) -> tuple[dict[str, _State], list[dict], Counter, str | None]:
    """Fold attempts in time order. Recheck retries against the previous *date*."""
    ordered = sorted(
        (run for run in runs if run["track"] == track and run["schema_version"] == 1 and run["date"] <= as_of),
        key=lambda run: (run["date"], datetime.fromisoformat(run["generated_at"].replace("Z", "+00:00")), run["run_id"]),
    )
    states = {}
    changes = []
    counts = Counter()
    for day, group in groupby(ordered, key=lambda run: run["date"]):
        attempts = defaultdict(list)
        for run in group:
            for source in run["sources"]:
                if ledger is not None and run["origin"] != "live":
                    source = {**source, "config_fingerprint": None}
                attempts[source["subscription_id"]].append({
                    **source, "date": day, "run_id": run["run_id"], "origin": run["origin"],
                    "generated_at": run["generated_at"],
                })
        for subscription, checks in attempts.items():
            previous = states.get(subscription, _State())
            last = previous.evidence
            first_trigger = {}
            comparable = []
            common_issues = set()
            for check in checks:
                if last and (
                    _scope(last) != _scope(check) or _days(last["date"], day) > STALE_DAYS
                    or (ledger is not None and ledger.ended(last))
                ):
                    previous = _State()
                    first_trigger.clear()
                    comparable.clear()
                    common_issues.clear()
                last = check
                state = _advance(previous, check, extra)
                change = _change(previous, state)
                if ledger is not None and not previous.detected and state.detected:
                    # A new episode must retain at least one issue throughout
                    # the day's adverse checks. A mixed result cannot bridge
                    # two disjoint episodes and an intervening good check
                    # cannot rearm a notice for an identical failure.
                    common_issues.intersection_update(state.issues)
                    if not common_issues:
                        common_issues.update(state.issues)
                        comparable.clear()
                        first_trigger.clear()
                    elif change:
                        # A retry can add a second issue under the same severity.
                        change = _change(comparable[-1], state) or change
                comparable.append(state)
                if change:
                    # Only the first equivalent attempt owns a material transition.
                    key = (change["overall"], change["action_code"])
                    change = first_trigger.setdefault(key, change)
            if ledger is not None:
                change = ledger.observe(previous, comparable, change)
            states[subscription] = state
            if day >= since:
                counts["checks"] += 1
                counts["superseded_attempts"] += len(checks) - 1
                counts["unverified_checks"] += check["config_fingerprint"] is None
                if change:
                    changes.append(change)
                    counts[change["kind"]] += 1
                elif state.detected:
                    counts["suppressed"] += 1

    run_id = ordered[-1]["run_id"] if ordered and ordered[-1]["date"] == as_of else None
    return states, changes, counts, run_id


def _summary(config: dict, state: _State, as_of: str) -> dict:
    latest = state.evidence
    if latest and _scope(config) != _scope(latest):
        if latest["config_fingerprint"] is None and _scope(config)[:2] == _scope(latest)[:2]:
            state = _State(evidence=latest, code="unverified_configuration")
        else:
            state = _State(code="configuration_changed")
            latest = None

    checked = latest["date"] if latest else None
    stale = bool(checked and _days(checked, as_of) > STALE_DAYS)
    code = "stale" if stale else state.code
    impact, action = ADVICE[code]
    reasons = [code, *state.issues.values()] if code != "healthy" else []
    return {
        **config, "overall": "unknown" if stale else state.overall, "stale": stale,
        "availability": state.availability, "enumeration": state.enumeration, "descriptions": state.descriptions,
        "since": state.since, "last_checked": checked, "last_complete": state.last_complete,
        "last_recovered": state.last_recovered, "checks": state.checks, "streaks": state.streaks,
        "persistent": bool(state.detected) and not stale, "reasons": list(dict.fromkeys(reasons)),
        "action_code": code, "action": action, "impact": impact, "evidence": latest,
        "description_coverage": latest["description_coverage"] if latest else None,
    }


def assess(track: str, configured: list[dict], runs: list[dict], as_of: str) -> dict:
    """Build the current read model from validated configuration and observations."""
    from health import incidents

    return _assess(track, configured, runs, as_of, incidents.Ledger())


def _assess(track, configured, runs, as_of, ledger, control=None):
    states, changes, _, run_id = _history(track, runs, as_of, as_of, ledger=ledger)
    sources = []
    for row in configured:
        state = states.get(row["subscription_id"], _State())
        if state.evidence and ledger.ended(state.evidence):
            state = _State(code="configuration_changed")
        sources.append(_summary(row, state, as_of))
    eligible = {row["subscription_id"] for row in sources if row["overall"] != "unknown"}
    current = {
        "schema_version": 1, "policy_version": POLICY_VERSION, "track": track, "date": as_of,
        "run_id": run_id, "sources": sources,
        "changes": [event for event in changes if event["run_id"] == run_id and event["subscription_id"] in eligible],
    }
    ledger.attach(current, states, control)
    return current


def refresh(root: Path, track: str, as_of: str, *, _control=None) -> dict:
    """Serialize readers and publishers with observation writers for this track."""
    from health import incidents, observations, reports

    observations.validate_track(track)
    observations.validate_date(as_of)
    path = reports._store(root, "current", f"{track}.json")
    reports._store(root, "locks", f"{track}.lock")
    reports._store(root, "current", f".{track}.json.tmp")
    reports._store(root, "incidents", f".{track}.json.tmp")
    reports._path(root, "tracks", track, "sources.json")
    with observations.track_lock(root, track):
        runs = observations.read_observations(root, track)
        try:
            cached = json.loads(path.read_text())
            previous_date = None
            if isinstance(cached, dict) and cached.get("track") == track and isinstance(cached.get("date"), str):
                previous_date = observations.validate_date(cached["date"])
        except (FileNotFoundError, ValueError, RecursionError):
            previous_date = None
        if any(run["date"] > as_of for run in runs) or (previous_date and previous_date > as_of):
            raise ValueError("A newer source health assessment or observation exists.")
        ledger = incidents.Ledger(incidents.read(root, track, as_of=as_of))
        current = _assess(track, observations.configured_sources(root, track), runs, as_of, ledger, _control)
        ledger.save(root, track, as_of)
        write_json_atomic(path, current)
        return current


def replay(root: Path, track: str, since: str, as_of: str, *, compare: bool = False) -> dict:
    """Read only. Include context before the window, without reporting earlier events."""
    from health import observations

    observations.validate_track(track)
    observations.validate_date(since)
    observations.validate_date(as_of)
    if since > as_of:
        raise ValueError("The start date must be on or before the end date.")
    runs = observations.read_observations(root, track)

    def simulate(extra: int) -> dict:
        _, changes, counts, _ = _history(track, runs, since, as_of, extra)
        keys = ("checks", "superseded_attempts", "unverified_checks", "new", "worsened", "recovered", "suppressed")
        return {"extra_checks": extra, "summary": {key: counts[key] for key in keys}, "changes": changes}

    result = {
        "schema_version": 1, "policy_version": POLICY_VERSION, "track": track,
        "since": since, "date": as_of, **simulate(0),
    }
    if compare:
        result["comparison"] = simulate(1)
    return result
