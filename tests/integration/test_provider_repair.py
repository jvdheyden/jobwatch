"""Real CLI, adapters, loopback and contracts. Replace only the model transport."""

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

import pytest

from test_source_maintenance import DETAIL, REPO, TODAY, read, site
from source_config import write_json_atomic


CODER = '''
import json, os, sys, time
from pathlib import Path

request = json.load(sys.stdin)
assert request.pop("key") == "fake-model-key"
assert "GH_TOKEN" not in os.environ
assert not list(Path.cwd().iterdir())
assert "private sentinel" not in str(request)
assert "127.0.0.1" not in str(request) and "Engineer" not in str(request)
log = Path(__file__).parents[1] / "calls"
with log.open("a") as out:
    print(json.dumps(request), file=out)
data = json.loads(request["input"].splitlines()[-1])
behavior = BEHAVIOR
if behavior == "sleep":
    time.sleep(20)
if behavior == "claim":
    response = {"success":True}
elif behavior == "unauthorized":
    response = {"edits":[{"site":0,"field":"jobDescription"}],"path":"tracks/example/sources.json"}
elif behavior == "handoff":
    response = 'SOURCE_INTEGRATION_HANDOFF: {"reason":"Cannot isolate field."}'
else:
    edits = [{"site":i,"field":s["fields"][0]} for i,s in enumerate(data["sites"])
             if behavior == "all" or (behavior == "improve" and data["previous"])
             or s["dimension"] == "descriptions"]
    response = {"edits": edits}
print(json.dumps({"type":"agent_message","text":response if isinstance(response,str) else json.dumps(response)}))
'''


@pytest.fixture
def board(site, monkeypatch):
    site.installation = site.root
    for folder in ("scripts", "tests"):
        shutil.copytree(REPO / folder, site.root / folder,
                        ignore=shutil.ignore_patterns("__pycache__", "local", "tmp", ".pytest_cache"))
    site.provider = site.root / "scripts/discover/sources/pinpoint.py"
    site.original = site.provider.read_bytes()
    site.calls = site.root / "calls"
    site.coder = site.root / "scripts/repair_model.py"
    site.coder.write_text(CODER.replace("BEHAVIOR", repr("all")))
    monkeypatch.setenv("OPENAI_API_KEY", "fake-model-key")
    monkeypatch.setenv("JOB_AGENT_PROVIDER", "codex")
    monkeypatch.setenv("GH_TOKEN", "private sentinel")
    site.source.update(discovery_mode="pinpoint_api", search_terms={"mode": "override", "terms": ["engineer"]})
    config = read(site.config)
    config["sources"][0] = site.source
    write_json_atomic(site.config, config)
    write_json_atomic(site.rules, {"schema_version": 1, "track": "example", "rules": []})
    site.jobs = [
        {"title": "Systems Engineer", "url": site.url + "/jobs/1", "benefits": "Benefits: Free lunches.",
         "jobDescription": DETAIL},
        {"jobTitle": "Privacy Engineer", "url": site.url + "/jobs/2", "description": DETAIL},
        {"title": "Test Engineer", "url": site.url + "/jobs/3", "description": DETAIL},
    ]
    site.responses["/jobs/1"] = vacancy(site, 1, "Systems Engineer")
    site.on_request = lambda path: feed(site)
    return site


def vacancy(board, number, title, identifier=""):
    data = {"@type": "JobPosting", "title": title, "description": DETAIL, "identifier": identifier,
            "url": board.url + f"/jobs/{number}"}
    return 200, DETAIL + f'<script type="application/ld+json">{json.dumps(data)}</script>', {}


def feed(board):
    board.responses["/postings.json"] = (200, json.dumps({"data": board.jobs}), {})


def authorize(check, scope="stage"):
    return ["--provider-scope", scope, "--from-check", check["run_id"], "--approve", check["provider_approvals"][scope]]


