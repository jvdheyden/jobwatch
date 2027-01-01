"""Track-local incidents derived from independent live checks and explicit user choices."""

from __future__ import annotations

import json
from pathlib import Path
import re

from candidate_reviews import fingerprint
from health import evaluation, observations, reports
from source_config import write_json_atomic


_OPEN = {"monitoring", "attention_required", "recovering", "acknowledged", "snoozed"}
_MUTED = {"acknowledged", "snoozed"}
_IDENTITY = ("source_id", "subscription_id", "source_key", "provider_id", "config_fingerprint")
_SUMMARY = ("id", "status", "detected", "snoozed_until")
_ISSUES = {
    "availability": {"execution_failed", "partial_no_results", "partial"},
    "descriptions": {"missing_descriptions", "low_usable"},
}


def _id(record: dict) -> str:
    fields = (*_IDENTITY, "detected", "detected_run_id")
    return fingerprint([record[key] for key in fields])[:32]


def _path(root, track):
    return reports._store(root, "incidents", f"{observations.validate_track(track)}.json")


def _check(valid):
    if not valid:
        raise ValueError("Invalid source incident data.")


def _issues(issues):
    _check(isinstance(issues, dict) and all(code in _ISSUES.get(key, ()) for key, code in issues.items()))


def _validate(record, track, stamp):
    """Reject malformed or cross-track state before copying history or applying an old choice."""
    _check(record.keys() == {
        *_IDENTITY, *_SUMMARY, "detected_run_id", "last_checked", "last_run_id", "checks",
        "issues", "action_code", "resolved", "scope_ended", "control",
    })
    for key in ("source_id", "provider_id"):
        _check(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", record[key]))
    _check(record["subscription_id"] == fingerprint([track, record["source_id"]]))
    for key in ("source_key", "config_fingerprint"):
        _check(re.fullmatch(r"[0-9a-f]{64}", record[key]))
    for key in ("detected_run_id", "last_run_id"):
        _check(re.fullmatch(r"[0-9a-f]{32}", record[key]))
    _check(record["id"] == _id(record))
    _check(observations.validate_date(record["detected"]) <= observations.validate_date(record["last_checked"]) <= stamp)
    status = record["status"]
    _check(status in _OPEN | {"resolved", "superseded"} and record["action_code"] in evaluation.ADVICE)
    _check(record["resolved"] == (record["last_checked"] if status == "resolved" else None))
    _check(type(record["scope_ended"]) is bool and (not record["scope_ended"] or status == "superseded"))
    _check(type(record["checks"]) is int and record["checks"] > 0)
    _issues(record["issues"])
    control = record["control"]
    if control is not None:
        _check(control.keys() == {"action", "after", "after_run_id", "date", "until", "issues"})
        _check(re.fullmatch(r"[0-9a-f]{32}", control["after_run_id"]))
        _check(record["detected"] <= observations.validate_date(control["after"])
               <= observations.validate_date(control["date"]) <= stamp)
        _validate_action(control["action"], control["date"], control["until"])
        _issues(control["issues"])
    if status in _MUTED:
        _check(control and control["action"] == ("snooze" if status == "snoozed" else "acknowledge"))
    _check(record["snoozed_until"] == (control["until"] if status == "snoozed" else None))


def read(root: Path, track: str, *, as_of: str | None = None) -> list[dict]:
    """Read one atomically published generation without creating any files."""
    try:
        data = json.loads(_path(root, track).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    _check(type(data["schema_version"]) is int and data["schema_version"] == 1 and data["track"] == track)
    stamp = observations.validate_date(data["date"])
    if as_of is not None and stamp > as_of:
        raise ValueError("A newer source incident assessment exists.")
    records = data["incidents"]
    _check(isinstance(records, list))
    for row in records:
        _validate(row, track, stamp)
    _check(len({row["id"] for row in records}) == len(records))
    return records


def _validate_action(action, today, until):
    observations.validate_date(today)
    if action == "snooze":
        _check(observations.validate_date(until) > today)
    else:
        _check(action in ("acknowledge", "resume") and until is None)


def act(root: Path, track: str, incident_id: str, action: str, today: str, *, until=None) -> dict:
    """Revalidate the live episode and publish both files under the observation lock."""
    _check(isinstance(incident_id, str) and re.fullmatch(r"[a-f0-9]{32}", incident_id))
    _validate_action(action, today, until)
    return evaluation.refresh(root, track, today, _control=(incident_id, action, until))


def _status(state):
    if not state.detected:
        return "resolved"
    if state.overall == "recovering":
        return "recovering"
    if any(code != "low_usable" for code in state.issues.values()):
        return "attention_required"
    return "monitoring"


def _apply(record, state, action, today, until):
    if action == "resume":
        _check(record["status"] in _MUTED)
    record["control"] = {
        "action": action, "date": today, "after": record["last_checked"],
        "after_run_id": record["last_run_id"], "issues": record["issues"], "until": until,
    }
    record["status"] = {"acknowledge": "acknowledged", "snooze": "snoozed", "resume": _status(state)}[action]
    record["snoozed_until"] = until


def _opening_attempts(attempts):
    """Keep the last chain of overlapping adverse checks on the detection date."""
    chain = []
    for state in attempts:
        if not state.issues:
            continue
        if chain and chain[-1].issues.keys().isdisjoint(state.issues):
            chain.clear()
        chain.append(state)
    return chain


def _opening_notice(previous, attempts, control):
    """Reconstruct which changes the user could see before and after a choice."""
    seen = set()
    before = previous
    muted = None
    for state in attempts:
        change = None
        if control and state.evidence["run_id"] == control["after_run_id"]:
            # A choice applies to the actual set of issues visible on that attempt.
            muted = {"acknowledge": "acknowledged", "snooze": "snoozed"}.get(control["action"])
            seen = set(state.issues.values())
            before = state
            continue
        if muted == "snoozed" and not control["issues"].keys().isdisjoint(state.issues):
            continue
        if muted == "acknowledged" and not evaluation.escalations(control["issues"], state.issues):
            continue
        # A retry may add a new issue, change the failure reason, or merely
        # correct an earlier result. Muted changes never consume a notice.
        muted = None
        change = evaluation._change(before, state) or evaluation._change(previous, state)
        if change and change["action_code"] in seen:
            change = None
        seen.update(state.issues.values())
        before = state
    return muted or _status(attempts[-1]), change


class Ledger:
    """Fold one authoritative check per day. Keep user choices separate from computed status."""

    def __init__(self, saved=()):
        self.records = {row["id"]: row.copy() for row in saved}
        self.boundaries = {
            (r["subscription_id"], r["last_checked"], r["last_run_id"]) for r in saved if r["scope_ended"]
        }
        self.latest = {}

    def ended(self, evidence):
        return (evidence["subscription_id"], evidence["date"], evidence["run_id"]) in self.boundaries

    def observe(self, previous, attempts, change):
        """Apply controls after retries have been reconciled, before exact-run filtering."""
        state = attempts[-1]
        evidence = state.evidence
        day, sid = evidence["date"], evidence["subscription_id"]
        if not evidence["config_fingerprint"] or not (previous.detected or state.detected):
            return None
        if not previous.detected:
            attempts = _opening_attempts(attempts)
            record = {key: evidence[key] for key in _IDENTITY}
            record.update(detected=day, detected_run_id=attempts[0].evidence["run_id"], checks=0)
            key = record["id"] = _id(record)
            saved = self.records.get(key)
            record["control"] = saved["control"] if saved else None
            self.latest[sid] = record
            # An edit can separate two attempts on the same day. The earlier
            # one is no longer authoritative, but still records that boundary.
            if not saved or not saved["scope_ended"]:
                self.records[key] = record
        else:
            record = self.latest[sid]

        old_status = record.get("status")
        control = record["control"]
        status = _status(state)
        if not previous.detected:
            status, change = _opening_notice(previous, attempts, control)
        elif control and status != "resolved":
            if day == control["after"]:
                if control["action"] == "snooze":
                    status = "snoozed"
                elif not evaluation.escalations(control["issues"], state.issues):
                    change = None
                    if control["action"] == "acknowledge":
                        status = "acknowledged"
            elif old_status == "acknowledged" and not change:
                status = "acknowledged"
            elif old_status == "snoozed":
                # The first eligible attempt consumes the reminder. A later
                # same-day correction can change health without rearming it.
                first = next((s for s in attempts if _adverse_code(s)), None)
                if day < control["until"] or first is None:
                    status = "snoozed"
                elif not change or not evaluation.escalations(first.issues, state.issues):
                    change = evaluation._event(first, "reminder", _adverse_code(first), state.started, state.detected)

        record.update(
            status=status, snoozed_until=control["until"] if status == "snoozed" else None,
            last_checked=day, last_run_id=evidence["run_id"], checks=record["checks"] + 1,
            resolved=None if state.detected else day, action_code=state.code if state.detected else "recovered",
            issues=state.issues if state.detected else previous.issues, scope_ended=False,
        )
        return None if status in _MUTED else change

    def attach(self, current, states, control):
        """Close out obsolete scopes without fabricating a recovery."""
        sources = {row["subscription_id"]: row for row in current["sources"]}
        for record in self.records.values():
            if record["status"] == "resolved":
                continue
            sid = record["subscription_id"]
            source = sources.get(sid)
            if self.latest.get(sid) is not record or not source or not source["persistent"]:
                record.update(status="superseded", snoozed_until=None)
                if (sid in states and states[sid].evidence["run_id"] == record["last_run_id"]
                        and (not source or not source["evidence"])):
                    # Preserve a removal/config edit seen between checks,
                    # even if the old settings are reinstated before the next run.
                    record["scope_ended"] = True
                continue
            if control and control[0] == record["id"]:
                _, action, until = control
                _apply(record, states[sid], action, current["date"], until)
                current["changes"] = [c for c in current["changes"] if c["subscription_id"] != sid]
                control = None
            source["incident"] = {key: record[key] for key in _SUMMARY}
        if control:
            raise ValueError("Incident is no longer active.")

    def save(self, root, track, today):
        records = sorted(self.records.values(), key=lambda row: (row["detected"], row["id"]))
        write_json_atomic(_path(root, track), {
            "schema_version": 1, "track": track, "date": today, "incidents": records,
        })


def _adverse_code(state):
    """A missing or undersized sample cannot freshly confirm a description gap."""
    coverage = state.evidence["description_coverage"]
    for code in (state.code, *state.issues.values()):
        if code in _ISSUES["availability"] and "availability" in state.issues and state.availability != "recovering":
            return code
        if (code in _ISSUES["descriptions"] and "descriptions" in state.issues
                and state.descriptions != "recovering" and coverage and coverage["total"] >= 5):
            return code
    return None
