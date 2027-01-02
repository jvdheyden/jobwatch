"""Read saved background checks. No discovery, repair or delivery side effects."""

from collections import Counter
from pathlib import Path
import re
from types import SimpleNamespace

import integrate_next_source as worker
import source_integration as maintenance
import start_source_integration as batches
from candidate_reviews import fingerprint
from health import observations, reports
from maintenance_evidence import require
from source_config import load_source_state, read_json_payload


TITLE = "Job site integration results"
OUTCOMES = {
    "verified": "passed with independent examples",
    "basic": "passed basic checks only",
    "settings": "had suggested settings changes",
    "repair": "had a possible repair to investigate",
    "review": "needed a review of search settings",
    "applied": "had verified settings saved",
    "staged": "had a staged patch that was not installed at reporting time",
    "installed": "matched a staged patch at reporting time and still needed a check",
    "failed_action": "had an unsuccessful change attempt",
    "inconclusive": "needed further investigation",
    "failed": "could not be checked",
    "budget_exhausted": "reached the agreed limit",
    "interrupted": "stopped before finishing",
    "unavailable": "had unavailable or mismatched evidence",
}
_FINISHED = {"completed", "decision_pending", "failed", "budget_exhausted", "interrupted"}


def read_record(path: Path):
    require(path.resolve() == path and path.is_file() and path.stat().st_size <= 2**21,
            "Missing, linked or oversized integration record.")
    return read_json_payload(path)


def _label(name):
    return reports._name(name, "Job site") if not re.search(r"[/\\@=]", name) else "Job site"


def saved_batches(parent, *, selected=None, covered=(), cutoff=None):
    """Old requests cannot distinguish foreground work. Leave them to --status."""
    records = []
    for folder in (parent / "batches").glob(selected or "*"):
        if folder.name in covered or not re.fullmatch(batches.ID, folder.name):
            continue
        try:
            folder = batches.batch_folder(parent, folder.name)
            request, progress = batches.load(folder, parent.name, read=read_record)
            if request.get("background") is not True:
                continue
            observations.validate_date(request["date"])
            started = observations._timestamp(progress["started"])
            status = progress["status"]
            require(status in ("running", "completed", "cancelled") and request["items"], "Invalid batch.")
            if status == "completed":
                end = observations._timestamp(progress["finished"])
                require(started <= end and all(
                    row["status"] in _FINISHED and (
                        # A killed attempt is marked interrupted at explicit resume.
                        # There is no trustworthy individual finish time in that case.
                        row["status"] == "interrupted" and "finished" not in row
                        or started <= observations._timestamp(row["finished"]) <= end
                    )
                    for row in progress["items"].values()
                ), "Unfinished batch.")
                if cutoff and end > cutoff:
                    continue
            elif cutoff:
                continue
            elif status == "running" and not batches.live(folder):
                status = "interrupted"
            records.append((started, request, progress, status))
        except maintenance._MAINTENANCE_ERRORS:
            continue
    return sorted(records, key=lambda record: record[0], reverse=True)


def _attempts(parent):
    """Index immutable requests once. A damaged newer summary still supersedes."""
    requests, latest = {}, {}
    incomplete = False
    for folder in parent.glob("*"):
        if not re.fullmatch(batches.ID, folder.name) or not folder.is_dir():
            continue
        try:
            request = maintenance.read_request(folder, read=read_record)
            requests[folder.name] = request
            if request["action"] != "check":
                continue
            sid = request["source_id"]
            started = observations._timestamp(request["started"])
            if sid not in latest or started > latest[sid][0]:
                latest[sid] = (started, folder.name)
            elif started == latest[sid][0]:
                latest[sid] = (started, None)
        except maintenance._MAINTENANCE_ERRORS:
            incomplete = True
    # Keep unrelated historical facts, but don't suggest a decision if a
    # damaged request could be a newer check.
    return requests, {} if incomplete else latest


