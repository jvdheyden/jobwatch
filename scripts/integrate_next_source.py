#!/usr/bin/env python3
"""Integrate one queued source for a track."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Any

from discover.constants import DEFAULT_TIMEOUT_SECONDS
from discover.registry import load_registry
from runtime_env import RuntimeEnvError, apply_runtime_env
from source_config import (
    SourceConfigError,
    file_lock,
    load_source_state,
    load_sources_config,
    mutate_source_state,
    write_json_atomic,
)
from source_quality import DEFAULT_REVIEW_TIMEOUT_SECONDS, positive_timeout_seconds, source_slug
from source_evidence import stored_canaries
from source_repair import TERM_STRATEGIES, RepairDecision, decide_repair


ROOT = Path(os.environ.get("JOB_AGENT_ROOT", Path(__file__).resolve().parents[1]))
PENDING_STATUSES = {"pending", "integration_needed", "deferred"}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--track", required=True, help="Track directory name under tracks/")
    parser.add_argument("--today", default=date.today().isoformat(), help="Date stamp in YYYY-MM-DD format")
    parser.add_argument("--source", help="Limit integration to a source name or id")
    parser.add_argument("--force", action="store_true", help="Allow another attempt for a source already attempted today")
    parser.add_argument("--dry-run", action="store_true", help="Select the next source without discovery, eval, or state mutation beyond missing entry initialization")
    parser.add_argument(
        "--reviewer",
        choices=("auto", "off", "force"),
        default="auto",
        help="Whether to run the LLM reviewer during quality evaluation",
    )
    parser.add_argument("--reviewer-bin", help="Binary to invoke for the LLM reviewer")
    parser.add_argument("--coder-bin", help="Binary to invoke for the coding integration run")
    parser.add_argument(
        "--timeout-seconds",
        type=positive_timeout_seconds,
        default=DEFAULT_TIMEOUT_SECONDS,
        help="Network timeout in seconds for discovery and evaluation requests (default: %(default)s)",
    )
    parser.add_argument(
        "--reviewer-timeout-seconds",
        type=positive_timeout_seconds,
        default=DEFAULT_REVIEW_TIMEOUT_SECONDS,
        help="Timeout in seconds for the LLM reviewer subprocess (default: %(default)s)",
    )
    parser.add_argument("--max-attempts", type=int, default=2, help="Maximum coding integration attempts if code is needed")
    return parser


def resolve_repo_python() -> str:
    venv_python = ROOT / ".venv" / "bin" / "python"
    if venv_python.exists():
        return str(venv_python)
    return sys.executable


def source_by_id(config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {source["id"]: source for source in config["sources"]}


def ensure_source_state_entries(config: dict[str, Any], state: dict[str, dict[str, Any]]) -> bool:
    changed = False
    for source in config["sources"]:
        if source["id"] not in state:
            state[source["id"]] = {"last_checked": None}
            changed = True
    return changed


def _integration_state(state_entry: dict[str, Any]) -> dict[str, Any]:
    integration = state_entry.setdefault("integration", {})
    if not isinstance(integration, dict):
        integration = {}
        state_entry["integration"] = integration
    return integration


def _priority(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def select_next_source(
    config: dict[str, Any],
    state: dict[str, dict[str, Any]],
    *,
    today: str,
    requested_source: str | None = None,
    force: bool = False,
) -> tuple[dict[str, Any] | None, str]:
    requested = requested_source.lower() if requested_source else None
    candidates: list[tuple[int, str, dict[str, Any]]] = []
    for source in config["sources"]:
        state_entry = state.setdefault(source["id"], {"last_checked": None})
        integration = _integration_state(state_entry)
        if requested and requested not in {source["id"].lower(), source["name"].lower()}:
            continue
        status = str(integration.get("status", "") or "")
        evidence = stored_canaries(integration, source["id"])
        needs_verification = bool(evidence) and (
            integration.get("verification") in {None, "pending", "inconclusive", "unverified"}
            or any(c.get("availability") != "expired" and (not c.get("expires_on") or c["expires_on"] < today) for c in evidence)
        )
        if not requested and status not in PENDING_STATUSES and not needs_verification:
            continue
        if requested and not status:
            integration["status"] = "pending"
            status = "pending"
        if integration.get("last_attempted") == today and not force:
            continue
        candidates.append((_priority(integration.get("priority")), source["name"], source))

    if not candidates:
        return None, "no queued source is pending or eligible today"
    candidates.sort(key=lambda item: (-item[0], item[1].lower()))
    return candidates[0][2], "selected"


def eval_dir(track: str, source_name: str) -> Path:
    return ROOT / "artifacts" / "evals" / track / source_slug(source_name)


def discovery_artifact_path(track: str, source_name: str, today: str, suffix: str = "integration") -> Path:
    return eval_dir(track, source_name) / f"{today}.{suffix}.discovery.json"


def eval_artifact_path(track: str, source_name: str, today: str, suffix: str = "integration") -> Path:
    return eval_dir(track, source_name) / f"{today}.{suffix}.json"


def loop_summary_path(track: str, source_name: str, today: str) -> Path:
    return eval_dir(track, source_name) / f"{today}.source_integration_loop.json"


def run_discovery(
    *,
    track: str,
    source_name: str,
    today: str,
    output: Path,
    timeout_seconds: int,
) -> subprocess.CompletedProcess[str]:
    command = [
        resolve_repo_python(),
        str(ROOT / "scripts" / "discover_jobs.py"),
        "--track",
        track,
        "--source",
        source_name,
        "--today",
        today,
        "--pretty",
        "--timeout-seconds",
        str(timeout_seconds),
        "--output",
        str(output),
    ]
    return subprocess.run(command, cwd=ROOT, text=True, capture_output=True, check=False)


def run_eval(
    *,
    track: str,
    source_name: str,
    today: str,
    artifact_path: Path,
    output: Path,
    canary_title: str,
    canary_url: str,
    reviewer: str,
    reviewer_bin: str | None,
    timeout_seconds: int,
    reviewer_timeout_seconds: int,
) -> subprocess.CompletedProcess[str]:
    command = [
        resolve_repo_python(),
        str(ROOT / "scripts" / "eval_source_quality.py"),
        "--track",
        track,
        "--source",
        source_name,
        "--today",
        today,
        "--artifact-path",
        str(artifact_path),
        "--output",
        str(output),
        "--reviewer",
        reviewer,
        "--timeout-seconds",
        str(timeout_seconds),
        "--reviewer-timeout-seconds",
        str(reviewer_timeout_seconds),
    ]
    if canary_title:
        command.extend(["--canary-title", canary_title])
    if canary_url:
        command.extend(["--canary-url", canary_url])
    if reviewer_bin:
        command.extend(["--reviewer-bin", reviewer_bin])
    return subprocess.run(command, cwd=ROOT, text=True, stdout=subprocess.PIPE, check=False)


def run_source_integration(
    *,
    track: str,
    source_name: str,
    today: str,
    artifact_path: Path,
    eval_output: Path,
    summary_output: Path,
    canary_title: str,
    canary_url: str,
    reviewer: str,
    reviewer_bin: str | None,
    coder_bin: str | None,
    timeout_seconds: int,
    reviewer_timeout_seconds: int,
    max_attempts: int,
) -> subprocess.CompletedProcess[str]:
    command = [
        resolve_repo_python(),
        str(ROOT / "scripts" / "source_integration.py"),
        "--track",
        track,
        "--source",
        source_name,
        "--today",
        today,
        "--artifact-path",
        str(artifact_path),
        "--eval-output",
        str(eval_output),
        "--summary-output",
        str(summary_output),
        "--reviewer",
        reviewer,
        "--timeout-seconds",
        str(timeout_seconds),
        "--reviewer-timeout-seconds",
        str(reviewer_timeout_seconds),
        "--max-attempts",
        str(max_attempts),
    ]
    if canary_title:
        command.extend(["--canary-title", canary_title])
    if canary_url:
        command.extend(["--canary-url", canary_url])
    if reviewer_bin:
        command.extend(["--reviewer-bin", reviewer_bin])
    if coder_bin:
        command.extend(["--coder-bin", coder_bin])
    return subprocess.run(
        command, cwd=ROOT, text=True, stdout=subprocess.PIPE, check=False,
        env={**os.environ, "JOBWATCH_QUEUED_SOURCE_INTEGRATION": "1"},
    )


def queued_config_values(ticket: dict[str, Any], integration: dict[str, Any]) -> dict[str, Any] | None:
    """Use only the queue's source-specific tuning inputs for this strategy."""
    strategy = ticket.get("suggested_strategy")
    if isinstance(strategy, str) and strategy in TERM_STRATEGIES:
        terms = integration.get("search_terms") or integration.get("suggested_search_terms")
        if terms:
            return {"search_terms": terms}
    if strategy == "config_native_filters":
        filters = integration.get("filters") or integration.get("suggested_filters")
        if filters:
            return {"filters": filters}
    return None


