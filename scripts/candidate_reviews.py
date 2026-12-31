#!/usr/bin/env python3
"""Prepare scheduled reviews, assemble digests, and record acknowledged candidate versions."""

from __future__ import annotations

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import sys
import time
from urllib.parse import urlsplit
from uuid import uuid4

from digest_json import DigestValidationError, ROOT, digest_artifact_path, normalize_digest_payload
from discover.descriptions import CANDIDATE_DESCRIPTION_DIAGNOSTICS
from source_config import file_lock, read_json_payload, write_json_atomic
from source_evidence import identity_url


SCHEMA_VERSION = 1
EVIDENCE_FIELDS = ("employer", "title", "location", "remote", "description")
REVIEW_REASON_ORDER = ("new", "deferred_evidence_changed", "reviewed_evidence_changed", "criteria_only")


def fingerprint(value):
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def file_fingerprint(path: Path) -> str | None:
    try:
        return sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return None


def criteria_fingerprint(root: Path, track: str) -> str:
    paths = (
        f"tracks/{track}/AGENTS.md",
        f"tracks/{track}/prefs.md",
        f"tracks/{track}/reference_jobs.json",
        "profile/prefs_global.md",
        "profile/cv.md",
        ".agents/skills/find-jobs/SKILL.md",
        ".agents/skills/rank-jobs/SKILL.md",
    )
    return fingerprint({name: file_fingerprint(root / name) for name in paths})


def evidence_fingerprint(candidate: dict) -> str:
    evidence = [" ".join((candidate.get(key) or "").split()) for key in EVIDENCE_FIELDS]
    return fingerprint([*evidence, candidate.get("description_truncated", False)])


def normalized_posting_url(value: str) -> str:
    try:
        parsed = urlsplit(value)
        if parsed.scheme in {"http", "https", "file"} and (parsed.hostname or parsed.scheme == "file"):
            return identity_url(value)
    except ValueError:
        pass
    return ""


def stable_candidate_id(source: dict, candidate: dict) -> str | None:
    if candidate.get("identity_ambiguous"):
        return None
    scope = source["source_id"]
    board = normalized_posting_url(source.get("source_url") or "")
    posting_id = candidate.get("posting_id")
    if type(posting_id) in (str, int) and str(posting_id).strip():
        identity = [scope, "native", source.get("discovery_mode"), board, str(posting_id).strip()]
        return "c_" + fingerprint(identity)[:32]

    for key in ("url", "alternate_url"):
        url = normalized_posting_url(candidate.get(key) or "")
        if not url:
            continue
        parsed = urlsplit(url)
        # A board or homepage link without a separate posting identity can be
        # reused for entirely different vacancies, even across separate scans.
        if url == board or (not parsed.query and (parsed.path == "/" or url == board.partition("?")[0])):
            continue
        return "c_" + fingerprint([scope, "url", url])[:32]
    return None


def history_path(root: Path, track: str) -> Path:
    return root / "tracks" / track / "candidate_review_history.json"


def load_history(path: Path) -> dict:
    if not path.exists():
        return {"schema_version": SCHEMA_VERSION, "candidates": {}}
    history = read_json_payload(path)
    if history.get("schema_version") != SCHEMA_VERSION or not isinstance(history.get("candidates"), dict):
        raise ValueError(f"Invalid candidate review history at {path}")
    return history


def review_paths(root: Path, track: str, run_id: str) -> tuple[Path, Path]:
    directory = root / "artifacts" / "reviews" / track
    return directory / f"{run_id}.json", directory / f"{run_id}.receipt.json"


