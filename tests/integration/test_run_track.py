from __future__ import annotations

import os
import time
import json
import re
import shutil
from pathlib import Path

import pytest

from conftest import bash_quote


def _write_executable(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


def _bootstrap_runner_root(root: Path, discover_script: str) -> None:
    (root / "tracks" / "demo" / "digests").mkdir(parents=True, exist_ok=True)
    (root / "artifacts" / "discovery" / "demo").mkdir(parents=True, exist_ok=True)
    (root / "logs").mkdir(parents=True, exist_ok=True)

    _write_executable(root / "scripts" / "discover_jobs.py", discover_script)
    _write_executable(
        root / "scripts" / "sync_to_logseq.sh",
        """#!/bin/bash
set -euo pipefail
ROOT="${JOB_AGENT_ROOT:?missing JOB_AGENT_ROOT}"
echo "sync $*" >> "$ROOT/sync.log"
""",
    )
    _write_executable(
        root / "scripts" / "send_digest_email.py",
        """#!/usr/bin/env python3
from __future__ import annotations

import os
import time
import sys
from pathlib import Path


root = Path(os.environ["JOB_AGENT_ROOT"])
(root / "email.log").write_text("email " + " ".join(sys.argv[1:]) + "\\n")
raise SystemExit(int(os.environ.get("JOB_AGENT_FAKE_EMAIL_STATUS", "0")))
""",
    )
    _write_executable(
        root / "scripts" / "send_run_failure_alert.py",
        """#!/usr/bin/env python3
from __future__ import annotations

import os
import time
import sys
from pathlib import Path


root = Path(os.environ["JOB_AGENT_ROOT"])
(root / "alert.log").write_text("alert " + " ".join(sys.argv[1:]) + "\\n")
""",
    )
    _write_executable(
        root / "scripts" / "send_digest_telegram.py",
        """#!/usr/bin/env python3
from __future__ import annotations

import os
import time
import sys
from pathlib import Path


root = Path(os.environ["JOB_AGENT_ROOT"])
(root / "telegram.log").write_text("telegram " + " ".join(sys.argv[1:]) + "\\n")
raise SystemExit(int(os.environ.get("JOB_AGENT_FAKE_TELEGRAM_STATUS", "0")))
""",
    )
    # Real persistence; process-control tests must not duplicate state logic.
    scripts = Path(__file__).resolve().parents[2] / "scripts"
    for name in ("source_config.py", "update_source_state.py"):
        shutil.copyfile(scripts / name, root / "scripts" / name)
    (root / "tracks/demo/sources.json").write_text(json.dumps({
        "schema_version": 1, "track": "demo", "track_terms": ["cryptography"],
        "sources": [{"id": "example_source", "name": "Example Source", "url": "https://example.com/jobs",
                     "discovery_mode": "html", "cadence_group": "every_run"}]}))
    _write_executable(
        root / "scripts" / "render_digest.py",
        """#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import time
from pathlib import Path


parser = argparse.ArgumentParser()
parser.add_argument("--track", required=True)
parser.add_argument("--date", required=True)
args = parser.parse_args()

root = Path(os.environ["JOB_AGENT_ROOT"])
digest_json = root / "artifacts" / "digests" / args.track / f"{args.date}.json"
output_md = root / "tracks" / args.track / "digests" / f"{args.date}.md"
output_md.parent.mkdir(parents=True, exist_ok=True)
output_md.write_text(f"# Rendered digest for {args.track} {args.date}\\n")
(root / "render-digest-ran.txt").write_text(f"{args.track} {args.date}\\n")
""",
    )
    _write_executable(
        root / "scripts" / "update_seen_jobs.py",
        """#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import time
from pathlib import Path


parser = argparse.ArgumentParser()
parser.add_argument("--track", required=True)
parser.add_argument("--date", required=True)
args = parser.parse_args()

root = Path(os.environ["JOB_AGENT_ROOT"])
(root / "seen-jobs-ran.txt").write_text(f"{args.track} {args.date}\\n")
""",
    )
    _write_executable(
        root / "scripts" / "update_ranked_overview.py",
        """#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import time
from pathlib import Path


parser = argparse.ArgumentParser()
parser.add_argument("--track", required=True)
args = parser.parse_args()

root = Path(os.environ["JOB_AGENT_ROOT"])
(root / "ranked-overview-ran.txt").write_text(f"{args.track}\\n")
""",
    )
    _write_executable(
        root / "fake_codex.sh",
        """#!/bin/bash
set -euo pipefail
ROOT="${JOB_AGENT_ROOT:?missing JOB_AGENT_ROOT}"
TRACK="${JOB_AGENT_TRACK:?missing JOB_AGENT_TRACK}"
TODAY="${JOB_AGENT_TODAY:?missing JOB_AGENT_TODAY}"
printf '%s\\n' "$@" > "$ROOT/codex-args.txt"
cat > "$ROOT/codex-prompt.txt"
mkdir -p "$ROOT/tracks/$TRACK/digests"
mkdir -p "$ROOT/artifacts/digests/$TRACK"
printf '{"schema_version":1,"track":"%s","date":"%s","runs":[]}\\n' "$TRACK" "$TODAY" > "$ROOT/artifacts/digests/$TRACK/$TODAY.json"
""",
    )
    _write_executable(
        root / "fake_claude.sh",
        """#!/bin/bash
set -euo pipefail
ROOT="${JOB_AGENT_ROOT:?missing JOB_AGENT_ROOT}"
TRACK="${JOB_AGENT_TRACK:?missing JOB_AGENT_TRACK}"
TODAY="${JOB_AGENT_TODAY:?missing JOB_AGENT_TODAY}"
printf '%s\\n' "$@" > "$ROOT/claude-args.txt"
pwd > "$ROOT/claude-cwd.txt"
cat > "$ROOT/claude-prompt.txt"
mkdir -p "$ROOT/tracks/$TRACK/digests"
mkdir -p "$ROOT/artifacts/digests/$TRACK"
printf '{"schema_version":1,"track":"%s","date":"%s","runs":[]}\\n' "$TRACK" "$TODAY" > "$ROOT/artifacts/digests/$TRACK/$TODAY.json"
printf '{"type":"result","subtype":"success","result":"done"}\\n'
""",
    )
    _write_executable(
        root / "fake_gemini.sh",
        """#!/bin/bash
set -euo pipefail
ROOT="${JOB_AGENT_ROOT:?missing JOB_AGENT_ROOT}"
TRACK="${JOB_AGENT_TRACK:?missing JOB_AGENT_TRACK}"
TODAY="${JOB_AGENT_TODAY:?missing JOB_AGENT_TODAY}"
printf '%s\\n' "$@" > "$ROOT/gemini-args.txt"
printf '%s\\n' "${GEMINI_SANDBOX-}" > "$ROOT/gemini-sandbox.txt"
pwd > "$ROOT/gemini-cwd.txt"
cat > "$ROOT/gemini-prompt.txt"
mkdir -p "$ROOT/tracks/$TRACK/digests"
mkdir -p "$ROOT/artifacts/digests/$TRACK"
printf '{"schema_version":1,"track":"%s","date":"%s","runs":[]}\\n' "$TRACK" "$TODAY" > "$ROOT/artifacts/digests/$TRACK/$TODAY.json"
printf '{"type":"result","result":"done"}\\n'
""",
    )


def _write_fake_caffeinate(root: Path) -> None:
    _write_executable(
        root / "bin" / "caffeinate",
        """#!/bin/bash
set -euo pipefail
ROOT="${JOB_AGENT_ROOT:?missing JOB_AGENT_ROOT}"
printf '%s\\n' "$@" > "$ROOT/caffeinate-args.txt"
while [[ $# -gt 0 ]]; do
  if [[ "$1" == -* ]]; then
    shift
    continue
  fi
  break
done
exec "$@"
""",
    )


def _write_path_codex(root: Path) -> None:
    _write_executable(
        root / "bin" / "codex",
        """#!/bin/bash
set -euo pipefail
ROOT="${JOB_AGENT_ROOT:?missing JOB_AGENT_ROOT}"
exec "$ROOT/fake_codex.sh" "$@"
""",
    )


def _write_symlink_codex(root: Path, target: Path) -> None:
    path = root / "bin" / "codex"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() or path.is_symlink():
        path.unlink()
    path.symlink_to(target)


def _successful_discovery_script() -> str:
    return """#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


parser = argparse.ArgumentParser()
parser.add_argument("--track", required=True)
parser.add_argument("--today", required=True)
parser.add_argument("--output", required=True)
parser.add_argument("--latest-output")
parser.add_argument("--due-only", action="store_true")
parser.add_argument("--runtime-dir", required=True)
parser.add_argument("--discovery-budget-seconds", type=float, required=True)
parser.add_argument("--pretty", action="store_true")
parser.add_argument("--progress", action="store_true")
args = parser.parse_args()

if args.progress:
    print("[progress] Discovering source 1/1: Example Source (mode=html)", file=sys.stderr, flush=True)

payload = {
    "schema_version": 1,
    "track": args.track,
    "today": args.today,
    "generated_at": f"{args.today}T08:00:00Z",
    "mode": "discover",
    "sources": [
            {
                "source_id": "example_source",
                "source": "Example Source",
                "source_url": "https://example.com/jobs",
            "discovery_mode": "html",
            "cadence_group": "every_run",
            "last_checked": None,
            "due_today": True,
            "status": "complete",
            "listing_pages_scanned": 1,
            "search_terms_tried": ["cryptography"],
            "result_pages_scanned": "local_filter=1",
            "direct_job_pages_opened": 0,
            "enumerated_jobs": 1,
            "matched_jobs": 1,
            "limitations": [],
            "candidates": [
                {
                    "employer": "Example Co",
                    "title": "Cryptography Engineer",
                    "url": "https://example.com/jobs/1",
                    "source_url": "https://example.com/jobs",
                    "alternate_url": "",
                    "location": "Remote",
                    "remote": "remote",
                    "matched_terms": ["cryptography"],
                    "notes": "fixture",
                }
            ],
        }
    ],
}

output_path = Path(args.output)
output_path.parent.mkdir(parents=True, exist_ok=True)
output_path.write_text(json.dumps(payload, indent=2 if args.pretty else None) + "\\n")
if args.latest_output:
    Path(args.latest_output).write_text(json.dumps(payload, indent=2 if args.pretty else None) + "\\n")

if args.progress:
    print(
        "[progress] Completed source 1/1: Example Source (status=complete, matched=1, candidates=1)",
        file=sys.stderr,
        flush=True,
    )
"""


def _slow_discovery_script() -> str:
    return """#!/usr/bin/env python3
from __future__ import annotations

import argparse
import signal
import sys
import time


parser = argparse.ArgumentParser()
parser.add_argument("--track", required=True)
parser.add_argument("--today", required=True)
parser.add_argument("--output", required=True)
parser.add_argument("--latest-output")
parser.add_argument("--due-only", action="store_true")
parser.add_argument("--runtime-dir", required=True)
parser.add_argument("--discovery-budget-seconds", type=float, required=True)
parser.add_argument("--pretty", action="store_true")
parser.add_argument("--progress", action="store_true")
args = parser.parse_args()

def _handle_term(_signum, _frame):
    raise SystemExit(124)


signal.signal(signal.SIGTERM, _handle_term)
if args.progress:
    print("[progress] Discovering source 1/1: Slow Source (mode=html)", file=sys.stderr, flush=True)
time.sleep(5)
"""


def _slow_codex_exit_zero_on_term_script() -> str:
    # A single process handles TERM immediately; a shell waiting on `sleep`
    # defers its trap and leaves the child's output pipe open for 30 seconds.
    return """#!/usr/bin/env python3
import signal
import sys
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
sys.stdin.read()
print("codex emitted one line", flush=True)
signal.pause()
"""


def _idle_codex_script() -> str:
    return _slow_codex_exit_zero_on_term_script()


def test_run_track_uses_caffeinate_and_logs_phase_markers(tmp_job_agent_root: Path, repo_root: Path, run_cmd) -> None:
    _bootstrap_runner_root(tmp_job_agent_root, _successful_discovery_script())
    _write_fake_caffeinate(tmp_job_agent_root)

    env = os.environ | {
        "JOB_AGENT_ROOT": str(tmp_job_agent_root),
        "JOB_AGENT_TODAY": "2030-01-15",
        "JOB_AGENT_BIN": str(tmp_job_agent_root / "fake_codex.sh"),
        "PATH": f"{tmp_job_agent_root / 'bin'}:{os.environ['PATH']}",
    }

    result = run_cmd(
        "bash",
        str(repo_root / "scripts" / "run_track.sh"),
        "--track",
        "demo",
        "--timeout-secs",
        "120",
        "--discovery-timeout-secs",
        "30",
        env=env,
        cwd=repo_root,
    )

    assert result.returncode == 0, result.stderr

    log_text = (tmp_job_agent_root / "logs" / "demo-2030-01-15.log").read_text()
    assert "Re-executing demo run under caffeinate" in log_text
    assert "Wake prevention active via caffeinate" in log_text
    assert "Discovery phase started" in log_text
    assert "Discovery phase finished successfully" in log_text
    assert "Wrote discovery artifact" in log_text
    assert "Codex phase started" in log_text
    assert "Codex phase finished successfully" in log_text
    args = (tmp_job_agent_root / "codex-args.txt").read_text().splitlines()
    assert args[args.index("-m") + 1] == "gpt-6.2-sol"
    assert args[args.index("-c") + 1] == 'model_reasoning_effort="medium"'
    assert "gpt-6.2-sol (tier=workhorse-latest, reasoning effort=medium)" in log_text
    assert "Source state update finished successfully" in log_text
    assert "Markdown digest rendered successfully" in log_text
    assert "Seen jobs updated successfully" in log_text
    assert "Ranked overview rebuilt successfully" in log_text
    assert (tmp_job_agent_root / "render-digest-ran.txt").read_text() == "demo 2030-01-15\n"
    assert (tmp_job_agent_root / "seen-jobs-ran.txt").read_text() == "demo 2030-01-15\n"
    assert (tmp_job_agent_root / "ranked-overview-ran.txt").read_text() == "demo\n"
    assert "No delivery targets requested; leaving local artifacts only" in log_text
    assert "Delivery phase started" not in log_text
    assert "Finished demo daily run" in log_text
    assert not (tmp_job_agent_root / "sync.log").exists()
    assert not (tmp_job_agent_root / "email.log").exists()
    assert json.loads((tmp_job_agent_root / "tracks/demo/source_state.json").read_text())["sources"]["example_source"]["last_checked"] == "2030-01-15"

    caffeinate_args = (tmp_job_agent_root / "caffeinate-args.txt").read_text()
    assert "-dimsu" in caffeinate_args
    assert "--discovery-timeout-secs" in caffeinate_args
    assert "--delivery" not in caffeinate_args


def test_run_track_loads_runtime_config_from_env_file_for_manual_invocation(
    tmp_job_agent_root: Path, repo_root: Path, run_cmd
) -> None:
    _bootstrap_runner_root(tmp_job_agent_root, _successful_discovery_script())
    _write_fake_caffeinate(tmp_job_agent_root)
    env_file = tmp_job_agent_root / ".env.local"
    env_file.write_text(
        "\n".join(
            [
                f"export JOB_AGENT_ROOT={bash_quote(tmp_job_agent_root)}",
                "export JOB_AGENT_PROVIDER=codex",
                f"export JOB_AGENT_BIN={bash_quote(tmp_job_agent_root / 'fake_codex.sh')}",
                "export JOB_AGENT_CODEX_SCHEDULED_MODEL=custom-scheduled-model",
                "export JOB_AGENT_SCHEDULED_TIER=frontier-latest",
                "export JOB_AGENT_CODEX_SCHEDULED_REASONING_EFFORT=low",
                "",
            ]
        )
    )

    env = os.environ | {
        "JOB_AGENT_ENV_FILE": str(env_file),
        "JOB_AGENT_TODAY": "2030-01-15",
        "PATH": f"{tmp_job_agent_root / 'bin'}:{os.environ['PATH']}",
    }

    result = run_cmd(
        "bash",
        str(repo_root / "scripts" / "run_track.sh"),
        "--track",
        "demo",
        "--timeout-secs",
        "120",
        "--discovery-timeout-secs",
        "30",
        env=env,
        cwd=repo_root,
    )

    assert result.returncode == 0, result.stderr
    assert (tmp_job_agent_root / "codex-prompt.txt").exists()
    log_text = (tmp_job_agent_root / "logs" / "demo-2030-01-15.log").read_text()
    assert "Using Codex provider via" in log_text
    args = (tmp_job_agent_root / "codex-args.txt").read_text().splitlines()
    assert args[args.index("-m") + 1] == "custom-scheduled-model"
    assert args[args.index("-c") + 1] == 'model_reasoning_effort="low"'
    assert "custom-scheduled-model (tier=explicit override, reasoning effort=low)" in log_text


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("JOB_AGENT_CODEX_SCHEDULED_MODEL", ""),
        ("JOB_AGENT_CODEX_SCHEDULED_MODEL", "bad model"),
        ("JOB_AGENT_CODEX_SCHEDULED_REASONING_EFFORT", ""),
        ("JOB_AGENT_CODEX_SCHEDULED_REASONING_EFFORT", "invalid"),
        ("JOB_AGENT_SCHEDULED_TIER", "economical"),
    ],
    ids=["empty-model", "malformed-model", "empty-reasoning", "invalid-reasoning", "invalid-tier"],
)
def test_run_track_rejects_invalid_codex_policy_before_discovery(
    tmp_job_agent_root: Path, repo_root: Path, run_cmd, key: str, value: str
) -> None:
    _bootstrap_runner_root(tmp_job_agent_root, _successful_discovery_script())
    env = os.environ | {
        "JOB_AGENT_ROOT": str(tmp_job_agent_root),
        "JOB_AGENT_TODAY": "2030-01-15",
        "JOB_AGENT_PROVIDER": "codex",
        "JOB_AGENT_BIN": str(tmp_job_agent_root / "fake_codex.sh"),
        key: value,
    }

    result = run_cmd(
        "bash", str(repo_root / "scripts" / "run_track.sh"), "--track", "demo", env=env, cwd=repo_root
    )

    assert result.returncode == 2
    log_text = (tmp_job_agent_root / "logs" / "demo-2030-01-15.log").read_text()
    assert key in log_text
    assert "Discovery phase started" not in log_text
    assert not (tmp_job_agent_root / "codex-args.txt").exists()


