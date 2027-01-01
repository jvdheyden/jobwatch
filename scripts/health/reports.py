"""Render subscriber and operator reports from local source health assessments."""

from __future__ import annotations

import json
import re
import tempfile
import unicodedata
from collections import Counter
from datetime import date
from html import escape
from pathlib import Path

from health import wording
from source_config import VALID_CADENCE_GROUPS, file_lock


_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_DIGEST = re.compile(r"[a-f0-9]{64}")
_RUN_ID = re.compile(r"[a-f0-9]{32}")
_MARKDOWN = re.compile(r'([\\`*_{}\[\]()#!|~@])')
_URL = re.compile(r"[a-z][a-z0-9+.-]*://|\bwww\.", re.IGNORECASE)
_STATES = ("failing", "degraded", "recovering", "unknown", "healthy")
_OPEN_STATUSES = ("attention_required", "monitoring", "recovering", "acknowledged", "snoozed")
_DIMENSIONS = ("availability", "enumeration", "descriptions")
_BOARD_SIGNALS = {"access_denied", "rate_limited"}
_COVERAGE_COUNTS = ("total", "usable", "ambiguous", "missing")
_COUNT_LABELS = {
    "enumerated_jobs": "Enumerated jobs",
    "matched_jobs": "Matched jobs",
    "listing_pages_scanned": "Listing pages scanned",
    "direct_job_pages_opened": "Direct job pages opened",
    "duration_ms": "Duration in milliseconds",
}
_RECOVERY_DAYS = 30


def _match(pattern: re.Pattern, value: object) -> str | None:
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def _id(value: object) -> str | None:
    return _match(_IDENTIFIER, value)


def _track(value: object) -> str:
    from health.observations import validate_track

    try:
        return validate_track(value)
    except ValueError:
        raise ValueError("Invalid source health track slug.") from None


def _path(root: Path, *parts: str) -> Path:
    """Reject symlinks so a track cannot address another track's files."""
    path = root
    for part in parts:
        path = path / part
        if path.is_symlink():
            raise ValueError("Unexpected symbolic link in source health paths.")
    return path


def _store(root: Path, *parts: str) -> Path:
    return _path(root, "artifacts", "source-health", *parts)


def _date(value: object) -> str | None:
    if isinstance(value, str) and len(value) == 10:
        try:
            if date.fromisoformat(value).isoformat() == value:
                return value
        except ValueError:
            pass
    return None


def _name(value: object, fallback: str) -> str:
    if not isinstance(value, str):
        return fallback
    label = " ".join(value[:160].split())
    label = "".join(char for char in label if not unicodedata.category(char).startswith("C"))
    if "?" in value.rstrip("?") or _URL.search(label):
        return fallback
    return label.strip() or fallback


def _md(value: str) -> str:
    return _MARKDOWN.sub(r"\\\1", escape(value, quote=False))


def _count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value < 2**63 else None


def _coverage(value: object) -> dict | None:
    if not isinstance(value, dict):
        return None
    counts = {key: _count(value.get(key)) for key in _COVERAGE_COUNTS}
    if None in counts.values():
        return None
    if sum(counts[key] for key in _COVERAGE_COUNTS[1:]) != counts["total"]:
        return None
    return counts


def _coverage_text(value: dict | None, *, empty: str = "0 emitted candidates") -> str:
    if value is None:
        return "Unknown"
    if not value["total"]:
        return empty
    return (
        f"{value['usable']}/{value['total']} usable "
        f"({value['ambiguous']} ambiguous, {value['missing']} missing)"
    )


def _codes(value: object, allowed: set | dict | tuple) -> list[str]:
    if not isinstance(value, list):
        return []
    return sorted({code for code in value if isinstance(code, str) and code in allowed})


def _advice(source: dict) -> tuple[str, str] | None:
    code = source["action_code"]
    if not code:
        return None
    from health.evaluation import ADVICE

    return ADVICE.get(code)