def _check_outcome(summary):
    if summary["status"] != "checked":
        return "failed"
    if summary.get("approval"):
        return "settings"
    if summary.get("provider_approval"):
        return "repair"
    if summary["execution"] == "failed":
        return "failed"
    if summary["evaluation_status"] == "pass" and summary["execution"] == "complete":
        if summary["quality_level"] == "independently_verified" and summary["evaluation_verification"] == "independently_verified":
            return "verified"
        if summary["quality_level"] == "basic_support":
            return "basic"
    if summary["diagnosis"]["decision"] == "review":
        return "review"
    return "inconclusive"


def _evidence(root, parent, request, item, result, requests, latest, *, chat):
    sid, action = item["source_id"], item["action"]
    run_id = result["run_id"]
    attempt = requests[run_id]
    summary = maintenance.read_attempt(parent / run_id, attempt, read=read_record)
    require(action in ("check", "apply-config", "repair-provider")
            and attempt["action"] == action and attempt["source_id"] == sid
            and attempt["date"] == request["date"] and attempt["started"] == result["started"]
            and attempt["from_check"] == item["from_check"] and attempt["incident"] == item["incident"]
            and result["maintenance_status"] == summary["status"]
            and result["summary_digest"] == fingerprint([request["batch_id"], item, summary]),
            "Mismatched batch attempt.")
    check_id = item["from_check"] or run_id
    check = requests[check_id]
    inputs = read_record(parent / check_id / "inputs.json")
    require(check["action"] == "check" and check["source_id"] == sid and check["scope"] == attempt["scope"]
            and check["date"] == attempt["date"] and check["incident"] == attempt["incident"]
            and inputs["source"]["id"] == sid and inputs["track"] == parent.name
            and fingerprint(inputs) == item["snapshot"] and maintenance._scope(inputs) == attempt["scope"],
            "Mismatched check.")
    args = SimpleNamespace(track=parent.name, today=maintenance._local_day(), source_id=sid,
                           incident=None, maintenance="history")
    _, current = maintenance._snapshot(root, args)
    scope = maintenance._scope(current)
    require(current["source"]["id"] == sid and scope in (attempt["scope"], summary.get("proposed_scope")),
            "Source changed.")
    provider = maintenance.provider_version(current["source"]["discovery_mode"])
    row = dict(name=_label(current["source"]["name"]),
               subscription=inputs["health"]["identity"]["subscription_id"],
               configuration=inputs["health"]["identity"]["config_fingerprint"],
               installed_changed=provider != inputs["provider"] or scope != attempt["scope"])
    claim = parent / check_id / "attempt"
    require(not claim.is_symlink(), "Invalid claim.")
    if action == "check":
        row["outcome"] = _check_outcome(summary)
        if summary["status"] == "checked":
            require(re.fullmatch(batches.DIGEST, summary["evidence_digest"])
                    and summary["execution"] in observations.EXECUTION_STATUSES
                    and reports._count(summary["enumerated"]) >= reports._count(summary["matched"]),
                    "Invalid check results.")
            row.update(execution=summary["execution"], enumerated=summary["enumerated"],
                       matched=summary["matched"], descriptions=reports._coverage(summary["descriptions"]))
    else:
        require(claim.is_file() and claim.stat().st_size == 32 and claim.read_text() == run_id,
                "Unlinked action.")
        row["outcome"] = "failed_action"
        if action == "apply-config" and summary["status"] == "applied":
            row.update(outcome="applied", settings_active=scope == summary["proposed_scope"])
            row["installed_changed"] = not row["settings_active"] or provider != item["providers"][-1]
        if action == "repair-provider" and summary["status"] == "successful":
            require(summary["patch_state"] == "staged" and summary["verification"] == "passed"
                    and summary["outcome"] == "pass" and re.fullmatch(batches.DIGEST, summary["candidate_sha256"]),
                    "Unverified repair.")
            installed = (provider or {}).get("sha256") == summary["candidate_sha256"]
            row.update(outcome="installed" if installed else "staged", provider_matches_now=installed)
            claim = parent / run_id / "activation"
    if sid not in latest:
        row["decision"] = "unknown"
    elif latest[sid][1] != check_id:
        row["decision"] = "superseded"
    elif row["outcome"] in ("settings", "review", "repair", "staged"):
        if claim.exists() or claim.is_symlink():
            row["decision"] = "spent"
        elif request["date"] != args.today:
            row["decision"] = "expired"
        elif chat:
            args.maintenance, args.incident = "check", item["incident"]
            row["decision"] = "changed"
            try:
                if maintenance._snapshot(root, args)[1] == inputs:
                    row["decision"] = "review"
            except maintenance._MAINTENANCE_ERRORS:
                pass
    return row