def defer_for_review(decision: RepairDecision, eval_status: str, ticket: dict[str, Any] | None) -> bool:
    return (
        decision.kind == "review" or eval_status == "inconclusive"
        or (decision.kind == "insufficient" and eval_status == "integration_needed" and ticket is not None)
    )


def update_integration_state(
    state_entry: dict[str, Any],
    *,
    today: str,
    status: str,
    discovery_path: Path | None = None,
    eval_path: Path | None = None,
    summary_path: Path | None = None,
    ticket: dict[str, Any] | None = None,
    note: str = "",
) -> None:
    integration = _integration_state(state_entry)
    integration["status"] = status
    integration["last_attempted"] = today
    integration["attempts"] = _priority(integration.get("attempts")) + 1
    if ticket:
        integration["next_action"] = ticket.get("suggested_strategy")
        integration["last_ticket_summary"] = ticket.get("summary")
    elif status == "pass":
        integration.pop("next_action", None)
        integration.pop("last_ticket_summary", None)
    if note:
        integration["last_note"] = note
    elif status == "pass":
        integration.pop("last_note", None)
    artifacts = integration.setdefault("artifacts", {})
    if isinstance(artifacts, dict):
        if discovery_path:
            artifacts["last_discovery"] = str(discovery_path)
        if eval_path:
            artifacts["last_eval"] = str(eval_path)
        if summary_path:
            artifacts["last_loop_summary"] = str(summary_path)