def test_run_track_surfaces_an_unsupported_model_without_retry(tmp_job_agent_root, repo_root, run_cmd):
    _bootstrap_runner_root(tmp_job_agent_root, _successful_discovery_script())
    _write_executable(
        tmp_job_agent_root / "fake_codex.sh",
        '#!/bin/bash\necho "Unsupported model: unavailable-model" >&2\nexit 42\n',
    )
    env = os.environ | {
        "JOB_AGENT_ROOT": str(tmp_job_agent_root),
        "JOB_AGENT_TODAY": "2030-01-15",
        "JOB_AGENT_BIN": str(tmp_job_agent_root / "fake_codex.sh"),
        "JOB_AGENT_CODEX_SCHEDULED_MODEL": "unavailable-model",
    }
    result = run_cmd(
        "bash", str(repo_root / "scripts" / "run_track.sh"), "--track", "demo", env=env, cwd=repo_root
    )

    assert result.returncode == 42
    log_text = (tmp_job_agent_root / "logs" / "demo-2030-01-15.log").read_text()
    assert log_text.count("Unsupported model: unavailable-model") == 1


def test_run_track_logseq_delivery_runs_sync_and_preserves_caffeinate_args(tmp_job_agent_root: Path, repo_root: Path, run_cmd) -> None:
    _bootstrap_runner_root(tmp_job_agent_root, _successful_discovery_script())
    _write_fake_caffeinate(tmp_job_agent_root)

    env = os.environ | {
        "JOB_AGENT_ROOT": str(tmp_job_agent_root),
        "JOB_AGENT_TODAY": "2030-01-15",
        "JOB_AGENT_BIN": str(tmp_job_agent_root / "fake_codex.sh"),
        "PATH": f"{tmp_job_agent_root / 'bin'}:{os.environ['PATH']}",
    }

    result = run_cmd(
        "bash",
        str(repo_root / "scripts" / "run_track.sh"),
        "--track",
        "demo",
        "--delivery",
        "logseq",
        "--timeout-secs",
        "120",
        "--discovery-timeout-secs",
        "30",
        env=env,
        cwd=repo_root,
    )

    assert result.returncode == 0, result.stderr

    log_text = (tmp_job_agent_root / "logs" / "demo-2030-01-15.log").read_text()
    assert "Delivery phase started: logseq" in log_text
    assert "Delivery phase finished successfully: logseq" in log_text
    assert "No delivery targets requested" not in log_text
    assert (tmp_job_agent_root / "sync.log").read_text() == "sync --track demo\n"

    caffeinate_args = (tmp_job_agent_root / "caffeinate-args.txt").read_text()
    assert "--delivery" in caffeinate_args
    assert "logseq" in caffeinate_args