def results(root, parent, records, *, chat=False):
    """Use only allowlisted facts. Never follow a log path or a path from a summary."""
    if not records:
        return {}
    requests, latest = _attempts(parent)
    batches_by_id = {}
    for started, request, progress, status in records:
        rows = batches_by_id[request["batch_id"]] = {}
        for item in request["items"]:
            sid = item["source_id"]
            result = progress["items"][sid]
            state = result["status"]
            if state == "running" and status == "interrupted":
                state = "interrupted"
            if state not in _FINISHED | {"queued", "running"}:
                state = "unavailable"
            row = rows[fingerprint(sid)] = dict(date=request["date"], status=state, time=started)
            try:
                if state in ("interrupted", "budget_exhausted", "queued", "running") or not result.get("run_id"):
                    row["outcome"] = state if state in ("interrupted", "budget_exhausted", "queued", "running", "failed") else "unavailable"
                    args = SimpleNamespace(track=parent.name, source_id=sid, today=request["date"],
                                           incident=None, maintenance="history")
                    source = maintenance._snapshot(root, args)[1]["source"]
                    if source["id"] == sid and item["name"] == source["name"]:
                        row["name"] = _label(source["name"])
                    continue
                row.update(_evidence(root, parent, request, item, result, requests, latest, chat=chat))
                row["time"] = observations._timestamp(result["started"])
            except maintenance._MAINTENANCE_ERRORS:
                row["outcome"] = "unavailable"
    return batches_by_id


def newest(groups):
    by_site = {}
    for group in groups:
        for key, row in group.items():
            if key not in by_site or row["time"] > by_site[key]["time"]:
                by_site[key] = row
    return list(by_site.values())


def inspect_results(root, track, selection):
    parent = maintenance.validate_paths(root, track)
    specific = selection not in ("latest", "decisions")
    records = saved_batches(parent, selected=selection if specific else None)
    if not records:
        return {"status": "unavailable" if specific else "empty", "items": []}
    if selection == "latest" and len(records) > 1 and records[0][0] == records[1][0]:
        return {"status": "ambiguous", "items": []}
    if selection != "decisions":
        records = records[:1]
    groups = results(root, parent, records, chat=True)
    _, request, progress, status = records[0]
    if selection == "decisions":
        # Eligibility follows the latest check and its claim. A later batch
        # that never started the action cannot consume an earlier proposal.
        items = [row for group in groups.values() for row in group.values()
                 if row.get("decision") in {"review", "expired", "changed"}]
        status = "decisions"
    else:
        items = newest(groups.values())
    for row in items:
        for key in ("time", "subscription", "configuration"):
            row.pop(key, None)
    response = dict(status=status, items=items, counts=dict(Counter(row["outcome"] for row in items)))
    if selection != "decisions":
        response.update(batch_id=request["batch_id"], date=request["date"])
        try:
            state = load_source_state(root / "tracks" / track / "source_state.json", track)
            args = SimpleNamespace(track=track, today=maintenance._local_day(), source=None, force=False)
            response["other_queued"] = sum(s["id"] not in progress["items"] for s in worker.queue(root, args, state))
        except maintenance._MAINTENANCE_ERRORS:
            response["other_queued"] = None
    return response
