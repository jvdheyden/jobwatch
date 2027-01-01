"""Present material changes for one freshly monitored digest attempt."""

from __future__ import annotations

from hashlib import sha256
import json
import re
from pathlib import Path
import tempfile

from health import reports


_LIMIT = 3
_PRIORITY = ("failing", "degraded", "healthy")
_CONCERNS = {"execution_failed", "partial_no_results", "partial", "missing_descriptions", "low_usable"}


def _current(root: Path, track: str, stamp: str, run_id: str) -> tuple[dict, list]:
    """Bind the saved assessment to this delivery and the current subscriptions."""
    from health import evaluation, observations

    observations.validate_track(track)
    path = reports._store(root, "current", f"{track}.json")
    payload = json.loads(path.read_text(encoding="utf-8"))
    current = reports._assessment(payload, track)
    if (
        current["date"] != stamp or payload.get("run_id") != run_id
        or not re.fullmatch(r"[a-f0-9]{32}", run_id)
        or type(payload.get("policy_version")) is not int
        or payload["policy_version"] != evaluation.POLICY_VERSION
        or not isinstance(payload.get("changes"), list)
    ):
        raise ValueError("No matching source health assessment.")

    # A track may have been reconfigured since evaluation. Never use an
    # artifact's source name or retrieval scope without checking it locally.
    reports._path(root, "tracks", track, "sources.json")
    configured = observations.configured_sources(root, track)
    sources = {row["source_id"]: row for row in payload["sources"]}
    if len(configured) != len(sources) or any(
        sources[config["source_id"]].get(key) != value
        for config in configured for key, value in config.items()
    ):
        raise ValueError("Source health configuration changed.")
    for source in current["sources"]:
        source["reasons"] = reports._codes(sources[source["source_id"]]["reasons"], _CONCERNS)
    return current, payload["changes"]


def _notice(source: dict, change: dict, stamp: str, run_id: str) -> str | None:
    from health.evaluation import ADVICE

    evidence = source["evidence"]
    if (
        source["stale"] or source["last_checked"] != stamp
        or evidence.get("origin") != "live" or evidence.get("run_id") != run_id
        or not evidence.get("config_fingerprint")
        or change.get("configuration_verified") is not True
        or change.get("date") != stamp or change.get("run_id") != run_id
        or change.get("subscription_id") != source["subscription_id"]
        or change.get("overall") != source["overall"]
    ):
        return None

    kind, code, state = change.get("kind"), change.get("action_code"), source["overall"]
    status = source.get("incident", {}).get("status")
    if kind == "recovered":
        if code != "recovered" or state != "healthy" or source["last_recovered"] != stamp:
            return None
        label = kind
    elif kind in ("new", "worsened", "reminder") and code in source["reasons"]:
        if not source["persistent"] or state not in ("degraded", "failing"):
            return None
        if status in ("acknowledged", "snoozed", "recovering") or (kind == "reminder" and not status):
            return None
        label = f"{kind}, {state}"
    else:
        return None
    # The change can concern a different dimension from the dominant issue.
    # Only use controlled advice, never saved explanations or diagnostic text.
    impact, action = ADVICE[code]
    if status == "attention_required":
        return (
            f"{source['source']} ({label}). Attention required. {impact} {action} "
            "Ask Jobwatch to investigate this source."
        )
    return f"{source['source']} ({label}). {impact} {action}"


def digest_notices(root: Path, track: str, stamp: str, run_id: str, digest: dict) -> tuple[str, ...]:
    """Best effort. Historical and fallback digests have no attempt ID."""
    if not run_id or digest.get("track") != track or digest.get("date") != stamp:
        return ()
    try:
        current, changes = _current(root, track, stamp, run_id)
        sources = {row["source_id"]: row for row in current["sources"]}
        notices = {}
        for change in changes:
            source = sources[change["source_id"]]
            if line := _notice(source, change, stamp, run_id):
                advisory = source.get("incident", {}).get("status") == "monitoring"
                notices[source["source_id"]] = (_PRIORITY.index(source["overall"]), advisory, line)
        lines = [line for _, _, line in sorted(notices.values())[:_LIMIT]]
        if len(notices) > _LIMIT:
            lines.append(f"{len(notices) - _LIMIT} more in the track's source health report.")
        return tuple(lines)
    except Exception:
        # Keep optional monitoring failures and private diagnostics out of delivery.
        return ()


def markdown_section(notices: tuple[str, ...]) -> str:
    if not notices:
        return ""
    return "\n## Source health changes\n\n" + "".join(f"- {reports._md(line)}\n" for line in notices)


_PAGE_MARKER = b"<!-- jobwatch-source-health "


def _managed_page(track: str, body: bytes) -> bytes:
    # Bind the marker to the exact track and contents so edits stop future writes.
    checksum = sha256(track.encode() + b"\0" + body).hexdigest().encode("ascii")
    return body + _PAGE_MARKER + checksum + b" -->\n"


def sync_health_page(root: Path, track: str, stamp: str, run_id: str, destination: Path) -> None:
    """Only copy the canonical subscriber page from this attempt, never an old export."""
    current, _ = _current(root, track, stamp, run_id)
    path = reports._path(root, "tracks", track, "source_health.md")
    text = reports._subscriber(current)
    if path.read_text(encoding="utf-8") != text or destination.is_symlink():
        raise ValueError("Source health page unavailable.")
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".jobwatch-") as directory:
        staged = Path(directory) / "page"
        staged.write_bytes(_managed_page(track, text.encode("utf-8")))
        staged.chmod(0o600)
        if not destination.is_file():
            # Exclusive first publication. A racing creator keeps their page.
            destination.hardlink_to(staged)
            return
        existing = destination.read_bytes()
        body, _, _ = existing.rpartition(_PAGE_MARKER)
        if existing != _managed_page(track, body):
            raise ValueError("Existing or edited Logseq page.")
        staged.replace(destination)