def write_state(
    track: str,
    config: dict[str, Any],
    state: dict[str, dict[str, Any]],
    *,
    source_id: str | None = None,
) -> None:
    """Persist source state to disk, race-safely against concurrent processes.

    Overlays only this process's entry for ``source_id`` on top of the current
    on-disk state via ``mutate_source_state``, so other sources' entries are
    preserved as-is and parallel integrate_next_source.py runs (one per source)
    coexist without losing each other's updates. When ``source_id`` is ``None``
    no entry is overwritten — only the auto-initialization of missing configured
    source entries happens, which is idempotent and race-safe.
    """
    track_dir = ROOT / "tracks" / track
    state_path = track_dir / "source_state.json"
    source_ids = [source["id"] for source in config["sources"]]

    def overlay(current: dict[str, dict[str, Any]]) -> None:
        if source_id is not None and source_id in state:
            # Long evaluations must not overwrite concurrent cadence updates,
            # reference registration, canary reviews or unrelated metadata.
            target = current.setdefault(source_id, {"last_checked": None})
            integration = target.setdefault("integration", {})
            evidence_keys = {"canary", "canaries", "canary_history", "canary_checks", "canary_title", "canary_url"}
            old_evidence = {k: v for k, v in state[source_id].get("integration", {}).items() if k in evidence_keys}
            new_evidence = {k: v for k, v in integration.items() if k in evidence_keys}
            result = state[source_id].get("integration", {})
            result_fields = {"status", "last_attempted", "attempts", "next_action", "last_ticket_summary", "last_note",
                             "last_config_tuning", "verification", "quality_level"}
            for key in result_fields:
                if key in result:
                    integration[key] = result[key]
                else:
                    integration.pop(key, None)
            if "artifacts" in result:
                integration.setdefault("artifacts", {}).update(result["artifacts"])
            disk_config = load_sources_config(track_dir / "sources.json", track)
            disk_source = source_by_id(disk_config).get(source_id)
            changed_config = disk_source != source_by_id(config).get(source_id) or disk_config["track_terms"] != config["track_terms"]
            if old_evidence != new_evidence or changed_config:
                integration["status"] = "pending"
                integration["verification"] = "pending"
                integration["quality_level"] = "configured"
                integration.pop("last_attempted", None)

    mutate_source_state(state_path, track, source_ids, overlay)


