"""Daily presentation and per-channel receipts for completed background work."""

from collections import Counter
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import tempfile

from candidate_reviews import fingerprint
from digest_json import normalize_digest_payload
from health import notifications, observations, reports
from integration_results import TITLE, OUTCOMES, _label, newest, read_record, results, saved_batches
from maintenance_evidence import require
from source_config import file_lock, write_json_atomic
import source_integration as maintenance


def _state_path(root, track):
    parent = maintenance.validate_paths(root, track)
    path = parent / "reporting.json"
    for name in (path.name, path.name + ".lock", "." + path.name + ".tmp"):
        require(not (parent / name).is_symlink(), "Unexpected reporting link.")
    return path


def _load(path):
    if not path.exists():
        return dict(version=1, track=path.parent.name, batches={}, runs={})
    state = read_record(path)
    require(state["version"] == 1 and state["track"] == path.parent.name
            and isinstance(state["batches"], dict) and isinstance(state["runs"], dict), "Invalid reporting state.")
    return state


def _names(root, track, day):
    """Only name sites cleared by the current health presentation."""
    try:
        current, changes = notifications._current(root, track, day, os.environ.get("JOBWATCH_HEALTH_RUN_ID", ""))
        changed = {change["subscription_id"] for change in changes}
        return {(s["subscription_id"], s["config_fingerprint"]): s["source"] for s in current["sources"]
                if not s.get("incident") and not s["persistent"] and s["subscription_id"] not in changed
                and s["overall"] == "healthy" and _label(s["source"]) == s["source"]}
    except Exception:
        return {}


def _lines(root, track, day, groups):
    rows = newest(groups)
    if not rows:
        return ()
    dates = sorted(observations.validate_date(row["date"]) for row in rows)
    period = dates[0] if dates[0] == dates[-1] else f"{dates[0]} to {dates[-1]}"
    counts = Counter(row["outcome"] for row in rows)
    breakdown = ", ".join(f"{counts[key]} {label}" for key, label in OUTCOMES.items() if counts[key])
    noun = "site" if len(rows) == 1 else "sites"
    lines = [f"Background work finished for {len(rows)} {noun} ({period}). {breakdown}."]
    if any(row.get("installed_changed") and row["outcome"] != "installed" for row in rows):
        lines.append("The installed code or settings have since changed. A fresh check is needed.")
    if counts.keys() - {"basic", "verified"} or len(lines) > 1:
        names = _names(root, track, day)
        examples = [names[key] for row in rows if row["outcome"] in ("settings", "repair", "review", "staged")
                    and not row.get("superseded") and not row.get("installed_changed")
                    and (key := (row.get("subscription"), row.get("configuration"))) in names]
        if examples:
            lines.append("These checks included " + ", ".join(examples[:3]) + ".")
        lines.append("Ask Jobwatch “How did those site checks go?” to see the evidence and current options.")
    return tuple(lines)


def _prepare(root, path, day, digest, state, run):
    """Freeze the selection at Markdown render, including requested but skipped channels."""
    entries = state["batches"]
    channels = set(os.environ.get("JOBWATCH_RESULT_CHANNELS", "").split()) & {"email", "telegram"}
    cutoff = observations._timestamp(datetime.now(timezone.utc).isoformat())
    records = saved_batches(path.parent, covered=entries, cutoff=cutoff)
    for batch_id, group in results(root, path.parent, records).items():
        rows = {}
        for sid, row in group.items():
            rows[sid] = {k: row[k] for k in ("date", "time", "outcome", "subscription", "configuration",
                                               "installed_changed") if k in row}
            if row.get("decision") in ("superseded", "spent", "unknown"):
                rows[sid]["superseded"] = True
        entries[batch_id] = dict(day=day, rows=rows, channels=dict.fromkeys(sorted(channels), "pending"))
    # Fold overlapping work before selecting a channel's pending subset. A
    # successful newer delivery must not expose an older pending site again.
    latest = {}
    for entry in entries.values():
        for sid, row in entry.get("rows", {}).items():
            latest[sid] = max(latest.get(sid, ""), row["time"])
    pending = {}
    for batch_id, entry in entries.items():
        if "rows" not in entry:
            continue
        entry["rows"] = {sid: row for sid, row in entry["rows"].items() if row["time"] == latest[sid]}
        for channel in channels:
            if entry["channels"].get(channel) == "pending" and entry["rows"]:
                pending.setdefault(channel, []).append(batch_id)
        if entry["day"] < day and "pending" not in entry["channels"].values():
            del entry["rows"]
    state["runs"] = {k: v for k, v in state["runs"].items() if v["day"] == day}
    if pending:
        state["runs"][run] = dict(day=day, digest=fingerprint(digest), pending=pending)


def _replace(path, body):
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".jobwatch-") as directory:
        staged = Path(directory) / "digest"
        staged.write_text(body, encoding="utf-8")
        staged.replace(path)


def publish_markdown(root, track, day, digest, output, body, *, allow_new=True):
    """A daily document survives same-day rerenders. Only scheduled commits add results."""
    written = False
    try:
        path = _state_path(root, track)
        run = os.environ.get("JOBWATCH_RESULT_RUN_ID", "")
        if (path.parent / "batches").is_dir() or path.exists():
            with file_lock(path):
                state = _load(path)
                scheduled = allow_new and re.fullmatch(r"[a-f0-9]{32}", run)
                if scheduled:
                    _prepare(root, path, day, digest, state, run)
                groups = [entry["rows"] for entry in state["batches"].values() if entry["day"] == day]
                lines = _lines(root, track, day, groups)
                section = f"\n## {TITLE}\n\n" + "".join(f"- {reports._md(line)}\n" for line in lines) if lines else ""
                _replace(output, body + section)
                written = True
                if scheduled and state["batches"]:
                    write_json_atomic(path, state)
    except Exception:
        # Optional evidence or receipts must never block the ordinary digest.
        pass
    if not written:
        _replace(output, body)


class Delivery:
    """Claim before sending. A crash or an ambiguous write leaves the claim uncertain."""

    def __init__(self, root, track, day, digest, channel, *, enabled):
        self.lines = ()
        run = os.environ.get("JOBWATCH_RESULT_RUN_ID", "")
        if not enabled or not re.fullmatch(r"[a-f0-9]{32}", run):
            return
        try:
            self.path = _state_path(root, track)
            if not self.path.exists():
                return
            with file_lock(self.path):
                state = _load(self.path)
                snapshot = state["runs"].get(run)
                if not snapshot or snapshot["day"] != day or snapshot["digest"] != fingerprint(
                    normalize_digest_payload(digest, expected_track=track, expected_date=day)
                ):
                    return
                self.channel = channel
                self.ids = [key for key in snapshot["pending"].get(channel, [])
                            if state["batches"][key]["channels"][channel] == "pending"]
                lines = _lines(root, track, day, [state["batches"][key]["rows"] for key in self.ids])
                if lines:
                    self.claim = {"uncertain": run}
                    for key in self.ids:
                        state["batches"][key]["channels"][channel] = self.claim
                    write_json_atomic(self.path, state)
                    self.lines = lines
        except Exception:
            pass

    def finish(self, *, sent):
        if not self.lines:
            return
        try:
            with file_lock(self.path):
                state = _load(self.path)
                for key in self.ids:
                    channels = state["batches"][key]["channels"]
                    if channels.get(self.channel) == self.claim:
                        channels[self.channel] = "sent" if sent else "pending"
                write_json_atomic(self.path, state)
        except Exception:
            pass
