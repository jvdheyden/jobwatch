"""Real CLI, adapters, loopback and contracts. Use fake coding CLIs."""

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


REVIEWER = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

prompt = sys.stdin.read()
root = Path(__file__).parent
assert "private sentinel" not in prompt + str(os.environ)
assert "GH_TOKEN" not in os.environ and (Path.home() / "cli-login").is_file()
assert not any(Path(p).exists() for p in (".git", "scripts", "tracks", "evidence.json", "artifacts"))
data = json.loads(prompt.split("Input follows.\n", 1)[1])
assert set(data) == {"board", "mode", "terms", "filters", "pages", "context"}
with (root / "review-calls").open("a") as log:
    print(json.dumps({"command": sys.argv, "input": data}), file=log)
if "--admin-policy" in sys.argv:
    policy = Path(sys.argv[sys.argv.index("--admin-policy")+1]).read_text()
    assert 'toolName = "*"' in policy and 'decision = "deny"' in policy

# Field references for the two synthetic board formats. No provider or candidate input.
reports = {}
for ref, page in data["pages"].items():
    rows = {}
    if "html" in page:
        collection = ["links"]
        continuation = None
        for i, link in enumerate(page["links"]):
            if link["text"] == "Next page":
                continuation = ["links", i, "href"]
                rows[str(i)] = None
            else:
                rows[str(i)] = dict(title=["text"], url=["href"], id=None, search=[], role="")
    else:
        body = page["json"]
        key = "data" if "data" in body else "results"
        collection = [key]
        continuation = None
        if "pagination" in body:
            continuation = ["pagination", "next"]
        elif body.get("next"):
            continuation = ["next", "url"] if isinstance(body["next"], dict) else ["next"]
        items = body[key]
        for i, row in (items.items() if isinstance(items, dict) else enumerate(items)):
            prefix = ["node"] if "node" in row else []
            row = row.get("node", row)
            title = "title" if "title" in row else "jobTitle" if "jobTitle" in row else "name"
            url = "url" if "url" in row else "apply_url" if "apply_url" in row else "href"
            rows[str(i)] = dict(title=prefix+[title], url=prefix+[url], id=prefix+["id"] if "id" in row else None,
                                 search=[prefix+["key_responsibilities"]] if "key_responsibilities" in row else [], role="")
    reports[ref] = dict(collection=collection, rows=rows, next=continuation)
print(json.dumps({"pages": reports}))
'''



CODER = r'''#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path

prompt = sys.stdin.read()
behavior = BEHAVIOR
work = Path.cwd()
assert Path(os.environ["JOB_AGENT_ROOT"]) == work
assert "GH_TOKEN" not in os.environ and "OPENAI_API_KEY" not in os.environ
assert "private sentinel" not in prompt + Path("evidence.json").read_text() + str(os.environ)
assert not any(Path(p).exists() for p in (".git", ".env.local", "profile", "artifacts", "tracks", "logs", "scripts/local"))
assert (Path.home() / "cli-login").is_file()
log = Path(__file__).parent / "calls"
with log.open("a") as out:
    print(json.dumps({"command":sys.argv, "prompt":prompt, "workspace":str(work),
                      "sandbox":os.getenv("GEMINI_SANDBOX")}), file=out)
if behavior == "sleep":
    provider = Path("scripts/discover/sources/pinpoint.py")
    provider.write_text(provider.read_text() + "\n# apparent progress\n")
    print(json.dumps({"type":"agent_message", "text":"Ready for rediscovery"}), flush=True)
    time.sleep(20)
if behavior == "claim":
    print('{"type":"agent_message","text":"I fixed everything!"}')
    sys.exit(0)
if behavior == "handoff":
    print(json.dumps({"type":"agent_message","text":'SOURCE_INTEGRATION_HANDOFF: {"reason":"Cannot reproduce."}'}))
    sys.exit(0)
if behavior == "unauthorized":
    Path("tracks/example").mkdir(parents=True)
    Path("tracks/example/sources.json").write_text("{}")
if behavior == "weaken":
    Path("tests/contract/test_source_contract.py").write_text("def test_always(): pass")
if behavior == "link":
    Path("escape").symlink_to("tests")
if behavior == "fixture":
    Path("tests/fixtures/sources/pinpoint_api/contract.json").write_text("{}")

provider = Path("scripts/discover/sources/pinpoint.py")
source = provider.read_text()
source = source.replace('"skills_knowledge_expertise", "benefits"', '"skills_knowledge_expertise", "jobDescription", "benefits"')
if behavior not in ("improve", "repeat") or behavior == "improve" and "Prior candidate" in prompt:
    source = source.replace('posting.get("title")', '(posting.get("title") or posting.get("jobTitle"))')
if behavior == "schema":
    source = source.replace("    # An empty", '    if isinstance(payload, dict) and "results" in payload:\n        payload = {"data": payload["results"]}\n    # An empty')
