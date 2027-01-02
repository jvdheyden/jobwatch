"""Private, bounded discovery/evaluation worker and its evidence contract."""

from __future__ import annotations

from datetime import datetime, timezone
from functools import partial
from pathlib import Path
import os
import sys
import time
from urllib.parse import urlsplit

from candidate_reviews import fingerprint
from discover import http, runner
from discover.constants import DEFAULT_TIMEOUT_SECONDS
from discover.core import SourceTermRule
from discover.descriptions import description_status
from discover.pacing import RequestPolicy, policy_context, request_budget
from discover.track_filters import filter_coverage_for_track
from health import observations
from source_config import read_json_payload
from source_evidence import INDEPENDENT_PROVENANCES, identity_url, matches_posting, stored_canaries
from source_quality import DEFAULT_REVIEW_TIMEOUT_SECONDS, build_integration_ticket, canary_verification, is_allowed_candidate_domain


def require(condition, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def terms(source: dict, track_terms: list[str]) -> list[str]:
    rule = source.get("search_terms")
    return runner.normalize_terms(track_terms, SourceTermRule(**rule) if rule else None)


def staged_files(directory: Path, inputs: dict) -> dict[Path, dict]:
    track, source = inputs["track"], inputs["source"]
    base = {"schema_version": 1, "track": track}
    folder = directory / "tracks" / track
    return {
        directory / "inputs.json": inputs,
        folder / "sources.json": {**base, "track_terms": inputs["track_terms"], "sources": [source]},
        folder / "match_rules.json": {**base, "rules": inputs["rules"]},
        folder / "source_state.json": {**base, "sources": {source["id"]: {"integration": inputs["integration"]}}},
    }


def validate_discovery(directory: Path, inputs: dict, started: str) -> tuple[dict, dict]:
    for path, expected in staged_files(directory, inputs).items():
        require(path.resolve() == path and read_json_payload(path) == expected, "Staged inputs changed.")
    payload = read_json_payload(directory / "discovery.json")
    target = inputs["source"]
    require(payload["schema_version"] == 1 and payload["mode"] == "discover"
            and payload["track"] == inputs["track"] and payload["today"] == inputs["date"]
            and payload["source_health"] is None and len(payload["sources"]) == 1,
            "Expected one fresh, targeted discovery.")
    stamp = datetime.fromisoformat(payload["generated_at"])
    require(datetime.fromisoformat(started).replace(microsecond=0) <= stamp <= datetime.now(timezone.utc),
            "Stale discovery.")
    row = payload["sources"][0]
    for key, field in (("source_id", "id"), ("source", "name"), ("source_url", "url"),
                       ("discovery_mode", "discovery_mode"), ("cadence_group", "cadence_group"), ("filters", "filters")):
        require(row[key] == target[field], f"Wrong discovery {key}.")
    jobs = row["candidates"]
    require(row["status"] in observations.EXECUTION_STATUSES and isinstance(jobs, list)
            and type(row["enumerated_jobs"]) is int and type(row["matched_jobs"]) is int
            and row["enumerated_jobs"] >= row["matched_jobs"] == len(jobs)
            and all(job["source_url"] == target["url"] and isinstance(job["title"], str)
                    and isinstance(job["url"], str) and isinstance(job["matched_terms"], list)
                    for job in jobs), "Invalid candidate evidence.")
    attempted = row["search_terms_tried"]
    require(isinstance(attempted, list) and all(t in inputs["terms"] for t in attempted),
            "Discovery used unexpected search terms.")
    sample = {"candidates": [job.copy() for job in jobs]}
    runner.annotate_description_coverage(sample)
    require(sample["description_coverage"] == row["description_coverage"], "Inconsistent description counts.")
    return payload, row


def read_result(directory: Path, inputs: dict, summary: dict) -> tuple[dict, dict]:
    """Cross-check both child products, including nonzero exits with valid tickets."""
    payload, row = validate_discovery(directory, inputs, summary["started"])
    result = read_json_payload(directory / "evaluation.json")
    status = result["final_status"]
    require(result["schema_version"] == 1 and result["track"] == inputs["track"]
            and result["date"] == inputs["date"] and result["source"] == row["source"]
            and result["artifact_path"] == str(directory / "discovery.json")
            and result["artifact_fingerprint"] == fingerprint(payload)
            and datetime.fromisoformat(payload["generated_at"]) <= datetime.fromisoformat(result["generated_at"])
            <= datetime.now(timezone.utc) and status in {"pass", "integration_needed", "inconclusive", "blocked"}
            and summary["exit_code"] == int(status != "pass"), "Mismatched or incomplete evaluation.")
    reviewer = result["reviewer"]
    expected = {"skipped"} if summary["reviewer"] == "off" else {"completed", "blocked"}
    require(reviewer["status"] in expected and (not reviewer["defects"] or reviewer["status"] == "completed"),
            "Unexpected reviewer result.")
    deterministic = result["deterministic"]
    checks = {item["name"]: item["status"] for item in deterministic["checks"]}
    require({"artifact_nonempty", "required_fields", "duplicate_jobs", "url_allowlist", "listing_kind",
             "detail_depth", "canary_present", "result_volume"} <= checks.keys()
            and all(status in {"pass", "fail", "skip", "warn"} for status in checks.values())
            and deterministic["description_coverage"]["total"] == len(row["candidates"]),
            "Incomplete deterministic evaluation.")
    stored = stored_canaries(inputs["integration"], row["source_id"])
    results = deterministic["canary_results"]
    for original, resolved, finding in zip(stored, result["canaries"], results, strict=True):
        require(original["source_id"] == resolved["source_id"] == row["source_id"]
                and all(original[key] == resolved[key] == finding[key]
                        for key in ("id", "url", "posting_id", "title", "provenance"))
                and finding["availability"] == resolved["availability"] and finding["scope"] == resolved["scope"],
                "Canary identity changed.")
        applicable = finding["availability"] == "live" and finding["scope"] == "in_scope"
        found = any(matches_posting(job, original) for job in row["candidates"])
        require(finding["status"] == (("pass" if found else "fail") if applicable else "skip"),
                "Canary result disagrees with discovered postings.")
    ticket = build_integration_ticket(inputs["track"], row, deterministic, reviewer,
                                      canary_title=result["canary"]["title"], canary_url=result["canary"]["url"])
    require(ticket == result["integration_ticket"] and bool(ticket) == (status in {"integration_needed", "blocked"}),
            "Evaluation and ticket disagree.")
    if status == "pass":
        require(row["status"] == "complete" and "fail" not in checks.values()
                and result["verification"] == canary_verification(results) == deterministic["verification"]
                and result["verification"] in {"unverified", "regression_only", "independently_verified"},
                "Contradictory evaluation pass.")
    return row, result


def _independent(positive: dict) -> bool:
    return bool(positive["provenance"] in INDEPENDENT_PROVENANCES and positive["url"]
                and positive["availability"] == "live" and positive["scope"] == "in_scope")


def _posting(jobs: list[dict], positive: dict) -> dict:
    """A reused ID on another board or a matching title alone cannot prove recall."""
    url = identity_url(positive["url"])
    matches = [
        job for job in jobs if matches_posting(job, positive)
        and url and url in (identity_url(job["url"]), identity_url(job.get("alternate_url", "")))
    ]
    require(len(matches) == 1 and not matches[0].get("identity_ambiguous")
            and not positive.get("identity_ambiguous"), "Missing or ambiguous posting: " + url)
    return matches[0]


def check_strategy(inputs: dict, row: dict, result: dict, proposed: dict) -> None:
    """Only offer to test changes for which we have an independent success criterion."""
    ticket = result["integration_ticket"]
    strategy = ticket["suggested_strategy"]
    require(row["status"] == "complete" and row["search_terms_tried"] == inputs["terms"]
            and result["final_status"] == "integration_needed" and result["reviewer"]["status"] != "blocked"
            and not ticket["reviewer_defects"],
            "A complete baseline with all effective terms is required.")
    positives = ticket["canary_results"]
    require(all(p["diagnosis"] != "inconclusive" for p in positives), "Inconclusive baseline canary.")
    if strategy == "config_terms_append":
        require(set(ticket["failing_checks"]) == {"canary_present"}
                and any(p["status"] == "fail" and _independent(p) for p in positives),
                "An independently confirmed missing posting with a URL is required.")
    elif strategy == "config_url_correction":
        require(set(ticket["failing_checks"]) == {"url_allowlist"}, "No isolated board domain failure.")
        # Candidate-derived roots are guesses. Require a live independent vacancy
        # under the exact proposed host and path, including any tenant prefix.
        root = urlsplit(proposed["url"])
        require(root.path.strip("/") or not proposed["discovery_mode"].endswith(("_api", "_json")),
                "The proposed ATS URL lacks an employer board.")
        for p in positives:
            vacancy = urlsplit(p["url"])
            if (_independent(p) and p["status"] == "pass"
                    and (vacancy.scheme, vacancy.netloc) == (root.scheme, root.netloc)
                    and vacancy.path.startswith(root.path.rstrip("/") + "/")
                    and not is_allowed_candidate_domain(row["source_url"], p["url"])):
                _posting(row["candidates"], p)
                return
        raise ValueError("Confirm the official listing root with an independent affected vacancy.")
    else:
        raise ValueError("Review intended search scope separately before narrowing terms or filters.")


def verify(before: tuple[dict, dict], after: tuple[dict, dict], staged: dict) -> str:
    original, diagnosis = before
    row, result = after
    require(row["status"] == "complete" and row["candidates"] and row["search_terms_tried"] == staged["terms"]
            and result["final_status"] == "pass" and result["verification"] == "independently_verified",
            "Staged results are empty, incomplete or lack independent verification.")
    jobs = row["candidates"]
    retained = set()
    for previous in original["candidates"]:
        job = _posting(jobs, previous)
        require(job["url"] not in retained, "Several previous jobs collapsed into one.")
        retained.add(job["url"])
        if description_status(previous.get("description")) == "usable":
            require(description_status(job.get("description")) == "usable", "A usable description was lost.")
    ticket = diagnosis["integration_ticket"]
    recovered = []
    seen = set()
    for old, new in zip(ticket["canary_results"], result["deterministic"]["canary_results"], strict=True):
        if old["status"] == "skip":
            continue
        require(new["status"] == "pass", "A previously live canary is no longer verified.")
        job = _posting(jobs, old)
        require(description_status(job.get("description")) == "usable",
                "Could not verify usable role details for a known posting.")
        require(job["url"] not in seen, "Several canaries resolved to the same posting.")
        seen.add(job["url"])
        if old["status"] == "fail" and _independent(old):
            recovered.append(job)
    if ticket["suggested_strategy"] == "config_terms_append":
        prior = original["search_terms_tried"]
        added = set(staged["terms"]) - set(prior)
        require(staged["terms"][:len(prior)] == prior and recovered
                and all(added.intersection(job["matched_terms"]) and job["url"] not in retained for job in recovered),
                "Added terms did not demonstrably recover the missing independent postings.")
        return "Recovered missing independent postings with the added terms and retained previous jobs."
    require(ticket["suggested_strategy"] == "config_url_correction" and staged["terms"] == original["search_terms_tried"]
            and all(is_allowed_candidate_domain(row["source_url"], job["url"]) for job in jobs),
            "Board domain mismatch persists.")
    return "The reviewed board returned the affected postings without the domain mismatch."


def _worker(directory: Path, runtime: Path, reviewer: str, budget: int, action: str,
            timeout=DEFAULT_TIMEOUT_SECONDS, review_timeout=DEFAULT_REVIEW_TIMEOUT_SECONDS, parent=None) -> int:
    """One process shares admission, path denials and a deadline across both steps."""
    import eval_source_quality
    import provider_repair

    inputs = read_json_payload(directory / "inputs.json")
    observations.validate_track(inputs["track"])
    require(reviewer in {"off", "force"} and budget > 0, "Invalid maintenance request.")
    started = datetime.now(timezone.utc).isoformat()
    deadline = time.monotonic() + budget
    policy = RequestPolicy(runtime / "origins")
    common = ["--track", inputs["track"], "--today", inputs["date"], "--source=" + inputs["source"]["name"]]
    common.extend(["--timeout-seconds", str(timeout)])
    artifact = str(directory / "discovery.json")

    def check_parent():
        require(parent and os.getppid() == parent, "The authorizing process exited.")

    def discover(source, terms, timeout):
        try:
            provider_repair.attest(directory, source.discovery_mode)
        except (AttributeError, KeyError, ValueError):
            if action != "check":
                raise
            # Ordinary diagnosis is available even for a non-isolatable adapter.
            return runner.discover_source(source, terms, timeout)
        return provider_repair.record_feed(directory, source, terms, timeout)

    code = runner.main(
        [*common, "--output", artifact, "--discovery-budget-seconds", str(budget)],
        load_track_config_func=partial(runner.load_track_config, root=directory),
        filter_coverage_func=partial(filter_coverage_for_track, tracks_root=directory / "tracks"),
        request_policy=policy, discover_source_func=discover if action != "apply-config" else None,
    )
    if code:
        return code
    validate_discovery(directory, inputs, started)
    # Corroborate an omission against the same response the evaluator saw.
    # A second request can return another vacancy or a different section.
    pages = {}

    def fetch_detail(url, timeout):
        page = http.probe_page(url, timeout)
        body, final_url, status, _ = page
        require(status == 200 and identity_url(final_url) == identity_url(url), "Unconfirmed vacancy page.")
        pages[identity_url(url)] = page
        return body

    token = policy_context.set(policy)
    try:
        with request_budget(10, deadline=deadline, requests=40):
            code = eval_source_quality.main(
                [*common, "--artifact-path", artifact, "--output", str(directory / "evaluation.json"),
                 "--reviewer", reviewer, "--reviewer-timeout-seconds", str(review_timeout)],
                 maintenance=True, before_review=check_parent, verify_present=action != "check",
                 verify_missing=action == "repair-provider",
                 detail_fetcher=fetch_detail if (directory / "feed.json").exists() else None,
            )
            if action != "apply-config":
                provider_repair.confirm_roles(directory, inputs, action, pages)
            return code
    finally:
        policy_context.reset(token)


if __name__ == "__main__":
    raise SystemExit(_worker(Path.cwd(), Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]), sys.argv[4], *map(int, sys.argv[5:])))
