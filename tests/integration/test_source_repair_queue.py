"""Queue contract through selection, persistence, rendering and escalation."""

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import integrate_next_source
from source_config import write_json_atomic


TODAY = "2026-11-18"
TRACK = "test_queue"
SOURCE = {
    "id": "example", "name": "Example", "url": "https://example.test/jobs",
    "discovery_mode": "html", "cadence_group": "every_run", "filters": {},
    "search_terms": {"mode": "override", "terms": ["hardware security"]},
}
UNRELATED = {
    "id": "other", "name": "Other", "url": "https://other.test/jobs",
    "discovery_mode": "html", "cadence_group": "every_month", "filters": {},
}
REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def queue(tmp_path, monkeypatch):
    track_dir = tmp_path / "tracks" / TRACK
    track_dir.mkdir(parents=True)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "render_sources_md.py").symlink_to(REPO_ROOT / "scripts" / "render_sources_md.py")
    write_json_atomic(track_dir / "sources.json", {
        "schema_version": 1, "track": TRACK, "track_terms": ["privacy"], "sources": [SOURCE, UNRELATED],
    })
    write_json_atomic(track_dir / "source_state.json", {
        "schema_version": 1, "track": TRACK, "sources": {
            "example": {
                "last_checked": "2026-11-10",
                "integration": {"status": "pending", "priority": 20, "suggested_search_terms": ["systems engineering"]},
            },
            "other": {"last_checked": "2026-11-14", "integration": {"status": "pass", "priority": 50}},
        },
    })
    monkeypatch.setenv("JOB_AGENT_ROOT", str(tmp_path))
    monkeypatch.setattr(integrate_next_source, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["integrate_next_source.py", "--track", TRACK, "--today", TODAY, "--reviewer", "off"])
    monkeypatch.setattr(integrate_next_source, "run_source_integration", lambda **_: pytest.fail("unexpected coder loop"))
    return track_dir


def ticket(strategy, *, suggestion=None, checks=()):
    return {
        "final_status": "integration_needed", "verification": "failed", "quality_level": "configured",
        "integration_ticket": {
            "suggested_strategy": strategy, "summary": "Example evaluator ticket.",
            "config_suggestion": suggestion or {},
            "failing_checks": list(checks), "primary_evidence": ["Example observation on the official board."],
        },
    }


def eval_to_file(output, payload):
    output.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(output, payload)
    return subprocess.CompletedProcess([], int(payload["final_status"] != "pass"))


def read_track(track_dir):
    return json.loads((track_dir / "sources.json").read_text())


def read_queue(track_dir):
    return json.loads((track_dir / "source_state.json").read_text())["sources"]


@pytest.mark.parametrize("concurrent_id", ["example", "other"])
def test_config_persistence_compares_selected_record_and_preserves_concurrent_updates(queue, monkeypatch, concurrent_id):
    configurations_seen = []

    def discover(**kwargs):
        assert kwargs["source_name"] == "Example"
        configurations_seen.append(read_track(queue)["sources"])
        return subprocess.CompletedProcess([], 0)

    def evaluate(**kwargs):
        if len(configurations_seen) == 1:
            config = read_track(queue)
            edited = next(source for source in config["sources"] if source["id"] == concurrent_id)
            edited["url"] = "https://updated.example.test/jobs"
            write_json_atomic(queue / "sources.json", config)
            return eval_to_file(kwargs["output"], ticket("config_terms_append"))
        return eval_to_file(kwargs["output"], {
            "final_status": "pass", "verification": "unverified", "quality_level": "basic_support",
        })

    monkeypatch.setattr(integrate_next_source, "run_discovery", discover)
    monkeypatch.setattr(integrate_next_source, "run_eval", evaluate)

    result = integrate_next_source.main()

    state = read_queue(queue)
    config = read_track(queue)
    assert config["track_terms"] == ["privacy"]
    assert configurations_seen[0] == [SOURCE, UNRELATED]
    assert state["example"]["last_checked"] == "2026-11-10"
    assert state["example"]["integration"]["suggested_search_terms"] == ["systems engineering"]
    assert state["other"] == {"last_checked": "2026-11-14", "integration": {"status": "pass", "priority": 50}}
    if concurrent_id == "other":
        tuned = {**SOURCE, "search_terms": {"mode": "override", "terms": ["hardware security", "systems engineering"]}}
        other = {**UNRELATED, "url": "https://updated.example.test/jobs"}
        assert result == 0
        assert configurations_seen == [[SOURCE, UNRELATED], [tuned, other]]
        assert config["sources"] == [tuned, other]
        assert "hardware security, systems engineering" in (queue / "sources.md").read_text()
        assert state["example"]["integration"]["status"] == "pass"
        assert state["example"]["integration"]["verification"] == "unverified"
        assert state["example"]["integration"]["quality_level"] == "basic_support"
    else:
        assert result == 1
        assert configurations_seen == [[SOURCE, UNRELATED]]
        assert config["sources"] == [{**SOURCE, "url": "https://updated.example.test/jobs"}, UNRELATED]
        assert not (queue / "sources.md").exists()
        assert state["example"]["integration"]["status"] == "pending"
        assert state["example"]["integration"]["verification"] == "pending"