if behavior in {"page", "swallow", "half"}:
    paging = """
    while payload.get("next"):
        next_page = payload["next"]
        payload = http.fetch_json(next_page["url"] if isinstance(next_page, dict) else next_page, timeout_seconds)
        postings.extend(payload["data"])
"""
    if behavior == "half":
        paging = paging.replace('extend(payload["data"])', 'extend(payload["data"][:1])')
    if behavior == "swallow":
        paging = paging.replace('        payload =', '        try:\n            payload =').replace(
            '        postings.extend', '        except Exception:\n            break\n        postings.extend')
    source = source.replace("    parsed_source =", paging + "    parsed_source =")
    source = source.replace("    while payload", "    pages = 1\n    while payload")
    source = source.replace('        postings.extend', '        pages += 1\n        postings.extend')
    source = source.replace("listing_pages_scanned=1", "listing_pages_scanned=pages")
if behavior in {"empty_terms", "extra_terms"}:
    source = source.replace("if not matched_terms:", 'if not matched_terms and not posting.get("jobTitle"):')
    if behavior == "extra_terms":
        source = source.replace("matched_terms=matched_terms,", 'matched_terms=matched_terms or ["arbitrary"],')
if behavior == "drop":
    source = source.replace('for posting in postings:', 'for posting in postings:\n        if posting.get("title") == "Test Engineer": continue')
if behavior == "displace":
    source = source.replace('"jobDescription", "benefits"', '"benefits"')
    source = source.replace('DESCRIPTION_FIELDS = ("description",', 'DESCRIPTION_FIELDS = ("jobDescription", "description",')
provider.write_text(source)
test = """
from discover import http
from discover.core import SourceConfig
from discover.registry import load_registry

def test_missing_job(monkeypatch):
    site = SourceConfig("Example", "https://example.test", "pinpoint_api", None, "every_run")
    item = {"url":"https://example.test/1","title":"Software Engineer","jobDescription":"Responsibilities: Build software."}
    first = {"data":[item]}
    monkeypatch.setattr(http, "fetch_json", lambda url, timeout: first)
    from discover.core import discover_source
    result = discover_source(site, ["engineer"], 5)
    assert result.candidates[0].description == "Responsibilities: Build software."
"""
if behavior in {"page", "swallow", "half"}:
    test = test.replace('first = {"data":[item]}', 'first = {"data":[], "next":"https://example.test/2"}')
    test = test.replace('timeout: first', 'timeout: {"data":[item]} if url.endswith("/2") else first')
    test = test.replace('assert result.candidates[0].description == "Responsibilities: Build software."',
                        'assert [job.url for job in result.candidates] == ["https://example.test/1"]')
if behavior == "schema":
    test = test.replace('first = {"data":', 'first = {"results":').replace('assert result.candidates[0].description == "Responsibilities: Build software."',
                                                          'assert [job.title for job in result.candidates] == ["Software Engineer"]')
if behavior == "title":
    test = test.replace('"title":', '"jobTitle":').replace('assert result.candidates[0].description == "Responsibilities: Build software."',
                                                          'assert [job.title for job in result.candidates] == ["Software Engineer"]')
if behavior == "exception":
    test = test.replace('assert result.candidates[0].description == "Responsibilities: Build software."',
                        'if not result.candidates[0].description: raise ValueError("assert result changed")')
if behavior == "always" or behavior == "red_retry" and "Prior candidate" not in prompt:
    test = "def test_says_yes(): assert True"
if behavior == "repeat" and "Prior candidate" in prompt:
    source += "\n# still missing the second job\n"
    provider.write_text(source)
Path("tests/test_provider_regression.py").write_text(test)
import subprocess
subprocess.run([sys.executable, "-m", "py_compile", str(provider)], check=True)
message = "Followed the next page." if behavior == "page" else "Read missing fields from the response."
if "--output-last-message" in sys.argv:
    Path(sys.argv[sys.argv.index("--output-last-message")+1]).write_text(message)
elif "--permission-mode" in sys.argv:
    print(json.dumps({"type":"result","result":message}))
else:
    print(json.dumps({"type":"message","role":"assistant","content":message}))
