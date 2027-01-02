"""Offline batch contracts through the real launcher, queue and maintenance actions."""
import json
import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from source_config import write_json_atomic
from test_source_maintenance import DETAIL, LISTING, TODAY, read, site
from test_provider_repair import activate, board


def command(site, *args, track="example", foreground=False):
    script = "integrate_next_source.py" if foreground else "start_source_integration.py"
    return [sys.executable, str(site.installation / "scripts" / script), "--track", track, *args]


def cli(site, *args, code=0, **options):
    result = subprocess.run(command(site, *args, **options), text=True, capture_output=True, timeout=15)
    assert result.returncode == code, (result.stderr, result.stdout)
    return json.loads(result.stdout) if result.stdout else result.stderr


def paid(site, *args):
    preview = cli(site, *args, "--dry-run")
    return cli(site, *args, "--confirm", preview["confirm"])


def wait(site, batch, *, track="example", timeout=30):
    end = time.monotonic() + timeout
    path = site.root / "artifacts/maintenance" / track / "batches" / batch / "progress.json"
    while time.monotonic() < end:
        if read(path)["status"] != "running":
            return cli(site, "--status", batch, track=track)
        time.sleep(.05)
    pytest.fail(str(read(path)))


def queue(site, *ids):
    config, state = read(site.config), read(site.state)
    for i, sid in enumerate(ids):
        if sid != "board":
            config["sources"].append(dict(site.source, id=sid, name=sid, url=site.url + "/" + sid))
            site.responses["/" + sid] = (200, LISTING, {})
        info = state["sources"].setdefault(sid, {}).setdefault("integration", {})
        info.update(status="pending", priority=100 - i)
    write_json_atomic(site.config, config)
    write_json_atomic(site.state, state)


def info(site, sid="board"):
    return read(site.state)["sources"][sid]["integration"]


def test_mixed_batch_keeps_history_and_installed_quality_separate(site, monkeypatch):
    queue(site, "board", "good", "blocked", "later")
    site.responses["/blocked"] = (403, "Unavailable", {})
    monkeypatch.setenv("JOBWATCH_QUEUED_SOURCE_INTEGRATION", "1")
    original = site.config.read_bytes()
    batch = cli(site, "--limit", "3")
    result = wait(site, batch["batch_id"])
    assert result["other_queued"] == ["later"]
    assert result["used"]["models"] == result["limits"]["models"] == 0
    assert not (site.root / "agents").exists()
    decision, good, blocked = result["items"]
    assert decision["status"] == "decision_pending" and decision["hints"]["suggested_search_terms"] == ["noise"]
    assert decision["integration"]["verification"] == "failed"
    assert good["matched"] == 1 and good["integration"] == {
        "status": "pass", "quality_level": "basic_support", "verification": "unverified"}
    assert good["descriptions"]["usable"] == 1
    assert blocked["execution"] == "failed" and blocked["integration"]["quality_level"] == "configured"
    assert info(site, "later")["status"] == "pending" and "/later" not in site.requests
    assert site.config.read_bytes() == original
    assert read(site.state)["sources"]["board"]["last_checked"] == TODAY
    before, calls = site.state_files(), list(site.requests)
    assert result == cli(site, "--status", batch["batch_id"])
    report = cli(site, "--results")
    assert report["batch_id"] == batch["batch_id"] and report["other_queued"] == 1
    assert report["counts"] == {"settings": 1, "basic": 1, "failed": 1}
    assert report["items"][1]["descriptions"]["usable"] == 1
    assert report["items"][1]["enumerated"] == 2
    assert cli(site, "--results", "decisions")["items"] == [report["items"][0]]
    assert report["items"][0]["decision"] == "review"
    assert all(marker not in json.dumps(report) for marker in ["noise", "http", "systems", "approved", "logs/"])
    assert site.state_files() == before and calls == site.requests
    assert all((site.root / row["log_path"]).is_file() for row in result["items"])
    assert cli(site, "--source", "board", "--force")["status"] == "empty"
    check, = site.run("history")["attempts"]
    assert check["run_id"] == decision["run_id"] and check["terms"] == ["systems"]
    assert check["diagnosis"]["diff"]["search_terms"]["after"]["terms"] == ["systems", "Privacy"]
    assert cli(site, "--source", "good")["status"] == "empty"
    assert cli(site, "--source", "good", "--force", foreground=True)["results"]["good"]["matched"] == 1
    assert cli(site, "--results")["batch_id"] == batch["batch_id"]
    monkeypatch.setenv("JOB_AGENT_TODAY", "2026-02-05")
    old = cli(site, "--results", batch["batch_id"])
    assert old["counts"] == report["counts"]
    assert old["items"][0]["decision"] == "expired"
    assert old["items"][1]["decision"] == "superseded"


