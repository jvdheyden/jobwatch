#!/usr/bin/env python3
"""Record discovery evidence, inspect source health and manage incident reminders."""

import argparse
from datetime import date
import json
import os
from pathlib import Path
import signal
import sys

from health import observations


ROOT = Path(os.environ.get("JOB_AGENT_ROOT", Path(__file__).resolve().parents[1]))
INCIDENT_ACTIONS = {
    "acknowledge": "Mark an incident seen until it worsens or resolves.",
    "snooze": "Mute adverse notices until a future date.",
    "resume": "Clear an acknowledgment or snooze without triggering delivery.",
}
DATA_ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    today = os.environ.get("JOB_AGENT_TODAY") or date.today().isoformat()
    help_text = {
        "record": "Record a fresh scheduled discovery attempt.",
        "finalize": "Attach a committed review to a discovery attempt.",
        "backfill": "Import saved dated discovery snapshots.",
        "rebuild": "Recompute assessments and reports from local evidence.",
        "replay": "Simulate the health policy on saved evidence.",
        "report": "Show track health or the local operator overview.",
        "inspect": "Show evidence for one configured source.",
        "incidents": "List active incidents and their IDs for one track.",
        **INCIDENT_ACTIONS,
    }
    for name, description in help_text.items():
        command = commands.add_parser(name, help=description, description=description)
        command.add_argument("--root", type=Path, default=ROOT)
        command.add_argument("--track", required=name not in ("replay", "report"))
        if name == "incidents":
            command.add_argument("--all", action="store_true", help="Include resolved and superseded incidents.")
        if name in INCIDENT_ACTIONS:
            command.add_argument("--incident", required=True, help="ID from the track's incidents list.")
        if name == "snooze":
            command.add_argument("--until", required=True, metavar="YYYY-MM-DD")
        if name == "report":
            view = command.add_mutually_exclusive_group()
            view.add_argument("--unhealthy", action="store_true")
            view.add_argument("--json", action="store_true", help="List configured sites and current issue IDs for one track.")
        if name == "inspect":
            command.add_argument("--source", required=True)
        if name == "replay":
            command.add_argument("--since", required=True)
            command.add_argument("--as-of", default=today)
            command.add_argument("--compare", action="store_true")
        if name in ("record", "finalize"):
            command.add_argument("--date", required=True)
            command.add_argument("--run-id", required=True)
        if name == "record":
            command.add_argument("--after", type=Path, required=True)
        if name == "finalize":
            command.add_argument("--review-id", required=True)
            command.add_argument("--fingerprint", required=True)
            command.add_argument("--receipt-fingerprint", required=True)
    args = parser.parse_args()
    if args.command == "report" and args.json and args.track is None:
        parser.error("report --json requires --track")
    if args.command in ("record", "finalize"):
        # A stuck file lock must not hold up the scheduled runner indefinitely.
        signal.alarm(30)
    try:
        if args.track is not None:
            observations.validate_track(args.track)
        if args.command in ("report", "inspect", "incidents"):
            from health import reports

            if args.command == "report":
                if args.json:
                    print(json.dumps(reports.track_index(args.root, args.track, today), ensure_ascii=False))
                else:
                    print(reports.report(args.root, args.track, args.unhealthy))
            elif args.command == "incidents":
                print(reports.incident_list(args.root, args.track, include_closed=args.all))
            else:
                print(reports.inspect_source(args.root, args.track, args.source))
            return 0
        if args.command in INCIDENT_ACTIONS:
            from health import incidents, reports

            if args.command == "snooze" and observations.validate_date(args.until) <= today:
                parser.error("--until must be a future date")
            current = incidents.act(args.root, args.track, args.incident, args.command, today,
                                    until=getattr(args, "until", None))
            try:
                reports.render(args.root, current)
            except DATA_ERRORS:
                print("Incident preference saved. Run rebuild for this track to refresh the reports.",
                      file=sys.stderr)
                return 1
            print("Incident preference saved.")
            return 0
        if args.command == "backfill":
            print(json.dumps(observations.backfill(args.root, args.track)))
            return 0
        if args.command == "record":
            observations.record(args.root, args.track, args.date, args.run_id, args.after)
        elif args.command == "finalize":
            observations.finalize(args.root, args.track, args.date, args.run_id, args.review_id,
                                  args.fingerprint, args.receipt_fingerprint)

        # Persist an attempt before deriving any views, even if a view fails.
        from health import evaluation

        if args.command == "replay":
            if observations.validate_date(args.since) > observations.validate_date(args.as_of):
                parser.error("--since must be on or before --as-of")
            tracks = [args.track] if args.track else observations.configured_tracks(args.root)
            result = {
                track: evaluation.replay(args.root, track, args.since, args.as_of, compare=args.compare)
                for track in tracks
            }
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            current = evaluation.refresh(args.root, args.track, getattr(args, "date", today))
            from health import reports

            reports.render(args.root, current)
    except DATA_ERRORS:
        if args.command in INCIDENT_ACTIONS:
            print("Could not complete the update. Check the track's incidents list and command arguments.",
                  file=sys.stderr)
        else:
            print("Source health data unavailable.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