@pytest.mark.parametrize("eval_payload", [
    ticket("config_url_correction", suggestion={"source_url": "https://jobs.lever.co/other"}),
    ticket("config_native_filters", suggestion={"filters_needed": ["location"]}),
    ticket("config_match_rules"),
    ticket("config_terms_override", suggestion={"search_terms": ["software"]}),
    ticket("dedicated_provider_logic", checks=["execution_complete", "canary_present"]),
])
def test_unexecutable_queue_suggestions_stop_before_configuration_or_coder(queue, monkeypatch, eval_payload):
    state = json.loads((queue / "source_state.json").read_text())
    state["sources"]["example"]["integration"].pop("suggested_search_terms")
    write_json_atomic(queue / "source_state.json", state)
    before = (queue / "sources.json").read_bytes()
    discoveries = []

    def discover(**kwargs):
        discoveries.append(kwargs["source_name"])
        return subprocess.CompletedProcess([], 0)

    monkeypatch.setattr(integrate_next_source, "run_discovery", discover)
    monkeypatch.setattr(integrate_next_source, "run_eval", lambda **kwargs: eval_to_file(kwargs["output"], eval_payload))

    assert integrate_next_source.main() == 1
    assert discoveries == ["Example"]
    assert (queue / "sources.json").read_bytes() == before
    assert read_queue(queue)["example"]["integration"]["status"] == "deferred"