def _incident(value: object, source: dict) -> dict:
    """Keep only validated public fields from the optional open incident."""
    if (
        not isinstance(value, dict)
        or not (incident_id := _match(_RUN_ID, value.get("id")))
        or (status := value.get("status")) not in _OPEN_STATUSES
        or not (detected := _date(value.get("detected")))
        or not source["last_checked"] or detected > source["last_checked"]
        or not source["persistent"] or source["stale"]
        or source["overall"] not in ("failing", "degraded", "recovering")
    ):
        raise ValueError("Invalid source health incident.")
    until = value.get("snoozed_until")
    if status == "snoozed":
        if not _date(until) or until <= detected:
            raise ValueError("Invalid incident snooze date.")
    elif until is not None:
        raise ValueError("Unexpected incident snooze date.")
    return {"id": incident_id, "status": status, "detected": detected, "snoozed_until": until}


def _incident_text(incident: dict) -> str:
    status = incident["status"].replace("_", " ").capitalize()
    if incident["status"] == "snoozed":
        status += f" until {incident['snoozed_until']}"
    if incident["status"] == "resolved":
        status += f" on {incident['resolved']}"
    return f"**{status}** · incident `{incident['id']}` detected {incident['detected']}."


def _source(record: object, stamp: str) -> dict:
    if not isinstance(record, dict) or not (source_id := _id(record.get("source_id"))):
        raise ValueError("Invalid source in source health assessment.")
    states = {field: record.get(field) for field in ("overall", *_DIMENSIONS)}
    if any(state not in _STATES for state in states.values()):
        raise ValueError("Invalid state in source health assessment.")
    source = {
        **states,
        "source_id": source_id,
        "source": _name(record.get("source"), source_id),
        "source_key": _match(_DIGEST, record.get("source_key")),
        "provider_id": _id(record.get("provider_id")),
        "subscription_id": _match(_DIGEST, record.get("subscription_id")),
        "config_fingerprint": _match(_DIGEST, record.get("config_fingerprint")),
        "persistent": record.get("persistent") is True,
        "stale": record.get("stale") is True,
        "action_code": _id(record.get("action_code")),
        "checks": _count(record.get("checks")),
        "description_coverage": _coverage(record.get("description_coverage")),
    }
    cadence = record.get("cadence_group")
    source["cadence_group"] = cadence if isinstance(cadence, str) and cadence in VALID_CADENCE_GROUPS else None
    for field in ("last_checked", "last_complete", "since", "last_recovered"):
        value = _date(record.get(field))
        source[field] = value if value and value <= stamp else None
    if "incident" in record:
        source["incident"] = _incident(record["incident"], source)
    evidence = record.get("evidence")
    source["evidence"] = evidence if (
        isinstance(evidence, dict)
        and source["last_checked"]
        and evidence.get("date") == source["last_checked"]
        and all(evidence.get(key) == source[key] and source[key] for key in (
            "source_id", "subscription_id", "source_key", "provider_id",
        ))
        and evidence.get("config_fingerprint") in (None, source["config_fingerprint"])
    ) else {}
    streaks = record.get("streaks")
    source["streaks"] = {
        key: _count(streaks.get(key))
        for key in ("failed", "no_results", "partial", "missing", "low_usable", "complete", "usable")
    } if isinstance(streaks, dict) else {}
    return source


def _assessment(payload: object, track: str) -> dict:
    if (
        not isinstance(payload, dict)
        or type(payload.get("schema_version")) is not int
        or payload["schema_version"] != 1
        or payload.get("track") != track
        or not (stamp := _date(payload.get("date")))
        or not isinstance(payload.get("sources"), list)
    ):
        raise ValueError("Invalid source health assessment.")
    sources = [_source(source, stamp) for source in payload["sources"]]
    if len({source["source_id"] for source in sources}) != len(sources):
        raise ValueError("Duplicate source IDs in source health assessment.")
    return {"track": track, "date": stamp, "sources": sources}


