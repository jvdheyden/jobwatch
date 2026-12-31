"""Structured post-discovery track filtering rules."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from discover import helpers
from discover.core import Candidate, Coverage, SourceConfig


DEFAULT_TRACKS_ROOT = Path(__file__).resolve().parents[2] / "tracks"


def candidate_searchable_text(candidate: Candidate) -> str:
    return helpers.normalize_for_matching(
        " ".join(
            part
            for part in [
                candidate.employer,
                candidate.title,
                candidate.location,
                candidate.notes,
                candidate.url,
                candidate.alternate_url,
            ]
            if part
        )
    )


def _string_list(value: Any, field: str) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list")
    result: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{field}[{index}] must be a non-empty string")
        result.append(item.strip())
    return result


def normalize_track_match_rules_payload(
    payload: dict[str, Any],
    track: str,
    *,
    field: str = "match_rules.json",
) -> list[dict[str, Any]]:
    """Validate and normalize an in-memory canonical match_rules.json payload."""

    path = field
    if payload.get("schema_version") != 1:
        raise ValueError(f"{path} schema_version must be 1")
    if payload.get("track") != track:
        raise ValueError(f"{path} track must be {track!r}")
    raw_rules = payload.get("rules")
    if not isinstance(raw_rules, list):
        raise ValueError(f"{path}.rules must be a list")

    rules: list[dict[str, Any]] = []
    for index, raw_rule in enumerate(raw_rules):
        field = f"{path}.rules[{index}]"
        if not isinstance(raw_rule, dict):
            raise ValueError(f"{field} must be an object")
        rule_id = raw_rule.get("id")
        if not isinstance(rule_id, str) or not rule_id.strip():
            raise ValueError(f"{field}.id must be a non-empty string")
        rule = {
            "id": rule_id.strip(),
            "source_ids": _string_list(raw_rule.get("source_ids", []), f"{field}.source_ids"),
            "source_names": _string_list(raw_rule.get("source_names", []), f"{field}.source_names"),
            "keep_if_any_text_term": _string_list(
                raw_rule.get("keep_if_any_text_term", []),
                f"{field}.keep_if_any_text_term",
            ),
        }
        if not rule["source_ids"] and not rule["source_names"]:
            raise ValueError(f"{field} must include source_ids or source_names")
        if not rule["keep_if_any_text_term"]:
            raise ValueError(f"{field}.keep_if_any_text_term must not be empty")
        limitation = raw_rule.get("limitation")
        if limitation is not None and not isinstance(limitation, str):
            raise ValueError(f"{field}.limitation must be a string")
        rule["limitation"] = limitation or "Track match rule {rule_id} removed {removed} candidate(s)."
        rules.append(rule)
    return rules


def load_track_match_rules(track: str, tracks_root: Path = DEFAULT_TRACKS_ROOT) -> list[dict[str, Any]]:
    path = tracks_root / track / "match_rules.json"
    if not path.exists():
        return []
    payload = json.loads(path.read_text())
    return normalize_track_match_rules_payload(payload, track, field=str(path))


def applicable_rules(track: str, source: Coverage | SourceConfig, tracks_root: Path = DEFAULT_TRACKS_ROOT) -> list[dict]:
    return [
        rule for rule in load_track_match_rules(track, tracks_root)
        if source.source_id in rule["source_ids"] or source.source in rule["source_names"]
    ]


def _candidate_matches_rule(candidate: Candidate, rule: dict[str, Any]) -> bool:
    haystack = candidate_searchable_text(candidate)
    return any(helpers.normalize_for_matching(term) in haystack for term in rule["keep_if_any_text_term"])


def filter_coverage_for_track(
    track: str,
    coverage: Coverage,
    tracks_root: Path = DEFAULT_TRACKS_ROOT,
    *,
    rules: list[dict] | None = None,
) -> Coverage:
    if rules is None:
        rules = applicable_rules(track, coverage, tracks_root)
    for rule in rules:
        kept_candidates = []
        incomplete = 0
        for candidate in coverage.candidates:
            if _candidate_matches_rule(candidate, rule):
                kept_candidates.append(candidate)
                continue
            # Count every uncertain rejection, even beyond the diagnostic sample.
            if candidate.search_evidence_incomplete:
                incomplete += 1
            if len(coverage.filter_rejections) < 100:
                coverage.filter_rejections.append({"url": candidate.url, "alternate_url": candidate.alternate_url,
                                                   "title": candidate.title, "rule_id": rule["id"]})
        removed = len(coverage.candidates) - len(kept_candidates)
        if not removed:
            continue
        coverage.candidates = kept_candidates
        coverage.matched_jobs = len(kept_candidates)
        limitation = rule["limitation"].format(removed=removed, rule_id=rule["id"])
        if incomplete:
            if coverage.status == "complete":
                coverage.status = "partial"
            coverage.limitations.append(
                f"Track rule {rule['id']} excluded {incomplete} candidate(s) with incomplete evidence "
                "because a provider request was suspended."
            )
        coverage.limitations = list(dict.fromkeys([*coverage.limitations, limitation]))
    return coverage