def test_local_activation_runs_real_adapter_contracts_and_preserves_history(board):
    issue = board.issue()
    before = {p: p.read_bytes() for p in board.folder.rglob("*") if p.is_file()}
    check = board.run("check", "--incident", issue)
    assert "provider_approvals" in check, check
    assert "approval" not in check and not board.calls.exists()
    result = board.run("repair-provider", "--incident", issue, *authorize(check, "activate"))
    assert result["status"] == "successful" and result["patch_state"] == "active"
    attempt, = result["attempts"]
    assert attempt["contracts"] == "passed"
    for dimension, number in (("descriptions", 1), ("discovery", 2)):
        url = board.url + f"/jobs/{number}"
        assert attempt["regression_before"][dimension][url] is False
        assert attempt["regression_after"][dimension][url] is True
        assert attempt["live"][dimension][url] is True
    assert not (board.root / "agents").exists()
    assert len(board.calls.read_text().splitlines()) == 1
    assert board.provider.read_bytes() != board.original
    assert all(p.read_bytes() == data for p, data in before.items())
    ordinary = subprocess.run([sys.executable, str(board.root / "scripts/discover_jobs.py"),
                               "--track", "example", "--source", "Sample Jobs", "--today", TODAY],
                              text=True, capture_output=True, check=True, timeout=20)
    jobs = json.loads(ordinary.stdout)["sources"][0]["candidates"]
    assert {job["title"] for job in jobs} == {"Systems Engineer", "Privacy Engineer", "Test Engineer"}
    assert next(j for j in jobs if j["title"] == "Systems Engineer")["description"].startswith(DETAIL)
    count = len(board.requests)
    previous = board.run("history", "--incident", issue)["attempts"][0]
    assert previous["provider_matches_now"] and previous["patch"] == result["patch"]
    assert len(board.requests) == count


def behavior(board, name):
    board.coder.write_text(CODER.replace("BEHAVIOR", repr(name)))


@pytest.mark.parametrize("kind", ["descriptions", "discovery"])
def test_staging_verifies_one_dimension_without_installation(board, kind):
    if kind == "descriptions":
        board.jobs[1]["title"] = "Privacy Engineer"
    else:
        board.jobs[0]["description"] = DETAIL
    check = board.run("check")
    assert set(check["provider_approvals"]) == {"stage", "activate"}
    assert check["provider_approvals"]["stage"] != check["provider_approvals"]["activate"]
    result = board.run("repair-provider", *authorize(check))
    assert result["patch_state"] == "staged" and result["verification"] == "passed"
    assert list(result["attempts"][0]["live"]) == [kind]
    assert (board.runs / result["run_id"] / result["patch"]).read_text().startswith("--- a/scripts/discover/sources/")
    assert not board.run("history")["attempts"][0]["provider_matches_now"]
    board.run("repair-provider", *authorize(check, "activate"), code=1)
    assert board.provider.read_bytes() == board.original
    assert len(board.calls.read_text().splitlines()) == 1


@pytest.mark.parametrize("kind", ["improve", "repeat"])
def test_retry_requires_partial_progress_and_reports_both_dimensions(board, kind):
    behavior(board, kind)
    check = board.run("check")
    success = kind == "improve"
    result = board.run("repair-provider", *authorize(check, "activate"), code=0 if success else 1)
    first, last = result["attempts"]
    assert len(board.calls.read_text().splitlines()) == 2
    assert first["live"] == {"descriptions": {board.url + "/jobs/1": True},
                             "discovery": {board.url + "/jobs/2": False}}
    assert Path(first["coding_postmortem_path"]).exists()
    assert result["status"] == ("successful" if success else "exhausted")
    assert (board.provider.read_bytes() != board.original) == success
    assert board.run("history")["attempts"][0]["unresolved"] == ([] if success else [board.url + "/jobs/2"])


@pytest.mark.parametrize("name", ["claim", "unauthorized", "handoff"])
def test_no_agent_statement_can_install_or_change_scope(board, name):
    behavior(board, name)
    check = board.run("check")
    source = board.config.read_bytes()
    result = board.run("repair-provider", *authorize(check, "activate"), code=1)
    attempt, = result["attempts"]
    assert result["status"] == "blocked" and result["patch_state"] == "none"
    assert Path(attempt["coding_postmortem_path"]).is_file()
    if name == "handoff":
        assert read(Path(attempt["coding_postmortem_path"]))["failure_class"] == "needs_handoff"
    assert board.provider.read_bytes() == board.original
    assert board.config.read_bytes() == source


@pytest.mark.parametrize("case", ["stage_token", "config_token", "provider", "settings", "newer", "feed", "incident"])
def test_stale_mixed_or_changed_approval_never_dispatches(board, case):
    issue = board.issue()
    check = board.run("check", "--incident", issue)
    options = ["--incident", issue, *authorize(check, "activate")]
    action = "repair-provider"
    if case == "stage_token":
        options[-1] = check["provider_approvals"]["stage"]
    if case == "config_token":
        action = "apply-config"
        del options[2:4]
    if case == "provider":
        board.provider.write_bytes(board.original + b"\n# local edit\n")
    if case == "settings":
        board.rules.write_text(json.dumps({"schema_version": 1, "track": "example", "rules": [{
            "id": "different", "source_ids": ["board"], "keep_if_any_text_term": ["engineering"],
        }]}))
    if case == "newer":
        board.run("check")
    if case == "feed":
        (board.runs / check["run_id"] / "feed.json").write_text("{}")
    if case == "incident":
        board.record(3, "complete")
        board.record(4, "complete")
    count = len(board.requests)
    board.run(action, *options, code=1)
    assert not board.calls.exists() and len(board.requests) == count