def _current(root: Path, track: str, *, missing_ok: bool = False) -> dict | None:
    if not _path(root, "tracks", track).is_dir():
        raise ValueError("Source health track directory was not found.")
    path = _store(root, "current", f"{track}.json")
    try:
        return _assessment(json.loads(path.read_text(encoding="utf-8")), track)
    except FileNotFoundError:
        if missing_ok:
            return None
        raise ValueError("No current source health assessment for this track.") from None
    except (OSError, ValueError, RecursionError):
        raise ValueError("Current source health assessment is invalid or unreadable.") from None


def _by_name(source: dict) -> tuple:
    return (source["source"].casefold(), source["source_id"])


def _priority(source: dict) -> str:
    if "incident" in source and source["incident"]["status"] != "attention_required":
        return "Monitor"
    if source["overall"] == "failing":
        return "High"
    if source["persistent"] and source["overall"] == "degraded":
        return "Investigate"
    return "Monitor"


def _needs_follow_up(source: dict) -> bool:
    return source["overall"] in ("failing", "degraded", "recovering") or source["stale"]


def _counts(sources: list[dict]) -> dict[str, int]:
    counts = dict.fromkeys(_STATES, 0)
    for source in sources:
        counts[source["overall"]] += 1
    return counts


def _counts_text(counts: dict[str, int]) -> str:
    return ", ".join(f"{count} {state}" for state, count in counts.items() if count)


def _site_status(source: dict, field: str) -> str:
    if source["stale"]:
        return "Out of date" if field == "overall" else "Unknown"
    if source[field] == "failing":
        # A site can return all the listings and still lack descriptions.
        if field == "descriptions" or (field == "overall" and source["availability"] != "failing"):
            return "Missing details"
        if source["evidence"].get("execution_status") == "partial":
            return "Limited coverage"
        return "Unable to check"
    return {
        "healthy": "OK", "unknown": "Unknown", "degraded": "Limited coverage", "recovering": "Improving",
    }[source[field]]


def _site_issue(source: dict) -> str:
    explanation = wording.explanation(source["action_code"], source)
    line = f"- **{_md(source['source'])}** — {explanation}"
    if issue := source.get("incident"):
        label = {
            "acknowledged": "Marked as seen", "snoozed": f"Snoozed until {issue['snoozed_until']}",
            "attention_required": "Needs attention", "recovering": "Improving", "monitoring": "Monitoring",
        }[issue["status"]]
        return f"{line} {label} · Issue `{issue['id']}` since {issue['detected']}."
    return line + (f" First seen in this state on {source['since']}." if source["since"] and not source["stale"] else "")


