#!/usr/bin/env python3
"""Record compact local discovery observations and optional committed review counts."""

import argparse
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
    for name in ("record", "finalize", "backfill"):
        command = commands.add_parser(name)
        command.add_argument("--root", type=Path, default=ROOT)
        command.add_argument("--track", required=True)
        if name != "backfill":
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
        if args.command == "backfill":
            print(json.dumps(observations.backfill(args.root, args.track)))
        elif args.command == "record":
            observations.record(args.root, args.track, args.date, args.run_id, args.after)
        else:
            observations.finalize(args.root, args.track, args.date, args.run_id, args.review_id,
                                  args.fingerprint, args.receipt_fingerprint)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        print("Source health data unavailable.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