@pytest.mark.parametrize("case", ["empty", "no_role", "unsupported", "blocked_review", "unauthorized",
                                  "cooldown", "closed", "changed_strategy", "missing_key", "provider"])
def test_unconfirmed_defect_or_unsafe_transport_never_dispatches(board, case, monkeypatch):
    if case in {"empty", "no_role", "unsupported", "blocked_review"}:
        if case == "empty":
            board.jobs.clear()
        if case == "no_role":
            board.jobs[1]["title"] = "Privacy Engineer"
            board.responses["/jobs/1"] = (200, "Benefits: Free lunches.", {})
        if case == "unsupported":
            del board.jobs[0]["jobDescription"]
        if case == "blocked_review":
            monkeypatch.setenv("JOB_AGENT_REVIEWER_BIN", "/missing-reviewer")
        check = board.run("check", *(["--reviewer", "force"] if case == "blocked_review" else []))
        assert not check.get("provider_approvals")
        board.run("repair-provider", "--from-check", check["run_id"], "--approve", "a" * 64,
                  "--provider-scope", "stage", code=1)
    else:
        if case == "provider":
            monkeypatch.setenv("JOB_AGENT_PROVIDER", "gemini")
        check = board.run("check")
        if case == "missing_key":
            monkeypatch.delenv("OPENAI_API_KEY")
        if case == "cooldown":
            board.on_request = lambda path: None
            board.responses["/postings.json"] = (429, "", {"Retry-After": "120"})
        if case == "closed":
            board.responses["/jobs/2"] = (410, "Gone", {})
        if case == "changed_strategy":
            board.jobs[1].pop("jobTitle")
        if case == "unauthorized":
            board.run("repair-provider", "--from-check", check["run_id"], "--provider-scope", "activate", code=2)
        else:
            result = board.run("repair-provider", *authorize(check, "activate"), code=1)
            assert result["status"] in {"blocked", "inconclusive"}
            assert result["attempts"] == []
    assert not board.calls.exists() and not (board.root / "agents").exists()
    assert board.provider.read_bytes() == board.original


@pytest.mark.parametrize("case", ["drop_affected", "drop_known", "different_text", "conflict", "contract"])
def test_false_improvement_failed_contract_or_conflict_never_activates(board, case):
    check = board.run("check")
    local = board.original + b"\n# concurrent provider edit\n"

    def change_during_verification(path):
        if board.calls.exists() and path == "/postings.json":
            if case == "drop_affected":
                board.jobs.pop(0)
            elif case == "drop_known":
                board.jobs.pop()
            elif case == "different_text":
                board.jobs[0]["jobDescription"] = "Responsibilities: Operate a commercial fishing boat."
            elif case == "conflict":
                board.provider.write_bytes(local)
        feed(board)

    board.on_request = change_during_verification
    if case == "contract":
        fixture = board.root / "tests/fixtures/sources/pinpoint_api/contract.json"
        expected = read(fixture)
        expected["response_expected"][0]["title"] = "Different job"
        write_json_atomic(fixture, expected)
    result = board.run("repair-provider", *authorize(check, "activate"), code=1)
    attempt, = result["attempts"]
    assert attempt["contracts"] == ("failed" if case == "contract" else "passed")
    assert result["patch_state"] != "active"
    assert board.provider.read_bytes() == (local if case == "conflict" else board.original)
    assert len(board.calls.read_text().splitlines()) == 1


@pytest.mark.parametrize("case", ["timeout", "interrupt"])
def test_coding_interruption_spends_claim_and_stops_worker(board, case):
    behavior(board, "sleep")
    if case == "timeout":
        # Shorten the tested production watchdog, leaving the fake sleeping.
        script = board.root / "scripts/source_integration.py"
        script.write_text(script.read_text().replace("timeout=600, idle=90", "timeout=1, idle=90"))
    check = board.run("check")
    cmd = board.command("repair-provider", *authorize(check, "activate"))
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
        for _ in range(250):
            if board.calls.exists():
                break
            time.sleep(0.05)
        assert board.calls.exists()
        if case == "interrupt":
            process.send_signal(signal.SIGTERM)
        output, error = process.communicate(timeout=10)
    assert process.returncode == 1, error
    result = json.loads(output)
    assert result["status"] == "blocked"
    attempt, = result["attempts"]
    with pytest.raises(ProcessLookupError):
        os.kill(attempt["coding_pid"], 0)
    board.run("repair-provider", *authorize(check), code=1)
    assert len(board.calls.read_text().splitlines()) == 1
    assert board.provider.read_bytes() == board.original