def test_run_track_email_delivery_invokes_email_sender(tmp_job_agent_root: Path, repo_root: Path, run_cmd) -> None:
    _bootstrap_runner_root(tmp_job_agent_root, _successful_discovery_script())
    _write_fake_caffeinate(tmp_job_agent_root)

    env = os.environ | {
        "JOB_AGENT_ROOT": str(tmp_job_agent_root),
        "JOB_AGENT_TODAY": "2030-01-15",
        "JOB_AGENT_BIN": str(tmp_job_agent_root / "fake_codex.sh"),
        "PATH": f"{tmp_job_agent_root / 'bin'}:{os.environ['PATH']}",
    }

    result = run_cmd(
        "bash",
        str(repo_root / "scripts" / "run_track.sh"),
        "--track",
        "demo",
        "--delivery",
        "email",
        "--timeout-secs",
        "120",
        "--discovery-timeout-secs",
        "30",
        env=env,
        cwd=repo_root,
    )

    assert result.returncode == 0, result.stderr

    log_text = (tmp_job_agent_root / "logs" / "demo-2030-01-15.log").read_text()
    assert "Delivery phase started: email" in log_text
    assert "Delivery phase finished successfully: email" in log_text
    assert (tmp_job_agent_root / "email.log").read_text() == "email --track demo --date 2030-01-15\n"
    assert not (tmp_job_agent_root / "sync.log").exists()


