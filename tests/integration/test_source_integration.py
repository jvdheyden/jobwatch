"""Manual CLI migration and parity with queued checks."""
import json
import subprocess
import sys

import pytest

from test_source_maintenance import read, site


@pytest.mark.parametrize("extra", [
    ["--source", "Sample Jobs", "--canary-title", "Privacy Engineer", "--max-attempts", "3"],
    ["--source-id", "board", "--artifact-path", "/tmp/old.json"],
    ["--maintenance", "check", "--source-id", "board", "--coder-bin", "bad"],
    ["--maintenance", "check", "--source-id", "board", "--approve", "a" * 64],
])
def test_retired_invocation_cannot_read_or_dispatch(site, monkeypatch, extra):
    before = site.state_files()
    monkeypatch.setenv("JOBWATCH_QUEUED_SOURCE_INTEGRATION", "1")
    monkeypatch.setenv("JOB_AGENT_PROVIDER", "invalid")
    result = subprocess.run([sys.executable, str(site.installation / "scripts/source_integration.py"),
                             "--track", "example", *extra], text=True, capture_output=True)
    assert result.returncode == 2 and "--maintenance" in result.stderr
    if "--maintenance" not in extra:
        assert "eval_source_quality.py" in result.stderr and "--source-id" in result.stderr
    assert not site.requests and not site.runs.exists() and site.state_files() == before


def test_manual_and_queue_use_identical_decision_and_scoped_evidence(site, monkeypatch):
    monkeypatch.setenv("JOBWATCH_QUEUED_SOURCE_INTEGRATION", "1")
    result = subprocess.run([sys.executable, str(site.installation / "scripts/integrate_next_source.py"),
                             "--track", "example", "--source", "Sample Jobs"], capture_output=True, text=True)
    assert result.returncode == 1, result.stderr
    queued = read(site.runs / json.loads(result.stdout)["results"]["board"]["run_id"] / "summary.json")
    manual = site.run("check")
    assert manual["run_id"] != queued["run_id"]
    assert read(site.runs / manual["run_id"] / "inputs.json") == read(site.runs / queued["run_id"] / "inputs.json")
    assert manual["diagnosis"] == queued["diagnosis"]
    assert manual["matched"] == queued["matched"] == 1
    assert manual["approval"] != queued["approval"]
    count = len(site.requests)
    site.run("apply-config", "--from-check", manual["run_id"], "--approve", queued["approval"], code=1)
    assert len(site.requests) == count and not (site.root / "agents").exists()