@pytest.mark.parametrize("effective", [True, False])
def test_apply_requires_exact_current_approval_and_private_verification(site, effective):
    check = site.run("check")
    before = site.config.read_bytes()
    assert cli(site, "--source", "board")["status"] == "empty"
    args = ["--apply-config", "board", check["run_id"]]
    cli(site, *args, "0" * 64, code=1)
    if not effective:
        site.listing = '<a href="/jobs/2">Privacy Engineer</a>'
    batch = cli(site, *args, check["approval"])
    item, = wait(site, batch["batch_id"])["items"]
    assert item["maintenance_status"] == ("applied" if effective else "failed"), item
    assert item["proposed_settings_active"] is effective
    assert cli(site, "--results")["counts"] == {("applied" if effective else "failed_action"): 1}
    if effective:
        assert read(site.config)["sources"][0]["search_terms"]["terms"] == ["systems", "Privacy"]
        assert info(site)["quality_level"] == "configured"
    else:
        assert site.config.read_bytes() == before
        assert item["integration"] == {"verification": "failed", "quality_level": "configured", "status": "deferred"}
        assert info(site)["verification"] == "failed"
    calls = len(site.requests)
    cli(site, *args, check["approval"], code=1)
    assert len(site.requests) == calls and not (site.root / "agents").exists()


def test_simultaneous_starts_claim_once_and_preserve_unrelated_state(site):
    queue(site, "good")
    entered, release = threading.Event(), threading.Event()

    def hold(path):
        if path == "/good":
            entered.set()
            release.wait(15)

    site.on_request = hold
    try:
        children = [subprocess.Popen(command(site, "--source", "good"), text=True, stdout=subprocess.PIPE)
                    for _ in range(2)]
        results = [json.loads(p.communicate(timeout=6)[0]) for p in children]
        assert sorted(r["status"] for r in results) == ["empty", "running"]
        assert entered.wait(5)
        batch = next(r["batch_id"] for r in results if "batch_id" in r)
        assert cli(site, "--status", batch)["items"][0]["status"] == "running"
        assert cli(site, "--results", batch)["counts"] == {"running": 1}
        state = read(site.state)
        state["sources"]["unrelated"] = {"last_checked": TODAY}
        state["sources"]["good"]["last_checked"] = TODAY
        state["sources"]["good"]["integration"].update(priority=111, last_note="old", next_action="stale")
        write_json_atomic(site.state, state)
    finally:
        release.set()
    item, = wait(site, batch)["items"]
    assert item["status"] == "completed" and site.requests.count("/good") == 1
    assert info(site, "good")["priority"] == 111 and "last_note" not in info(site, "good")
    assert "next_action" not in info(site, "good")
    assert all(read(site.state)["sources"][key]["last_checked"] == TODAY for key in ("unrelated", "good"))