def project_source(source: dict, history: dict, criteria: str, run_id: str) -> dict:
    candidates = source["candidates"]
    identities = [stable_candidate_id(source, candidate) for candidate in candidates]
    occurrences = Counter(identities)
    queued = []
    counts = {"queued": 0, "skipped": 0, "deferred": 0}
    for index, (candidate, candidate_id) in enumerate(zip(candidates, identities), start=1):
        if candidate_id is None or occurrences[candidate_id] > 1:
            candidate_id = f"run-{run_id}-{source['source_id']}-{index}"
        previous = history.get(candidate_id, {})
        status = previous.get("status")
        if status not in {"reviewed", "deferred"}:
            reason = "new"
        elif previous.get("evidence") != evidence_fingerprint(candidate):
            reason = f"{status}_evidence_changed"
        elif previous.get("criteria") != criteria:
            reason = "criteria_only"
        else:
            counts["deferred" if status == "deferred" else "skipped"] += 1
            continue
        evidence = {key: value for key, value in candidate.items() if key not in CANDIDATE_DESCRIPTION_DIAGNOSTICS}
        queued.append({**evidence, "candidate_id": candidate_id, "review_reason": reason})
    counts["queued"] = len(queued)
    projected = {key: value for key, value in source.items() if key != "description_coverage"}
    return {**projected, "candidates": queued, "review_counts": counts}


def prepare(root: Path, track: str, date: str, discovery_path: Path, *, after: Path | None = None,
            include_discovery_id: bool = False) -> tuple[str, ...]:
    if after is not None and discovery_path.stat().st_mtime_ns <= after.stat().st_mtime_ns:
        raise ValueError("Discovery artifact predates the scheduled attempt")
    snapshot = read_json_payload(discovery_path)
    if (snapshot.get("schema_version") != 1 or snapshot.get("mode") != "discover"
            or snapshot.get("track") != track or snapshot.get("today") != date
            or not isinstance(snapshot.get("sources"), list)):
        raise ValueError("Discovery artifact does not match the scheduled track and date")

    source_ids = set()
    for source in snapshot["sources"]:
        source_id = source.get("source_id")
        if not isinstance(source_id, str) or not source_id or source_id in source_ids:
            raise ValueError("Discovery artifact needs unique source IDs")
        source_ids.add(source_id)
        if not isinstance(source.get("candidates"), list):
            raise ValueError(f"Discovery artifact is missing candidates for {source_id}")

    metadata = snapshot.pop("source_health", None)
    run_id = uuid4().hex
    prepared_at_ns = time.time_ns()
    history = load_history(history_path(root, track))["candidates"]
    criteria = criteria_fingerprint(root, track)
    sources = [project_source(source, history, criteria, run_id) for source in snapshot["sources"]]
    buckets = {reason: [] for reason in REVIEW_REASON_ORDER}
    for source in sources:
        for candidate in source["candidates"]:
            buckets[candidate["review_reason"]].append(candidate["candidate_id"])
    totals = {key: sum(source["review_counts"][key] for source in sources)
              for key in ("queued", "skipped", "deferred")}
    artifact = {
        **snapshot,
        "mode": "candidate_review",
        "run_id": run_id,
        "prepared_at_ns": prepared_at_ns,
        "criteria_fingerprint": criteria,
        "previous_digest_fingerprint": file_fingerprint(digest_artifact_path(track, date, root)),
        "review_counts": totals,
        "review_order": [candidate_id for bucket in buckets.values() for candidate_id in bucket],
        "sources": sources,
    }
    review_path, _ = review_paths(root, track, run_id)
    write_json_atomic(review_path, artifact)
    print(f"Candidate review counts: {totals}", file=sys.stderr)
    result = run_id, sha256(review_path.read_bytes()).hexdigest()
    if include_discovery_id:
        # Report the identity read from this exact input only to the runner.
        discovery_id = metadata.get("run_id") if isinstance(metadata, dict) else None
        if isinstance(discovery_id, str) and len(discovery_id) == 32 and discovery_id.isalnum():
            return (*result, discovery_id)
    return result


def receipt_ids(batch: dict, field: str, available: dict, label: str) -> set[str]:
    ids = batch.get(field, [])
    if not isinstance(ids, list) or any(not isinstance(cid, str) or cid not in available for cid in ids):
        raise ValueError(f"{label}.{field}: expected an array of candidate IDs from this source")
    if len(ids) != len(set(ids)):
        raise ValueError(f"{label}.{field}: duplicate candidate ID")
    return set(ids)


