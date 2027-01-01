"""Immutable discovery observations and optional run-bound review facts."""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
import re
from typing import get_args

import candidate_reviews as reviews
from discover.descriptions import DescriptionFailure
from discover.runner import annotate_description_coverage, load_track_config, normalize_terms, retrieval_fingerprint
from discover.track_filters import applicable_rules
from source_config import VALID_CADENCE_GROUPS, file_lock, read_json_payload, write_json_atomic
from source_evidence import identity_url


EXECUTION_STATUSES = {"complete", "partial", "failed"}
DESCRIPTION_REASONS = set(get_args(DescriptionFailure)) - {"unknown"}
# Limitations are provider prose and may include private URLs or exception text.
# A match is a hint, never a structured diagnosis.
_HINTS = {
    "rate_limited": r"\b429\b|rate[-_ ]limit|too many requests",
    "access_denied": r"\b(401|403)\b|access denied|forbidden|challenge|captcha",
    "timeout": r"time[ -]?out|timed out",
    "budget_exhausted": r"budget|deadline",
    "request_deferred": r"suspended|deferred|cooldown",
    "pagination": r"pagination|missing pages?|page (?:cap|limit)|repeated page",
    "extraction_failed": r"pars(?:e|ing) (?:error|failed)|extraction failed|invalid json",
    "network_error": r"connection (?:error|reset|refused)|urlerror|dns error",
    "unsupported_provider": r"unsupported discovery_mode",
}
REASONS = DESCRIPTION_REASONS | _HINTS.keys()
_COUNTERS = ("enumerated_jobs", "matched_jobs", "listing_pages_scanned", "direct_job_pages_opened", "duration_ms")
_EVENT_FIELDS = {"schema_version", "track", "date", "run_id", "generated_at", "origin", "snapshot_fingerprint", "sources"}
_SOURCE_FIELDS = {
    "source_id", "source", "provider_id", "source_key", "subscription_id", "cadence_group", "config_fingerprint",
    "execution_status", "description_coverage", "description_derived", "reasons", "inferred_reasons", *_COUNTERS,
}
_REVIEW_COUNTS = {"queued", "skipped", "previously_deferred", "reviewed", "deferred", "untouched"}
_ARTIFACT_ERRORS = (ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError)
_READ_ERRORS = _ARTIFACT_ERRORS + (OSError,)
_ID = r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}"


def _check(condition: bool) -> None:
    if not condition:
        raise ValueError("Invalid source health evidence")