'''


@pytest.fixture
def board(site, monkeypatch):
    site.installation = site.root
    for folder in ("scripts", "tests"):
        shutil.copytree(REPO / folder, site.root / folder,
                        ignore=shutil.ignore_patterns("__pycache__", "local", "tmp", ".pytest_cache"))
    site.provider = site.root / "scripts/discover/sources/pinpoint.py"
    site.original = site.provider.read_bytes()
    site.reviewer = site.root / "configured-reviewer"
    site.review_calls = site.root / "review-calls"
    site.reviewer.write_text(REVIEWER)
    site.reviewer.chmod(0o755)
    monkeypatch.setenv("JOB_AGENT_REVIEWER_BIN", str(site.reviewer))
    site.calls = site.root / "calls"
    site.coder = site.root / "configured-coder"
    site.coder.write_text(CODER.replace("BEHAVIOR", repr("all")))
    site.coder.chmod(0o755)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("JOB_AGENT_CODER_BIN", str(site.coder))
    (Path.home() / "cli-login").touch()
    (site.root / "scripts/local").mkdir()
    (site.root / "scripts/local/private.py").write_text("private sentinel")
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


def authorize(check):
    return ["--from-check", check["run_id"], "--approve", check["provider_approval"]]


def activate(result):
    return ["--from-repair", result["run_id"], "--approve", result["activation_approval"]]


def test_local_activation_runs_real_adapter_contracts_and_preserves_history(board):
    issue = board.issue()
    before = {p: p.read_bytes() for p in board.folder.rglob("*") if p.is_file()}
    check = board.run("check", "--incident", issue)
    assert "provider_approval" in check, check
    assert "approval" not in check and not board.calls.exists() and not board.review_calls.exists()
    assert check["diagnosis"]["reviewer"]["calls"] == 4
    result = board.run("repair-provider", "--incident", issue, *authorize(check))
    assert result["status"] == "successful" and result["patch_state"] == "staged"
    assert board.provider.read_bytes() == board.original
    count = len(board.requests)
    active = board.run("activate-provider", "--incident", issue, *activate(result))
    assert active["patch_state"] == "active" and len(board.requests) == count
    board.run("activate-provider", "--incident", issue, *activate(result), code=1)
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
    activation, previous, _ = board.run("history", "--incident", issue)["attempts"]
    assert activation["from_repair"] == previous["run_id"] and activation["provider_matches_now"]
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
        behavior(board, "title")
    check = board.run("check")
    assert "provider_approval" in check and "activation_approval" not in check
    result = board.run("repair-provider", *authorize(check))
    assert result["patch_state"] == "staged" and result["verification"] == "passed"
    assert list(result["attempts"][0]["live"]) == [kind]
    assert result["outcome"] == "pass"
    assert result["investigation"]["calls"] == (kind == "discovery")
    assert board.review_calls.exists() == (kind == "discovery")
    assert (board.runs / result["run_id"] / result["patch"]).read_text().startswith("--- a/scripts/discover/sources/")
    assert not board.run("history")["attempts"][0]["provider_matches_now"]
    board.run("repair-provider", *authorize(check), code=1)
    assert board.provider.read_bytes() == board.original
    assert len(board.calls.read_text().splitlines()) == 1


@pytest.mark.parametrize("kind", ["improve", "repeat"])
def test_retry_uses_remaining_targets_and_reports_both_dimensions(board, kind):
    behavior(board, kind)
    check = board.run("check")
    success = kind == "improve"
    result = board.run("repair-provider", *authorize(check), code=0 if success else 1)
    first, last = result["attempts"]
    assert len(board.calls.read_text().splitlines()) == 2
    assert first["live"] == {"descriptions": {board.url + "/jobs/1": True},
                             "discovery": {board.url + "/jobs/2": False}}
    assert Path(first["coding_postmortem_path"]).exists()
    assert result["status"] == ("successful" if success else "exhausted")
    assert board.provider.read_bytes() == board.original and ("activation_approval" in result) == success
    assert board.run("history")["attempts"][0]["unresolved"] == ([] if success else [board.url + "/jobs/2"])


@pytest.mark.parametrize("name", ["claim", "unauthorized", "handoff", "weaken", "link", "fixture"])
def test_no_agent_statement_can_install_or_change_scope(board, name):
    behavior(board, name)
    check = board.run("check")
    source = board.config.read_bytes()
    result = board.run("repair-provider", *authorize(check), code=1)
    attempt, = result["attempts"]
    assert result["status"] == "blocked" and result["patch_state"] == "none"
    assert Path(attempt["coding_postmortem_path"]).is_file()
    if name == "handoff":
        assert read(Path(attempt["coding_postmortem_path"]))["failure_class"] == "needs_handoff"
    assert board.provider.read_bytes() == board.original
    assert board.config.read_bytes() == source


@pytest.mark.parametrize("case", ["wrong_token", "config_token", "provider", "settings", "newer", "feed", "incident"])
def test_stale_mixed_or_changed_approval_never_dispatches(board, case):
    issue = board.issue()
    check = board.run("check", "--incident", issue)
    options = ["--incident", issue, *authorize(check)]
    action = "repair-provider"
    if case == "wrong_token":
        options[-1] = "b" * 64
    if case == "config_token":
        action = "apply-config"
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


@pytest.mark.parametrize("case", ["empty", "no_role", "unconfirmed", "blocked_review", "unauthorized",
                                  "cooldown", "closed", "changed_strategy", "missing_binary", "provider"])
def test_unconfirmed_defect_or_missing_cli_never_dispatches(board, case, monkeypatch):
    if case in {"empty", "no_role", "unconfirmed", "blocked_review"}:
        if case == "empty":
            board.jobs.clear()
        if case == "no_role":
            board.jobs[1]["title"] = "Privacy Engineer"
            board.responses["/jobs/1"] = (200, "Benefits: Free lunches.", {})
        if case == "unconfirmed":
            board.jobs.pop(1)
        if case == "blocked_review":
            monkeypatch.setenv("JOB_AGENT_REVIEWER_BIN", "/missing-reviewer")
        check = board.run("check", *(["--reviewer", "force"] if case == "blocked_review" else []))
        if case in {"empty", "unconfirmed"}:
            assert check["diagnosis"]["decision"] == "investigate"
            result = board.run("repair-provider", *authorize(check), code=1)
            assert result["outcome"] == "inconclusive" and not result["attempts"]
        else:
            assert not check.get("provider_approval")
            board.run("repair-provider", "--from-check", check["run_id"], "--approve", "a" * 64, code=1)
    else:
        if case == "provider":
            monkeypatch.setenv("JOB_AGENT_CODER_BIN", "/missing-gemini")
        check = board.run("check")
        if case == "missing_binary":
            board.coder.unlink()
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
            result = board.run("repair-provider", *authorize(check), code=1)
            assert result["status"] in {"blocked", "inconclusive"}
            assert all(not a.get("coding_invoked") for a in result["attempts"])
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
    result = board.run("repair-provider", *authorize(check), code=1)
    attempt = result["attempts"][-1]
    assert attempt["contracts"] == ("failed" if case == "contract" else "passed")
    assert result["patch_state"] != "active"
    assert board.provider.read_bytes() == (local if case == "conflict" else board.original)
    assert len(board.calls.read_text().splitlines()) == (2 if case == "contract" else 1)


@pytest.mark.parametrize("case", ["timeout", "interrupt"])
def test_coding_interruption_spends_claim_and_stops_worker(board, case):
    behavior(board, "sleep")
    if case == "timeout":
        # Shorten the tested production watchdog, leaving the fake sleeping.
        script = board.root / "scripts/source_integration.py"
        script.write_text(script.read_text().replace("timeout=600, idle=90", "timeout=1, idle=90"))
    check = board.run("check")
    cmd = board.command("repair-provider", *authorize(check))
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
    result = board.run("repair-provider", *authorize(check), code=1)
    assert board.calls.exists() == (case == "changed")
    assert result["patch_state"] != "active"
    assert board.provider.read_bytes() == board.original


def test_new_field_does_not_displace_existing_role_text_under_character_limit(board):
    board.jobs[2]["jobDescription"] = "Responsibilities: Manage projects. " * 300
    board.jobs[2]["description"] = "Requirements: Proven experience in multilingual German customer support."
    result = board.run("repair-provider", *authorize(board.run("check")))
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
        result = board.run("repair-provider", *authorize(check), code=1)
        assert len(result["attempts"]) == 1
        assert board.provider.read_bytes() == board.original
    else:
        result = board.run("repair-provider", *authorize(check), code=1)
        assert not result["attempts"] and not board.calls.exists()


def test_second_attempt_history_uses_latest_unresolved_targets_on_sample_failure(board):
    behavior(board, "improve")

    def drop_after_retry(path):
        if path == "/postings.json" and board.calls.exists() and len(board.calls.read_text().splitlines()) == 2:
            board.jobs.pop(0)
        feed(board)

    board.on_request = drop_after_retry
    board.run("repair-provider", *authorize(board.run("check")), code=1)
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
    assert "provider_approval" in check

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
    result = board.run("repair-provider", *authorize(check), code=1)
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
    target, = check["diagnosis"]["provider_plan"]["targets"]
    assert city.casefold() in target["expected"]
    result = board.run("repair-provider", *authorize(check), code=int(case in {"conflict", "changed"}))
    assert (result["patch_state"] == "staged") == (case not in {"conflict", "changed"})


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
    result = board.run("repair-provider", *authorize(check), code=1)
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
    target, = check["diagnosis"]["provider_plan"]["targets"]
    assert "build software for 東京" in target["expected"]
    if case == "changed_page":
        serve(qualifications)
    result = board.run("repair-provider", *authorize(check), code=int(case != "full"))
    assert board.calls.exists() == (case != "changed_page")
    assert (result["patch_state"] == "staged") == (case == "full")


@pytest.mark.parametrize("provider", ["codex", "claude", "gemini"])
def test_configured_cli_and_permissions_without_an_api_key(board, monkeypatch, provider):
    monkeypatch.delenv("JOB_AGENT_CODER_BIN")
    (board.root / ".env.local").write_text(
        f'export JOB_AGENT_PROVIDER={provider}\nexport JOB_AGENT_BIN="{board.coder}"\n'
        f'export JOB_AGENT_{provider.upper()}_CODER_MODEL=local-choice\n'
        'export JOB_AGENT_GEMINI_SANDBOX=true\nexport JOB_AGENT_GEMINI_CODER_APPROVAL_MODE=auto_edit\n'
        'export JOB_AGENT_CLAUDE_CODER_ALLOWED_TOOLS=Read,Edit,Bash\n'
        'export JOB_AGENT_CLAUDE_PERMISSION_MODE=default\n'
        'export JOB_AGENT_TELEGRAM_BOT_TOKEN="private sentinel"\n'
    )
    check = board.run("check")
    result = board.run("repair-provider", *authorize(check))
    call = json.loads(board.calls.read_text())
    command = call["command"]
    reviewer = json.loads(board.review_calls.read_text())["command"]
    assert "local-choice" not in reviewer
    assert "local-choice" in command
    if provider == "codex":
        assert "read-only" in reviewer and "--search" not in reviewer and 'web_search="disabled"' in reviewer
        assert "--skip-git-repo-check" in command and "workspace-write" in command
        assert command[command.index("-C") + 1] == call["workspace"]
    if provider == "claude":
        assert reviewer[reviewer.index("--tools") + 1] == "" and "--strict-mcp-config" in reviewer
        assert command[command.index("--allowedTools") + 1] == "Read,Edit,Bash"
        assert command[command.index("--permission-mode") + 1] == "default"
    if provider == "gemini":
        assert "--admin-policy" in reviewer and "auto_edit" not in reviewer and "yolo" not in reviewer
        assert command[command.index("--approval-mode") + 1] == "auto_edit"
        assert call["sandbox"] == "true"
    assert not Path(call["workspace"]).exists()
    assert result["changes"] and result["attempts"][0]["coding_provider"] == provider
    assert result["patch_state"] == "staged"


@pytest.mark.parametrize("kind", ["page", "swallow", "half", "title", "nested"])
def test_repair_must_enumerate_the_next_page_and_report_interruptions(board, kind):
    behavior(board, "title" if kind == "nested" else kind)
    board.jobs[0]["description"] = DETAIL
    first = 2 if kind in {"title", "nested"} else 1
    if first == 1:
        board.jobs[1]["title"] = "Privacy Engineer"
    board.on_request = lambda path: None
    links = {"next": board.url + "/page-two"}
    if kind == "nested":
        links = {"pagination": links}
    board.responses["/postings.json"] = (200, json.dumps({"data": board.jobs[:first], **links}), {})
    if kind == "page":
        board.responses["/page-two"] = (200, json.dumps({
            "data": board.jobs[1:2], "next": {"url": board.url + "/page-three"},
        }), {})
        board.responses["/page-three"] = (200, json.dumps({"data": board.jobs[2:]}), {})
    else:
        board.responses["/page-two"] = (200, json.dumps({"data": board.jobs[first:]}), {})
    check = board.run("check")
    assert "/page-two" not in board.requests
    result = board.run("repair-provider", *authorize(check), code=int(kind != "page"))
    if kind in {"title", "nested"}:
        assert board.requests.count("/page-two") == 1  # Only the independent read.
    assert result["investigation"]["requests"] == (2 if kind == "page" else 1)
    attempt = result["attempts"][0]
    assert attempt["regression"] == "passed" and attempt["contracts"] == "passed"
    assert attempt["regression_before"]["discovery"][board.url + "/jobs/2"] is False
    assert attempt["raw_live"]["discovery"][board.url + "/jobs/2"] is True
    assert attempt["verification"]["execution"] == "complete"
    assert board.provider.read_bytes() == board.original
    if kind != "page":
        assert "activation_approval" not in result
        if kind != "swallow":
            assert attempt["outcome"] == "fail"
            assert (board.url + ("/jobs/3" if kind == "half" else "/page-two")) in attempt["unresolved"]
    else:
        assert "/page-three" in board.requests
        assert attempt["verification"]["enumerated"] == 3
        assert attempt["regression_after"]["discovery"][board.url + "/jobs/2"] is True
        board.run("activate-provider", *activate(result))
        assert b'while payload.get("next")' in board.provider.read_bytes()


def test_positive_raw_evidence_can_repair_silently_empty_extraction(board):
    behavior(board, "title")
    board.jobs = [board.jobs[1]]
    check = board.run("check")
    assert check["matched"] == 0
    result = board.run("repair-provider", *authorize(check))
    assert result["attempts"][0]["verification"]["matched"] == 1
    assert result["patch_state"] == "staged"


@pytest.mark.parametrize("kind", ["always", "red_retry", "exception"])
def test_regression_requires_an_assertion_failure_before_the_fix(board, kind):
    behavior(board, kind)
    result = board.run("repair-provider", *authorize(board.run("check")), code=int(kind != "red_retry"))
    first, last = result["attempts"]
    assert first["regression"] == "failed" and not first.get("rediscovery_invoked")
    assert Path(first["coding_postmortem_path"]).is_file()
    assert len(board.calls.read_text().splitlines()) == 2
    assert ("activation_approval" in result) == (kind == "red_retry")
    assert result["status"] == ("successful" if kind == "red_retry" else "exhausted")
    assert board.provider.read_bytes() == board.original


@pytest.mark.parametrize("kind", ["drop", "displace"])
def test_harmful_python_patch_fails_despite_passing_focused_test(board, kind):
    behavior(board, kind)
    board.jobs[2]["jobDescription"] = "Responsibilities: Change our commercial strategy. " * 200
    result = board.run("repair-provider", *authorize(board.run("check")), code=1)
    assert result["attempts"][0]["regression"] == "passed"
    assert "activation_approval" not in result and board.provider.read_bytes() == board.original


def test_activation_binds_bundle_and_dependencies_and_preserves_unrelated_changes(board, monkeypatch):
    config = read(board.config)
    config["sources"][1]["discovery_mode"] = "pinpoint_api"
    write_json_atomic(board.config, config)
    check = board.run("check")
    result = board.run("repair-provider", *authorize(check))
    assert result["other_sources"] == [{"track": "example", "source": "Other"}]
    assert "Other" not in board.calls.read_text()
    folder = board.runs / result["run_id"]
    attempt = folder / "attempt-1"
    count = len(board.requests)
    board.run("activate-provider", *authorize(check), code=2)
    board.run("activate-provider", "--from-repair", result["run_id"], "--approve", check["provider_approval"], code=1)
    for path in (board.provider, board.folder / "prefs.md", folder / result["patch"], folder / result["regression"],
                 folder / "review.json", board.root / "scripts/repair_review.py",
                 attempt / "candidate.py", attempt / "verified/discovery.json", attempt / "baseline/feed.json",
                 board.root / "scripts/maintenance_evidence.py", board.root / "tests/contract/test_source_contract.py"):
        original = path.read_bytes()
        path.write_bytes(original + b"\n ")
        board.run("activate-provider", *activate(result), code=1)
        assert path.read_bytes() == original + b"\n "
        path.write_bytes(original)
    assert board.provider.read_bytes() == board.original
    board.coder.unlink()
    monkeypatch.setenv("JOB_AGENT_PROVIDER", "unavailable")
    unrelated = board.root / "scripts/digest_email.py"
    unrelated.write_text("pending edit")
    board.run("activate-provider", *activate(result))
    assert unrelated.read_text() == "pending edit"
    assert board.provider.read_bytes() == (attempt / "candidate.py").read_bytes()
    assert len(board.requests) == count and len(board.calls.read_text().splitlines()) == 1
    board.provider.write_bytes(board.original)
    board.run("activate-provider", *activate(result), code=1)


def test_later_check_invalidates_even_a_verified_patch(board):
    result = board.run("repair-provider", *authorize(board.run("check")))
    board.run("check")
    board.run("activate-provider", *activate(result), code=1)
    assert board.provider.read_bytes() == board.original


@pytest.mark.parametrize("mapping", ["complete", "truncate", "discard_sections", "missing_url", "apply_url"])
def test_acquired_changed_schema_with_independent_job_can_be_repaired(board, mapping):
    behavior(board, "schema")
    projections = {
        "complete": 'payload["results"]',
        "truncate": 'payload["results"][:2]',
        "discard_sections": '[{k: row.get(k) for k in ("title", "url", "description")} for row in payload["results"]]',
        "missing_url": '[row for row in payload["results"] if row.get("url")]',
        "apply_url": '[dict(row, url=row.get("url") or row["apply_url"]) for row in payload["results"]]',
    }
    board.coder.write_text(board.coder.read_text().replace('payload["results"]', projections[mapping]))
    board.jobs[0]["description"] = DETAIL
    board.jobs[1]["title"] = "Privacy Engineer"
    board.on_request = lambda path: None
    config = read(board.config)
    config["sources"][0]["search_terms"]["terms"].append("product manager")
    write_json_atomic(board.config, config)
    board.jobs[0]["job"] = {"department": {"id": "10", "name": "Engineering"}}
    lead = {"title": "Team Lead", "url": board.url + "/jobs/4", "id": "4", "description": DETAIL,
            "key_responsibilities": "Work with the product\n    manager on data tooling."}
    lead["attachments"] = [{"title": "Job profile", "url": "/media/profile.pdf"}]
    if mapping == "missing_url":
        lead["name"] = lead.pop("title")
        del lead["url"]
    elif mapping == "apply_url":
        lead["apply_url"] = lead.pop("url")
    board.jobs.append(lead)
    board.responses["/postings.json"] = (200, json.dumps({"title": "Openings", "results": board.jobs}), {})
    check = board.run("check")
    assert check["execution"] == "failed" and check["matched"] == 0
    success = mapping in {"complete", "apply_url"}
    result = board.run("repair-provider", *authorize(check), code=int(not success))
    if mapping == "missing_url":
        assert not board.calls.exists() and result["outcome"] == "inconclusive"
        return
    verified = result["attempts"][0]["verification"]
    assert verified["matched"] == {"truncate": 2, "discard_sections": 3, "missing_url": 3}.get(mapping, 4)
    if mapping == "discard_sections":
        assert verified["enumerated"] == 4
    assert ("activation_approval" in result) == success
    assert board.provider.read_bytes() == board.original

@pytest.mark.parametrize("kind", ["empty_terms", "extra_terms"])
def test_admitting_an_unmatched_job_prevents_activation(board, kind):
    behavior(board, kind)
    board.jobs.append({"jobTitle": "Plant Manager", "url": board.url + "/jobs/4", "description": DETAIL})
    result = board.run("repair-provider", *authorize(board.run("check")), code=1)
    attempt = result["attempts"][0]
    assert attempt["verification"]["matched"] == 4 and attempt["contracts"] == "passed"
    assert result["status"] == "inconclusive" and "activation_approval" not in result


def test_a_matching_category_cannot_corroborate_a_different_title(board):
    board.jobs[1].update(jobTitle="Privacy Officer", category="Privacy Engineer")
    result = board.run("repair-provider", *authorize(board.run("check")), code=1)
    assert result["outcome"] == "inconclusive"
    assert not board.calls.exists()


@pytest.mark.parametrize("paging", ["single", "ignore", "titles", "all"])
def test_html_filter_fix_requires_every_matching_link(board, paging):
    config = read(board.config)
    config["sources"][0]["discovery_mode"] = "html"
    write_json_atomic(board.config, config)
    state = read(board.state)
    link = "/jobs/privacy-engineer"
    state["sources"]["board"]["integration"]["canaries"][0].update(url=board.url + link, evidence_url=board.url + link)
    write_json_atomic(board.state, state)
    board.listing = '<a href="/jobs/systems-engineer">Systems Engineer</a><a href="/jobs/privacy-engineer">Privacy Engineer</a>'
    if paging != "single":
        board.listing += '<a rel="next" href="/openings?page=2">Next page</a>'
    board.responses["/openings?page=2"] = (200, (
        '<a href="/jobs/test-engineer">Test Engineer</a>'
        '<a href="/jobs/engineering-director">Director of Technology</a>'
    ), {})
    posting = {"@type": "JobPosting", "title": "Privacy Engineer", "description": DETAIL, "url": board.url + link}
    board.responses[link] = (200, DETAIL + f'<script type="application/ld+json">{json.dumps(posting)}</script>', {})
    board.coder.write_text('''#!/usr/bin/env python3
