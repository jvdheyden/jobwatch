#!/usr/bin/env python3
"""Record discovery evidence, rebuild current assessments and inspect source health."""

import argparse
from datetime import date
import json
import os
from pathlib import Path
import signal
import sys

from health import observations


ROOT = Path(os.environ.get("JOB_AGENT_ROOT", Path(__file__).resolve().parents[1]))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    today = os.environ.get("JOB_AGENT_TODAY") or date.today().isoformat()
    for name in ("record", "finalize", "backfill", "rebuild", "replay", "report", "inspect"):
        command = commands.add_parser(name)
        command.add_argument("--root", type=Path, default=ROOT)
        command.add_argument("--track", required=name not in ("replay", "report"))
        if name == "report":
            command.add_argument("--unhealthy", action="store_true")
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
    if args.command in ("record", "finalize"):
        # A stuck file lock must not hold up the scheduled runner indefinitely.
        signal.alarm(30)
    try:
        if args.track is not None:
            observations.validate_track(args.track)
        if args.command in ("report", "inspect"):
            from health import reports

            if args.command == "report":
                print(reports.report(args.root, args.track, args.unhealthy))
            else:
                print(reports.inspect_source(args.root, args.track, args.source))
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
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        print("Source health data unavailable.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