@pytest.mark.parametrize(("recheck", "expected_verification", "next_action"), [
    (ticket("config_native_filters"), "failed", "config_native_filters"),
    ({"final_status": "inconclusive", "verification": "inconclusive"}, "inconclusive", None),
])
def test_config_recheck_defers_further_tuning_or_inconclusive_evidence(
    queue, monkeypatch, recheck, expected_verification, next_action,
):
    outputs = iter([ticket("config_terms_append"), recheck])
    monkeypatch.setattr(integrate_next_source, "run_discovery", lambda **_: subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(integrate_next_source, "run_eval", lambda **kwargs: eval_to_file(kwargs["output"], next(outputs)))

    assert integrate_next_source.main() == 1
    source = read_track(queue)["sources"][0]
    assert source["search_terms"] == {"mode": "override", "terms": ["hardware security", "systems engineering"]}
    assert source["filters"] == {}
    integration = read_queue(queue)["example"]["integration"]
    assert integration["status"] == "deferred"
    assert integration["verification"] == expected_verification
    assert integration.get("next_action") == next_action


def test_provider_defect_dispatches_single_source_loop_without_config_tuning(queue, monkeypatch):
    before = (queue / "sources.json").read_bytes()
    payload = ticket("dedicated_provider_logic", checks=["duplicate_jobs"])
    monkeypatch.setattr(integrate_next_source, "run_discovery", lambda **_: subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(integrate_next_source, "run_eval", lambda **kwargs: eval_to_file(kwargs["output"], payload))

    def integrate(**kwargs):
        assert kwargs["source_name"] == "Example"
        assert kwargs["canary_title"] == kwargs["canary_url"] == ""
        write_json_atomic(kwargs["summary_output"], {
            "final_status": "pass", "final_eval": {"verification": "unverified", "quality_level": "basic_support"},
        })
        return subprocess.CompletedProcess([], 0)

    monkeypatch.setattr(integrate_next_source, "run_source_integration", integrate)

    assert integrate_next_source.main() == 0
    assert (queue / "sources.json").read_bytes() == before
    assert read_queue(queue)["example"]["integration"]["status"] == "pass"


@pytest.mark.parametrize(("http_status", "coverage_status", "failing_checks", "mode", "defect"), [
    (200, "complete", ["artifact_nonempty"], "kula_rss", None),
    (429, "failed", ["execution_complete", "artifact_nonempty"], "kula_rss", None),
    (200, "complete", ["artifact_nonempty"], "kula_rss", "other"),
    (200, "complete", ["artifact_nonempty"], "kula_rss", "no_postings"),
    (200, "complete", [], "html", "no_postings"),
])
def test_queue_dispatch_requires_affirmative_provider_evidence(
    tmp_job_agent_root, run_cmd, http_status, coverage_status, failing_checks, mode, defect,
):
    root = tmp_job_agent_root
    track_dir = root / "tracks" / TRACK
    track_dir.mkdir(parents=True)
    (root / "scripts").symlink_to(REPO_ROOT / "scripts")
    coder = root / "record_coder.sh"
    coder.write_text('#!/bin/bash\ncat >/dev/null\ntouch "$JOB_AGENT_ROOT/coder-ran"\n')
    coder.chmod(0o755)
    review_args = ["--reviewer", "off"]
    should_code = mode == "html"
    if defect:
        reviewer = root / "record_reviewer.sh"
        reviewer.write_text(
            '#!/bin/bash\ncat >"$JOB_AGENT_ROOT/review-input.txt"\ncat "$JOB_AGENT_ROOT/review-result.json"\n'
        )
        reviewer.chmod(0o755)
        observed = "The sampled landing page only contains company navigation." if should_code else "The feed returned zero jobs."
        write_json_atomic(root / "review-result.json", {
            "defects": [{"type": defect, "severity": "major", "observed": observed}],
        })
        review_args = ["--reviewer-bin", str(reviewer)]  # Leave the default automatic reviewer enabled.
    if should_code:
        content = b'<h1>Company overview</h1><nav><a href="/about">About</a><a href="/contact">Contact</a></nav>'
    else:
        content = (REPO_ROOT / "tests" / "fixtures" / "sources" / "kula_rss" / "empty.html").read_bytes()
    requests = []

    class Board(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_response(http_status)
            if http_status == 429:
                self.send_header("Retry-After", "120")
            self.end_headers()
            if http_status == 200:
                self.wfile.write(content)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Board) as site:
        thread = threading.Thread(target=site.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{site.server_port}/example"
            write_json_atomic(track_dir / "sources.json", {
                "schema_version": 1, "track": TRACK, "track_terms": ["privacy"],
                "sources": [{**SOURCE, "url": url, "discovery_mode": mode}],
            })
            result = run_cmd(
                sys.executable, str(REPO_ROOT / "scripts" / "integrate_next_source.py"),
                "--track", TRACK, "--today", TODAY, "--source", "example", *review_args,
                "--coder-bin", str(coder), "--max-attempts", "1",
                env={**os.environ, "JOB_AGENT_ROOT": str(root)}, cwd=root,
            )
        finally:
            site.shutdown()
            thread.join(timeout=5)

    assert result.returncode == 1, result.stderr
    state = read_queue(track_dir)["example"]["integration"]
    output = json.loads(Path(state["artifacts"]["last_eval"]).read_text())
    ticket = output["integration_ticket"]
    assert ticket["suggested_strategy"] == "dedicated_provider_logic"
    assert ticket["failing_checks"] == failing_checks
    assert ticket["page_evidence"]["status"] == coverage_status
    if defect:
        assert ticket["reviewer_defects"][0]["type"] == defect
        reviewer_input = (root / "review-input.txt").read_text()
        assert ('"kind": "listing_page"' if should_code else '"raw_samples": []') in reviewer_input
    assert (root / "coder-ran").exists() == should_code
    if should_code:
        assert state["status"] == "integration_needed"
    else:
        assert requests == ["/example/feed"]
        assert state["status"] == "deferred"


def test_reviewer_changed_action_in_child_keeps_source_deferred(queue, monkeypatch):
    first_eval = ticket("dedicated_provider_logic", checks=["duplicate_jobs"])
    monkeypatch.setattr(integrate_next_source, "run_discovery", lambda **_: subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(integrate_next_source, "run_eval", lambda **kwargs: eval_to_file(kwargs["output"], first_eval))

    def integrate(**kwargs):
        write_json_atomic(kwargs["summary_output"], {
            "final_status": "blocked", "final_eval": ticket("config_native_filters", suggestion={"filters_needed": ["location"]}),
        })
        return subprocess.CompletedProcess([], 1)

    monkeypatch.setattr(integrate_next_source, "run_source_integration", integrate)

    assert integrate_next_source.main() == 1
    state = read_queue(queue)["example"]["integration"]
    assert state["status"] == "deferred"
    assert state["next_action"] == "config_native_filters"