from pathlib import Path
provider = Path("scripts/discover/sources/generic_html.py")
source = provider.read_text().replace('"/privacy",', '"/privacy-policy",')
if PAGING in ("titles", "all"):
    extra = """
    pages = 1
    next_page = re.search(r'<a rel="next" href="([^"]+)"', html)
    if next_page:
        later = helpers.LinkCollector()
        later.feed(http.fetch_text(urljoin(source.url, next_page.group(1)), timeout_seconds))
        parser.links.extend(later.links)
        pages += 1
    source_location = urlparse(source.url)
"""
    if PAGING == "titles":
        extra = extra.replace("extend(later.links)", 'extend(i for i in later.links if helpers.match_terms(i["text"], terms))')
    prefix, rest = source.split("    source_location = urlparse(source.url)", 1)
    source = prefix + extra + rest.replace("listing_pages_scanned=1", "listing_pages_scanned=pages", 1)
provider.write_text(source)
Path("tests/test_provider_regression.py").write_text("""
from discover import http
from discover.core import SourceConfig, discover_source

def test_missing_job(monkeypatch):
    site = SourceConfig("Example", "https://example.test", "html", None, "every_run")
    monkeypatch.setattr(http, "fetch_text", lambda url, timeout: '<a href="/jobs/privacy-engineer">Privacy Engineer</a>')
    result = discover_source(site, ["engineer"], 5)
    assert [job.title for job in result.candidates] == ["Privacy Engineer"]
""")
'''.replace("PAGING", repr(paging)))
    success = paging in {"single", "all"}
    result = board.run("repair-provider", *authorize(board.run("check")), code=int(not success))
    assert result["attempts"][0]["verification"]["matched"] == {"titles": 3, "all": 4}.get(paging, 2)
    assert ("activation_approval" in result) == success
    assert result["investigation"]["requests"] == (paging != "single")
    if paging == "ignore":
        assert result["attempts"][0]["comparison"]["raw"]["unread"] == [board.url + "/openings?page=2"]
    if paging == "titles":
        assert board.url + "/jobs/engineering-director" in result["attempts"][0]["unresolved"]


def review_behavior(board, code):
    board.reviewer.write_text(REVIEWER.replace('print(json.dumps({"pages": reports}))', code))


@pytest.mark.parametrize("reply", [
    "not-json", '{"outcome":"pass","confidence":1}', '{"pages":{}}',
    '{"pages":{},"pages":{}}', '{"uncertainty":"more pages may exist"}',
    '{"fetch":[{"page":"0","link":"/not-cited"}]}',
    '{"fetch":[{"page":"0","link":"title"}]}',
    '{"fetch":[{"page":"0","link":["data",0,"title"]}]}',
    '{"fetch":[{"page":"0","link":["data",0,"related"]}]}',
])
def test_unsubstantiated_investigation_stops_before_coding(board, reply):
    board.jobs[0]["related"] = "https://other.invalid/private"
    review_behavior(board, f"print({reply!r})")
    check = board.run("check")
    assert not board.review_calls.exists() and check["diagnosis"]["decision"] == "investigate"
    result = board.run("repair-provider", *authorize(check), code=1)
    assert result["outcome"] == "inconclusive" and result["attempts"] == []
    assert not board.calls.exists() and "activation_approval" not in result
    assert result["investigation"]["requests"] == 0
    assert "/not-cited" not in board.requests and "/title" not in board.requests
    assert result["investigation"]["calls"] == 1
    assert board.run("history")["attempts"][0]["investigation"] == result["investigation"]


@pytest.mark.parametrize("failure", ["timeout", "exit", "missing", "calls", "requests", "redirect", "denied"])
def test_required_review_cannot_fall_back_to_an_unrestricted_agent(board, failure):
    board.jobs[0]["links"] = [f"/evidence/{i}" for i in range(7)]
    if failure == "timeout":
        module = board.root / "scripts/repair_review.py"
        module.write_text(module.read_text().replace("timeout=DEFAULT_REVIEW_TIMEOUT_SECONDS", "timeout=1"))
        review_behavior(board, "import time; time.sleep(20)")
    elif failure == "exit":
        review_behavior(board, "sys.exit(1)")
    elif failure == "missing":
        board.reviewer.unlink()
    else:
        if failure == "redirect":
            board.responses["/evidence/0"] = 302, "", {"Location": board.url + "/never-follow"}
        if failure == "denied":
            board.responses["/evidence/0"] = 429, "", {"Retry-After": "120"}
        entries = "range(7)" if failure == "requests" else "[len(data['context'])]"
        review_behavior(board, 'print(json.dumps({"fetch":[{"page":"0","link":["data",0,"links",i]} for i in '
                        + entries + ']}))')
    result = board.run("repair-provider", *authorize(board.run("check")), code=1)
    assert result["outcome"] == "inconclusive" and "activation_approval" not in result
    assert not board.calls.exists() and "/never-follow" not in board.requests
    assert not (board.root / "agents").exists()
    if failure == "calls":
        assert result["investigation"]["calls"] == 4
    if failure == "requests":
        assert len([p for p in board.requests if p.startswith("/evidence/")]) == 6
    if failure == "denied":
        assert board.requests.count("/evidence/0") == 1


def test_reviewer_can_request_and_cite_a_vacancy_without_seeing_the_candidate(board):
    review_behavior(board, '''
