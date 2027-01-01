"""Pure source configuration proposals and routing for evaluator tickets."""

from __future__ import annotations

from collections.abc import Collection
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Literal

from discover.core import SourceTermRule
from discover.runner import normalize_terms
from source_config import SourceConfigError
from source_evidence import EvidenceError, posting_url


TERM_STRATEGIES = {"config_terms_append": "append", "config_terms_override": "override"}
CONFIG_STRATEGIES = {*TERM_STRATEGIES, "config_url_correction", "config_native_filters"}


@dataclass(frozen=True)
class RepairDecision:
    kind: Literal["config", "review", "provider", "insufficient"]
    note: str
    proposed_source: dict[str, Any] | None = None


def _strings(value: Any, field: str) -> list[str]:
    if not isinstance(value, list) or not value or any(not isinstance(item, str) or not item.strip() for item in value):
        raise SourceConfigError(f"{field} must contain one or more non-empty strings")
    return list(dict.fromkeys(item.strip() for item in value))


def _filter_keys(source: dict[str, Any]) -> set[str]:
    # The browser adapter dispatches by exact source name. Other modes with
    # native URL parameters do not read the structured filters field.
    if source["discovery_mode"] == "browser" and source["name"] == "Google":
        return {"location", "degree"}
    if source["discovery_mode"] == "softgarden_html":
        return {"jobcategory", "location", "company"}
    return set()


def _effective_terms(source: dict[str, Any], track_terms: list[str]) -> list[str]:
    payload = source.get("search_terms")
    rule = SourceTermRule(**payload) if payload else None
    return [term.lower() for term in normalize_terms(track_terms, rule)]


def propose_source_config(
    source: dict[str, Any],
    strategy: str,
    values: dict[str, Any],
    *,
    track_terms: list[str],
    supported_modes: Collection[str] = (),
) -> dict[str, Any] | None:
    """Return a detached source record, or None for a no-op.

    The source is a canonical sources.json record. Values are concrete
    source_url/discovery_mode, search_terms, or filters, for the named strategy.
    Supply registry mode names if the proposal specifies a discovery_mode.
    Invalid or unsupported values raise SourceConfigError.
    """
    if not isinstance(values, dict):
        raise SourceConfigError("configuration suggestion must be an object")
    proposed = deepcopy(source)
    if strategy in TERM_STRATEGIES:
        mode = TERM_STRATEGIES[strategy]
        current = source.get("search_terms")
        payload = values.get("search_terms")
        if isinstance(payload, dict):
            supplied_mode = payload.get("mode", mode)
            allowed_modes = ("append", "override") if mode == "append" and current else (mode,)
            if supplied_mode not in allowed_modes:
                raise SourceConfigError(f"search_terms.mode is invalid for {strategy}")
            payload = payload.get("terms")
        terms = _strings(payload, "search_terms")
        if mode == "append" and current:
            mode = current["mode"]
            terms = [*current["terms"], *(term for term in terms if term not in current["terms"])]
        proposed["search_terms"] = {"mode": mode, "terms": terms}
        if _effective_terms(source, track_terms) == _effective_terms(proposed, track_terms):
            return None
    elif strategy == "config_url_correction":
        value = values.get("source_url")
        try:
            posting_url(value, "source_url")
        except EvidenceError as exc:
            raise SourceConfigError(str(exc)) from exc
        url = value.strip()
        if any(char.isspace() for char in url):
            raise SourceConfigError("source_url must not contain whitespace")
        proposed["url"] = url
        if "discovery_mode" in values:
            mode = values["discovery_mode"]
            if not isinstance(mode, str) or mode not in supported_modes:
                raise SourceConfigError("suggested discovery_mode is unsupported")
            proposed["discovery_mode"] = mode
            if mode != source["discovery_mode"] and set(source.get("filters", {})) - _filter_keys(proposed):
                raise SourceConfigError("suggested discovery_mode does not support the existing native filters")
    elif strategy == "config_native_filters":
        filters = values.get("filters")
        if not isinstance(filters, dict) or not filters:
            raise SourceConfigError("native filter review requires concrete filter values")
        supported = _filter_keys(source)
        target = proposed.setdefault("filters", {})
        for key, raw_values in filters.items():
            if not isinstance(key, str) or key.strip() not in supported:
                raise SourceConfigError(f"native filter {key!r} is unsupported for this source")
            key = key.strip()
            additions = _strings(raw_values, f"filters.{key}")
            current_values = target.get(key, [])
            target[key] = [*current_values, *(value for value in additions if value not in current_values)]
    else:
        raise SourceConfigError(f"unsupported configuration strategy {strategy!r}")
    return proposed if proposed != source else None


