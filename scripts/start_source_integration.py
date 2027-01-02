#!/usr/bin/env python3
"""Start a bounded background batch, inspect it, cancel it or explicitly resume unfinished work."""

from __future__ import annotations

import argparse
from contextlib import ExitStack, redirect_stderr
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from uuid import uuid4

import integrate_next_source as worker
import source_integration as maintenance
from candidate_reviews import fingerprint
from discover.constants import DEFAULT_TIMEOUT_SECONDS
from health import observations
from maintenance_evidence import require
from runtime_env import apply_runtime_env
from source_config import load_source_state, read_json_payload, source_state_payload, write_json_atomic
from source_quality import DEFAULT_REVIEW_TIMEOUT_SECONDS, positive_timeout_seconds

ID = r"[0-9a-f]{32}"
DIGEST = r"[0-9a-f]{64}"


def parse(foreground):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
        epilog="For coding use --repair-provider with an approved check. See docs/contributing/adding-sources.md.")
    parser.add_argument("--track", required=True)
    parser.add_argument("--today", default=maintenance._local_day())
    parser.add_argument("--source", help="One exact configured ID or unambiguous name")
    parser.add_argument("--force", action="store_true", help="Allow a same-day recheck")
    parser.add_argument("--reviewer", choices=("off", "force"), default="off",
                        help="force authorizes one sample-only quality review per site, subject to the batch cap")
    parser.add_argument("--timeout-seconds", type=positive_timeout_seconds, default=DEFAULT_TIMEOUT_SECONDS)
    parser.add_argument("--reviewer-timeout-seconds", type=positive_timeout_seconds, default=DEFAULT_REVIEW_TIMEOUT_SECONDS)
    parser.add_argument("--dry-run", action="store_true")
    size = parser.add_mutually_exclusive_group()
    size.add_argument("--limit", type=int)
    size.add_argument("--all-eligible", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    for name in ("status", "cancel", "resume"):
        mode.add_argument("--" + name, metavar="BATCH")
    mode.add_argument("--results", nargs="?", const="latest", metavar="latest|decisions|BATCH",
                      help="Read saved background results without starting work")
    parser.add_argument("--confirm", help="Reviewed --dry-run or --status fingerprint for paid checks or approved resume")
    for action in ("apply-config", "repair-provider"):
        parser.add_argument("--" + action, nargs=3, action="append", default=[], metavar=("SOURCE_ID", "CHECK", "DIGEST"))
    parser.add_argument("--max-model-calls", type=int, help="Lower the total quality, coding and independent review cap")
    parser.add_argument("--max-review-gets", type=int, help="Lower the separate independent reviewer page budget")
    args = parser.parse_args()
    for batch_id in (args.status, args.cancel, args.resume):
        if batch_id is not None and not re.fullmatch(ID, batch_id):
            parser.error("Expected a batch ID from start_source_integration.py.")
    if args.confirm is not None and not re.fullmatch(DIGEST, args.confirm):
        parser.error("Expected a confirmation fingerprint from --status.")
    actions = args.apply_config + args.repair_provider
    selection = args.limit is not None or args.all_eligible or args.source is not None or args.force
    caps = [n for n in (args.max_model_calls, args.max_review_gets) if n is not None]
    if (args.limit is not None and args.limit < 1) or any(n < 0 for n in caps):
        parser.error("Use a positive site limit and nonnegative budgets.")
    if args.results is not None and args.results not in ("latest", "decisions") and not re.fullmatch(ID, args.results):
        parser.error("Expected latest, decisions or a complete batch ID.")
    if foreground and (args.status or args.results or args.resume or args.cancel or args.limit or args.all_eligible or actions):
        parser.error("Use start_source_integration.py for batch controls and approved actions.")
    if args.status or args.cancel or args.results:
        if selection or actions or args.dry_run or args.reviewer != "off" or caps or args.confirm:
            parser.error("Use --track T with --status BATCH, --results or --cancel BATCH alone.")
    if args.resume and (selection or caps or args.dry_run):
        parser.error("Resume the frozen selection and budgets.")
    if args.confirm and (args.dry_run or not args.resume and args.reviewer != "force"):
        parser.error("Use --confirm for a paid check or to resume approved work.")
    if args.reviewer == "force" and not (args.dry_run or args.resume or args.confirm):
        parser.error("Preview paid checks with --dry-run, then supply --confirm HASH for the reviewed sites and costs.")
    if actions and (selection or args.reviewer != "off"):
        parser.error("Submit approved actions separately from fresh checks.")
    if (actions or args.resume or args.status or args.cancel or args.results) and any(
        flag.split("=")[0] in {"--timeout-seconds", "--reviewer-timeout-seconds"} for flag in sys.argv[1:]
    ):
        parser.error("Set request and sample reviewer timeouts when starting fresh checks.")
    if args.max_review_gets is not None and not args.repair_provider:
        parser.error("--max-review-gets applies only to approved provider repairs.")
    if len({s for s, _, _ in actions}) != len(actions) or any(
        not re.fullmatch(ID, run) or not re.fullmatch(DIGEST, digest) for _, run, digest in actions
    ):
        parser.error("Supply each configured ID once with its check ID and exact approval digest.")
    return args


def batch_folder(parent, batch_id):
    require(re.fullmatch(ID, batch_id), "Invalid batch ID.")
    folder = parent / "batches" / batch_id
    require(folder.resolve() == folder and all(not (folder / name).is_symlink()
            for name in ("request.json", "progress.json", "lease", "cancel")), "Unexpected linked batch path.")
    return folder


def live(folder):
    # A lease dies with its owner. No PID probes or signals from saved records.
    with (folder / "lease").open("rb") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def busy(parent, sid, info):
    if not info.get("batch_id"):
        return False
    folder = batch_folder(parent, info["batch_id"])
    if not (folder / "lease").exists() or not live(folder):
        return False
    progress = read_json_payload(folder / "progress.json")
    return progress["items"][sid]["status"] in {"queued", "running"}


def limits(args, items):
    repairs = sum(i["action"] == "repair-provider" for i in items)
    quality = len(items) if args.reviewer == "force" else 0
    models, gets = quality + 6 * repairs, 6 * repairs
    if args.max_model_calls is not None:
        models = min(models, args.max_model_calls)
    if args.max_review_gets is not None:
        gets = min(gets, args.max_review_gets)
    return dict(models=models, quality=quality, coding=2 * repairs, independent=4 * repairs, gets=gets)


def prepare(root, parent, args, state, approvals):
    items = []
    actions = [(sid, action, run) for action, triples in (
        ("apply-config", args.apply_config), ("repair-provider", args.repair_provider)) for sid, run, _ in triples]
    candidates = actions or [(s["id"], "check", None) for s in worker.queue(root, args, state)]
    for sid, action, run in candidates:
        info = state.get(sid, {}).get("integration", {})
        if run:
            info = state.setdefault(sid, {"last_checked": None}).setdefault("integration", {})
        if busy(parent, sid, info):
            require(not actions, "An approved site is already claimed.")
            continue
        item = worker.target(root, args, sid, info, approvals, action, run)
        if item:
            items.append(item)
        if not actions and not args.all_eligible and len(items) == (args.limit or 1):
            break
    return items


def load(folder, track, *, read=read_json_payload):
    request = read(folder / "request.json")
    progress = read(folder / "progress.json")
    require(request["schema_version"] == 1 and request["batch_id"] == folder.name
            and request["track"] == track and progress["request"] == fingerprint(request)
            and [i["source_id"] for i in request["items"]] == list(progress["items"]), "Inconsistent batch records.")
    charges = [kind for result in progress["items"].values() for kind in result["reservations"]]
    usage = {k: charges.count(k) for k in ("coding", "independent", "quality", "gets")}
    require(sum(usage.values()) == len(charges), "Invalid batch reservations.")
    usage["models"] = len(charges) - usage["gets"]
    require(progress["used"] == usage and all(n <= request["limits"][k] for k, n in usage.items()),
            "Inconsistent batch usage.")
    return request, progress


def eligible_resume(root, args, request, progress, state, approvals):
    require(request["date"] == args.today and progress["status"] in ("running", "cancelled", "interrupted"),
            "Batch completed or expired. Inspect status and start fresh work.")
    pending = [i for i in request["items"] if progress["items"][i["source_id"]]["status"] == "queued"]
    require(pending, "No unstarted work. Inspect linked attempts before a new check.")
    actions = {(s, action, run) for action, triples in (
        ("apply-config", args.apply_config), ("repair-provider", args.repair_provider)) for s, run, _ in triples}
    require(actions == {(i["source_id"], i["action"], i["from_check"]) for i in pending if i["action"] != "check"}
            and args.reviewer == request["reviewer"], "Repeat the exact remaining approvals or reviewer choice.")
    if actions or args.reviewer == "force":
        require(args.confirm == fingerprint([request, progress]), "Review --status and supply --confirm for this revision.")
    require(request["quality_policy"] == quality_policy(args), "Reviewer selection changed.")
    for item in pending:
        sid = item["source_id"]
        info = state[sid]["integration"]
        require(info.get("batch_id") == args.resume and not progress["items"][sid].get("run_id")
                and not progress["items"][sid]["reservations"]
                and worker.target(root, args, sid, info, approvals, item["action"], item["from_check"]) == item,
                "Unfinished work changed. Review current evidence and start a fresh batch.")
    for result in progress["items"].values():
        if result["status"] == "running":
            result.update(status="interrupted", error="Inspect the linked attempt. Never automatically replay it.")
    args.timeout_seconds = request["timeout_seconds"]
    args.reviewer_timeout_seconds = request["reviewer_timeout_seconds"]
    return pending


def quality_policy(args):
    if args.reviewer == "off":
        return None
    return {k: v for k, v in maintenance.repair_review.policy(os.environ).items()
            if k in {"provider", "binary", "model", "reasoning"}}


def selection_plan(args, items):
    """The preview and launch must agree on every site, model, input and limit."""
    return dict(schema_version=1, track=args.track, date=args.today, items=items,
                limits=limits(args, items), reviewer=args.reviewer,
                timeout_seconds=args.timeout_seconds, reviewer_timeout_seconds=args.reviewer_timeout_seconds,
                quality_policy=quality_policy(args))


def describe(root, folder, request, progress):
    """Read-only projection. Installed evidence is distinct from a saved attempt."""
    active = live(folder)
    status = progress["status"]
    if status == "running" and not active:
        status = "interrupted"
    result = dict(request, **{k: progress[k] for k in ("used", "pid", "started")}, status=status,
                  cancelled=(folder / "cancel").exists(), confirm=fingerprint([request, progress]))
    result["items"] = []
    if "finished" in progress:
        result["finished"] = progress["finished"]
    for item in request["items"]:
        sid = item["source_id"]
        row = dict(item, **progress["items"][sid])
        if row["status"] == "running" and not active:
            row["status"] = "interrupted"
        try:
            args = argparse.Namespace(track=request["track"], source_id=sid, today=maintenance._local_day(),
                                      incident=None, maintenance="check")
            _, inputs = maintenance._snapshot(root, args)
            check, runs = worker.latest(folder.parent.parent, sid)
            row["current"] = (item["snapshot"] == fingerprint(dict(inputs, incident=item["incident"]))
                              and check is not None and check["run_id"] == (item["from_check"] or row.get("run_id")))
            if row.get("run_id"):
                saved = next(r for r in runs if r["run_id"] == row["run_id"])
                row["maintenance_status"] = saved["status"]
                if saved.get("candidate_sha256"):
                    row["provider_matches_now"] = (inputs["provider"] or {}).get("sha256") == saved["candidate_sha256"]
                if saved.get("proposed_scope"):
                    row["proposed_settings_active"] = saved["proposed_scope"] == maintenance._scope(inputs)
        except (StopIteration, *maintenance._MAINTENANCE_ERRORS):
            row.update(current=False, evidence_unavailable=True)
        result["items"].append(row)
    result["remaining"] = [i["source_id"] for i in result["items"] if i["status"] == "queued"]
    try:
        state = load_source_state(root / "tracks" / request["track"] / "source_state.json", request["track"])
        selection = argparse.Namespace(track=request["track"], today=maintenance._local_day(), source=None, force=False)
        result["other_queued"] = [s["id"] for s in worker.queue(root, selection, state)
                                  if s["id"] not in progress["items"]]
    except maintenance._MAINTENANCE_ERRORS:
        result["other_queued"] = None
    return result


def log_path(root, track, folder, sid):
    name = re.sub(r"[^a-zA-Z0-9_-]", "_", sid)[:64]
    path = root / "logs/source-integration" / track / f"{folder.name}-{fingerprint(sid)[:12]}-{name}.log"
    require(path.resolve() == path, "Unexpected linked log path.")
    return path


def index(root, args, folder, item, result):
    path = root / "logs/source-integration" / args.track
    require(path.resolve() == path, "Unexpected linked log folder.")
    path.mkdir(parents=True, exist_ok=True)
    sid = item["source_id"]
    log = log_path(root, args.track, folder, sid)
    result["log_path"] = str(log.relative_to(root))
    with log.open("x"):
        pass
    require(not (path.parent / "jobs.jsonl").is_symlink(), "Unexpected linked jobs index.")
    with (path.parent / "jobs.jsonl").open("a") as out:
        print(json.dumps(dict(batch_id=folder.name, track=args.track, source_id=sid, status="queued",
                              pid=os.getpid(), start_time=worker.now(), log_path=result["log_path"])), file=out)


def coordinate(root, parent, args, foreground):
    folder = batch_folder(parent, args.resume or uuid4().hex)
    state_path = root / "tracks" / args.track / "source_state.json"
    approvals = {sid: digest for sid, _, digest in args.apply_config + args.repair_provider}
    with ExitStack() as stack:
        with maintenance.track_locks(root, args.track):
            state = load_source_state(state_path, args.track)
            if args.resume:
                lease = stack.enter_context((folder / "lease").open("rb"))
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                request, progress = load(folder, args.track)
                items = eligible_resume(root, args, request, progress, state, approvals)
                (folder / "cancel").unlink(missing_ok=True)
            else:
                items = prepare(root, parent, args, state, approvals)
                plan = selection_plan(args, items)
                if args.reviewer == "force":
                    require(args.confirm == fingerprint(plan),
                            "Paid selection, inputs, reviewer or budget changed. Review a new --dry-run.")
                if not items:
                    print(json.dumps({"status": "empty", "items": []}))
                    return 0
                folder.mkdir(mode=0o700, parents=True)
                lease = stack.enter_context((folder / "lease").open("xb"))
                fcntl.flock(lease, fcntl.LOCK_EX)
                request = dict(plan, batch_id=folder.name, background=not foreground)
                progress = dict(request=fingerprint(request), used=dict.fromkeys(request["limits"], 0),
                                items={}, started=worker.now())
                for item in items:
                    sid = item["source_id"]
                    result = progress["items"][sid] = dict(status="queued", reservations=[])
                    index(root, args, folder, item, result)
                    state.setdefault(sid, {"last_checked": None}).setdefault("integration", {})["batch_id"] = folder.name
                write_json_atomic(folder / "request.json", request)
            progress.pop("finished", None)
            progress.update(pid=os.getpid(), status="running")
            write_json_atomic(folder / "progress.json", progress)
            if not args.resume:
                write_json_atomic(state_path, source_state_payload(args.track, list(state), state))
        if not foreground:
            print(json.dumps(dict(request, status="running", pid=os.getpid(), progress=progress["items"],
                                  used=progress["used"])), flush=True)
            with (folder / "coordinator.log").open("a") as log:
                os.dup2(log.fileno(), 1)
                os.dup2(log.fileno(), 2)
        for item in items:
            if (folder / "cancel").exists():
                break
            sid = item["source_id"]
            result = progress["items"][sid]
            used, cap = progress["used"], request["limits"]
            if (item["action"] == "repair-provider" or args.reviewer == "force") and used["models"] >= cap["models"]:
                result.update(status="budget_exhausted", error="No remaining model calls.", finished=worker.now())
                write_json_atomic(folder / "progress.json", progress)
                continue
            work = worker.Work(root, folder, request, progress, item, result, worker.action_args(args, item, approvals))
            # Derive the path locally. Never follow a saved log path on resume.
            try:
                log = log_path(root, args.track, folder, sid)
                with log.open("a") as handle, redirect_stderr(handle):
                    work.execute()
                    print(json.dumps(result), file=handle)
            except maintenance._MAINTENANCE_ERRORS as exc:
                if isinstance(exc, worker.Stopped) and "run_id" not in result and (folder / "cancel").exists():
                    break
                result.update(status="interrupted" if isinstance(exc, worker.Stopped) else "failed", error=str(exc))
            result["finished"] = worker.now()
            work.save()
        progress.update(status="cancelled" if (folder / "cancel").exists() else "completed", finished=worker.now())
        write_json_atomic(folder / "progress.json", progress)
        if foreground:
            result = progress["items"][items[0]["source_id"]]
            print(json.dumps(dict(request, results=progress["items"], used=progress["used"])))
            return int(result.get("integration", {}).get("status") != "pass" or result.get("status") != "completed")
    return 0


def main(*, foreground=False):
    coordinator = not foreground and sys.argv[1:2] == ["--coordinate"]
    if coordinator:
        del sys.argv[1]
    args = parse(foreground)
    try:
        root = Path(os.environ.get("JOB_AGENT_ROOT", maintenance.REPO_ROOT)).resolve()
        parent = maintenance.validate_paths(root, args.track)
        if args.results:
            from integration_results import inspect_results
            print(json.dumps(inspect_results(root, args.track, args.results)))
            return 0
        if args.status or args.cancel:
            folder = batch_folder(parent, args.status or args.cancel)
            request, progress = load(folder, args.track)
            if args.cancel and progress["status"] == "running" and live(folder):
                (folder / "cancel").touch()
            print(json.dumps(describe(root, folder, request, progress)))
            return 0
        observations.validate_date(args.today)
        require(args.today == maintenance._local_day(), "Use Jobwatch's current local day.")
        if args.dry_run or foreground or coordinator:
            if args.reviewer == "force":
                apply_runtime_env(load_secrets=False)
            if args.dry_run:
                state = load_source_state(root / "tracks" / args.track / "source_state.json", args.track)
                approvals = {sid: digest for sid, _, digest in args.apply_config + args.repair_provider}
                items = prepare(root, parent, args, state, approvals)
                plan = selection_plan(args, items)
                if args.reviewer == "force":
                    plan["confirm"] = fingerprint(plan)
                print(json.dumps(plan))
                return 0
            return coordinate(root, parent, args, foreground)

        # The detached process itself selects and claims. Only its launch
        # acknowledgement crosses this pipe. No saved job can dispatch it.
        process = subprocess.Popen([maintenance.resolve_repo_python(), str(Path(__file__).resolve()), "--coordinate", *sys.argv[1:]],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   start_new_session=True, text=True)
        with process.stdout:
            response = process.stdout.readline()
        if not response:
            raise ValueError("Coordinator exited before acknowledging startup.")
        try:
            payload = json.loads(response)
            require(payload["status"] in {"empty", "running"}, "Invalid startup acknowledgement.")
        except (ValueError, KeyError) as exc:
            raise ValueError(response.strip()) from exc
        print(response, end="")
        return 0
    except maintenance._MAINTENANCE_ERRORS as exc:
        print(f"Source integration stopped: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