def validate_track(track: str) -> str:
    _check(isinstance(track, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", track))
    return track


def validate_date(day: str) -> str:
    _check(isinstance(day, str) and date.fromisoformat(day).isoformat() == day)
    return day


def _timestamp(value: str) -> str:
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    _check(stamp.tzinfo is not None)
    return stamp.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _run_id(value: str) -> str:
    _check(re.fullmatch(r"[0-9a-f]{32}", value))
    return value


def _count(value: int) -> int:
    _check(type(value) is int and 0 <= value < 2**63)
    return value


def track_lock(root: Path, track: str):
    return file_lock(root / "artifacts/source-health/locks" / validate_track(track))


def _path(root: Path, kind: str, track: str, day: str, run_id: str) -> Path:
    return root / "artifacts/source-health" / kind / validate_track(track) / validate_date(day) / f"{_run_id(run_id)}.json"


def _identifier(value: str) -> str:
    """Keep regular config IDs readable and represent other valid strings opaquely."""
    _check(isinstance(value, str) and value.strip())
    return value if re.fullmatch(_ID, value) else "opaque_" + reviews.fingerprint(value)


def _safe_label(name: str) -> bool:
    return (len(name) <= 160 and name.isprintable() and "://" not in name
            and "www." not in name.lower() and "?" not in name.rstrip("?"))


def _identity(track, source_id, name, url, provider, cadence, config):
    # Keep tenant-defining query parameters in the opaque key, never the URL.
    _check(isinstance(name, str) and name.strip())
    board = identity_url(url) if url else None
    if not source_id:
        source_id = "legacy_" + reviews.fingerprint([board, provider, name])[:24]
    source_id = _identifier(source_id)
    identity = {
        "source_id": source_id, "source": name if _safe_label(name) else source_id,
        "provider_id": _identifier(provider),
        "source_key": reviews.fingerprint(board or [track, source_id]),
        "subscription_id": reviews.fingerprint([track, source_id]),
        "cadence_group": cadence, "config_fingerprint": config,
    }
    _validate_identity(identity)
    return identity


def _validate_identity(source: dict) -> None:
    name = source["source"]
    _check(isinstance(name, str) and name.strip() and _safe_label(name))
    for field in ("source_id", "provider_id"):
        _check(re.fullmatch(_ID, source[field]))
    for field in ("subscription_id", "source_key", "config_fingerprint"):
        if field != "config_fingerprint" or source[field] is not None:
            _check(re.fullmatch(r"[0-9a-f]{64}", source[field]))
    _check(source["cadence_group"] in VALID_CADENCE_GROUPS or source["cadence_group"] is None)


def configured_sources(root: Path, track: str) -> list[dict]:
    """Identity for the current configuration, never used to reconstruct older scopes."""
    sources, terms, overrides = load_track_config(validate_track(track), root, include_state=False)
    result = []
    for source in sources:
        effective = normalize_terms(terms, overrides.get(source.source_id) or overrides.get(source.source))
        rules = applicable_rules(track, source, root / "tracks")
        result.append(_identity(track, source.source_id, source.source, source.url, source.discovery_mode,
                                source.cadence_group, retrieval_fingerprint(source, effective, rules)))
    return result


def _coverage(raw: dict, matched: int | None) -> dict:
    total = _count(raw["total"])
    _check(matched is None or total == matched)
    counts = {key: _count(raw[key]) for key in ("usable", "ambiguous", "missing", "truncated")}
    _check(counts["usable"] + counts["ambiguous"] + counts["missing"] == total and counts["truncated"] <= total)
    failures = {key: _count(n) for key, n in raw["failure_reasons"].items() if key in DESCRIPTION_REASONS and n}
    _check(sum(failures.values()) <= total)
    return {"total": total, **counts, "usable_fraction": counts["usable"] / total if total else None,
            "failure_reasons": failures}


def _observe_source(track: str, source: dict, measurement: dict, live: bool) -> dict:
    status = source["status"]
    _check(status in EXECUTION_STATUSES)
    identity = _identity(track, source.get("source_id"), source["source"], source.get("source_url"),
                         source["discovery_mode"], source.get("cadence_group"),
                         measurement.get("config_fingerprint") if live else None)
    counts = {key: source.get(key) for key in _COUNTERS}
    counts["duration_ms"] = measurement.get("duration_ms")
    if counts["listing_pages_scanned"] == "unknown":
        counts["listing_pages_scanned"] = None
    for value in counts.values():
        if value is not None:
            _count(value)
    matched, enumerated = counts["matched_jobs"], counts["enumerated_jobs"]
    candidates = source.get("candidates")
    if live:
        _check(source.get("source_id") and source.get("due_today") is True and matched is not None)
    _check(isinstance(candidates, list) and all(isinstance(item, dict) for item in candidates))
    _check(matched is None or matched == len(candidates))
    _check(enumerated is None or enumerated >= len(candidates))

    derived = "description_coverage" not in source
    if derived and all("description" in item for item in candidates):
        annotate_description_coverage(source)
    raw = source.get("description_coverage")
    coverage = _coverage(raw, len(candidates)) if raw is not None else None
    observed = set(coverage["failure_reasons"]) if coverage else set()
    inferred = set()
    if status != "complete":
        text = " ".join(line[:512] for line in source.get("limitations", [])[:12] if isinstance(line, str))
        inferred = {code for code, pattern in _HINTS.items() if re.search(pattern, text, re.I)} - observed
    return {
        **identity, **counts, "execution_status": status, "description_coverage": coverage,
        "description_derived": derived and coverage is not None,
        "reasons": sorted(observed | inferred), "inferred_reasons": sorted(inferred),
    }


def _observation(snapshot: dict, track: str, day: str, run_id: str | None) -> dict:
    _check(type(snapshot["schema_version"]) is int and snapshot["schema_version"] == 1
           and snapshot["mode"] == "discover" and snapshot["track"] == track
           and snapshot["today"] == day and isinstance(snapshot["sources"], list))
    # No marker on historical snapshots. An explicit null marks a manual scan.
    metadata = snapshot.get("source_health", {})
    _check(isinstance(metadata, dict))
    if run_id is not None:
        _check(_run_id(run_id) == metadata.get("run_id"))
    generated = _timestamp(metadata.get("observed_at", snapshot["generated_at"]))
    _check(generated[:19] == _timestamp(snapshot["generated_at"])[:19])
    fingerprint = reviews.fingerprint(snapshot)
    sources = []
    seen = set()
    for source in snapshot["sources"]:
        _check(source.get("due_today", True) is True)
        measurement = metadata.get("sources", {}).get(source.get("source_id"), {})
        entry = _observe_source(track, source, measurement, run_id is not None)
        _check(entry["source_id"] not in seen)
        seen.add(entry["source_id"])
        sources.append(entry)
    return {
        "schema_version": 1, "track": track, "date": day, "run_id": run_id or fingerprint[:32],
        "generated_at": generated, "origin": "live" if run_id else "backfill",
        "snapshot_fingerprint": fingerprint, "sources": sources,
    }


def _publish(root: Path, event: dict, *, original_id: str | None = None) -> bool:
    track, day, run_id = event["track"], event["date"], event["run_id"]
    kind = "reviews" if "review_run_id" in event else "observations"
    path = _path(root, kind, track, day, run_id)
    with track_lock(root, track):
        if original_id:
            original = _path(root, kind, track, day, original_id)
            if original.exists():
                _check(read_json_payload(original)["snapshot_fingerprint"] == event["snapshot_fingerprint"])
                return False
        if path.exists():
            _check(read_json_payload(path) == event)
            return False
        write_json_atomic(path, event)
        return True


def record(root: Path, track: str, day: str, run_id: str, after: Path) -> None:
    path = root / "artifacts/discovery" / validate_track(track) / f"{validate_date(day)}.json"
    _check(path.stat().st_mtime_ns > after.stat().st_mtime_ns)
    _publish(root, _observation(read_json_payload(path), track, day, _run_id(run_id)))


def backfill(root: Path, track: str) -> dict[str, int]:
    """Import canonical dated snapshots only. No present-day config or review joins."""
    directory = root / "artifacts/discovery" / validate_track(track)
    counts = {"imported": 0, "existing": 0, "invalid": 0}
    for path in sorted(directory.glob("????-??-??.json")):
        try:
            snapshot = read_json_payload(path)
            event = _observation(snapshot, track, validate_date(path.stem), None)
            original_id = snapshot.get("source_health", {}).get("run_id")
        except _READ_ERRORS:
            counts["invalid"] += 1
            continue
        try:
            added = _publish(root, event, original_id=original_id)
        except _ARTIFACT_ERRORS:
            counts["invalid"] += 1
            continue
        counts["imported" if added else "existing"] += 1
    return counts


def _validate_counts(source: dict, counts: dict) -> None:
    _check(counts.keys() == _REVIEW_COUNTS)
    for count in counts.values():
        _count(count)
    _check(counts["queued"] + counts["skipped"] + counts["previously_deferred"] == source["matched_jobs"])
    _check(counts["reviewed"] + counts["deferred"] + counts["untouched"] == counts["queued"])


def finalize(root: Path, track: str, day: str, run_id: str, review_id: str,
             fingerprint: str, receipt_fingerprint: str) -> None:
    """The runner supplies the ID from prepare and a hash of the receipt consumed at commit."""
    event = _read_event(_path(root, "observations", track, day, run_id), track)
    review = reviews.load_prepared_review(root, track, day, _run_id(review_id), fingerprint)
    _, receipt_path = reviews.review_paths(root, track, review_id)
    receipt = read_json_payload(receipt_path)
    _check(event["origin"] == "live" and event["generated_at"][:19] == _timestamp(review["generated_at"])[:19])
    _check(receipt["run_id"] == review_id and reviews.fingerprint([run_id, receipt]) == receipt_fingerprint)
    batches = {sid: (len(done), len(deferred)) for sid, _, done, deferred
               in reviews.review_batch_members(review, receipt["batches"])}
    counts = {}
    for source, projected in zip(event["sources"], review["sources"], strict=True):
        sid = source["source_id"]
        _check(sid == _identifier(projected["source_id"]) and source["matched_jobs"] == projected["matched_jobs"])
        queue = projected["review_counts"]
        _check(queue["queued"] == len(projected["candidates"]))
        reviewed, deferred = batches.get(projected["source_id"], (0, 0))
        counts[sid] = {
            "queued": queue["queued"], "skipped": queue["skipped"], "previously_deferred": queue["deferred"],
            "reviewed": reviewed, "deferred": deferred, "untouched": queue["queued"] - reviewed - deferred,
        }
        _validate_counts(source, counts[sid])
    _publish(root, {"schema_version": 1, "track": track, "date": day, "run_id": run_id,
                    "review_run_id": review_id, "counts": counts})


def _read_event(path: Path, track: str) -> dict:
    event = read_json_payload(path)
    _check(event.keys() == _EVENT_FIELDS and type(event["schema_version"]) is int and event["schema_version"] == 1
           and event["track"] == track and event["date"] == validate_date(path.parent.name)
           and event["run_id"] == _run_id(path.stem) and event["origin"] in ("live", "backfill")
           and event["generated_at"] == _timestamp(event["generated_at"]) and isinstance(event["sources"], list)
           and re.fullmatch(r"[a-f0-9]{64}", event["snapshot_fingerprint"]))
    ids = set()
    for source in event["sources"]:
        _check(source.keys() == _SOURCE_FIELDS and type(source["description_derived"]) is bool)
        _validate_identity(source)
        _check(source["subscription_id"] == reviews.fingerprint([track, source["source_id"]]))
        _check(event["origin"] == "live" or source["config_fingerprint"] is None)
        _check(source["source_id"] not in ids and source["execution_status"] in EXECUTION_STATUSES)
        ids.add(source["source_id"])
        for key in _COUNTERS:
            if source[key] is not None:
                _count(source[key])
        coverage = source["description_coverage"]
        if coverage is not None:
            _check(_coverage(coverage, source["matched_jobs"]) == coverage)
        _check(isinstance(source["reasons"], list) and isinstance(source["inferred_reasons"], list)
               and set(source["inferred_reasons"]) <= set(source["reasons"]) <= REASONS)
    return event


def _attach_review(root: Path, event: dict) -> None:
    track, day, run_id = event["track"], event["date"], event["run_id"]
    facts = read_json_payload(_path(root, "reviews", track, day, run_id))
    _check(facts["schema_version"] == 1 and facts["track"] == track and facts["date"] == day and facts["run_id"] == run_id)
    for source in event["sources"]:
        _validate_counts(source, facts["counts"][source["source_id"]])
    event["review_run_id"] = _run_id(facts["review_run_id"])
    for source in event["sources"]:
        source["review"] = facts["counts"][source["source_id"]]


def read_observations(root: Path, track: str) -> list[dict]:
    """Read valid runs in discovery order. A bad review cannot erase discovery."""
    directory = root / "artifacts/source-health/observations" / validate_track(track)
    snapshots = {}
    for path in sorted(directory.glob("*/*.json")):
        try:
            event = _read_event(path, track)
        except _READ_ERRORS:
            continue
        key = event["snapshot_fingerprint"]
        if event["origin"] == "live":
            try:
                _attach_review(root, event)
            except _READ_ERRORS:
                pass
        elif key in snapshots:
            continue
        # A concurrent import may have reconstructed the snapshot before record.
        snapshots[key] = event
    return sorted(snapshots.values(), key=lambda event: (event["date"], event["generated_at"], event["run_id"]))


def configured_tracks(root: Path) -> list[str]:
    """List local subscriptions, excluding the bundled workflow fixture."""
    tracks = []
    for path in sorted((root / "tracks").glob("*/sources.json")):
        track = path.parent.name
        if track == "test_workflow" or path.parent.is_symlink() or path.is_symlink():
            continue
        try:
            validate_track(track)
        except ValueError:
            continue
        tracks.append(track)
    return tracks