url = data["board"].replace("/openings", "/jobs/1")
if not data["context"]:
    print(json.dumps({"fetch":[{"page":"0","link":["data",0,"url"]}]}))
else:
    assert "Build software" in data["context"][url]
    reports["0"]["rows"]["0"]["role"] = "Responsibilities: Build software to help protect customer data."
    print(json.dumps({"pages":reports}))
''')
    result = board.run("repair-provider", *authorize(board.run("check")))
    assert result["investigation"]["requests"] == 1 and result["investigation"]["calls"] == 2
    assert result["outcome"] == "pass"
    review = read(board.runs / result["run_id"] / "review.json")
    assert review["reads"][board.url + "/jobs/1"]["status"] == 200
    assert len(review["reviews"]) == 2
    assert result["attempts"][0]["comparison"]["live"]["omissions"] == []


@pytest.mark.parametrize("shape", ["node", "keyed"])
def test_wrapped_matching_vacancy_missing_from_complete_results_blocks_staging(board, shape):
    behavior(board, "schema")
    board.jobs[0]["description"] = DETAIL
    board.jobs[1]["title"] = "Privacy Engineer"
    row = board.jobs[2]
    row["name"] = row.pop("title")
    row["href"] = row.pop("url")
    records = [{"node": r} for r in board.jobs] if shape == "node" else dict(zip("abc", board.jobs))
    board.on_request = lambda path: None
    board.responses["/postings.json"] = 200, json.dumps({"results": records}), {}
    projection = ('[e.get("node", e) for e in payload["results"] if "url" in e.get("node", e)]'
                  if shape == "node" else
                  '[r for r in (payload["results"].values() if isinstance(payload["results"],dict) else payload["results"]) if "url" in r]')
    board.coder.write_text(board.coder.read_text().replace('payload["results"]', projection))
    result = board.run("repair-provider", *authorize(board.run("check")), code=1)
    first = result["attempts"][0]
    assert first["verification"]["execution"] == "complete" and first["verification"]["matched"] == 2
    assert first["outcome"] == "fail" and "activation_approval" not in result
    for sample in ("live", "raw", "replay"):
        omission, = first["comparison"][sample]["omissions"]
        assert omission["url"] == board.url + "/jobs/3" and omission["title"] == "Test Engineer"
    assert board.url + "/jobs/3" in json.loads(board.calls.read_text().splitlines()[1])["prompt"]


def test_changed_listing_must_be_reviewed_even_when_candidate_reports_complete(board):
    def on_request(path):
        if board.calls.exists():
            board.jobs[0]["revision"] = "fresh"
        feed(board)

    board.on_request = on_request
    review_behavior(board, '''