@pytest.mark.parametrize("change", ["canary", "terms", "rules", "provider", "identity"])
def test_inputs_changed_in_flight_never_certify_the_site(site, change):
    queue(site, "good")
    if change == "provider":
        import shutil
        shutil.copytree(site.installation / "scripts", site.root / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        site.installation = site.root

    def change_input(path):
        if path != "/good":
            return
        if change == "provider":
            with (site.root / "scripts/discover/sources/generic_html.py").open("a") as out:
                out.write("\n# concurrent local edit\n")
        elif change == "canary":
            state = read(site.state)
            state["sources"]["good"]["integration"].update(canaries=[dict(site.canary, source_id="good")])
            write_json_atomic(site.state, state)
        elif change == "rules":
            rules = read(site.rules)
            rules["rules"][0]["source_ids"] = ["good"]
            write_json_atomic(site.rules, rules)
        else:
            config = read(site.config)
            if change == "terms":
                config["track_terms"] = ["economist"]
            else:
                config["sources"][-1]["url"] = site.url + "/other"
            write_json_atomic(site.config, config)

    site.on_request = change_input
    batch = cli(site, "--source", "good")
    item, = wait(site, batch["batch_id"])["items"]
    assert item["status"] == "failed" and not item["current"]
    assert info(site, "good")["status"] == "pending"
    if change == "canary":
        assert info(site, "good")["canaries"][0]["id"] == "missing"


@pytest.mark.parametrize("kill", [False, True])
def test_interrupted_quality_work_never_replays_and_resume_requires_authority(site, kill):
    queue(site, "slow", "second", "third")
    entered, release = threading.Event(), threading.Event()

    def hold(path):
        if path == "/slow":
            entered.set()
            release.wait(15)

    site.on_request = hold
    try:
        request = paid(site, "--limit", "3", "--reviewer", "force", "--max-model-calls", "2")
        batch = request["batch_id"]
        assert entered.wait(5)
        if kill:
            os.kill(request["pid"], signal.SIGKILL)
        else:
            cli(site, "--cancel", batch)
        for _ in range(25):
            saved = cli(site, "--status", batch)
            if saved["status"] != "running":
                break
        assert saved["status"] == ("interrupted" if kill else "cancelled")
        report = cli(site, "--results")
        assert report["status"] == saved["status"] and report["counts"]["queued"] == 2
        assert saved["remaining"] == ["second", "third"] and saved["used"]["models"] == 1
    finally:
        release.set()
    cli(site, "--resume", batch, code=1)
    cli(site, "--resume", batch, "--reviewer", "force", "--confirm", "0" * 64, code=1)
    args = ["--resume", batch, "--reviewer", "force", "--confirm", saved["confirm"]]
    cli(site, *args)
    cli(site, *args, code=1)
    final = wait(site, batch)
    assert final["used"]["quality"] == 2
    assert [i["status"] for i in final["items"]] == ["interrupted", "completed", "budget_exhausted"]
    assert cli(site, "--results")["status"] == "completed"
    assert len((site.root / "agents").read_text().splitlines()) == 1
    assert site.requests.count("/slow") == 1 and "/third" not in site.requests


def test_failed_listing_search_can_still_have_a_reviewable_repair(board):
    board.jobs[0]["description"] = DETAIL
    board.jobs[1]["title"] = "Privacy Engineer"
    board.on_request = lambda path: None
    board.responses["/postings.json"] = (200, json.dumps({"title": "Openings", "results": board.jobs}), {})
    checked, = wait(board, cli(board, "--source", "board")["batch_id"])["items"]
    check = read(board.runs / checked["run_id"] / "summary.json")
    assert check["execution"] == "failed"
    assert cli(board, "--repair-provider", "board", check["run_id"], check["provider_approval"], "--dry-run")["items"]
    item, = cli(board, "--results", "decisions")["items"]
    assert item["execution"] == "failed" and item["outcome"] == "repair" and item["decision"] == "review"
    assert not board.calls.exists() and not board.review_calls.exists()


@pytest.mark.parametrize("cap", [0, 1, 6])
def test_background_repair_is_bounded_and_only_separate_activation_installs(board, cap):
    check_batch = cli(board, "--source", "board")
    checked, = wait(board, check_batch["batch_id"])["items"]
    check = read(board.runs / checked["run_id"] / "summary.json")
    assert not board.calls.exists() and not board.review_calls.exists()
    batch = cli(board, "--repair-provider", "board", check["run_id"], check["provider_approval"],
                "--max-model-calls", str(cap))
    result = wait(board, batch["batch_id"], timeout=100)
    item, = result["items"]
    assert result["limits"] == dict(quality=0, models=cap, coding=2, independent=4, gets=6)
    assert result["used"]["models"] <= cap
    assert board.provider.read_bytes() == board.original
    if cap < 6:
        assert not board.calls.exists() and not item.get("provider_matches_now")
        # A zero cap prevented even starting the action. Only a started
        # attempt spends the check, including a failed investigation.
        assert cli(board, "--results", "decisions")["counts"] == ({} if cap else {"repair": 1})
        assert item["status"] in {"budget_exhausted", "failed"}
        if cap:
            assert item["outcome"] == "inconclusive" and result["used"]["independent"] == 1
        return
    assert item["status"] == "decision_pending" and item["patch_state"] == "staged", item
    assert info(board)["attempts"] == 1
    assert info(board)["quality_level"] == "configured" and not item["provider_matches_now"]
    assert cli(board, "--source", "board", "--force")["status"] == "empty"
    staged = board.run("history")["attempts"][0]
    assert staged["outcome"] == "pass"
    report = cli(board, "--results", "decisions")
    assert report["counts"] == {"staged": 1}
    assert report["items"][0]["provider_matches_now"] is False
    board.run("activate-provider", *activate(staged))
    board.run("activate-provider", *activate(staged), code=1)
    installed, = cli(board, "--status", batch["batch_id"])["items"]
    assert installed["provider_matches_now"] and not installed["current"]
    assert cli(board, "--results")["counts"] == {"installed": 1}
    assert not cli(board, "--results", "decisions")["items"]
    assert len(board.calls.read_text().splitlines()) == result["used"]["coding"] == 1
    again = cli(board, "--source", "board")
    assert wait(board, again["batch_id"])["items"][0]["matched"] == 3
    assert info(board)["quality_level"] == "independently_verified"


def test_shared_module_waits_across_tracks_and_ownerless_unstarted_work_resumes(site, monkeypatch):
    queue(site, "first")
    second = site.root / "tracks/second"
    source = dict(site.source, id="second", name="Second", url=site.url + "/second")
    write_json_atomic(second / "sources.json", dict(read(site.config), track="second", sources=[source]))
    site.responses["/second"] = (200, LISTING, {})
    entered, release = threading.Event(), threading.Event()

    def hold(path):
        if path == "/first":
            entered.set()
            release.wait(25)

    site.on_request = hold
    try:
        first = cli(site, "--source", "first")
        assert entered.wait(8)
        second = cli(site, "--source", "second", track="second")
        batch = second["batch_id"]
        saved = cli(site, "--status", batch, track="second")
        assert saved["remaining"] == ["second"]
        assert "/second" not in site.requests
        os.kill(second["pid"], signal.SIGKILL)
        assert cli(site, "--status", batch, track="second")["status"] == "interrupted"
        with monkeypatch.context() as env:
            env.setenv("JOB_AGENT_TODAY", "2026-02-05")
            cli(site, "--resume", batch, track="second", code=1)
        cli(site, "--resume", batch, track="second")
        cli(site, "--resume", batch, track="second", code=1)
        assert "/second" not in site.requests
    finally:
        release.set()
    assert wait(site, first["batch_id"])["items"][0]["matched"] == 1
    assert wait(site, batch, track="second")["items"][0]["matched"] == 1
    assert site.requests.count("/second") == 1


def test_newer_interactive_decision_supersedes_queued_check(site):
    queue(site, "board")
    entered, release = threading.Event(), threading.Event()

    def hold(path):
        if path == "/openings" and not entered.is_set():
            entered.set()
            release.wait(20)

    site.on_request = hold
    try:
        batch = cli(site, "--source", "board")
        assert entered.wait(8)
        latest = site.run("check")
    finally:
        release.set()
    item, = wait(site, batch["batch_id"])["items"]
    assert item["status"] == "failed" and not item["current"]
    assert info(site)["status"] == "pending"
    assert site.run("apply-config", check=latest)["status"] == "applied"


def test_reviewer_read_budget_refuses_uncached_get(board):
    from test_provider_repair import review_behavior
    review_behavior(board, '''
print(json.dumps({"fetch":[{"page":"0","link":["data",0,"url"]}]}))
''')
    check = board.run("check")
    result = cli(board, "--repair-provider", "board", check["run_id"], check["provider_approval"],
                 "--max-review-gets", "0")
    status = wait(board, result["batch_id"])
    item, = status["items"]
    assert status["used"]["independent"] == 1 and status["used"]["gets"] == 0
    assert not board.calls.exists() and item["outcome"] == "inconclusive"
    assert item["patch_state"] == "none"


def test_real_registration_three_opt_in_reviews_and_requeue_during_check(site):
    script = str(site.installation / "scripts/curate_sources.py")
    source = dict(site.source, id="new", url=site.url + "/new", name="New")
    source.pop("extra")
    path = site.root / "new.json"
    write_json_atomic(path, source)
    subprocess.run([sys.executable, script, "register", "--track", "example", "--source-file", str(path)],
                   check=True, capture_output=True)
    assert info(site, "new")["status"] == "pending" and not site.requests
    site.responses["/new"] = (200, LISTING, {})
    queue(site, "first", "second")

    def requeue(url):
        if url == "/first":
            subprocess.run([sys.executable, script, "queue", "--track", "example", "--source", "first"],
                           check=True, capture_output=True)

    site.on_request = requeue
    result = paid(site, "--limit", "3", "--reviewer", "force")
    status = wait(site, result["batch_id"])
    assert status["used"]["quality"] == status["limits"]["quality"] == 3
    assert len((site.root / "agents").read_text().splitlines()) == 3
    assert info(site, "first")["status"] == "pending"
    assert info(site, "new")["quality_level"] == "basic_support"


@pytest.mark.parametrize("change", ["target", "count", "policy", "input", "cap"])
def test_quality_review_requires_unchanged_preview(site, monkeypatch, change):
    queue(site, "wanted", "private")
    flags = ["--reviewer", "force", *(["--all-eligible"] if change == "count" else ["--limit", "1"])]
    preview = cli(site, *flags, "--dry-run")
    assert preview["items"][0]["source_id"] == "wanted"
    cli(site, *flags, code=2)
    if change == "target":
        state = read(site.state)
        state["sources"]["private"]["integration"]["priority"] = 500
        write_json_atomic(site.state, state)
    elif change == "count":
        queue(site, "extra")
    elif change == "policy":
        monkeypatch.setenv("JOB_AGENT_CODEX_REVIEWER_MODEL", "new-reviewer")
    elif change == "input":
        config = read(site.config)
        config["sources"][-2]["url"] = site.url + "/private-tenant"
        write_json_atomic(site.config, config)
    else:
        flags.extend(["--max-model-calls", "0"])
    cli(site, *flags, "--confirm", preview["confirm"], code=1)
    assert not site.requests and not (site.root / "agents").exists()
    assert not (site.runs / "batches").exists()


def test_staged_manual_repair_cannot_reuse_old_queue_pass(board):
    assert info(board)["verification"] == "independently_verified"
    check = board.run("check")
    assert check["evaluation_verification"] == "failed"
    batch = cli(board, "--repair-provider", "board", check["run_id"], check["provider_approval"])
    item, = wait(board, batch["batch_id"], timeout=100)["items"]
    assert item["current"] and item["patch_state"] == "staged" and not item["provider_matches_now"]
    assert item["integration"] == {"status": "integration_needed", "quality_level": "configured", "verification": "failed"}
    assert info(board)["verification"] == "failed" and info(board)["attempts"] == 1