def review_batch_members(review: dict, batches: list):
    sources = {source["source_id"]: source for source in review["sources"]}
    for index, batch in enumerate(batches):
        label = f"batches[{index}]"
        if (not isinstance(batch, dict) or not isinstance(batch.get("source_id"), str)
                or type(batch.get("complete")) is not bool
                or set(batch) - {"source_id", "complete", "reviewed", "deferred"}):
            raise ValueError(f"{label}: expected a source_id string, complete boolean and optional reviewed/deferred arrays")
        source = sources.pop(batch["source_id"], None)
        if source is None:
            raise ValueError(f"{label}.source_id: expected a unique source ID from this review")
        available = {candidate["candidate_id"]: candidate for candidate in source["candidates"]}
        deferred = receipt_ids(batch, "deferred", available, label)
        if batch["complete"]:
            if "reviewed" in batch:
                raise ValueError(f"{label}: omit reviewed when complete is true")
            reviewed = available.keys() - deferred
        else:
            reviewed = receipt_ids(batch, "reviewed", available, label)
            if deferred & reviewed:
                raise ValueError(f"{label}: reviewed and deferred must contain distinct IDs")

        yield batch["source_id"], available, reviewed, deferred


def acknowledged_candidates(review: dict, receipt: dict) -> dict:
    if receipt.get("run_id") != review["run_id"]:
        raise ValueError("Receipt run ID does not match the review artifact")
    if set(receipt) != {"run_id", "digest_unchanged", "batches"} or type(receipt["digest_unchanged"]) is not bool:
        raise ValueError("Invalid candidate review receipt fields")
    if not isinstance(receipt["batches"], list):
        raise ValueError("Receipt batches must be a list")

    acknowledged = {}
    for _, available, reviewed, deferred in review_batch_members(review, receipt["batches"]):
        for ids, status in ((reviewed, "reviewed"), (deferred, "deferred")):
            for cid in sorted(ids):
                if cid.startswith("c_"):
                    acknowledged[cid] = {
                        "criteria": review["criteria_fingerprint"],
                        "evidence": evidence_fingerprint(available[cid]),
                        "status": status,
                        "prepared_at_ns": review["prepared_at_ns"],
                    }
    return acknowledged


def record_history(path: Path, updates: dict) -> None:
    if not updates:
        return
    with file_lock(path):
        history = load_history(path)
        candidates = history["candidates"]
        # A late acknowledgment cannot overwrite work from a newer input.
        newer = {cid: entry for cid, entry in updates.items()
                 if entry["prepared_at_ns"] > candidates.get(cid, {}).get("prepared_at_ns", 0)}
        if newer:
            candidates.update(newer)
            write_json_atomic(path, history)


def valid_existing_digest(content: bytes | None, track: str, date: str) -> dict | None:
    if content is None:
        return None
    try:
        digest = json.loads(content.decode())
        normalize_digest_payload(digest, expected_track=track, expected_date=date)
    except (ValueError, AttributeError, OverflowError, RecursionError):
        return None
    return digest


def load_prepared_review(root: Path, track: str, date: str, run_id: str, expected_fingerprint: str) -> dict:
    review_path, _ = review_paths(root, track, run_id)
    review_bytes = review_path.read_bytes()
    if sha256(review_bytes).hexdigest() != expected_fingerprint:
        raise ValueError("Review artifact changed after preparation")
    review = json.loads(review_bytes)
    if (review.get("schema_version") != SCHEMA_VERSION or review.get("mode") != "candidate_review"
            or review.get("track") != track or review.get("today") != date or review.get("run_id") != run_id):
        raise ValueError("Review artifact does not match the scheduled attempt")
    return review


COVERAGE_FIELDS = (
    "source", "discovery_mode", "status", "listing_pages_scanned",
    "search_terms_tried", "direct_job_pages_opened", "limitations",
)
DECISION_REQUIRED = {"schema_version", "run_id", "batches", "executive_summary", "top_matches", "other_new_roles"}
DECISION_OPTIONAL = {"recommended_actions", "notes_for_next_run", "filtered_roles", "source_observations"}
RANKING_FIELDS = {"candidate_id", "fit_score", "recommendation"}
RANKING_DETAILS = ("team_or_domain", "posted_date", "updated_date")
ROLE_FIELDS = {
    "top_matches": (RANKING_FIELDS | {"why_match"}, {"concerns", "remote_override", *RANKING_DETAILS}),
    "other_new_roles": (RANKING_FIELDS | {"short_note"}, set()),
    "filtered_roles": ({"candidate_id", "reason_filtered_out"}, set()),
}


