import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

import integrate_next_source
from scripts import start_source_integration

def test_get_eligible_sources_selects_pending_sources(tmp_path):
    tracks_dir = tmp_path / "tracks"
    track_dir = tracks_dir / "test_track"
    track_dir.mkdir(parents=True)
    
    sources_json = track_dir / "sources.json"
    sources_json.write_text(json.dumps({
        "schema_version": 1,
        "track": "test_track",
        "track_terms": [],
        "sources": [
            {"id": "eligible1", "name": "Eligible 1", "url": "url1", "cadence_group": "every_run", "discovery_mode": "html"},
            {"id": "eligible2", "name": "Eligible 2", "url": "url2", "cadence_group": "every_run", "discovery_mode": "html"},
            {"id": "ignored", "name": "Ignored", "url": "url3", "cadence_group": "every_run", "discovery_mode": "html"},
        ]
    }))
    
    source_state_json = track_dir / "source_state.json"
    source_state_json.write_text(json.dumps({
        "schema_version": 1,
        "track": "test_track",
        "sources": {
            "eligible1": {"integration": {"status": "pending", "priority": 10}},
            "eligible2": {"integration": {"status": "integration_needed", "priority": 5}},
            "ignored": {"integration": {"status": "pass"}},
        }
    }))
    
    with patch("scripts.start_source_integration.ROOT", tmp_path):
        # Test --all-eligible
        sources = start_source_integration.get_eligible_sources(
            "test_track", source_query=None, limit=None, all_eligible=True, today="2026-04-26"
        )
        assert sources == ["eligible1", "eligible2"]
        
        # Test --limit 1
        sources = start_source_integration.get_eligible_sources(
            "test_track", source_query=None, limit=1, all_eligible=False, today="2026-04-26"
        )
        assert sources == ["eligible1"]
        
        # Test --source
        sources = start_source_integration.get_eligible_sources(
            "test_track", source_query="Eligible 2", limit=None, all_eligible=False, today="2026-04-26"
        )
        assert sources == ["eligible2"]


@pytest.mark.parametrize(("flags", "network_seconds", "reviewer_seconds"), [
    ([], "20", "120"),
    (["--timeout-seconds", "7"], "7", "120"),
    (["--reviewer-timeout-seconds", "45"], "20", "45"),
    (["--timeout-seconds", "7", "--reviewer-timeout-seconds", "45"], "7", "45"),
])
def test_queued_integration_forwards_timeouts_through_config_retry(
    tmp_path, monkeypatch, flags, network_seconds, reviewer_seconds,
):
    track_dir = tmp_path / "tracks" / "test"
    track_dir.mkdir(parents=True)
    (track_dir / "sources.json").write_text(json.dumps({
        "schema_version": 1, "track": "test", "track_terms": [],
        "sources": [{
            "id": "example", "name": "Example", "url": "https://jobs.example.com/search",
            "cadence_group": "every_run", "discovery_mode": "html",
        }],
    }))
    (track_dir / "source_state.json").write_text(json.dumps({
        "schema_version": 1, "track": "test", "sources": {
            "example": {"last_checked": None, "integration": {
                "status": "pending", "suggested_search_terms": ["Security"],
            }},
        },
    }))
    monkeypatch.setattr(start_source_integration, "ROOT", tmp_path)
    monkeypatch.setattr(integrate_next_source, "ROOT", tmp_path)
    monkeypatch.setenv("JOB_AGENT_ROOT", str(tmp_path))
    monkeypatch.setattr(integrate_next_source, "apply_runtime_env", lambda **_: None)
    spawn = Mock(return_value=Mock(pid=1234))
    monkeypatch.setattr(start_source_integration.subprocess, "Popen", spawn)
    monkeypatch.setattr(sys, "argv", [
        "start_source_integration.py", "--track", "test", "--source", "example",
        "--today", "2026-04-02", *flags,
    ])
    assert start_source_integration.main() == 0
    spawn.assert_called_once()
    worker_command = spawn.call_args.args[0]
    assert Path(worker_command[1]).name == "integrate_next_source.py"

    eval_tickets = iter([
        {"suggested_strategy": "config_terms_override", "config_suggestion": {"search_terms": ["Security"]}},
        {
            "suggested_strategy": "dedicated_provider_logic", "failing_checks": ["duplicate_jobs"],
            "primary_evidence": ["The same job was returned twice under the same posting identity."],
        },
    ])
    commands = []

    def fake_run(command, **kwargs):
        script = Path(command[1]).name
        commands.append(script)
        assert "timeout" not in kwargs
        if script != "render_sources_md.py":
            assert command[command.index("--timeout-seconds") + 1] == network_seconds
        if script in {"eval_source_quality.py", "source_integration.py"}:
            assert command[command.index("--reviewer-timeout-seconds") + 1] == reviewer_seconds
        if script == "discover_jobs.py":
            assert "--reviewer-timeout-seconds" not in command
        elif script == "eval_source_quality.py":
            output = Path(command[command.index("--output") + 1])
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps({
                "final_status": "integration_needed", "integration_ticket": next(eval_tickets),
            }))
        elif script == "source_integration.py":
            assert kwargs["env"]["JOBWATCH_QUEUED_SOURCE_INTEGRATION"] == "1"
            output = Path(command[command.index("--summary-output") + 1])
            output.write_text(json.dumps({"final_status": "pass"}))
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(integrate_next_source.subprocess, "run", fake_run)
    monkeypatch.setattr(sys, "argv", worker_command[1:])
    assert integrate_next_source.main() == 0
    assert commands == [
        "discover_jobs.py", "eval_source_quality.py", "render_sources_md.py",
        "discover_jobs.py", "eval_source_quality.py", "source_integration.py",
    ]
