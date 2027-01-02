#!/bin/bash
set -euo pipefail

TRACK=""
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --track)
      TRACK="${2:?missing value for --track}"
      shift 2
      ;;
    *)
      echo "Usage: $0 --track <slug>" >&2
      exit 2
      ;;
  esac
done

if [[ -z "$TRACK" ]]; then
  echo "Usage: $0 --track <slug>" >&2
  exit 2
fi

ROOT="${JOB_AGENT_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
TODAY_STAMP="${JOB_AGENT_TODAY:-$(date +%F)}"
DIGEST="$ROOT/tracks/$TRACK/digests/$TODAY_STAMP.md"
RANKED_OVERVIEW="$ROOT/tracks/$TRACK/ranked_overview.md"
GRAPH_DIR="${LOGSEQ_GRAPH_DIR:-}"

if [[ -z "$GRAPH_DIR" ]]; then
  echo "LOGSEQ_GRAPH_DIR is not set; skipping Logseq sync" >&2
  exit 0
fi

JOURNAL_DIR="$GRAPH_DIR/journals"
PAGES_DIR="$GRAPH_DIR/pages"

track_display_name() {
  python3 - "$1" <<'PY'
import re
import sys
track = sys.argv[1]
print(" ".join(part.capitalize() for part in re.split(r"[_-]+", track) if part))
PY
}

TRACK_DISPLAY_NAME="$(track_display_name "$TRACK")"
TODAY="${JOB_AGENT_JOURNAL_DATE:-$(date +%Y_%m_%d)}"
STAMP="$TODAY_STAMP"
JOURNAL_FILE="$JOURNAL_DIR/$TODAY.md"
PAGE_NAME="$TRACK_DISPLAY_NAME Job Digest $STAMP"
PAGE_FILE="$PAGES_DIR/$PAGE_NAME.md"
RANKED_OVERVIEW_PAGE_FILE="$PAGES_DIR/$TRACK_DISPLAY_NAME Ranked Overview.md"

mkdir -p "$JOURNAL_DIR" "$PAGES_DIR"

if [[ -f "$RANKED_OVERVIEW" ]]; then
  cp "$RANKED_OVERVIEW" "$RANKED_OVERVIEW_PAGE_FILE"
fi

if [[ -n "${JOBWATCH_HEALTH_RUN_ID:-}" && -f "$ROOT/tracks/$TRACK/source_health.md" ]]; then
  PYTHON_BIN="$ROOT/.venv/bin/python"
  [[ -x "$PYTHON_BIN" ]] || PYTHON_BIN=python3
  HEALTH_PAGE="$PAGES_DIR/$TRACK_DISPLAY_NAME Source Health.md"
  if ! "$PYTHON_BIN" - "$SCRIPT_DIR" "$ROOT" "$TRACK" "$STAMP" "$HEALTH_PAGE" 2>/dev/null <<'PY'
import os
from pathlib import Path
import sys

_, scripts, root, track, stamp, target = sys.argv
sys.path.insert(0, scripts)
from health.notifications import sync_health_page

sync_health_page(Path(root), track, stamp, os.environ["JOBWATCH_HEALTH_RUN_ID"], Path(target))
PY
  then
    echo "Skipping unavailable source health page" >&2
  fi
fi

if [[ ! -f "$DIGEST" ]]; then
  exit 0
fi

# Serialize the daily copy and link check even for overlapping manual runs.
python3 - "$DIGEST" "$PAGE_FILE" "$JOURNAL_FILE" "$PAGE_NAME" <<'PY'
import fcntl
from pathlib import Path
import sys

_, digest, page, journal, name = sys.argv
link = f"- New [[{name}]]".encode()
with open(journal, "a+b") as handle:
    fcntl.flock(handle, fcntl.LOCK_EX)
    Path(page).write_bytes(Path(digest).read_bytes())
    handle.seek(0)
    existing = handle.read()
    if link not in existing.splitlines():
        handle.write((b"\n" if existing else b"") + link + b"\n")
        handle.flush()
PY