@pytest.mark.parametrize("case", ["redirect", "mismatch", "closed", "changed"])
def test_unrelated_or_closed_role_cannot_authorize_or_verify_a_patch(board, case):
    check = board.run("check")
    if case == "redirect":
        board.responses["/jobs/1"] = (302, "", {"Location": board.url + "/jobs/3"})
    if case == "mismatch":
        board.responses["/jobs/1"] = vacancy(board, 3, "Systems Engineer")
    if case == "closed":
        board.responses["/jobs/1"] = (200, "This job is no longer available. " + board.responses["/jobs/1"][1], {})
    if case == "changed":
        def after_dispatch(path):
            if board.calls.exists():
                board.responses["/jobs/1"] = vacancy(board, 1, "Different Engineer")
            feed(board)
        board.on_request = after_dispatch
    result = board.run("repair-provider", *authorize(check, "activate"), code=1)
    assert board.calls.exists() == (case == "changed")
    assert result["patch_state"] != "active"
    assert board.provider.read_bytes() == board.original


def test_new_field_does_not_displace_existing_role_text_under_character_limit(board):
    board.jobs[2]["jobDescription"] = "Responsibilities: Manage projects. " * 300
    board.jobs[2]["description"] = "Requirements: Proven experience in multilingual German customer support."
    result = board.run("repair-provider", *authorize(board.run("check"), "activate"))
    assert result["attempts"][0]["retention"] == "passed"
    jobs = read(board.runs / result["run_id"] / "attempt-1/verified/discovery.json")["sources"][0]["candidates"]
    assert board.jobs[2]["description"] in next(j for j in jobs if j["title"] == "Test Engineer")["description"]


@pytest.mark.parametrize("case", ["title", "id", "after_title", "after_id"])
def test_contradictory_listing_identity_before_and_after_coding(board, case):
    state = read(board.state)
    title = "Privacy Engineer 東京"
    state["sources"]["board"]["integration"]["canaries"][0].update(title=title, posting_id="100")
    write_json_atomic(board.state, state)
    board.responses["/jobs/2"] = vacancy(board, 2, title, "100")
    board.jobs[1].update(jobTitle=title, id="100")

    def change_identity(path):
        if not case.startswith("after_") or board.calls.exists():
            if case.endswith("title"):
                board.jobs[1]["jobTitle"] = "Privacy Engineer 北京"
            else:
                board.jobs[1]["id"] = "200"
        feed(board)

    board.on_request = change_identity
    check = board.run("check")
    if case.startswith("after_"):
        result = board.run("repair-provider", *authorize(check, "activate"), code=1)
        assert len(result["attempts"]) == 1
        assert board.provider.read_bytes() == board.original
    else:
        assert not check.get("provider_approvals") and not board.calls.exists()


def test_second_attempt_history_uses_latest_unresolved_targets_on_sample_failure(board):
    behavior(board, "improve")

    def drop_after_retry(path):
        if path == "/postings.json" and board.calls.exists() and len(board.calls.read_text().splitlines()) == 2:
            board.jobs.pop(0)
        feed(board)

    board.on_request = drop_after_retry
    board.run("repair-provider", *authorize(board.run("check"), "activate"), code=1)
    latest = board.run("history")["attempts"][0]
    first, second = latest["attempts"]
    assert first["unresolved"] == [board.url + "/jobs/2"]
    assert second["sample"] == "inconclusive"
    assert second["unresolved"] == latest["unresolved"] == [board.url + "/jobs/1"]
    assert board.provider.read_bytes() == board.original