def test_run_track_telegram_delivery_invokes_telegram_sender(tmp_job_agent_root: Path, repo_root: Path, run_cmd) -> None:
    _bootstrap_runner_root(tmp_job_agent_root, _successful_discovery_script())
    _write_fake_caffeinate(tmp_job_agent_root)

    env = os.environ | {
        "JOB_AGENT_ROOT": str(tmp_job_agent_root),
        "JOB_AGENT_TODAY": "2030-01-15",
        "JOB_AGENT_BIN": str(tmp_job_agent_root / "fake_codex.sh"),
        "PATH": f"{tmp_job_agent_root / 'bin'}:{os.environ['PATH']}",
    }

    result = run_cmd(
        "bash",
        str(repo_root / "scripts" / "run_track.sh"),
        "--track",
        "demo",
        "--delivery",
        "telegram",
        "--timeout-secs",
        "120",
        "--discovery-timeout-secs",
        "30",
        env=env,
        cwd=repo_root,
    )

    assert result.returncode == 0, result.stderr

    log_text = (tmp_job_agent_root / "logs" / "demo-2030-01-15.log").read_text()
    assert "Delivery phase started: telegram" in log_text
    assert "Delivery phase finished successfully: telegram" in log_text
    assert (tmp_job_agent_root / "telegram.log").read_text() == "telegram --track demo --date 2030-01-15\n"
    assert not (tmp_job_agent_root / "email.log").exists()


def test_run_track_email_delivery_loads_external_secrets_file(
    tmp_job_agent_root: Path, repo_root: Path, run_cmd
) -> None:
    _bootstrap_runner_root(tmp_job_agent_root, _successful_discovery_script())
    _write_fake_caffeinate(tmp_job_agent_root)
    env_file = tmp_job_agent_root / ".env.local"
    secrets_file = tmp_job_agent_root.parent / "jobwatch.secrets.sh"

    _write_executable(
        tmp_job_agent_root / "scripts" / "send_digest_email.py",
        f"""#!/usr/bin/env python3
from __future__ import annotations

import os
import time
import sys
from pathlib import Path

sys.path.insert(0, {str(repo_root / "scripts")!r})

from runtime_env import apply_runtime_env


apply_runtime_env(load_secrets=True)

root = Path(os.environ["JOB_AGENT_ROOT"])
(root / "email-env.log").write_text(
    "|".join(
        [
            os.environ.get("JOB_AGENT_SMTP_HOST", ""),
            os.environ.get("JOB_AGENT_SMTP_USERNAME", ""),
            os.environ.get("JOB_AGENT_SMTP_PASSWORD", ""),
            os.environ.get("JOB_AGENT_RUNTIME_SECRETS_FILE_LOADED", ""),
        ]
    )
    + "\\n"
)
""",
    )
    env_file.write_text(
        "\n".join(
            [
                f"export JOB_AGENT_ROOT={bash_quote(tmp_job_agent_root)}",
                "export JOB_AGENT_PROVIDER=codex",
                f"export JOB_AGENT_BIN={bash_quote(tmp_job_agent_root / 'fake_codex.sh')}",
                f"export JOB_AGENT_SECRETS_FILE={bash_quote(secrets_file)}",
                "export JOB_AGENT_SMTP_HOST=smtp.example.com",
                "export JOB_AGENT_SMTP_FROM=jobs@example.com",
                "export JOB_AGENT_SMTP_TO=me@example.com",
                "export JOB_AGENT_SMTP_USERNAME=smtp-user",
                "",
            ]
        )
    )
    secrets_file.write_text("export JOB_AGENT_SMTP_PASSWORD=secret\n")

    env = os.environ | {
        "JOB_AGENT_ENV_FILE": str(env_file),
        "JOB_AGENT_TODAY": "2030-01-15",
        "PATH": f"{tmp_job_agent_root / 'bin'}:{os.environ['PATH']}",
    }

    result = run_cmd(
        "bash",
        str(repo_root / "scripts" / "run_track.sh"),
        "--track",
        "demo",
        "--delivery",
        "email",
        "--timeout-secs",
        "120",
        "--discovery-timeout-secs",
        "30",
        env=env,
        cwd=repo_root,
    )

    assert result.returncode == 0, result.stderr
    assert (tmp_job_agent_root / "email-env.log").read_text().strip() == "smtp.example.com|smtp-user|secret|1"


def test_run_track_email_delivery_rejects_missing_external_secrets_file(
    tmp_job_agent_root: Path, repo_root: Path, run_cmd
) -> None:
    _bootstrap_runner_root(tmp_job_agent_root, _successful_discovery_script())
    _write_fake_caffeinate(tmp_job_agent_root)
    env_file = tmp_job_agent_root / ".env.local"
    secrets_file = tmp_job_agent_root.parent / "missing.secrets.sh"
    env_file.write_text(
        "\n".join(
            [
                f"export JOB_AGENT_ROOT={bash_quote(tmp_job_agent_root)}",
                "export JOB_AGENT_PROVIDER=codex",
                f"export JOB_AGENT_BIN={bash_quote(tmp_job_agent_root / 'fake_codex.sh')}",
                f"export JOB_AGENT_SECRETS_FILE={bash_quote(secrets_file)}",
                "",
            ]
        )
    )

    env = os.environ | {
        "JOB_AGENT_ENV_FILE": str(env_file),
        "JOB_AGENT_TODAY": "2030-01-15",
        "PATH": f"{tmp_job_agent_root / 'bin'}:{os.environ['PATH']}",
    }

    result = run_cmd(
        "bash",
        str(repo_root / "scripts" / "run_track.sh"),
        "--track",
        "demo",
        "--delivery",
        "email",
        "--timeout-secs",
        "120",
        "--discovery-timeout-secs",
        "30",
        env=env,
        cwd=repo_root,
    )

    assert result.returncode == 1
    assert f"JOB_AGENT_SECRETS_FILE does not exist: {secrets_file}" in result.stderr


