#!/usr/bin/env python3
"""Select queued sites and run one claimed maintenance action at a time."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone

import source_integration as maintenance
from health import observations
from candidate_reviews import fingerprint
from maintenance_evidence import require
from source_config import (load_source_state, load_sources_config, read_json_payload,
                           source_state_payload, write_json_atomic)
from source_evidence import stored_canaries

PENDING = {"pending", "integration_needed", "deferred"}


def now():
    return datetime.now(timezone.utc).isoformat()


def _priority(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def select_sources(config, state, *, today, requested=None, force=False, changed=()):
    """Pure queue order. Named work may include a previously successful site."""
    sources = config["sources"]
    if requested is not None:
        sources = [s for s in sources if requested.casefold() in (s["id"].casefold(), s["name"].casefold())]
        require(len(sources) == 1, "Unknown or ambiguous --source. Use a unique configured ID.")
    candidates = []
    for source in sources:
        sid = source["id"]
        info = state.get(sid, {}).get("integration", {})
        canaries = stored_canaries(info, sid)
        refresh = canaries and (
            info.get("verification") in {None, "pending", "inconclusive", "unverified"}
            or any(c["availability"] != "expired" and (not c.get("expires_on") or c["expires_on"] < today)
                   for c in canaries)
        )
        if sid not in changed:
            if requested is None and info.get("status") not in PENDING and not refresh:
                continue
            if info.get("last_attempted") == today and not force:
                continue
        candidates.append(source)
    return sorted(candidates, key=lambda s: (
        -_priority(state.get(s["id"], {}).get("integration", {}).get("priority")), s["name"].casefold(), s["id"]
    ))


def queue(root, args, state):
    config = load_sources_config(root / "tracks" / args.track / "sources.json", args.track)
    changed = set()
    identities = observations.configured_sources(root, args.track)
    for source, identity in zip(config["sources"], identities, strict=True):
        info = state.get(source["id"], {}).get("integration", {})
        if ("provider" in info and info["provider"] != maintenance.provider_version(source["discovery_mode"])
                or "config_fingerprint" in info and info["config_fingerprint"] != identity["config_fingerprint"]):
            changed.add(source["id"])
    return select_sources(config, state, today=args.today, requested=args.source, force=args.force, changed=changed)


def latest(parent, sid):
    runs = maintenance._runs(parent, sid)
    check = next((r for r in runs if r["action"] == "check"), None)
    return check, runs


def outstanding(parent, inputs, check, runs):
    """Incidental checks must not consume the latest interactive decision."""
    if not check or check["date"] != inputs["date"]:
        return False
    if check["status"] in {"running", "unavailable"}:
        return True
    if not (check.get("approval") or check.get("provider_approval")):
        return False
    path = parent / check["run_id"]
    if read_json_payload(path / "inputs.json") != dict(inputs, incident=check["incident"]):
        return False
    claim = path / "attempt"
    if not claim.exists():
        return True
    attempt = next((r for r in runs if r["run_id"] == claim.read_text()), None)
    return (not attempt or attempt["status"] in {"running", "committing", "unavailable"}
            or attempt.get("patch_state") == "staged" and not (parent / attempt["run_id"] / "activation").exists())


def action_args(args, item, approvals):
    return argparse.Namespace(track=args.track, today=args.today, source_id=item["source_id"],
                              incident=item["incident"], maintenance=item["action"],
                              from_check=item["from_check"], approve=approvals.get(item["source_id"]),
                              reviewer=args.reviewer, timeout_seconds=args.timeout_seconds,
                              reviewer_timeout_seconds=args.reviewer_timeout_seconds)


def generation(info):
    return fingerprint([info.get(k) for k in ("status", "last_attempted", "attempts", "verification", "queued_at")])


def target(root, args, sid, info, approvals, action="check", run=None):
    """Freeze local inputs only. Never copy authority into the batch request."""
    parent = maintenance.validate_paths(root, args.track)
    check, runs = latest(parent, sid)
    if run:
        require(check and check["run_id"] == run and not (parent / run / "attempt").exists(),
                "Expected a current unused check for this site.")
    item = dict(source_id=sid, action=action, from_check=run, incident=check["incident"] if run else None)
    request = action_args(args, item, approvals)
    raw, inputs = maintenance._snapshot(root, request)
    require(inputs["source"]["id"] == sid, "Use the configured source ID.")
    versions = [inputs["provider"]]
    if run:
        staged, _, diagnosis = maintenance._approved(parent, inputs, raw, request)
        versions.append(staged["provider"])
        # A manual check may be newer than the queue's last known quality.
        # Adopt that validated baseline in the same write as the claim.
        if not args.resume and not args.dry_run:
            record_result(info, check, parent / run, inputs)
        if action == "repair-provider":
            item.update(coder=diagnosis["coding"], reviewer=diagnosis["reviewer"])
    elif outstanding(parent, inputs, check, runs):
        return None
    return dict(item, name=inputs["source"]["name"], snapshot=fingerprint(inputs),
                previous=check and check["run_id"], generation=generation(info), providers=versions)


def record_result(info, summary, directory, inputs):
    """Overlay only a fresh check. Neither staging nor approval is a live pass."""
    diagnosis = summary.get("diagnosis", {})
    passed = summary["status"] == "checked" and summary["evaluation_status"] == "pass"
    if passed:
        status = "pass"
    elif summary.get("provider_approval"):
        status = "integration_needed"
    elif summary["status"] != "checked" or summary.get("execution") != "complete" or summary.get("evaluation_status") == "blocked":
        status = "blocked"
    else:
        status = "deferred"
    verification = summary["evaluation_verification"] if summary["status"] == "checked" else "inconclusive"
    paths = info.setdefault("artifacts", {})
    summary_path = str(directory / "summary.json")
    if paths.get("last_summary") != summary_path:
        info["attempts"] = _priority(info.get("attempts")) + 1
    info.update(status=status, last_attempted=summary["date"],
                provider=inputs["provider"], verification=verification,
                config_fingerprint=inputs["health"]["identity"]["config_fingerprint"],
                quality_level=summary["quality_level"] if passed else "configured")
    for key in ("next_action", "last_ticket_summary", "last_note", "last_config_tuning"):
        info.pop(key, None)
    if not passed:
        info["last_note"] = summary.get("error") or diagnosis.get("note")
        if diagnosis.get("strategy"):
            info["next_action"] = diagnosis["strategy"]
            info["last_ticket_summary"] = diagnosis["note"]
    paths["last_summary"] = summary_path
    for key in ("discovery", "eval"):
        path = directory / ("evaluation.json" if key == "eval" else "discovery.json")
        paths.pop("last_" + key, None)
        if path.is_file():
            paths["last_" + key] = str(path)


class Stopped(OSError):
    """Cancellation and budget exhaustion are never retryable verification failures."""


class Work:
    """One live claim. The maintenance coordinator owns all consequential actions."""

    def __init__(self, root, folder, request, progress, item, result, args):
        self.root, self.folder = root, folder
        self.request, self.progress = request, progress
        self.item, self.result, self.args = item, result, args
        self.state = root / "tracks" / args.track / "source_state.json"

    def save(self):
        write_json_atomic(self.folder / "progress.json", self.progress)

    def checkpoint(self):
        if (self.folder / "cancel").exists():
            raise Stopped("Batch cancelled.")
        if self.args.today != maintenance._local_day():
            raise Stopped("Local day changed. Start a new check.")

    def guard(self, inputs):
        """Called under the maintenance input locks, including at a settings commit."""
        self.checkpoint()
        sid = self.args.source_id
        info = load_source_state(self.state, self.args.track).get(sid, {}).get("integration", {})
        require(info.get("batch_id") == self.folder.name and generation(info) == self.item["generation"]
                and fingerprint(inputs) == self.item["snapshot"], "Queue claim, provider or source evidence changed.")
        check, _ = latest(self.folder.parent.parent, sid)
        expected = self.item["previous"]
        if self.args.maintenance == "check" and self.result.get("run_id"):
            expected = self.result["run_id"]
        require((check and check["run_id"]) == expected, "Another check superseded this work.")

    def link(self, summary):
        self.result.update(run_id=summary["run_id"], started=summary["started"], status="running")
        self.save()

    def reserve(self, kind):
        with maintenance.track_locks(self.root, self.args.track):
            raw, inputs = maintenance._snapshot(self.root, self.args)
            self.guard(inputs)
            if self.args.maintenance == "repair-provider":
                maintenance._approved(self.folder.parent.parent, inputs, raw, self.args)
        limits = self.request["limits"]
        used = self.progress["used"]
        if used[kind] >= limits[kind] or (kind != "gets" and used["models"] >= limits["models"]):
            self.result["exhausted"] = kind
            raise Stopped("Batch budget exhausted for " + kind)
        used[kind] += 1
        if kind != "gets":
            used["models"] += 1
        self.result["reservations"].append(kind)
        self.save()

    def finish(self, summary):
        sid = self.args.source_id
        with maintenance.track_locks(self.root, self.args.track):
            state = load_source_state(self.state, self.args.track)
            info = state[sid]["integration"]
            require(info.get("batch_id") == self.folder.name, "Queue claim changed.")
            directory = self.folder.parent.parent / summary["run_id"]
            require(read_json_payload(directory / "summary.json") == summary, "Maintenance summary changed.")
            if self.args.maintenance == "check":
                _, current = maintenance._snapshot(self.root, self.args)
                self.guard(current)
                if summary["status"] == "checked":
                    sample = maintenance.evidence.read_result(directory, current, summary)
                    require(fingerprint(sample) == summary["evidence_digest"], "Check evidence changed.")
                record_result(info, summary, directory, current)
            elif summary["status"] == "applied":
                _, current = maintenance._snapshot(self.root, argparse.Namespace(**{**vars(self.args), "incident": None}))
                require(maintenance._scope(current) == summary["proposed_scope"], "Settings changed again after apply.")
                info.update(status="pending", verification="pending", quality_level="configured")
                info.pop("last_attempted", None)
            self.result["integration"] = {k: info.get(k) for k in ("status", "verification", "quality_level")}
            self.result["hints"] = {k: info[k] for k in ("suggested_search_terms", "suggested_filters",
                                                        "search_terms", "filters") if k in info}
            if self.args.maintenance != "repair-provider":
                write_json_atomic(self.state, source_state_payload(self.args.track, list(state), state))
            # Bind the validated outcome outside the approval-bound run directory.
            # Reporting can check this small record without reopening captures.
            self.result["summary_digest"] = fingerprint([self.folder.name, self.item, summary])

    def execute(self):
        with maintenance.provider_work(self.root, self.item["providers"], self.checkpoint):
            summary = maintenance.run_action(self.root, self.args, self)
            self.result.update({key: summary[key] for key in (
                "execution", "enumerated", "matched", "descriptions", "limitations", "evaluation_status",
                "evaluation_verification", "reviewer_status", "patch_state", "outcome", "error", "report_failures",
                "reviewed_descriptions") if key in summary})
            self.result["maintenance_status"] = summary["status"]
            self.finish(summary)
            decision = summary.get("diagnosis", {})
            if summary.get("activation_approval") or summary.get("provider_approval") or (
                summary["action"] == "check" and (summary.get("approval") or decision.get("decision") == "review")
            ):
                self.result["status"] = "decision_pending"
            elif "exhausted" in self.result:
                self.result["status"] = "budget_exhausted"
            elif "error" in summary:
                self.result["status"] = "failed"
            else:
                self.result["status"] = "completed"
            if summary.get("evaluation_status") != "pass":
                self.result["note"] = decision.get("note")
            if summary.get("evaluation_status") != "pass" and decision.get("provider_limitation"):
                self.result["development_handoff"] = decision["provider_limitation"] + " See docs/contributing/adding-sources.md."


def main():
    from start_source_integration import main as launch
    return launch(foreground=True)


if __name__ == "__main__":
    raise SystemExit(main())