def _subscriber(current: dict, unhealthy: bool = False) -> str:
    stamp = current["date"]
    sources = current["sources"]
    concerns = [s for s in sorted(sources, key=_by_name) if _needs_follow_up(s)]
    priority = sorted((s for s in concerns if _priority(s) != "Monitor"), key=lambda s: _STATES.index(s["overall"]))
    lines = [f"# Job site status — {_md(current['track'])}", "", f"Updated {stamp}."]
    if sources:
        counts = Counter(_site_status(s, "overall") for s in sources)
        lines.append(" · ".join(
            f"{count} {label.lower() if label != 'OK' else label}" for label, count in sorted(counts.items())
        ))
    lines += ["", "## Needs attention", ""]
    lines.extend(_site_issue(s) for s in priority)
    if priority:
        lines += ["", wording.FOLLOW_UP_TIP]
    else:
        lines.append("No issues need your attention.")

    monitored = [s for s in concerns if _priority(s) == "Monitor"]
    if monitored:
        lines += ["", "## Other sites we're watching", ""]
        lines.extend(_site_issue(s) for s in monitored)

    if not unhealthy:
        lines += ["", "## Recently back to normal", ""]
        recovered = sorted(
            (
                source for source in sources
                if source["last_recovered"]
                and (date.fromisoformat(stamp) - date.fromisoformat(source["last_recovered"])).days
                <= _RECOVERY_DAYS
            ),
            key=lambda source: source["last_recovered"],
            reverse=True,
        )
        lines.extend(f"- **{_md(source['source'])}** on {source['last_recovered']}." for source in recovered)
        if not recovered:
            lines.append(f"No sites returned to normal in the last {_RECOVERY_DAYS} days.")

    lines += ["", "## Sites to check" if unhealthy else "## All job sites", ""]
    displayed = [source for source in sources if not unhealthy or _needs_follow_up(source)]
    if not displayed:
        lines.append("No job sites configured." if not sources else "No sites currently need follow-up.")
    else:
        lines += [
            "| Site | Status | Site access | Listing search | Descriptions | Last checked | Last complete search | Job details |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        for source in sorted(displayed, key=_by_name):
            name = _md(source["source"])
            source_id = source["source_id"]
            label = name if source_id == source["source"] else f"{name} (`{source_id}`)"
            cells = [
                label, *(_site_status(source, field) for field in ("overall", *_DIMENSIONS)),
                source["last_checked"] or "Unknown", source["last_complete"] or "Unknown",
                _coverage_text(source["description_coverage"], empty="No sample"),
            ]
            lines.append("| " + " | ".join(cells) + " |")
    lines += [
        "",
        "Unknown means we need more recent information. Description counts cover matching listings. "
        "Even a complete search can miss relevant jobs.",
    ]
    return "\n".join(lines) + "\n"


def _issues(current: dict) -> list[dict]:
    issues = []
    for source in current["sources"]:
        if not _needs_follow_up(source):
            continue
        categories = [field for field in _DIMENSIONS if source[field] in _STATES[:3] and not source["stale"]]
        if not categories:
            categories = ["stale evidence" if source["stale"] else "insufficient evidence"]
        advice = _advice(source)
        issues.append({
            "track": current["track"],
            "assessment_date": current["date"],
            "source": source["source"],
            "source_id": source["source_id"],
            "overall": source["overall"],
            "categories": categories,
            "priority": _priority(source),
            **({"incident": source["incident"]} if "incident" in source else {}),
            "persistent": source["persistent"],
            "last_checked": source["last_checked"],
            "since": source["since"],
            "description_coverage": source["description_coverage"],
            "impact": advice[0] if advice else None,
            "action": advice[1] if advice else None,
        })
    return issues


def _shared_evidence(currents: dict[str, dict]) -> list[dict]:
    groups: dict[tuple[str, ...], set[str]] = {}
    for track, current in currents.items():
        for source in current["sources"]:
            if (
                source["overall"] not in ("failing", "degraded")
                or not source["source_key"]
                or not source["provider_id"]
                or not source["config_fingerprint"]
                or not source["last_checked"]
            ):
                continue
            evidence = source["evidence"]
            if evidence.get("origin") != "live" or evidence.get("date") != source["last_checked"]:
                continue
            if evidence.get("config_fingerprint") != source["config_fingerprint"]:
                continue
            inferred = _codes(evidence.get("inferred_reasons"), _BOARD_SIGNALS)
            for reason in _codes(evidence.get("reasons"), _BOARD_SIGNALS):
                is_inferred = reason in inferred
                dimension = "availability" if is_inferred else "descriptions"
                if source[dimension] in ("failing", "degraded"):
                    provenance = "inferred" if is_inferred else "description fetches"
                    key = (source["source_key"], source["provider_id"], source["last_checked"], reason, provenance)
                    groups.setdefault(key, set()).add(track)
    return [
        {"source_key": board, "provider_id": provider, "date": stamp, "signal": reason,
         "provenance": provenance, "tracks": sorted(tracks)}
        for (board, provider, stamp, reason, provenance), tracks in sorted(groups.items())
        if len(tracks) > 1
    ]


def _overview(root: Path, selected: dict | None = None, *, unhealthy: bool = False) -> dict:
    from health.observations import configured_tracks

    _path(root, "tracks")
    currents = {selected["track"]: selected} if selected else {}
    warnings = []
    for track in sorted(set(configured_tracks(root)) - currents.keys()):
        try:
            currents[track] = _current(root, track)
        except ValueError as exc:
            warnings.append({"track": track, "message": str(exc)})
    issues = [issue for current in currents.values() for issue in _issues(current)]
    issues.sort(key=lambda issue: (
        issue["priority"] == "Monitor", _STATES.index(issue["overall"]), not issue["persistent"],
        issue["track"], _by_name(issue),
    ))
    tracks = []
    for track, current in sorted(currents.items()):
        counts = _counts(current["sources"])
        if not unhealthy or any(_needs_follow_up(source) for source in current["sources"]):
            tracks.append({"track": track, "assessment_date": current["date"], "counts": counts})
    return {
        "schema_version": 1,
        "track_count": len(currents),
        "counts": _counts([source for current in currents.values() for source in current["sources"]]),
        "tracks": tracks,
        "issues": issues,
        "shared_evidence": _shared_evidence(currents),
        "warnings": warnings,
    }


def _operator(overview: dict) -> str:
    lines = ["# Source health overview", ""]
    counts = overview["counts"]
    lines += [
        f"{overview['track_count']} tracks assessed with {sum(counts.values())} configured sources "
        f"({_counts_text(counts) or 'no evidence to summarize'}).",
        "",
    ]
    for warning in overview["warnings"]:
        lines += [f"- Warning for `{warning['track']}`. {warning['message']}"]
    if overview["warnings"]:
        lines.append("")
    lines += ["## Tracks", ""]
    if not overview["tracks"]:
        lines.append("No matching track assessments.")
    for track in overview["tracks"]:
        counts = _counts_text(track["counts"])
        lines.append(f"- `{track['track']}` assessed {track['assessment_date']} ({counts or 'no configured sources'}).")
    lines += ["", "## Issues and follow-up", ""]
    if not overview["issues"]:
        lines.append("No active issues in the available assessments.")
    for issue in overview["issues"]:
        categories = ", ".join(issue["categories"])
        lines.append(
            f"- **{issue['priority']}** · `{issue['track']}` · {_md(issue['source'])} "
            f"(`{issue['source_id']}`) · {issue['overall']} ({categories}). "
            f"Last checked {issue['last_checked'] or 'unknown'}."
        )
        if "incident" in issue:
            lines.append(f"  {_incident_text(issue['incident'])}")
        if issue["action"]:
            lines.append(f"  {issue['impact']} {issue['action']}")
    lines += ["", "## Shared board evidence", ""]
    if not overview["shared_evidence"]:
        lines.append("No same-day corroboration in the available assessments.")
    for group in overview["shared_evidence"]:
        tracks = ", ".join(f"`{track}`" for track in group["tracks"])
        signal = group["signal"].replace("_", " ")
        lines.append(
            f"- {signal.capitalize()} ({group['provenance']}) on {group['date']} for the same board "
            f"via `{group['provider_id']}` in {tracks}."
        )
    lines += [
        "",
        "Each subscription is assessed separately. Shared signals are supporting evidence and cannot establish "
        "a provider-wide outage.",
    ]
    return "\n".join(lines) + "\n"


def _publish(files: dict[Path, str]) -> None:
    staged = {}
    try:
        for path, contents in files.items():
            with tempfile.NamedTemporaryFile(
                dir=path.parent, encoding="utf-8", mode="w", prefix=f".{path.name}.", delete=False,
            ) as output:
                staged[path] = Path(output.name)
                output.write(contents)
        for path, temporary in staged.items():
            temporary.replace(path)
    finally:
        for temporary in staged.values():
            temporary.unlink(missing_ok=True)


def render(root: Path, current: dict) -> None:
    """Publish a subscriber report and regenerate the locked operator overview."""
    root = root.resolve()
    track = _track(current.get("track") if isinstance(current, dict) else None)
    selected = _assessment(current, track)
    subscriber = _path(root, "tracks", track, "source_health.md")
    if not subscriber.parent.is_dir():
        raise ValueError("Source health track directory was not found.")
    operator = _store(root, "overview.md")
    machine = _store(root, "overview.json")
    _store(root, "overview.json.lock")
    with file_lock(machine):
        # A concurrent evaluation can supersede the caller before it gets the overview lock.
        if _store(root, "current", f"{track}.json").exists():
            selected = _current(root, track)
        overview = _overview(root, selected)
        _publish({
            subscriber: _subscriber(selected),
            operator: _operator(overview),
            machine: json.dumps(overview, ensure_ascii=False, indent=2) + "\n",
        })


def report(root: Path, track: str | None = None, unhealthy: bool = False) -> str:
    """Read assessments and return a subscriber report or operator overview."""
    root = root.resolve()
    if track is not None:
        return _subscriber(_current(root, _track(track)), unhealthy)
    return _operator(_overview(root, unhealthy=unhealthy))


def track_index(root: Path, track: str, today: str) -> dict:
    """Resolve configured sites and usable incident IDs without refreshing health."""
    from health import evaluation, incidents, observations

    root = root.resolve()
    track = _track(track)
    day = date.fromisoformat(observations.validate_date(today))
    _path(root, "tracks", track, "sources.json")
    _path(root, "tracks", track, "match_rules.json")
    configured = observations.configured_sources(root, track)
    current = _current(root, track, missing_ok=True)
    if current and current["date"] > today:
        raise ValueError("A newer source health assessment exists.")
    saved = {source["source_id"]: source for source in current["sources"]} if current else {}
    active = {
        record["source_id"]: record for record in incidents.read(root, track, as_of=today)
        if record["status"] in _OPEN_STATUSES
    }

    def stale(last_checked: str) -> bool:
        return (day - date.fromisoformat(last_checked)).days > evaluation.STALE_DAYS

    rows = []
    for config in sorted(configured, key=_by_name):
        source_id = config["source_id"]
        assessment = saved.get(source_id)
        last_checked = None
        evidence_status = "missing"
        if assessment:
            if evaluation._scope(assessment) != evaluation._scope(config):
                evidence_status = "configuration_changed"
            else:
                last_checked = assessment["last_checked"]
                if last_checked:
                    evidence_status = "stale" if stale(last_checked) else "saved"
                if assessment["action_code"] in ("configuration_changed", "unverified_configuration"):
                    evidence_status = assessment["action_code"]

        episode = active.get(source_id)
        incident = None
        if episode and evaluation._scope(episode) == evaluation._scope(config) and not stale(episode["last_checked"]):
            incident = {key: episode[key] for key in ("id", "status", "last_checked", "snoozed_until")}
        rows.append({
            "source": config["source"], "source_id": source_id, "evidence_status": evidence_status,
            "last_checked": last_checked, "incident": incident,
        })
    return {"track": track, "today": today, "assessment_date": current["date"] if current else None, "sources": rows}


def incident_list(root: Path, track: str, include_closed: bool = False) -> str:
    """List validated incidents from one track without refreshing any views."""
    from health import incidents

    track = _track(track)
    records = incidents.read(root.resolve(), track)
    lines = [f"# Source incidents — {_md(track)}", ""]
    records.sort(key=lambda row: (
        row["status"] == "attention_required", row["status"] in _OPEN_STATUSES, row["detected"],
    ), reverse=True)
    for record in records:
        if record["status"] not in _OPEN_STATUSES and not include_closed:
            continue
        lines.append(
            f"- Source `{record['source_id']}` · {_incident_text(record)} Last checked {record['last_checked']}."
        )
        if record["status"] in _OPEN_STATUSES and (advice := _advice(record)):
            lines.append(f"  {advice[0]} {advice[1]}")
    if not lines[-1]:
        lines.append("No incidents." if include_closed else "No open incidents.")
    return "\n".join(lines) + "\n"


def _attempts(root: Path, track: str, as_of: str, source: dict) -> list[tuple[dict, dict]]:
    if not source["subscription_id"] or not source["config_fingerprint"]:
        return []
    _store(root, "observations", track)
    from health.observations import read_observations

    identity = ("source_id", "subscription_id", "source_key", "provider_id", "config_fingerprint")
    attempts = []
    for run in read_observations(root, track):
        if run["track"] != track or run["date"] > as_of:
            continue
        for observation in run["sources"]:
            if all(observation[key] == source[key] for key in identity):
                attempts.append((run, observation))
    return list(reversed(attempts[-5:]))


def _details(evidence: dict) -> list[str]:
    if not evidence:
        return []
    from health.observations import DESCRIPTION_REASONS, EXECUTION_STATUSES, REASONS

    status = evidence.get("execution_status")
    lines = []
    if isinstance(status, str) and status in EXECUTION_STATUSES:
        lines.append(f"- Execution status **{status.replace('_', ' ')}**.")
    for field, label in _COUNT_LABELS.items():
        if (value := _count(evidence.get(field))) is not None:
            lines.append(f"- {label} **{value}**.")
    lines.append(f"- Description sample **{_coverage_text(_coverage(evidence.get('description_coverage')))}**.")
    inferred = _codes(evidence.get("inferred_reasons"), REASONS)
    observed = [code for code in _codes(evidence.get("reasons"), DESCRIPTION_REASONS) if code not in inferred]
    if observed:
        lines.append(f"- Observed reasons from description checks: {', '.join(observed)}.")
    if inferred:
        lines.append(f"- Inferred reasons for the incomplete search: {', '.join(inferred)}.")
    review = evidence.get("review")
    if isinstance(review, dict):
        fields = ("queued", "skipped", "previously_deferred", "reviewed", "deferred", "untouched")
        counts = [
            f"{count} {field.replace('_', ' ')}"
            for field in fields
            if (count := _count(review.get(field))) is not None
        ]
        if counts:
            lines.append(f"- Candidate review counts ({', '.join(counts)}).")
    return lines


def inspect_source(root: Path, track: str, source_id: str) -> str:
    """Inspect one subscription without changing assessments or reports."""
    root = root.resolve()
    track = _track(track)
    if not _id(source_id):
        raise ValueError("Invalid source health source ID.")
    current = _current(root, track)
    source = next((row for row in current["sources"] if row["source_id"] == source_id), None)
    if source is None:
        raise ValueError("Source ID was not found in this track's current assessment.")

    lines = [
        f"# {_md(source['source'])} source health",
        "",
        f"Track `{track}`, source `{source_id}`, assessed {current['date']}.",
        "",
        f"- Overall **{source['overall']}**.",
        *(f"- {field.capitalize()} **{source[field]}**." for field in _DIMENSIONS),
        f"- Latest check **{source['last_checked'] or 'unknown'}**. "
        f"Latest complete check **{source['last_complete'] or 'unknown'}**.",
        f"- Current assessment sample **{_coverage_text(source['description_coverage'])}**.",
    ]
    if source["stale"]:
        lines.append("- Evidence is stale for this source's cadence.")
    if source["cadence_group"]:
        lines.append(f"- Configured cadence `{source['cadence_group']}`.")
    if "incident" in source:
        lines.append(f"- {_incident_text(source['incident'])}")
    if source["since"] and source["overall"] in ("failing", "degraded", "recovering"):
        lines.append(f"- Current issue since **{source['since']}**.")
    if source["last_recovered"]:
        lines.append(f"- Last confirmed recovery **{source['last_recovered']}**.")
    if source["checks"] is not None:
        lines.append(f"- Comparable checks **{source['checks']}**.")
    if source["persistent"]:
        lines.append("- Issue persisted across comparable checks.")
    streaks = [f"{count} {key.replace('_', ' ')}" for key, count in source["streaks"].items() if count]
    if streaks:
        lines.append(f"- Current streaks ({', '.join(streaks)}).")
    if advice := _advice(source):
        lines += ["", *advice]

    latest = _details(source["evidence"])
    lines += ["", "## Latest assessment evidence", "", *(latest or ["No execution evidence in this assessment."])]
    lines += ["", "## Recent attempts under this configuration", ""]
    attempts = _attempts(root, track, current["date"], source)
    for run, observation in attempts:
        stamp = _date(run["date"])
        run_id = _match(_RUN_ID, run["run_id"])
        if stamp and run_id:
            origin = "backfill" if run.get("origin") == "backfill" else "live"
            lines += [f"### {stamp} · {origin} · `{run_id}`", "", *_details(observation), ""]
    if not attempts:
        lines.append("No comparable attempts in local history.")
    return "\n".join(lines).rstrip() + "\n"