def test_run_track_telegram_delivery_rejects_missing_external_secrets_file(
    tmp_job_agent_root: Path, repo_root: Path, run_cmd
) -> None:
    _bootstrap_runner_root(tmp_job_agent_root, _successful_discovery_script())
    _write_fake_caffeinate(tmp_job_agent_root)
    env_file = tmp_job_agent_root / ".env.local"
    secrets_file = tmp_job_agent_root.parent / "missing.secrets.sh"
    env_file.write_text(
        "\n".join(
            [
                f"export JOB_AGENT_ROOT={bash_quote(tmp_job_agent_root)}",
                "export JOB_AGENT_PROVIDER=codex",
                f"export JOB_AGENT_BIN={bash_quote(tmp_job_agent_root / 'fake_codex.sh')}",
                f"export JOB_AGENT_SECRETS_FILE={bash_quote(secrets_file)}",
                "export JOB_AGENT_TELEGRAM_CHAT_ID=123456789",
                "",
            ]
        )
    )

    env = os.environ | {
        "JOB_AGENT_ENV_FILE": str(env_file),
        "JOB_AGENT_TODAY": "2030-01-15",
        "PATH": f"{tmp_job_agent_root / 'bin'}:{os.environ['PATH']}",
    }

    result = run_cmd(
        "bash",
        str(repo_root / "scripts" / "run_track.sh"),
        "--track",
        "demo",
        "--delivery",
        "telegram",
        "--timeout-secs",
        "120",
        "--discovery-timeout-secs",
        "30",
        env=env,
        cwd=repo_root,
    )

    assert result.returncode == 1
    assert f"JOB_AGENT_SECRETS_FILE does not exist: {secrets_file}" in result.stderr


def test_run_track_runs_multiple_deliveries_in_cli_order(tmp_job_agent_root: Path, repo_root: Path, run_cmd) -> None:
    _bootstrap_runner_root(tmp_job_agent_root, _successful_discovery_script())
    _write_fake_caffeinate(tmp_job_agent_root)

    env = os.environ | {
        "JOB_AGENT_ROOT": str(tmp_job_agent_root),
        "JOB_AGENT_TODAY": "2030-01-15",
        "JOB_AGENT_BIN": str(tmp_job_agent_root / "fake_codex.sh"),
        "PATH": f"{tmp_job_agent_root / 'bin'}:{os.environ['PATH']}",
    }

    result = run_cmd(
        "bash",
        str(repo_root / "scripts" / "run_track.sh"),
        "--track",
        "demo",
        "--delivery",
        "email",
        "--delivery",
        "logseq",
        "--timeout-secs",
        "120",
        "--discovery-timeout-secs",
        "30",
        env=env,
        cwd=repo_root,
    )

    assert result.returncode == 0, result.stderr

    log_text = (tmp_job_agent_root / "logs" / "demo-2030-01-15.log").read_text()
    assert log_text.index("Delivery phase started: email") < log_text.index("Delivery phase started: logseq")
    assert (tmp_job_agent_root / "email.log").exists()
    assert (tmp_job_agent_root / "sync.log").exists()


def test_run_track_rejects_unknown_delivery(tmp_job_agent_root: Path, repo_root: Path, run_cmd) -> None:
    result = run_cmd(
        "bash",
        str(repo_root / "scripts" / "run_track.sh"),
        "--track",
        "demo",
        "--delivery",
        "slack",
        env=os.environ | {"JOB_AGENT_ROOT": str(tmp_job_agent_root)},
        cwd=repo_root,
    )

    assert result.returncode == 2
    assert "Usage:" in result.stderr


def test_run_track_fails_when_requested_delivery_fails(tmp_job_agent_root: Path, repo_root: Path, run_cmd) -> None:
    _bootstrap_runner_root(tmp_job_agent_root, _successful_discovery_script())
    _write_fake_caffeinate(tmp_job_agent_root)

    env = os.environ | {
        "JOB_AGENT_ROOT": str(tmp_job_agent_root),
        "JOB_AGENT_TODAY": "2030-01-15",
        "JOB_AGENT_BIN": str(tmp_job_agent_root / "fake_codex.sh"),
        "JOB_AGENT_FAKE_EMAIL_STATUS": "17",
        "PATH": f"{tmp_job_agent_root / 'bin'}:{os.environ['PATH']}",
    }

    result = run_cmd(
        "bash",
        str(repo_root / "scripts" / "run_track.sh"),
        "--track",
        "demo",
        "--delivery",
        "email",
        "--timeout-secs",
        "120",
        "--discovery-timeout-secs",
        "30",
        env=env,
        cwd=repo_root,
    )

    assert result.returncode == 17, result.stderr

    log_text = (tmp_job_agent_root / "logs" / "demo-2030-01-15.log").read_text()
    assert "Codex phase finished successfully" in log_text
    assert "Delivery phase started: email" in log_text
    assert "Delivery phase failed: email status 17" in log_text
    assert "Finished demo daily run" not in log_text


def test_run_track_sends_failure_alert_when_agent_fails_with_email_delivery(
    tmp_job_agent_root: Path, repo_root: Path, run_cmd
) -> None:
    _bootstrap_runner_root(tmp_job_agent_root, _successful_discovery_script())
    log_path = tmp_job_agent_root / "logs" / "demo-2030-01-15.log"
    log_path.write_text("[2030-01-15 08:00:00] earlier attempt that failed differently\n")
    _write_fake_caffeinate(tmp_job_agent_root)
    _write_executable(
        tmp_job_agent_root / "failing_agent.sh",
        "#!/bin/bash\ncat >/dev/null\necho 'API Error: 401 OAuth access token has expired.'\nexit 1\n",
    )

    env = os.environ | {
        "JOB_AGENT_ROOT": str(tmp_job_agent_root),
        "JOB_AGENT_TODAY": "2030-01-15",
        "JOB_AGENT_BIN": str(tmp_job_agent_root / "failing_agent.sh"),
        "PATH": f"{tmp_job_agent_root / 'bin'}:{os.environ['PATH']}",
    }

    result = run_cmd(
        "bash",
        str(repo_root / "scripts" / "run_track.sh"),
        "--track",
        "demo",
        "--delivery",
        "email",
        "--timeout-secs",
        "120",
        "--discovery-timeout-secs",
        "30",
        env=env,
        cwd=repo_root,
    )

    assert result.returncode == 1, result.stderr

    log_text = log_path.read_text()
    assert "Codex exited with status 1" in log_text
    assert "Sent failure alert email" in log_text
    assert not (tmp_job_agent_root / "email.log").exists()
    alert_call = (tmp_job_agent_root / "alert.log").read_text()
    prefix = f"alert --track demo --date 2030-01-15 --status 1 --log-file {log_path} --log-offset "
    assert alert_call.startswith(prefix)
    attempt_log = log_path.read_bytes()[int(alert_call.removeprefix(prefix)) :].decode()
    assert "earlier attempt" not in attempt_log
    assert "Codex exited with status 1" in attempt_log