def read_eval_payload(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError) as exc:
        raise SourceConfigError(f"Could not read eval artifact {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise SourceConfigError(f"{path} must contain a JSON object")
    return payload


def main() -> int:
    args = build_parser().parse_args()
    try:
        date.fromisoformat(args.today)
    except ValueError:
        print("integrate_next_source.py: --today must use YYYY-MM-DD", file=sys.stderr)
        return 2

    try:
        apply_runtime_env(load_secrets=False)
    except RuntimeEnvError as exc:
        print(f"integrate_next_source.py: {exc}", file=sys.stderr)
        return 1

    global ROOT
    ROOT = Path(os.environ.get("JOB_AGENT_ROOT", Path(__file__).resolve().parents[1]))

    track_dir = ROOT / "tracks" / args.track
    state_path = track_dir / "source_state.json"
    sources_path = track_dir / "sources.json"
    try:
        config = load_sources_config(sources_path, args.track)
        state = load_source_state(state_path, args.track)
        ensure_source_state_entries(config, state)
        source, reason = select_next_source(
            config,
            state,
            today=args.today,
            requested_source=args.source,
            force=args.force,
        )
    except SourceConfigError as exc:
        print(f"integrate_next_source.py: {exc}", file=sys.stderr)
        return 2

    if source is None:
        write_state(args.track, config, state)
        print(f"No source selected: {reason}")
        return 0
    if args.dry_run:
        write_state(args.track, config, state, source_id=source["id"])
        print(f"Selected source: {source['name']} ({source['id']})")
        return 0

    state_entry = state.setdefault(source["id"], {"last_checked": None})
    integration = _integration_state(state_entry)
    # The evaluator loads all stored evidence itself. Do not flatten it to one
    # title/URL, which would lose provenance, availability and review deadlines.
    canary_title, canary_url = "", ""
    source_name = source["name"]
    discovery_path = discovery_artifact_path(args.track, source_name, args.today)
    eval_path = eval_artifact_path(args.track, source_name, args.today)
    summary_path = loop_summary_path(args.track, source_name, args.today)

    discovery = run_discovery(
        track=args.track,
        source_name=source_name,
        today=args.today,
        output=discovery_path,
        timeout_seconds=args.timeout_seconds,
    )
    if discovery.returncode != 0:
        update_integration_state(
            state_entry,
            today=args.today,
            status="blocked",
            discovery_path=discovery_path,
            note=discovery.stderr.strip() or f"discovery exited {discovery.returncode}",
        )
        write_state(args.track, config, state, source_id=source["id"])
        print(f"Discovery failed for {source_name}", file=sys.stderr)
        return 1

    run_eval(
        track=args.track,
        source_name=source_name,
        today=args.today,
        artifact_path=discovery_path,
        output=eval_path,
        canary_title=canary_title,
        canary_url=canary_url,
        reviewer=args.reviewer,
        reviewer_bin=args.reviewer_bin,
        timeout_seconds=args.timeout_seconds,
        reviewer_timeout_seconds=args.reviewer_timeout_seconds,
    )
    try:
        eval_payload = read_eval_payload(eval_path)
    except SourceConfigError as exc:
        print(f"integrate_next_source.py: {exc}", file=sys.stderr)
        return 2

    status = str(eval_payload.get("final_status") or "blocked")
    ticket = eval_payload.get("integration_ticket") if isinstance(eval_payload.get("integration_ticket"), dict) else None
    integration["verification"] = eval_payload.get("verification", "unverified")
    integration["quality_level"] = eval_payload.get("quality_level", "basic_support" if status == "pass" else "configured")
    if status == "inconclusive":
        update_integration_state(state_entry, today=args.today, status="deferred", discovery_path=discovery_path, eval_path=eval_path,
                                 note="Independent availability or scope is inconclusive; review evidence before integration.")
        write_state(args.track, config, state, source_id=source["id"])
        print(f"{source_name}: inconclusive; evidence retained")
        return 1
    if status == "pass":
        update_integration_state(state_entry, today=args.today, status="pass", discovery_path=discovery_path, eval_path=eval_path)
        write_state(args.track, config, state, source_id=source["id"])
        print(f"{source_name}: pass")
        return 0

    supported_modes = load_registry()
    decision = decide_repair(
        source, eval_payload, track_terms=config["track_terms"], supported_modes=supported_modes,
        reviewed_values=queued_config_values(ticket, integration) if ticket else None,
    )
    if decision.kind == "config" and decision.proposed_source is not None:
        before_tuning = source
        source = decision.proposed_source
        note = f"updated source configuration using {ticket['suggested_strategy']}"

        # Race-safe write: lock the sources file, reload, overlay only this
        # source's entry, then atomically replace. Without this, two parallel
        # integrate_next_source.py runs that each apply config_tuning for
        # different sources can clobber each other's url/discovery_mode
        # changes when writing the full config back.
        with file_lock(sources_path):
            disk_config = load_sources_config(sources_path, args.track)
            sid = source["id"]
            disk_source = source_by_id(disk_config).get(sid)
            if disk_source != before_tuning:
                update_integration_state(state_entry, today=args.today, status="deferred", discovery_path=discovery_path,
                                         eval_path=eval_path, note="Source configuration changed during evaluation; retry with current config.")
                write_state(args.track, config, state, source_id=sid)
                return 1
            disk_config["sources"] = [source if item["id"] == sid else item for item in disk_config["sources"]]
            write_json_atomic(sources_path, disk_config)
        config["sources"] = [source if item["id"] == sid else item for item in config["sources"]]
        render = subprocess.run(
            [resolve_repo_python(), str(ROOT / "scripts" / "render_sources_md.py"), "--track", args.track],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
        if render.returncode != 0:
            update_integration_state(
                state_entry,
                today=args.today,
                status="blocked",
                discovery_path=discovery_path,
                eval_path=eval_path,
                ticket=ticket,
                note=render.stderr.strip() or "render_sources_md.py failed after config tuning",
            )
            write_state(args.track, config, state, source_id=source["id"])
            return 1

        tuned_discovery_path = discovery_artifact_path(args.track, source_name, args.today, suffix="integration.tuned")
        tuned_eval_path = eval_artifact_path(args.track, source_name, args.today, suffix="integration.tuned")
        tuned_discovery = run_discovery(
            track=args.track,
            source_name=source_name,
            today=args.today,
            output=tuned_discovery_path,
            timeout_seconds=args.timeout_seconds,
        )
        if tuned_discovery.returncode != 0:
            update_integration_state(
                state_entry,
                today=args.today,
                status="blocked",
                discovery_path=tuned_discovery_path,
                eval_path=eval_path,
                ticket=ticket,
                note=tuned_discovery.stderr.strip() or "discovery failed after config tuning",
            )
            write_state(args.track, config, state, source_id=source["id"])
            return 1
        tuned_eval = run_eval(
            track=args.track,
            source_name=source_name,
            today=args.today,
            artifact_path=tuned_discovery_path,
            output=tuned_eval_path,
            canary_title=canary_title,
            canary_url=canary_url,
            reviewer=args.reviewer,
            reviewer_bin=args.reviewer_bin,
            timeout_seconds=args.timeout_seconds,
            reviewer_timeout_seconds=args.reviewer_timeout_seconds,
        )
        eval_path = tuned_eval_path
        discovery_path = tuned_discovery_path
        eval_payload = read_eval_payload(eval_path)
        status = str(eval_payload.get("final_status") or "blocked")
        ticket = eval_payload.get("integration_ticket") if isinstance(eval_payload.get("integration_ticket"), dict) else None
        integration["last_config_tuning"] = note
        integration["verification"] = eval_payload.get("verification", "unverified")
        integration["quality_level"] = eval_payload.get("quality_level", "configured")
        if tuned_eval.returncode == 0 and status == "pass":
            update_integration_state(
                state_entry,
                today=args.today,
                status="pass",
                discovery_path=discovery_path,
                eval_path=eval_path,
                ticket=ticket,
                note=note,
            )
            write_state(args.track, config, state, source_id=source["id"])
            print(f"{source_name}: pass after config tuning")
            return 0
        decision = decide_repair(
            source, eval_payload, track_terms=config["track_terms"], supported_modes=supported_modes,
        )

    if decision.kind != "provider":
        # A queue attempt may tune configuration once before reevaluation.
        # Further configuration suggestions belong to review.
        state_status = "deferred" if defer_for_review(decision, status, ticket) else "blocked"
        update_integration_state(
            state_entry, today=args.today, status=state_status, discovery_path=discovery_path,
            eval_path=eval_path, ticket=ticket, note=decision.note,
        )
        write_state(args.track, config, state, source_id=source["id"])
        print(f"{source_name}: {state_status} ({decision.note})")
        return 1

    integration_result = run_source_integration(
        track=args.track,
        source_name=source_name,
        today=args.today,
        artifact_path=discovery_path,
        eval_output=eval_path,
        summary_output=summary_path,
        canary_title=canary_title,
        canary_url=canary_url,
        reviewer=args.reviewer,
        reviewer_bin=args.reviewer_bin,
        coder_bin=args.coder_bin,
        timeout_seconds=args.timeout_seconds,
        reviewer_timeout_seconds=args.reviewer_timeout_seconds,
        max_attempts=args.max_attempts,
    )
    loop_status = "blocked"
    final_eval: dict[str, Any] = {}
    if summary_path.exists():
        try:
            summary = json.loads(summary_path.read_text())
            loop_status = str(summary.get("final_status") or "blocked")
            final_eval = summary.get("final_eval") or {}
            integration["verification"] = final_eval.get("verification", "unverified")
            integration["quality_level"] = final_eval.get("quality_level", "configured")
        except json.JSONDecodeError:
            loop_status = "blocked"
    state_status = "pass" if loop_status == "pass" else "integration_needed" if loop_status == "retry_limit" else "blocked"
    note = f"source_integration.py final_status={loop_status}"
    if state_status != "pass" and final_eval:
        final_status = str(final_eval.get("final_status") or "blocked")
        final_ticket = final_eval.get("integration_ticket")
        final_ticket = final_ticket if isinstance(final_ticket, dict) else None
        decision = decide_repair(
            source, final_eval, track_terms=config["track_terms"], supported_modes=supported_modes,
        )
        if defer_for_review(decision, final_status, final_ticket):
            state_status = "deferred"
            ticket = final_ticket
            note = decision.note
    update_integration_state(
        state_entry,
        today=args.today,
        status=state_status,
        discovery_path=discovery_path,
        eval_path=eval_path,
        summary_path=summary_path,
        ticket=ticket,
        note=note,
    )
    write_state(args.track, config, state, source_id=source["id"])
    print(f"{source_name}: {state_status}")
    return 0 if integration_result.returncode == 0 and state_status == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