@pytest.mark.parametrize("case", ["check_to_baseline", "baseline_to_verified", "retry", "role_swap", "late_id"])
def test_known_ids_survive_across_scans_without_a_stored_id(board, case):
    if case == "check_to_baseline":
        board.jobs[1]["id"] = "100"
    if case in {"role_swap", "late_id"}:
        board.responses["/jobs/1"] = vacancy(board, 1, "Systems Engineer", "100")
    if case == "retry":
        behavior(board, "improve")
    check = board.run("check")
    assert "provider_approvals" in check

    def change(path):
        if path == "/postings.json":
            coded = board.calls.exists()
            if case in {"check_to_baseline", "baseline_to_verified", "retry"}:
                changed = (case == "check_to_baseline" or case == "baseline_to_verified" and coded
                           or case == "retry" and board.requests.count(path) >= 4)
                value = "200" if changed else "100"
                board.jobs[1]["id"] = value
                board.responses["/jobs/2"] = vacancy(board, 2, "Privacy Engineer", value)
            elif coded and case == "role_swap":
                board.responses["/jobs/1"] = vacancy(board, 1, "Systems Engineer", "200")
            elif coded and case == "late_id":
                board.jobs[0]["id"] = "200"
        feed(board)

    board.on_request = change
    result = board.run("repair-provider", *authorize(check, "activate"), code=1)
    assert len(result["attempts"]) == (0 if case == "check_to_baseline" else 1)
    assert board.provider.read_bytes() == board.original
    assert "posting IDs" in result["error"] or "identity" in result["error"]


@pytest.mark.parametrize("case", ["München", "東京", "conflict", "changed"])
def test_verified_role_preserves_original_characters(board, case):
    city = "München" if case == "München" else "東京"
    text = DETAIL.replace("customer data", city)
    data = {"@type": "JobPosting", "title": "Systems Engineer", "description": text,
            "url": board.url + "/jobs/1"}
    board.responses["/jobs/1"] = (200, text + f'<script type="application/ld+json">{json.dumps(data)}</script>', {})
    board.jobs[1]["title"] = "Privacy Engineer"

    def body(path):
        wrong = case == "conflict" or case == "changed" and board.calls.exists()
        board.jobs[0]["jobDescription"] = text.replace(city, "北京") if wrong else text
        feed(board)

    board.on_request = body
    check = board.run("check")
    if case == "conflict":
        assert "provider_approvals" not in check and not board.calls.exists()
        return
    target, = check["diagnosis"]["provider_plan"]["targets"]
    assert city.casefold() in target["expected"]
    result = board.run("repair-provider", *authorize(check, "activate"), code=int(case == "changed"))
    assert (result["patch_state"] == "active") == (case != "changed")


@pytest.mark.parametrize("with_feed_id", [False, True])
def test_refresh_during_initial_check_keeps_independent_id(board, with_feed_id):
    board.jobs[0]["description"] = DETAIL
    state = read(board.state)
    state["sources"]["board"]["integration"]["canaries"][0]["checked_on"] = "2026-02-03"
    write_json_atomic(board.state, state)
    board.responses["/jobs/2"] = vacancy(board, 2, "Privacy Engineer", "100")
    check = board.run("check")
    assert check["diagnosis"]["provider_plan"]["posting_ids"][board.url + "/jobs/2"] == "100"
    if with_feed_id:
        board.jobs[1]["id"] = "200"
    board.responses["/jobs/2"] = vacancy(board, 2, "Privacy Engineer", "200")
    result = board.run("repair-provider", *authorize(check, "activate"), code=1)
    assert result["attempts"] == [] and not board.calls.exists()
    assert board.provider.read_bytes() == board.original


@pytest.mark.parametrize("case", ["only_requirements", "changed_page", "full"])
def test_verify_the_same_duty_the_evaluator_identified(board, case):
    duty = "What you’ll do: Build software for 東京."
    qualifications = "Requirements: Experience in Python."
    text = duty + " " + qualifications
    board.jobs[1]["title"] = "Privacy Engineer"
    board.jobs[0]["jobDescription"] = qualifications if case == "only_requirements" else text

    def serve(body):
        data = {"@type": "JobPosting", "title": "Systems Engineer", "description": body,
                "url": board.url + "/jobs/1"}
        board.responses["/jobs/1"] = (200, body + f'<script type="application/ld+json">{json.dumps(data)}</script>', {})

    serve(text)
    check = board.run("check")
    assert board.requests.count("/jobs/1") == 1
    if case == "only_requirements":
        assert "provider_approvals" not in check and not board.calls.exists()
        return
    target, = check["diagnosis"]["provider_plan"]["targets"]
    assert "build software for 東京" in target["expected"]
    if case == "changed_page":
        serve(qualifications)
    result = board.run("repair-provider", *authorize(check, "activate"), code=int(case != "full"))
    assert board.calls.exists() == (case == "full")
    assert (result["patch_state"] == "active") == (case == "full")
