"""Exercise interactive maintenance through the published CLI with real discovery and evaluation."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from health import evaluation, incidents, observations
from source_config import write_json_atomic


TODAY = "2026-02-04"
REPO = Path(__file__).resolve().parents[2]
LISTING = '<a href="/jobs/1">Systems Engineer</a><a href="/jobs/2">Privacy Engineer</a>'
NOISE = '<a href="/jobs/3">Privacy Officer</a><a href="/jobs/4">Hardware Engineer</a>'
DETAIL = "Responsibilities: Build software to help protect customer data. Requirements: Experience in Python."


def read(path):
    return json.loads(path.read_text())


class Site:
    def __init__(self, root, url):
        self.root = root
        self.installation = REPO
        self.url = url
        self.folder = root / "tracks/example"
        self.folder.mkdir(parents=True)
        self.runs = root / "artifacts/maintenance/example"
        self.requests = []
        self.listing = LISTING + NOISE
        self.on_request = lambda path: None
        vacancy = json.dumps({"@type": "JobPosting", "title": "Privacy Engineer", "description": DETAIL,
                              "url": url + "/jobs/2", "validThrough": "2026-03-01"})
        self.responses = {
            "/jobs/2": (200, DETAIL + f'<script type="application/ld+json">{vacancy}</script>', {}),
        }
        self.config = self.folder / "sources.json"
        self.state = self.folder / "source_state.json"
        self.rules = self.folder / "match_rules.json"
        self.source = {
            "id": "board", "name": "Sample Jobs", "url": url + "/openings",
            "discovery_mode": "html", "cadence_group": "every_month", "extra": "retain",
            "search_terms": {"mode": "override", "terms": ["systems"]},
        }
        base = {"schema_version": 1, "track": "example"}
        write_json_atomic(self.config, {
            **base, "track_terms": ["hardware"], "sources": [self.source, {
                **self.source, "name": "Other", "id": "other", "url": url + "/unrelated",
            }],
        })
        write_json_atomic(self.rules, {**base, "rules": [{
            "id": "only_engineers", "source_ids": ["board"], "keep_if_any_text_term": ["engineer"],
        }]})
        self.canary = {
            "id": "missing", "source_id": "board", "title": "Privacy Engineer", "url": url + "/jobs/2",
            "availability": "live", "scope": "in_scope", "provenance": "user_supplied",
            "checked_on": TODAY, "evidence_url": url + "/jobs/2", "evidence_note": "Confirmed open.",
        }
        write_json_atomic(self.state, {**base, "sources": {"board": {
            "last_checked": TODAY, "integration": {"status": "pass", "verification": "independently_verified",
                                                 "canaries": [self.canary], "suggested_search_terms": ["noise"]},
        }}})
        for name in ("tracks/example/seen_jobs.json", "tracks/example/digests/previous.md",
                     "artifacts/discovery/example/latest.json", "artifacts/evals/example/board/old.json",
                     "shared/ranked_jobs/history.json", "tracks/example/prefs.md"):
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("private sentinel")

    def state_files(self):
        return {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*")
                if p.is_file() and p.suffix != ".lock"
                and not ({"maintenance", "discovery-state"} & set(p.relative_to(self.root).parts))}

    def command(self, action, *options, check=None, target="board"):
        args = [sys.executable, str(self.installation / "scripts/source_integration.py"), "--maintenance", action,
                "--track", "example", "--source-id", target, "--today", TODAY, *options]
        if check:
            args.extend(["--from-check", check["run_id"], "--approve", check["approval"]])
        return args

    def run(self, action, *options, check=None, target="board", code=0):
        result = subprocess.run(self.command(action, *options, check=check, target=target), text=True,
                                capture_output=True, timeout=120 if action == "repair-provider" else 30)
        assert result.returncode == code, (result.stderr, result.stdout)
        return json.loads(result.stdout) if result.stdout else {}

    def record(self, day, status):
        run_id = f"{day:032x}"
        stamp = f"2026-02-{day:02d}"
        identity = observations.configured_sources(self.root, "example")[0]
        path = self.root / f"artifacts/discovery/example/{stamp}.json"
        write_json_atomic(path, {
            "schema_version": 1, "track": "example", "mode": "discover", "today": stamp,
            "generated_at": f"{stamp}T12:00:00Z", "sources": [{
                "source": identity["source"], "source_id": "board", "source_url": self.url + "/openings",
                "discovery_mode": self.source["discovery_mode"], "status": status, "due_today": True, "cadence_group": "every_month",
                "enumerated_jobs": 0, "matched_jobs": 0, "candidates": [],
            }], "source_health": {"run_id": run_id, "sources": {
                "board": {"duration_ms": 8, "config_fingerprint": identity["config_fingerprint"]},
            }},
        })
        marker = self.root / "before"
        marker.touch()
        os.utime(marker, (1, 1))
        observations.record(self.root, "example", stamp, run_id, marker)

    def issue(self):
        for day in (1, 2):
            self.record(day, "failed")
        current = evaluation.refresh(self.root, "example", TODAY)
        episode = current["sources"][0]["incident"]["id"]
        incidents.act(self.root, "example", episode, "snooze", TODAY, until="2026-02-20")
        return episode


@pytest.fixture
def site(tmp_job_agent_root, monkeypatch):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            board.requests.append(self.path)
            board.on_request(self.path)
            default = board.listing if self.path == "/openings" else DETAIL
            status, body, headers = board.responses.get(self.path, (200, default, {}))
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body.encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        board = Site(tmp_job_agent_root, f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("JOB_AGENT_ROOT", str(board.root))
        monkeypatch.setenv("JOB_AGENT_TODAY", TODAY)
        fake = board.root / "fake-agent"
        fake.write_text(f'#!/bin/sh\necho "$@" >> "{board.root}/agents"\ncat >/dev/null\n'
                        """echo '{"defects":[],"description_verdicts":[]}'\n""")
        fake.chmod(0o755)
        monkeypatch.setenv("JOB_AGENT_BIN", str(fake))
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield board
        finally:
            server.shutdown()
            thread.join()


def test_verified_repair_of_integrated_source_preserves_cadence_scope_and_history(site):
    issue = site.issue()
    before = site.state_files()
    check = site.run("check", "--incident", issue)
    assert site.state_files() == before
    assert check["status"] == "checked" and check["exit_code"] == 1
    assert check["diagnosis"]["decision"] == "review"
    change = {"mode": "override", "terms": ["systems", "Privacy"]}
    assert check["diagnosis"]["diff"] == {"search_terms": {
        "before": {"mode": "override", "terms": ["systems"]}, "after": change,
    }}
    assert site.requests == ["/openings", "/jobs/1"]
    applied = site.run("apply-config", "--incident", issue, check=check)
    assert applied["status"] == "applied" and not applied["report_failures"]
    assert applied["verification"] == "independently_verified"
    assert applied["run_id"] != check["run_id"]
    assert site.requests == ["/openings", "/jobs/1", "/openings", "/jobs/1", "/jobs/2", "/jobs/2"]
    assert read(site.config)["sources"][0] == {**site.source, "search_terms": change}
    assert "systems, Privacy" in (site.folder / "sources.md").read_text()
    for path, content in before.items():
        if path.name != "sources.json" and "source-health" not in path.parts:
            assert (site.root / path).read_bytes() == content
    for run in (check, applied):
        directory = site.runs / run["run_id"]
        assert directory.stat().st_mode & 0o777 == 0o700
        assert read(directory / "summary.json") == run
    verified = read(site.runs / applied["run_id"] / "discovery.json")["sources"][0]
    assert [job["title"] for job in verified["candidates"]] == ["Systems Engineer", "Privacy Engineer"]
    assert [r["title"] for r in verified["filter_rejections"]] == ["Privacy Officer"]
    assert not (site.root / "agents").exists()
    assert incidents.read(site.root, "example")[0]["status"] == "superseded"
    assert site.run("history", "--incident", issue)["attempts"][0]["proposed_settings_active"]
    site.run("apply-config", "--incident", issue, check=check, code=1)
    assert len(site.requests) == 6
    # Ordinary discovery locates match rules relative to its installed scripts.
    shutil.copytree(REPO / "scripts", site.root / "scripts", ignore=shutil.ignore_patterns("__pycache__", "local"))
    later = subprocess.run([sys.executable, str(site.root / "scripts/discover_jobs.py"),
                            "--track", "example", "--today", "2026-03-01", "--due-only"],
                           text=True, capture_output=True, check=True, timeout=20)
    ordinary = json.loads(later.stdout)["sources"][0]
    assert ordinary["search_terms_tried"] == ["systems", "Privacy"]
    assert [job["title"] for job in ordinary["candidates"]] == ["Systems Engineer", "Privacy Engineer"]
    for day in (5, 6):
        site.record(day, "failed")
    current = evaluation.refresh(site.root, "example", "2026-02-06")
    new = current["sources"][0]["incident"]
    assert new["id"] != issue and new["status"] == "attention_required"


@pytest.mark.parametrize("listing", [
    "", '<a href="/jobs/1">Systems Engineer</a>', '<a href="/jobs/2">Privacy Engineer</a>',
    LISTING.replace("Privacy Engineer", "Privacy Officer"),
])
def test_unverified_repairs_are_single_use_and_leave_live_state_intact(site, listing):
    before = site.state_files()
    check = site.run("check")
    site.listing = listing
    attempt = site.run("apply-config", check=check, code=1)
    assert attempt["status"] == "failed"
    requests = list(site.requests)
    site.run("apply-config", check=check, code=1)
    history = site.run("history")["attempts"]
    assert [row["status"] for row in history] == ["failed", "checked"]
    assert history[0]["from_check"] == check["run_id"] and not history[0]["proposed_settings_active"]
    assert site.requests == requests and before == site.state_files()


def test_same_day_isolation_stale_approval_and_optional_sample_review(site, monkeypatch):
    first = site.run("check")
    saved = site.runs / first["run_id"] / "evaluation.json"
    previous = saved.read_bytes()
    site.listing = ""
    later = site.run("check")
    assert later["diagnosis"]["decision"] == "insufficient" and "approval" not in later
    assert later["run_id"] != first["run_id"] and previous == saved.read_bytes()
    requests = list(site.requests)
    site.run("apply-config", check=first, code=1)
    site.run("apply-config", "--from-check", first["run_id"], code=2)
    site.run("apply-config", "--reviewer", "force", check=first, code=2)
    site.run("check", "--coder-bin", str(site.root / "fake-agent"), code=2)
    assert site.requests == requests and not (site.root / "agents").exists()
    site.listing = LISTING
    monkeypatch.setenv("JOB_AGENT_PROVIDER", "codex")
    check = site.run("check", "--reviewer", "force")
    assert check["reviewer_status"] == "completed"
    site.run("apply-config", check=check)
    calls = (site.root / "agents").read_text().splitlines()
    assert len(calls) == 1 and "--search" not in calls[0] and "read-only" in calls[0]


@pytest.mark.parametrize("change", ["track", "source", "incident", "board", "mode", "terms", "rules", "closed", "stale"])
def test_validate_incident_against_live_scope_before_dispatch(site, change, monkeypatch):
    issue = site.issue()
    options = ["--incident", issue]
    config = read(site.config)
    if change == "track":
        other = site.root / "tracks/second"
        other.mkdir()
        write_json_atomic(other / "sources.json", dict(config, track="second"))
        options.extend(["--track", "second"])
    elif change == "source":
        options.extend(["--source-id", "other"])
    elif change == "incident":
        options[1] = "b" * 32
    elif change == "closed":
        # The saved ledger and published index both lag these observations.
        for day in (3, 4):
            site.record(day, "complete")
    elif change == "stale":
        monkeypatch.setenv("JOB_AGENT_TODAY", "2026-07-01")
        options.extend(["--today", "2026-07-01"])
    elif change == "rules":
        rules = read(site.rules)
        rules["rules"][0]["keep_if_any_text_term"] = ["other"]
        write_json_atomic(site.rules, rules)
    else:
        key, value = {"board": ("url", site.url + "/new"), "mode": ("discovery_mode", "successfactors_rss"),
                      "terms": ("search_terms", {"mode": "append", "terms": ["new"]})}[change]
        config["sources"][0][key] = value
        write_json_atomic(site.config, config)
    site.run("check", *options, code=1)
    assert not site.requests and not site.runs.exists()


def test_refuse_ambiguous_names_foreign_canaries_and_invalid_targets(site):
    site.run("check", target="Sample Jobs", code=1)
    site.run("check", "--track", "../example", code=1)
    config = read(site.config)
    config["sources"][1]["name"] = "SAMPLE JOBS"
    write_json_atomic(site.config, config)
    site.run("check", code=1)
    config["sources"][1]["name"] = "Other"
    config["sources"][0]["url"] = "https://example.test:bad/jobs"
    write_json_atomic(site.config, config)
    site.run("check", code=1)
    config["sources"][0] = site.source
    write_json_atomic(site.config, config)
    state = read(site.state)
    state["sources"]["board"]["integration"]["canaries"][0]["source_id"] = "other"
    write_json_atomic(site.state, state)
    site.run("check", code=1)
    assert not site.requests


def test_reject_stale_check_or_unapproved_evidence_before_dispatch(site, monkeypatch):
    check = site.run("check")
    requests = list(site.requests)
    site.run("apply-config", check=check, target="other", code=1)
    site.run("apply-config", check=dict(check, approval="0" * 64), code=1)
    site.run("apply-config", check=dict(check, run_id="../other"), code=2)
    with monkeypatch.context() as context:
        context.setenv("JOB_AGENT_TODAY", "2026-02-05")
        site.run("apply-config", check=check, code=1)
    path = site.runs / check["run_id"] / "evaluation.json"
    original = path.read_bytes()
    result = read(path)
    result["integration_ticket"]["config_suggestion"]["search_terms"]["terms"] = ["other"]
    write_json_atomic(path, result)
    site.run("apply-config", check=check, code=1)
    path.write_bytes(original)
    (site.folder / "prefs.md").write_text("New preferences")
    site.run("apply-config", check=check, code=1)
    assert site.requests == requests and read(site.config)["sources"][0] == site.source


@pytest.mark.parametrize("change", ["same", "other", "global", "prefs", "rules", "canary", "check", "health", "evidence"])
def test_changes_during_verification(site, change):
    check = site.run("check")

    def concurrent(path):
        if path != "/openings":
            return
        if change in {"same", "other", "global"}:
            config = read(site.config)
            if change == "global":
                config["track_terms"] = ["different"]
            else:
                config["sources"][int(change == "other")]["url"] = site.url + "/concurrent"
            write_json_atomic(site.config, config)
        elif change == "prefs":
            (site.folder / "prefs.md").write_text("Changed intent")
        elif change == "rules":
            write_json_atomic(site.rules, dict(read(site.rules), rules=[]))
        elif change in {"canary", "check"}:
            state = read(site.state)
            integration = state["sources"]["board"]["integration"]
            if change == "canary":
                integration["canaries"][0]["title"] = "New title"
            else:
                integration["canary_checks"] = {"missing": {"availability": "unknown", "checked_on": TODAY}}
            write_json_atomic(site.state, state)
        elif change == "health":
            site.record(4, "failed")
        else:
            (site.runs / check["run_id"] / "discovery.json").write_text("{}")

    site.on_request = concurrent
    attempt = site.run("apply-config", check=check, code=0 if change == "other" else 1)
    config = read(site.config)
    if change == "other":
        assert attempt["status"] == "applied"
        assert config["sources"][1]["url"] == site.url + "/concurrent"
    else:
        assert attempt["status"] == "failed"
        assert config["sources"][0]["search_terms"] == site.source["search_terms"]
        if change == "same":
            assert config["sources"][0]["url"] == site.url + "/concurrent"
    assert not (site.root / "agents").exists()


def test_origin_cooldown_shared_by_staged_verification_and_next_check(site):
    check = site.run("check")
    site.responses["/openings"] = (429, "", {"Retry-After": "600"})
    attempt = site.run("apply-config", check=check, code=1)
    assert attempt["execution"] == "failed"
    requests = list(site.requests)
    site.responses.clear()
    check = site.run("check")
    assert check["execution"] == "failed" and "approval" not in check
    assert site.requests == requests
    assert read(site.config)["sources"][0] == site.source


@pytest.mark.parametrize("failure", ["redirect", "denied", "cooldown"])
def test_stale_evidence_uses_bounded_paced_probes(site, failure):
    state = read(site.state)
    state["sources"]["board"]["integration"]["canaries"][0].update(
        checked_on="2025-01-01", expires_on="2025-01-15",
    )
    write_json_atomic(site.state, state)
    if failure == "redirect":
        site.responses["/jobs/2"] = (302, "", {"Location": "/other"})
        site.responses["/other"] = (200, '<script type="application/ld+json">'
                                     '{"@type":"JobPosting","title":"Other","description":"Example"}</script>', {})
    elif failure == "denied":
        site.listing = LISTING.replace("Privacy", "Systems")
        site.responses["/jobs/2"] = (403, "", {})
    else:
        site.responses["/jobs/2"] = (429, "", {"Retry-After": "600"})
    check = site.run("check")
    assert "approval" not in check
    assert read(site.runs / check["run_id"] / "evaluation.json")["canaries"][0]["availability"] == "unknown"
    assert site.requests.count("/jobs/2") == 1
    if failure == "cooldown":
        requests = list(site.requests)
        site.run("check")
        assert requests == site.requests
    assert state == read(site.state)


def test_failed_renders_preserve_and_report_saved_change(site):
    check = site.run("check")
    (site.folder / "sources.md").mkdir()
    (site.folder / "source_health.md").mkdir()
    attempt = site.run("apply-config", check=check, code=1)
    assert attempt["status"] == "applied" and set(attempt["report_failures"]) == {"sources.md", "source health"}
    assert read(site.config)["sources"][0]["search_terms"]["terms"] == ["systems", "Privacy"]
    assert site.run("history")["attempts"][0]["proposed_settings_active"]



def test_out_of_order_checks_cannot_reactivate_an_older_proposal(site):
    waiting = threading.Event()
    release = threading.Event()

    def hold_first(path):
        if path == "/openings" and not waiting.is_set():
            waiting.set()
            release.wait(15)

    site.on_request = hold_first
    with subprocess.Popen(site.command("check"), text=True, stdout=subprocess.PIPE) as older:
        try:
            assert waiting.wait(8)
            latest = site.run("check")
        finally:
            release.set()
        output, _ = older.communicate(timeout=10)
        assert older.returncode == 1 and "approval" not in json.loads(output)
    assert site.run("apply-config", check=latest)["status"] == "applied"


def test_partial_scan_through_real_provider_cannot_verify_even_when_positive_found(site):
    config = read(site.config)
    config["sources"][0]["discovery_mode"] = "successfactors_rss"
    write_json_atomic(site.config, config)
    feed = "/services/rss/job/?locale=en_US&keywords="
    items = "".join(
        f"<item><title>{title} Engineer</title><link>{site.url}/jobs/{n}</link><description>{DETAIL}</description></item>"
        for n, title in enumerate(("Systems", "Privacy"), 1)
    )
    site.responses[feed + "systems"] = (200, f"<rss><channel>{items}</channel></rss>", {})
    check = site.run("check")
    site.responses[feed + "systems"] = (200, "bad XML", {})
    site.responses[feed + "Privacy"] = (200, f"<rss><channel>{items}</channel></rss>", {})
    failed = site.run("apply-config", check=check, code=1)
    assert failed["execution"] == "partial" and failed["matched"] == 2
    assert read(site.config) == config


@pytest.mark.parametrize("corrupt", ["missing", "malformed", "source", "scope", "exit", "crash", "artifact",
                                     "ticket", "canaries", "counts", "interrupted"])
def test_worker_result_must_match_request_before_write(site, corrupt, monkeypatch, capsys):
    import source_integration

    check = site.run("check")
    communicate = subprocess.Popen.communicate

    def worker(process, *args, **kwargs):
        if corrupt == "interrupted":
            raise subprocess.TimeoutExpired(process.args, 1)
        stdout, stderr = communicate(process, *args, **kwargs)
        assert process.returncode == 0
        path, = site.runs.glob("*/attempt")
        path = site.runs / path.read_text() / "evaluation.json"
        payload = read(path)
        if corrupt == "missing":
            path.unlink()
        elif corrupt == "malformed":
            path.write_text("{")
        elif corrupt == "exit":
            process.returncode = 1
        elif corrupt == "crash":
            process.returncode = -9
        elif corrupt == "scope":
            discovery = path.with_name("discovery.json")
            data = read(discovery)
            data["sources"][0]["search_terms_tried"] = ["Privacy"]
            write_json_atomic(discovery, data)
        else:
            if corrupt == "source":
                payload["source"] = "Other"
            elif corrupt == "artifact":
                payload["artifact_path"] = "/wrong/input"
            elif corrupt == "ticket":
                payload["integration_ticket"] = {"suggested_strategy": "config_url_correction"}
            elif corrupt == "counts":
                payload["deterministic"]["description_coverage"]["total"] = 0
            else:
                payload["canaries"] = []
            write_json_atomic(path, payload)
            stdout = path.read_bytes()
        return stdout, stderr

    monkeypatch.setattr(subprocess.Popen, "communicate", worker)
    monkeypatch.setattr(sys, "argv", site.command("apply-config", check=check)[1:])
    assert source_integration.main() == 1
    assert json.loads(capsys.readouterr().out)["status"] == "failed"
    assert read(site.config)["sources"][0] == site.source
    assert not (site.root / "agents").exists()


@pytest.mark.parametrize("interrupt", ["before", "after", "hard"])
def test_interrupted_commit_preserves_outcome_and_never_redispatches(site, monkeypatch, capsys, interrupt):
    import source_integration

    check = site.run("check")
    replace = Path.replace

    def fail_at_config(self, target):
        if target == site.config:
            if interrupt == "before":
                raise OSError("disk full")
            replace(self, target)
            if interrupt == "hard":
                raise SystemExit(137)
            raise KeyboardInterrupt
        return replace(self, target)

    monkeypatch.setattr(Path, "replace", fail_at_config)
    monkeypatch.setattr(sys, "argv", site.command("apply-config", check=check)[1:])
    if interrupt == "hard":
        with pytest.raises(SystemExit):
            source_integration.main()
    else:
        assert source_integration.main() == 1
        result = json.loads(capsys.readouterr().out)
        assert result["status"] == ("failed" if interrupt == "before" else "applied")
    requests = list(site.requests)
    site.run("apply-config", check=check, code=1)
    history = site.run("history")["attempts"][0]
    assert history["proposed_settings_active"] == (interrupt != "before")
    assert history["reports_pending"] == (interrupt != "before")
    if interrupt == "hard":
        assert history["status"] == "committing"
    assert requests == site.requests


def test_wrong_or_weak_positive_cannot_authorize_a_repair(site):
    state = read(site.state)
    state["sources"]["board"]["integration"]["canaries"][0]["provenance"] = "discovery_output"
    write_json_atomic(site.state, state)
    check = site.run("check")
    assert check["diagnosis"]["decision"] == "review" and "approval" not in check
    assert "diff" in check["diagnosis"]
    assert not (site.root / "agents").exists()


def test_legacy_term_fallback_cannot_change_a_second_site(site):
    check = site.run("check")
    config = read(site.config)
    config["sources"][1]["name"] = "board"
    del config["sources"][1]["search_terms"]
    write_json_atomic(site.config, config)
    site.run("apply-config", check=check, code=1)
    assert site.requests == ["/openings", "/jobs/1"]
    assert read(site.config) == config


@pytest.mark.parametrize("response", [404, 410, 403, 429, 302])
def test_unavailable_or_redirected_recovered_posting_cannot_verify(site, response):
    check = site.run("check")
    site.responses["/jobs/2"] = (response, "", {"Location": "/other/jobs/2", "Retry-After": "600"}
                                 if response == 429 else {"Location": "/other/jobs/2"})
    attempted = site.run("apply-config", check=check, code=1)
    assert attempted["status"] == "failed"
    assert attempted.get("verification") != "independently_verified"
    assert read(site.config)["sources"][0] == site.source


@pytest.mark.parametrize("redirect", [True, False])
def test_probe_cannot_renew_from_another_vacancy_with_the_same_id(site, redirect):
    state = read(site.state)
    state["sources"]["board"]["integration"]["canaries"][0].update(
        checked_on="2025-01-01", expires_on="2025-01-15", posting_id="2",
    )
    write_json_atomic(site.state, state)
    url = site.url + "/other/jobs/2"
    markup = '<script type="application/ld+json">' + json.dumps({
        "@type": "JobPosting", "url": url, "identifier": "2", "title": "Another role", "description": DETAIL,
    }) + "</script>"
    if redirect:
        site.responses["/jobs/2"] = (302, "", {"Location": url})
    site.responses["/other/jobs/2" if redirect else "/jobs/2"] = (200, markup, {})
    check = site.run("check")
    assert "approval" not in check
    assert read(site.runs / check["run_id"] / "evaluation.json")["canaries"][0]["availability"] == "unknown"


def test_timeout_stops_reviewer_and_its_descendants(site, monkeypatch):
    fake = site.root / "fake-agent"
    started, finished = site.root / "started", site.root / "finished"
    fake.write_text(f'#!/bin/sh\ncat >/dev/null\ntouch "{started}"\nsleep 4\ntouch "{finished}"\n')
    monkeypatch.setenv("DISCOVERY_TIMEOUT_SECS", "3")
    result = site.run("check", "--reviewer", "force", code=1)
    assert started.exists() and result["status"] == "failed"
    threading.Event().wait(4.5)
    assert not finished.exists()


def test_damaged_summary_is_scoped_and_never_restores_previous_approval(site):
    other = site.run("check", target="other")
    (site.runs / other["run_id"] / "summary.json").write_text("{")
    first = site.run("check")
    assert [row["run_id"] for row in site.run("history")["attempts"]] == [first["run_id"]]
    second = site.run("check")
    (site.runs / second["run_id"] / "summary.json").write_text("{")
    site.run("apply-config", check=first, code=1)
    assert site.run("history")["attempts"][0]["status"] == "unavailable"
    assert read(site.config)["sources"][0] == site.source


@pytest.mark.parametrize("message, structured", [
    ("This job is no longer available.", False),
    ("Applications are closed.", False),
    ("", False),
    ("This position has been filled.", True),
    ("We are no longer accepting applications for this position.", True),
    ("Wir nehmen keine Bewerbungen mehr an.", True),
])
def test_role_text_cannot_establish_an_open_vacancy(site, message, structured):
    check = site.run("check")
    page = f"<h1>Privacy Engineer</h1><p>{message}</p><section>{DETAIL}</section>"
    if structured:
        page += '<script type="application/ld+json">' + json.dumps({
            "@type": "JobPosting", "title": "Privacy Engineer", "description": DETAIL,
            "url": site.url + "/jobs/2", "validThrough": "2026-03-01",
        }) + "</script>"
    site.responses["/jobs/2"] = (200, page, {})
    attempt = site.run("apply-config", check=check, code=1)
    assert attempt["status"] == "failed"
    assert read(site.config)["sources"][0] == site.source


@pytest.mark.parametrize("title, deadline", [
    ("Privacy Engineer", "2026-02-01"),
    ("Other Engineer", "2026-04-01"),
])
def test_staged_vacancy_must_be_current_and_match_the_known_job(site, title, deadline):
    check = site.run("check")
    markup = json.dumps({"@type": "JobPosting", "title": title, "description": DETAIL,
                         "validThrough": deadline, "url": site.url + "/jobs/2"})
    site.responses["/jobs/2"] = (200, DETAIL + f'<script type="application/ld+json">{markup}</script>', {})
    assert site.run("apply-config", check=check, code=1)["status"] == "failed"
    assert read(site.config)["sources"][0] == site.source


def test_incomplete_run_initialization_never_masks_future_checks(site, monkeypatch):
    import source_integration

    replace = Path.replace

    def fail_before_request(self, path):
        if path.name == "request.json":
            raise OSError("disk full")
        return replace(self, path)

    with monkeypatch.context() as context:
        context.setattr(Path, "replace", fail_before_request)
        context.setattr(sys, "argv", site.command("check")[1:])
        assert source_integration.main() == 1
        assert not site.requests
    assert site.run("history")["attempts"] == []
    check = site.run("check")
    assert site.run("history")["attempts"][0]["run_id"] == check["run_id"]


@pytest.mark.parametrize("mode", ["workday_api", "eightfold_api", "infineon_api"])
def test_check_runs_decorated_adapters(site, mode, monkeypatch, tmp_path):
    source = read(REPO / f"tests/fixtures/sources/{mode}/contract.json")["source"]
    config = read(site.config)
    config["sources"][0].update(url=source["url"], discovery_mode=mode)
    write_json_atomic(site.config, config)
    # These providers derive external endpoints from their required tenant host.
    # Replace the physical reads below pacing, keeping the registered functions.
    guard = (REPO / "tests/offline/sitecustomize.py").read_text()
    (tmp_path / "sitecustomize.py").write_text(guard + """
from email.message import Message
from io import BytesIO
from urllib.request import OpenerDirector

def respond(self, request, *args, **kwargs):
    response = BytesIO(b'{"data":{"positions":[],"count":0},"total":0,"jobPostings":[]}')
    response.headers = Message()
    return response

OpenerDirector.open = respond
""")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    result = site.run("check")
    assert result["status"] == "checked" and result["execution"] == "complete"
    modes = read(site.runs / result["run_id"] / "provider.json")["registrations"]
    assert set(modes) == ({"workday_api"} if mode == "workday_api" else {"eightfold_api", "infineon_api"})
    assert not (site.root / "agents").exists()