def decision_key_label(key: str) -> str:
    # A misplaced text value can contain a posting excerpt.
    return repr(key) if len(key) <= 64 and key.isidentifier() else "<non-field key>"


def decision_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key in decisions: {decision_key_label(key)}")
        result[key] = value
    return result


def decision_fields(value, field: str, required: set[str], optional=(), *, hint="") -> None:
    optional = set(optional)
    if isinstance(value, dict):
        missing = required - value.keys()
        extra = value.keys() - (required | optional)
        if not (missing or extra):
            return
        problems = []
        if missing:
            problems.append(f"missing {', '.join(sorted(missing))}")
        if extra:
            unexpected = sorted({decision_key_label(key) for key in extra})
            problems.append(f"unexpected {', '.join(unexpected)}")
        problem = ". ".join(problems)
    else:
        problem = "expected an object"
    expected = f"Required keys: {', '.join(sorted(required))}."
    if optional:
        expected += f" Optional keys: {', '.join(sorted(optional))}."
    raise ValueError(f"{field}: {problem}. {expected}{hint}")


def decision_array(value, field: str) -> list:
    if not isinstance(value, list):
        raise ValueError(f"{field} must be an array")
    return value


def decision_text(value, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value.strip()


def decision_lines(value, field: str) -> list[str]:
    return [decision_text(line, field) for line in decision_array(value, field)]


def expand_decision_batches(review: dict, batches: list) -> list:
    sources = {source["source_id"]: source for source in review["sources"]}
    expanded = []
    for index, batch in enumerate(batches):
        label = f"batches[{index}]"
        decision_fields(batch, label, {"source_id", "complete"}, {"reviewed", "deferred", "defer_all"})
        if "defer_all" in batch:
            source_id = batch["source_id"]
            if (not isinstance(source_id, str) or source_id not in sources
                    or batch["defer_all"] is not True or batch["complete"] is not False
                    or {"reviewed", "deferred"} & batch.keys()):
                raise ValueError(f"{label}: defer_all requires a known source_id, complete false and no ID lists")
            batch = {
                "source_id": source_id, "complete": False,
                "deferred": [candidate["candidate_id"] for candidate in sources[source_id]["candidates"]],
            }
        expanded.append(batch)
    return expanded


def optional_evidence(value):
    return None if isinstance(value, str) and not value.strip() else value


def assemble_role(category: str, label: str, judgment: dict, source: dict, candidate: dict) -> dict:
    role = {
        "company": candidate["employer"],
        "title": candidate_label(candidate),
        "listing_url": optional_evidence(candidate.get("url")),
        **{key: value for key, value in judgment.items() if key not in {"candidate_id", "remote_override"}},
    }
    if category != "filtered_roles":
        role.update(
            alternate_url=optional_evidence(candidate.get("alternate_url")),
            location=optional_evidence(candidate.get("location")),
            source=source["source"],
        )
    if category == "top_matches":
        role.update(remote=optional_evidence(candidate.get("remote")),
                    source_url=optional_evidence(candidate.get("source_url")) or optional_evidence(source.get("source_url")))
        for key in RANKING_DETAILS:
            if key in judgment:
                decision_text(judgment[key], f"{label}.{key}")
            role[key] = optional_evidence(candidate.get(key)) or judgment.get(key)
        for key in ("why_match", "concerns"):
            role[key] = decision_lines(role.get(key, []), f"{label}.{key}")
        if "remote_override" in judgment:
            override = judgment["remote_override"]
            field = f"{label}.remote_override"
            decision_fields(override, field, {"value", "evidence"})
            value = decision_text(override["value"], f"{field}.value")
            if value not in {"remote", "hybrid", "on-site", "unknown"}:
                raise ValueError(f"{field}.value must be remote, hybrid, on-site or unknown")
            evidence = decision_text(override["evidence"], f"{field}.evidence")
            role["remote"] = value
            role["concerns"].append(f"Work arrangement evidence: {evidence}")
    return role


def source_coverage(source: dict, note: str) -> dict:
    return {
        **{field: source[field] for field in COVERAGE_FIELDS if field in source},
        "result_pages_summary": source.get("result_pages_scanned"),
        "note": note,
    }


def candidate_label(candidate: dict) -> str:
    title = (candidate.get("title") or "").strip()
    url = (candidate.get("url") or "").strip()
    return title or url or candidate["candidate_id"]


def review_source_note(source: dict, reviewed: set, deferred: set, observations: list[str]) -> dict:
    counts = source["review_counts"]
    handled = reviewed | deferred
    untouched = counts["queued"] - len(handled)
    coverage = source_coverage(source, (
        f"{source['matched_jobs']} matches. {counts['skipped']} previously reviewed. "
        f"{counts['deferred']} previously deferred. {len(reviewed)} reviewed this run. "
        f"{len(deferred)} newly deferred. {untouched} left untouched."
    ))
    limitations = [*coverage.get("limitations", []), *observations]
    for label, candidates in (
        ("Deferred for unusable descriptions", [c for c in source["candidates"] if c["candidate_id"] in deferred]),
        ("Left unreviewed", [c for c in source["candidates"] if c["candidate_id"] not in handled]),
        ("Missing descriptions", [c for c in source["candidates"] if not (c.get("description") or "").strip()]),
    ):
        if candidates:
            limitations.append(f"{label}: {', '.join(candidate_label(c) for c in candidates)}.")
    return {**coverage, "limitations": limitations}


def assemble_decisions(review: dict, decisions: dict, artifact: str) -> tuple[dict, list]:
    decision_fields(decisions, "decisions", DECISION_REQUIRED, DECISION_OPTIONAL)
    if type(decisions["schema_version"]) is not int or decisions["schema_version"] != SCHEMA_VERSION:
        raise ValueError("Invalid decision schema_version")
    if decisions["run_id"] != review["run_id"]:
        raise ValueError("Decision run ID does not match the review artifact")

    sources = {source["source_id"]: source for source in review["sources"]}
    batches = expand_decision_batches(review, decision_array(decisions["batches"], "batches"))
    members = {}
    reportable = {}
    for source_id, available, reviewed, deferred in review_batch_members(review, batches):
        members[source_id] = (reviewed, deferred)
        reportable.update({cid: (sources[source_id], available[cid]) for cid in reviewed})

    observations = {}
    for index, observation in enumerate(decision_array(decisions.get("source_observations", []), "source_observations")):
        label = f"source_observations[{index}]"
        decision_fields(observation, label, {"source_id", "limitations"})
        source_id = observation["source_id"]
        if not isinstance(source_id, str) or source_id not in sources or source_id in observations:
            raise ValueError(f"{label}.source_id: expected a unique source ID from this review")
        observations[source_id] = decision_lines(observation["limitations"], f"{label}.limitations")

    run = {
        "generated_at": review["generated_at"],
        "executive_summary": decision_text(decisions["executive_summary"], "executive_summary"),
        "discovery_artifacts": [artifact],
        "source_notes": [
            review_source_note(source, *members.get(sid, (set(), set())), observations.get(sid, []))
            for sid, source in sources.items()
        ],
    }
    for key in ("recommended_actions", "notes_for_next_run"):
        run[key] = decision_lines(decisions.get(key, []), key)
    for category, (required, optional) in ROLE_FIELDS.items():
        roles = []
        for index, judgment in enumerate(decision_array(decisions.get(category, []), category)):
            label = f"{category}[{index}]"
            hint = " Use remote_override.value and remote_override.evidence for work arrangement corrections."
            decision_fields(judgment, label, required, optional, hint=hint if category == "top_matches" else "")
            candidate_id = decision_text(judgment["candidate_id"], f"{label}.candidate_id")
            if candidate_id != judgment["candidate_id"] or candidate_id not in reportable:
                raise ValueError(f"{label}.candidate_id: expected a unique, reviewed candidate ID from this review")
            roles.append(assemble_role(category, label, judgment, *reportable.pop(candidate_id)))
        run[category] = roles
    return run, batches


def unchanged_daily_digest(root: Path, review: dict) -> dict | None:
    track, date = review["track"], review["today"]
    try:
        current_bytes = digest_artifact_path(track, date, root).read_bytes()
    except FileNotFoundError:
        current_bytes = None
    current = sha256(current_bytes).hexdigest() if current_bytes is not None else None
    if current != review["previous_digest_fingerprint"]:
        raise ValueError("Daily digest changed during the scheduled attempt")
    return valid_existing_digest(current_bytes, track, date)


def validate_decisions(root: Path, track: str, date: str, run_id: str, expected_fingerprint: str) -> tuple[dict, dict]:
    review = load_prepared_review(root, track, date, run_id, expected_fingerprint)
    review_path, _ = review_paths(root, track, run_id)
    decisions = json.loads(review_path.with_suffix(".decisions.json").read_text(), object_pairs_hook=decision_object)
    run, batches = assemble_decisions(review, decisions, str(review_path.relative_to(root)))
    existing = unchanged_daily_digest(root, review)
    unchanged = existing is not None and not (run["top_matches"] or run["other_new_roles"])
    run["kind"] = "update" if existing is not None else "initial"
    draft = {
        "schema_version": SCHEMA_VERSION, "track": track, "date": date,
        "runs": [*(existing["runs"] if existing else []), run],
    }
    # Even on acknowledgment-only attempts, validate every supplied judgment.
    normalize_digest_payload(draft, expected_track=track, expected_date=date)
    if not unchanged:
        # Staging writes UTF-8. Escaped unpaired surrogates can pass JSON parsing.
        try:
            json.dumps(draft, ensure_ascii=False).encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("Digest draft contains invalid Unicode text") from exc
    receipt = {"run_id": run_id, "digest_unchanged": unchanged, "batches": batches}
    acknowledged_candidates(review, receipt)
    return draft, receipt


def assemble(root: Path, track: str, date: str, run_id: str, expected_fingerprint: str) -> None:
    draft, receipt = validate_decisions(root, track, date, run_id, expected_fingerprint)
    review_path, receipt_path = review_paths(root, track, run_id)
    if not receipt["digest_unchanged"]:
        write_json_atomic(review_path.with_suffix(".digest.json"), draft)
    write_json_atomic(receipt_path, receipt)


def write_empty_review(
    root: Path, track: str, date: str, run_id: str, expected_fingerprint: str, discovery_path: Path,
) -> bool:
    review = load_prepared_review(root, track, date, run_id, expected_fingerprint)
    counts = {"queued": 0, "skipped": 0, "deferred": 0}
    source_notes = []
    for source in review["sources"]:
        source_counts = source.get("review_counts", {})
        if (source.get("due_today") is not True or source.get("candidates") != []
                or any(type(source_counts.get(key)) is not int or source_counts[key] < 0 for key in counts)
                or source_counts["queued"] != 0
                or type(source.get("matched_jobs")) is not int
                or source["matched_jobs"] != source_counts["skipped"] + source_counts["deferred"]
                or not all(field in source for field in (*COVERAGE_FIELDS, "result_pages_scanned"))):
            return False
        for key in counts:
            counts[key] += source_counts[key]
        source_notes.append(source_coverage(source, (
            f"{source['matched_jobs']} matches. {source_counts['skipped']} previously reviewed. "
            f"{source_counts['deferred']} previously deferred."
        )))
    totals = review.get("review_counts", {})
    if any(type(totals.get(key)) is not int or totals[key] != value for key, value in counts.items()):
        return False

    summary = "No sources were due, so no candidates were queued for review."
    if source_notes:
        summary = (f"No candidates were queued for review. {counts['skipped']} were previously reviewed "
                   f"and {counts['deferred']} were previously deferred.")
    draft = {
        "schema_version": 1, "track": track, "date": date,
        "runs": [{
            "kind": "initial", "generated_at": review.get("generated_at"), "executive_summary": summary,
            "top_matches": [], "other_new_roles": [], "filtered_roles": [], "source_notes": source_notes,
            "discovery_artifacts": [str(discovery_path.relative_to(root))],
        }],
    }
    try:
        normalize_digest_payload(draft, expected_track=track, expected_date=date)
    except DigestValidationError:
        return False

    unchanged = unchanged_daily_digest(root, review) is not None
    review_path, receipt_path = review_paths(root, track, run_id)
    if not unchanged:
        write_json_atomic(review_path.with_suffix(".digest.json"), draft)
    write_json_atomic(receipt_path, {"run_id": run_id, "digest_unchanged": unchanged, "batches": []})
    print(f"Candidate review queue is empty ({counts['skipped']} skipped, {counts['deferred']} deferred).")
    return True


def commit(root: Path, track: str, date: str, run_id: str, expected_fingerprint: str,
           *, discovery_id: str | None = None) -> str | None:
    review_path, receipt_path = review_paths(root, track, run_id)
    review = load_prepared_review(root, track, date, run_id, expected_fingerprint)
    receipt = read_json_payload(receipt_path)
    updates = acknowledged_candidates(review, receipt)
    if updates and review["criteria_fingerprint"] != criteria_fingerprint(root, track):
        raise ValueError("Review criteria changed during the scheduled attempt")

    digest_path = digest_artifact_path(track, date, root)
    draft_path = review_path.with_suffix(".digest.json")
    with file_lock(digest_path):
        try:
            current_bytes = digest_path.read_bytes()
        except FileNotFoundError:
            current_bytes = None
        current = sha256(current_bytes).hexdigest() if current_bytes is not None else None
        previous = review["previous_digest_fingerprint"]
        existing = valid_existing_digest(current_bytes, track, date)
        if receipt["digest_unchanged"]:
            if existing is None or current != previous or draft_path.exists():
                raise ValueError("Receipt requires a valid, unchanged digest and no draft")
        else:
            digest = read_json_payload(draft_path)
            normalize_digest_payload(digest, expected_track=track, expected_date=date)
            if current != previous and digest != existing:
                raise ValueError("Daily digest changed during the scheduled attempt")
            if current == previous:
                draft_runs = digest["runs"]
                if existing is not None and (draft_runs[:-1] != existing["runs"] or draft_runs[-1]["kind"] != "update"):
                    raise ValueError("Same-day draft must preserve all existing runs and append one update")
                if file_fingerprint(digest_path) != current:
                    raise ValueError("Daily digest changed during the scheduled attempt")
                write_json_atomic(digest_path, digest)
        record_history(history_path(root, track), updates)
    if discovery_id:
        return fingerprint([discovery_id, receipt])
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--track", required=True)
    parser.add_argument("--date", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare_parser = commands.add_parser("prepare")
    prepare_parser.add_argument("--discovery", type=Path, required=True)
    prepare_parser.add_argument("--after", type=Path)
    prepare_parser.add_argument("--include-discovery-id", action="store_true")
    for name in ("commit", "assemble", "check-decisions", "write-empty"):
        command = commands.add_parser(name)
        command.add_argument("--run-id", required=True)
        command.add_argument("--fingerprint", required=True)
        if name == "write-empty":
            command.add_argument("--discovery", type=Path, required=True)
        if name == "commit":
            command.add_argument("--receipt-fingerprint", metavar="DISCOVERY_ID")
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            print(*prepare(args.root, args.track, args.date, args.discovery, after=args.after,
                           include_discovery_id=args.include_discovery_id))
        elif args.command == "write-empty":
            if not write_empty_review(args.root, args.track, args.date, args.run_id, args.fingerprint, args.discovery):
                return 3
        elif args.command == "assemble":
            assemble(args.root, args.track, args.date, args.run_id, args.fingerprint)
        elif args.command == "check-decisions":
            validate_decisions(args.root, args.track, args.date, args.run_id, args.fingerprint)
            print("Decisions are valid.")
        else:
            receipt_hash = commit(args.root, args.track, args.date, args.run_id, args.fingerprint,
                                  discovery_id=args.receipt_fingerprint)
            if receipt_hash:
                print(receipt_hash)
    except (OSError, ValueError, AttributeError, TypeError, KeyError, OverflowError, RecursionError) as exc:
        print(f"candidate_reviews.py: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