def test_run_track_gives_up_on_a_hung_failure_alert_and_keeps_the_run_status(
    tmp_job_agent_root: Path, repo_root: Path, run_cmd
) -> None:
    _bootstrap_runner_root(tmp_job_agent_root, _successful_discovery_script())
    _write_fake_caffeinate(tmp_job_agent_root)
    _write_executable(tmp_job_agent_root / "failing_agent.sh", "#!/bin/bash\ncat >/dev/null\nexit 1\n")
    # Stands in for an SMTP server that accepts the connection and never answers.
    _write_executable(
        tmp_job_agent_root / "scripts" / "send_run_failure_alert.py",
        "#!/usr/bin/env python3\nimport time\ntime.sleep(60)\n",
    )

    env = os.environ | {
        "JOB_AGENT_ROOT": str(tmp_job_agent_root),
        "JOB_AGENT_TODAY": "2030-01-15",
        "JOB_AGENT_BIN": str(tmp_job_agent_root / "failing_agent.sh"),
        "JOB_AGENT_ALERT_TIMEOUT_SECS": "1",
        "PATH": f"{tmp_job_agent_root / 'bin'}:{os.environ['PATH']}",
    }

    started = time.monotonic()
    result = run_cmd(
        "bash",
        str(repo_root / "scripts" / "run_track.sh"),
        "--track",
        "demo",
        "--delivery",
        "email",
        "--timeout-secs",
        "120",
        "--discovery-timeout-secs",
        "30",
        env=env,
        cwd=repo_root,
    )

    assert result.returncode == 1, result.stderr
    assert time.monotonic() - started < 30
    log_text = (tmp_job_agent_root / "logs" / "demo-2030-01-15.log").read_text()
    assert "Failure alert email could not be sent: timed out after 1s" in log_text
    assert "Sent failure alert email" not in log_text