if "revision" in data["pages"]["0"]["json"]["data"][0]:
    print('{"uncertainty":"cannot establish current listing"}')
else:
    print(json.dumps({"pages":reports}))
''')
    result = board.run("repair-provider", *authorize(board.run("check")), code=1)
    assert result["outcome"] == "inconclusive" and "activation_approval" not in result
    assert result["investigation"]["calls"] == 2 and len(result["attempts"]) == 1
    assert result["attempts"][0]["verification"]["execution"] == "complete"


@pytest.mark.parametrize("discard", [True, False])
def test_listing_duty_must_survive_frozen_replay_even_when_live_schema_changed(board, discard):
    board.jobs[0]["description"] = DETAIL
    board.jobs[1]["title"] = "Privacy Engineer"
    board.jobs[2]["key_responsibilities"] = board.jobs[2].pop("description")
    board.responses["/jobs/3"] = (200, "Apply now", {})
    behavior(board, "schema")
    if discard:
        board.coder.write_text(board.coder.read_text().replace(
            'payload["results"]', '[{k: row.get(k) for k in ("title", "url", "description")} for row in payload["results"]]'
        ))

    def serve(path):
        row = board.jobs[2]
        if board.calls.exists() and "key_responsibilities" in row:
            row["description"] = row.pop("key_responsibilities")
        board.responses["/postings.json"] = 200, json.dumps({"results": board.jobs}), {}

    board.on_request = serve
    review_behavior(board, '''
for ref,page in data["pages"].items():
    row = page["json"]["results"][2]
    field = "description" if "description" in row else "key_responsibilities"
    reports[ref]["rows"]["2"].update(search=[[field]], role=row[field])
print(json.dumps({"pages":reports}))
''')
    result = board.run("repair-provider", *authorize(board.run("check")), code=int(discard))
    first = result["attempts"][0]
    assert not first["comparison"]["live"]["omissions"]
    assert not first["comparison"]["raw"]["omissions"]
    if discard:
        missing, = first["comparison"]["replay"]["omissions"]
        assert missing["url"] == board.url + "/jobs/3" and missing["role"] == DETAIL
        assert first["outcome"] == "fail" and "activation_approval" not in result
    else:
        assert result["outcome"] == "pass" and result["patch_state"] == "staged"