# These checks identify defects in emitted postings. Execution, emptiness,
# volume, acceptance floors and missing canaries describe outcomes whose
# causes may be independent of provider code.
_PROVIDER_DEFECT_CHECKS = {"detail_depth", "duplicate_jobs", "listing_kind", "required_fields", "url_allowlist"}
_INSUFFICIENT_REVIEW_COVERAGE = {"artifact_nonempty", "execution_complete", "source_coverage_present"}
_POSTING_REVIEW_DEFECTS = (
    "bad_url", "duplication", "missing_field", "navigation_noise", "partial_description", "wrong_content",
)


def _reviewer_provider_defect(ticket: dict[str, Any], checks: set[str]) -> bool:
    # A model observation needs a specific diagnosis and matching evidence.
    # The evaluator samples a listing page for generic HTML with no candidates.
    counts = ticket.get("candidate_counts")
    defects = ticket.get("reviewer_defects")
    if checks & _INSUFFICIENT_REVIEW_COVERAGE or not isinstance(counts, dict) or not isinstance(defects, list):
        return False
    candidates = counts.get("candidates")
    if isinstance(candidates, int) and candidates > 0:
        allowed_types = _POSTING_REVIEW_DEFECTS
    elif ticket.get("discovery_mode") == "html" and candidates == 0:
        allowed_types = ("no_postings",)
    else:
        return False
    return any(
        isinstance(defect, dict)
        and defect.get("severity") in ("blocking", "major")
        and defect.get("type") in allowed_types
        and isinstance(defect.get("observed"), str)
        and defect["observed"].strip()
        for defect in defects
    )


def decide_repair(
    source: dict[str, Any],
    evaluation: dict[str, Any],
    *,
    track_terms: list[str],
    supported_modes: Collection[str] = (),
    reviewed_values: dict[str, Any] | None = None,
    corroborated_title_omission: bool = False,
) -> RepairDecision:
    """Route one evaluator result without changing configuration or evidence.

    Pass reviewed_values only from this workflow's concrete, reviewed inputs
    for the ticket's strategy. Evaluator suggestions can yield a proposal for
    review. Only a proposal made with reviewed values yields kind="config".
    Only maintenance supplies corroborated_title_omission, after matching an
    independent in-scope title to a raw listing with a missing title field.
    The caller owns authorization, persistence and verification.
    """
    status = evaluation.get("final_status")
    if status == "inconclusive" or evaluation.get("verification") == "inconclusive":
        return RepairDecision("insufficient", "Independent availability, scope or quality evidence is inconclusive.")
    ticket = evaluation.get("integration_ticket")
    if status not in ("integration_needed", "blocked") or not isinstance(ticket, dict):
        return RepairDecision("insufficient", "No actionable evaluator ticket.")
    strategy = ticket.get("suggested_strategy")
    if strategy == "config_match_rules":
        return RepairDecision("review", "Review the identified track match rule against preferences before changing it.")
    if isinstance(strategy, str) and strategy in CONFIG_STRATEGIES:
        values = reviewed_values if reviewed_values is not None else ticket.get("config_suggestion", {})
        try:
            proposed = propose_source_config(
                source, strategy, values, track_terms=track_terms, supported_modes=supported_modes,
            )
        except SourceConfigError as exc:
            return RepairDecision("review", str(exc))
        if proposed is None:
            return RepairDecision("review", "The suggested configuration has no effective change.")
        if reviewed_values is None:
            return RepairDecision("review", "Confirm the official board or intended retrieval scope before applying this suggestion.", proposed)
        return RepairDecision("config", f"Configuration proposal uses {strategy}.", proposed)
    if isinstance(strategy, str) and strategy.startswith("config_"):
        return RepairDecision("review", "The proposed configuration strategy requires review.")
    if strategy == "provider_filter_support":
        configured = source.get("filters", {})
        if not configured or set(configured) - _filter_keys(source):
            return RepairDecision("review", "Review missing or unsupported configured native filters before considering provider support.")
        return RepairDecision("insufficient", "The ticket does not demonstrate that a supported native filter was ignored.")
    if status == "integration_needed" and strategy == "dedicated_provider_logic":
        failing_checks = ticket.get("failing_checks")
        checks = {name for name in failing_checks if isinstance(name, str)} if isinstance(failing_checks, list) else set()
        evidence = ticket.get("primary_evidence")
        if isinstance(evidence, list) and any(isinstance(item, str) and item.strip() for item in evidence):
            if corroborated_title_omission and "canary_present" in checks:
                return RepairDecision("provider", "An independent matching title was omitted from the listing response.")
            if checks & _PROVIDER_DEFECT_CHECKS or _reviewer_provider_defect(ticket, checks):
                return RepairDecision("provider", "The evaluator reports an actionable provider defect.")
    return RepairDecision("insufficient", "The evaluator did not establish an actionable provider defect.")