def test_run_track_stops_the_alert_credential_helper_on_timeout(
    tmp_job_agent_root: Path, repo_root: Path, run_cmd
) -> None:
    _bootstrap_runner_root(tmp_job_agent_root, _successful_discovery_script())
    _write_fake_caffeinate(tmp_job_agent_root)
    _write_executable(tmp_job_agent_root / "failing_agent.sh", "#!/bin/bash\ncat >/dev/null\nexit 7\n")
    helper_pid_file = tmp_job_agent_root / "helper.pid"
    # Stands in for a JOB_AGENT_SMTP_PASSWORD_CMD that hangs: the sender waits on it.
    _write_executable(
        tmp_job_agent_root / "scripts" / "send_run_failure_alert.py",
        "#!/usr/bin/env python3\n"
        "import subprocess\n"
        "helper = subprocess.Popen(['sleep', '60'])\n"
        f"open({str(helper_pid_file)!r}, 'w').write(str(helper.pid))\n"
        "helper.wait()\n",
    )

    env = os.environ | {
        "JOB_AGENT_ROOT": str(tmp_job_agent_root),
        "JOB_AGENT_TODAY": "2030-01-15",
        "JOB_AGENT_BIN": str(tmp_job_agent_root / "failing_agent.sh"),
        "JOB_AGENT_ALERT_TIMEOUT_SECS": "1",
        "PATH": f"{tmp_job_agent_root / 'bin'}:{os.environ['PATH']}",
    }

    result = run_cmd(
        "bash",
        str(repo_root / "scripts" / "run_track.sh"),
        "--track",
        "demo",
        "--delivery",
        "email",
        "--timeout-secs",
        "120",
        "--discovery-timeout-secs",
        "30",
        env=env,
        cwd=repo_root,
    )

    assert result.returncode == 7, result.stderr
    log_text = (tmp_job_agent_root / "logs" / "demo-2030-01-15.log").read_text()
    assert "Failure alert email could not be sent: timed out after 1s" in log_text
    helper_pid = int(helper_pid_file.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(helper_pid, 0)


def test_run_track_resolves_codex_from_path(tmp_job_agent_root: Path, repo_root: Path, run_cmd) -> None:
    _bootstrap_runner_root(tmp_job_agent_root, _successful_discovery_script())
    _write_fake_caffeinate(tmp_job_agent_root)
    _write_path_codex(tmp_job_agent_root)

    env = os.environ | {
        "JOB_AGENT_ROOT": str(tmp_job_agent_root),
        "JOB_AGENT_TODAY": "2030-01-15",
        "PATH": f"{tmp_job_agent_root / 'bin'}:{os.environ['PATH']}",
    }

    result = run_cmd(
        "bash",
        str(repo_root / "scripts" / "run_track.sh"),
        "--track",
        "demo",
        "--timeout-secs",
        "120",
        "--discovery-timeout-secs",
        "30",
        env=env,
        cwd=repo_root,
    )

    assert result.returncode == 0, result.stderr
    assert (tmp_job_agent_root / "codex-prompt.txt").exists()


@pytest.mark.parametrize(
    ("overrides", "model", "tier", "effort"),
    [
        pytest.param({}, "sonnet", "workhorse-latest", "medium", id="defaults"),
        pytest.param(
            {"ANTHROPIC_MODEL": "", "JOB_AGENT_SCHEDULED_TIER": "cheapo-latest"},
            "haiku", "cheapo-latest", "medium", id="empty-native-model",
        ),
        pytest.param(
            {"CLAUDE_CODE_EFFORT_LEVEL": "", "JOB_AGENT_CLAUDE_SCHEDULED_REASONING_EFFORT": "low"},
            "sonnet", "workhorse-latest", "low", id="empty-native-effort",
        ),
        pytest.param(
            {"ANTHROPIC_MODEL": "claude-haiku-4-5@20251001"},
            "claude-haiku-4-5@20251001", "explicit override", "medium", id="google-cloud-model",
        ),
    ],
)
def test_run_track_invokes_claude_provider_with_same_prompt(
    tmp_job_agent_root: Path, repo_root: Path, run_cmd, overrides: dict[str, str],
    model: str, tier: str, effort: str,
) -> None:
    _bootstrap_runner_root(tmp_job_agent_root, _successful_discovery_script())
    _write_fake_caffeinate(tmp_job_agent_root)

    env = os.environ | {
        "JOB_AGENT_ROOT": str(tmp_job_agent_root),
        "JOB_AGENT_TODAY": "2030-01-15",
        "JOB_AGENT_PROVIDER": "claude",
        "JOB_AGENT_BIN": str(tmp_job_agent_root / "fake_claude.sh"),
        "PATH": f"{tmp_job_agent_root / 'bin'}:{os.environ['PATH']}",
        **overrides,
    }

    result = run_cmd(
        "bash",
        str(repo_root / "scripts" / "run_track.sh"),
        "--track",
        "demo",
        "--timeout-secs",
        "120",
        "--discovery-timeout-secs",
        "30",
        env=env,
        cwd=repo_root,
    )

    log_text = (tmp_job_agent_root / "logs" / "demo-2030-01-15.log").read_text()
    assert result.returncode == 0, log_text
    args_text = (tmp_job_agent_root / "claude-args.txt").read_text()
    args = args_text.splitlines()
    prompt_text = (tmp_job_agent_root / "claude-prompt.txt").read_text()

    assert "-p" in args_text
    assert "--output-format" in args_text
    assert "stream-json" in args_text
    assert "--verbose" in args_text
    assert "--allowedTools" in args_text
    assert args[args.index("--model") + 1] == model
    assert args[args.index("--effort") + 1] == effort
    assert (tmp_job_agent_root / "claude-cwd.txt").read_text().strip() == str(tmp_job_agent_root)
    assert "Run today's demo workflow from the repository root in mode: track_run." in prompt_text
    assert "Discovery exited successfully, but no prepared review is available." in prompt_text
    assert "./artifacts/discovery/demo/2030-01-15.json" in prompt_text
    assert "./artifacts/digests/demo/2030-01-15.json" in prompt_text
    assert "Claude phase started" in log_text
    assert f"{model} (tier={tier}, reasoning effort={effort})" in log_text
    assert "Claude phase finished successfully" in log_text


def test_run_track_uses_configured_gemini_tier_with_empty_native_model(
    tmp_job_agent_root: Path, repo_root: Path, run_cmd
) -> None:
    _bootstrap_runner_root(tmp_job_agent_root, _successful_discovery_script())
    _write_fake_caffeinate(tmp_job_agent_root)

    env = os.environ | {
        "JOB_AGENT_ROOT": str(tmp_job_agent_root),
        "JOB_AGENT_TODAY": "2030-01-15",
        "JOB_AGENT_PROVIDER": "gemini",
        "JOB_AGENT_SCHEDULED_TIER": "cheapo-latest",
        "GEMINI_MODEL": "",
        "JOB_AGENT_BIN": str(tmp_job_agent_root / "fake_gemini.sh"),
        "PATH": f"{tmp_job_agent_root / 'bin'}:{os.environ['PATH']}",
    }

    result = run_cmd(
        "bash",
        str(repo_root / "scripts" / "run_track.sh"),
        "--track",
        "demo",
        "--timeout-secs",
        "120",
        "--discovery-timeout-secs",
        "30",
        env=env,
        cwd=repo_root,
    )

    assert result.returncode == 0, result.stderr
    args_text = (tmp_job_agent_root / "gemini-args.txt").read_text()
    args = args_text.splitlines()
    prompt_text = (tmp_job_agent_root / "gemini-prompt.txt").read_text()
    log_text = (tmp_job_agent_root / "logs" / "demo-2030-01-15.log").read_text()

    assert "--skip-trust" in args_text
    assert "--output-format" in args_text
    assert "stream-json" in args_text
    assert "--approval-mode" in args_text
    assert "yolo" in args_text
    assert args[args.index("--model") + 1] == "flash-lite"
    assert (tmp_job_agent_root / "gemini-sandbox.txt").read_text() == "false\n"
    assert (tmp_job_agent_root / "gemini-cwd.txt").read_text().strip() == str(tmp_job_agent_root)
    assert "Run today's demo workflow from the repository root in mode: track_run." in prompt_text
    assert "Discovery exited successfully, but no prepared review is available." in prompt_text
    assert "./artifacts/discovery/demo/2030-01-15.json" in prompt_text
    assert "./artifacts/digests/demo/2030-01-15.json" in prompt_text
    assert "Gemini phase started" in log_text
    assert "flash-lite (tier=cheapo-latest, reasoning effort=provider-managed)" in log_text
    assert "Gemini phase finished successfully" in log_text


def test_run_track_prefers_repo_venv_python_for_discovery(tmp_job_agent_root: Path, repo_root: Path, run_cmd) -> None:
    _bootstrap_runner_root(tmp_job_agent_root, _successful_discovery_script())
    _write_fake_caffeinate(tmp_job_agent_root)
    _write_executable(
        tmp_job_agent_root / ".venv" / "bin" / "python",
        """#!/bin/bash
set -euo pipefail
ROOT="${JOB_AGENT_ROOT:?missing JOB_AGENT_ROOT}"
printf '%s\n' "$0 $*" > "$ROOT/python-invoked.txt"
exec python3 "$@"
""",
    )

    env = os.environ | {
        "JOB_AGENT_ROOT": str(tmp_job_agent_root),
        "JOB_AGENT_TODAY": "2030-01-15",
        "JOB_AGENT_BIN": str(tmp_job_agent_root / "fake_codex.sh"),
        "PATH": f"{tmp_job_agent_root / 'bin'}:{os.environ['PATH']}",
    }

    result = run_cmd(
        "bash",
        str(repo_root / "scripts" / "run_track.sh"),
        "--track",
        "demo",
        "--timeout-secs",
        "120",
        "--discovery-timeout-secs",
        "30",
        env=env,
        cwd=repo_root,
    )

    assert result.returncode == 0, result.stderr
    assert str(tmp_job_agent_root / ".venv" / "bin" / "python") in (tmp_job_agent_root / "python-invoked.txt").read_text().strip()
    log_text = (tmp_job_agent_root / "logs" / "demo-2030-01-15.log").read_text()
    assert f"Using discovery Python interpreter: {tmp_job_agent_root / '.venv' / 'bin' / 'python'}" in log_text


def test_run_track_canonicalizes_codex_bin_on_linux(tmp_job_agent_root: Path, repo_root: Path, run_cmd) -> None:
    _bootstrap_runner_root(tmp_job_agent_root, _successful_discovery_script())
    _write_fake_caffeinate(tmp_job_agent_root)
    canonical_codex = tmp_job_agent_root / "tools" / "codex" / "bin" / "codex.js"
    _write_executable(
        canonical_codex,
        """#!/bin/bash
set -euo pipefail
ROOT="${JOB_AGENT_ROOT:?missing JOB_AGENT_ROOT}"
printf '%s\\n' "$0" > "$ROOT/codex-invoked-as.txt"
exec "$ROOT/fake_codex.sh" "$@"
""",
    )
    symlink_codex = tmp_job_agent_root / "bin" / "codex"
    _write_symlink_codex(tmp_job_agent_root, canonical_codex)

    env = os.environ | {
        "JOB_AGENT_ROOT": str(tmp_job_agent_root),
        "JOB_AGENT_TODAY": "2030-01-15",
        "JOB_AGENT_PLATFORM": "Linux",
        "JOB_AGENT_BIN": str(symlink_codex),
        "PATH": f"{tmp_job_agent_root / 'bin'}:{os.environ['PATH']}",
    }

    result = run_cmd(
        "bash",
        str(repo_root / "scripts" / "run_track.sh"),
        "--track",
        "demo",
        "--timeout-secs",
        "120",
        "--discovery-timeout-secs",
        "30",
        env=env,
        cwd=repo_root,
    )

    assert result.returncode == 0, result.stderr
    assert (tmp_job_agent_root / "codex-invoked-as.txt").read_text().strip() == str(canonical_codex)


def test_run_track_keeps_codex_bin_path_on_non_linux(tmp_job_agent_root: Path, repo_root: Path, run_cmd) -> None:
    _bootstrap_runner_root(tmp_job_agent_root, _successful_discovery_script())
    _write_fake_caffeinate(tmp_job_agent_root)
    canonical_codex = tmp_job_agent_root / "tools" / "codex" / "bin" / "codex.js"
    _write_executable(
        canonical_codex,
        """#!/bin/bash
set -euo pipefail
ROOT="${JOB_AGENT_ROOT:?missing JOB_AGENT_ROOT}"
printf '%s\\n' "$0" > "$ROOT/codex-invoked-as.txt"
exec "$ROOT/fake_codex.sh" "$@"
""",
    )
    symlink_codex = tmp_job_agent_root / "bin" / "codex"
    _write_symlink_codex(tmp_job_agent_root, canonical_codex)

    env = os.environ | {
        "JOB_AGENT_ROOT": str(tmp_job_agent_root),
        "JOB_AGENT_TODAY": "2030-01-15",
        "JOB_AGENT_PLATFORM": "Darwin",
        "JOB_AGENT_BIN": str(symlink_codex),
        "PATH": f"{tmp_job_agent_root / 'bin'}:{os.environ['PATH']}",
    }

    result = run_cmd(
        "bash",
        str(repo_root / "scripts" / "run_track.sh"),
        "--track",
        "demo",
        "--timeout-secs",
        "120",
        "--discovery-timeout-secs",
        "30",
        env=env,
        cwd=repo_root,
    )

    assert result.returncode == 0, result.stderr
    assert (tmp_job_agent_root / "codex-invoked-as.txt").read_text().strip() == str(symlink_codex)


def test_run_track_times_out_discovery_and_continues_to_codex_fallback(
    tmp_job_agent_root: Path, repo_root: Path, run_cmd
) -> None:
    _bootstrap_runner_root(tmp_job_agent_root, _slow_discovery_script())
    _write_fake_caffeinate(tmp_job_agent_root)
    _write_executable(tmp_job_agent_root / "scripts/source_health.py",
                      "from pathlib import Path\nPath(__file__).with_suffix('.called').touch()\n")

    env = os.environ | {
        "JOB_AGENT_ROOT": str(tmp_job_agent_root),
        "JOB_AGENT_TODAY": "2030-01-15",
        "JOB_AGENT_BIN": str(tmp_job_agent_root / "fake_codex.sh"),
        "PATH": f"{tmp_job_agent_root / 'bin'}:{os.environ['PATH']}",
    }

    result = run_cmd(
        "bash",
        str(repo_root / "scripts" / "run_track.sh"),
        "--track",
        "demo",
        "--timeout-secs",
        "120",
        "--discovery-timeout-secs",
        "1",
        env=env,
        cwd=repo_root,
    )

    assert result.returncode == 0, result.stderr

    log_text = (tmp_job_agent_root / "logs" / "demo-2030-01-15.log").read_text()
    prompt_text = (tmp_job_agent_root / "codex-prompt.txt").read_text()

    assert "Discovery exceeded 1s; terminating" in log_text
    assert not (tmp_job_agent_root / "scripts/source_health.called").exists()
    assert "Discovery phase timed out after 1s; Codex will fall back to live discovery as needed" in log_text
    assert "Codex phase started" in log_text
    assert "Codex phase finished successfully" in log_text
    assert "Discovery artifact generation timed out." in prompt_text
    assert "Fall back to live discovery only for affected due sources without usable coverage." in prompt_text
    assert not (tmp_job_agent_root / "artifacts" / "discovery" / "demo" / "2030-01-15.json").exists()


def test_run_track_fails_when_codex_times_out_even_if_codex_exits_zero_on_term(
    tmp_job_agent_root: Path, repo_root: Path, run_cmd
) -> None:
    _bootstrap_runner_root(tmp_job_agent_root, _successful_discovery_script())
    _write_fake_caffeinate(tmp_job_agent_root)
    _write_executable(tmp_job_agent_root / "fake_codex.sh", _slow_codex_exit_zero_on_term_script())

    env = os.environ | {
        "JOB_AGENT_ROOT": str(tmp_job_agent_root),
        "JOB_AGENT_TODAY": "2030-01-15",
        "JOB_AGENT_BIN": str(tmp_job_agent_root / "fake_codex.sh"),
        "AGENT_IDLE_TIMEOUT_SECS": "30",
        "PATH": f"{tmp_job_agent_root / 'bin'}:{os.environ['PATH']}",
    }

    result = run_cmd(
        "bash",
        str(repo_root / "scripts" / "run_track.sh"),
        "--track",
        "demo",
        "--timeout-secs",
        "1",
        "--discovery-timeout-secs",
        "30",
        env=env,
        cwd=repo_root,
    )

    assert result.returncode == 124, result.stderr

    log_text = (tmp_job_agent_root / "logs" / "demo-2030-01-15.log").read_text()
    assert "Codex exceeded 1s; terminating" in log_text
    assert "Codex phase timed out after 1s" in log_text
    assert "Codex phase finished successfully" not in log_text
    assert not (tmp_job_agent_root / "tracks" / "demo" / "digests" / "2030-01-15.md").exists()
    assert not (tmp_job_agent_root / "sync.log").exists()
    assert not (tmp_job_agent_root / "alert.log").exists()


def test_run_track_aborts_idle_codex_and_logs_heartbeat(tmp_job_agent_root: Path, repo_root: Path, run_cmd) -> None:
    _bootstrap_runner_root(tmp_job_agent_root, _successful_discovery_script())
    _write_fake_caffeinate(tmp_job_agent_root)
    _write_executable(tmp_job_agent_root / "fake_codex.sh", _idle_codex_script())

    env = os.environ | {
        "JOB_AGENT_ROOT": str(tmp_job_agent_root),
        "JOB_AGENT_TODAY": "2030-01-15",
        "JOB_AGENT_BIN": str(tmp_job_agent_root / "fake_codex.sh"),
        "AGENT_HEARTBEAT_SECS": "1",
        # Give the heartbeat its own interval before the idle cutoff.
        "AGENT_IDLE_TIMEOUT_SECS": "3",
        "PATH": f"{tmp_job_agent_root / 'bin'}:{os.environ['PATH']}",
    }

    result = run_cmd(
        "bash",
        str(repo_root / "scripts" / "run_track.sh"),
        "--track",
        "demo",
        "--timeout-secs",
        "30",
        "--discovery-timeout-secs",
        "30",
        env=env,
        cwd=repo_root,
    )

    assert result.returncode == 125, result.stderr

    log_text = (tmp_job_agent_root / "logs" / "demo-2030-01-15.log").read_text()
    assert re.search(r"Codex still running after \d+s", log_text)
    assert "Codex went idle after 3s without new output; terminating" in log_text
    assert "Codex phase went idle after 3s without new output" in log_text
    assert "Codex phase finished successfully" not in log_text
    assert not (tmp_job_agent_root / "tracks" / "demo" / "digests" / "2030-01-15.md").exists()
    assert not (tmp_job_agent_root / "sync.log").exists()
