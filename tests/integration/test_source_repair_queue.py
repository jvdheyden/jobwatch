"""Queue contract through selection, persistence, rendering and escalation."""

import json
import subprocess
import sys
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
