from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import sys
import time
from pathlib import Path
import shutil
import subprocess
import threading

import run_setup_preview
import run_setup_worker
import scaffold_track
import setup_contracts


FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "setup"


class _CareersHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
        if self.path == "/careers":
            body = b'<html><body><a href="/jobs/crypto">Senior Cryptography Engineer</a></body></html>'
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/jobs/crypto":
            body = (
                b"<html><body><main>Build production cryptographic protocols in Rust. "
                b"This role is remote within Europe.</main></body></html>"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_error(404)

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return


def _write_fake_provider(path: Path) -> None:
    path.write_text(
        """#!/usr/bin/env python3
import hashlib
import json
import os
from pathlib import Path
import sys

prompt = sys.stdin.read()
begin = prompt.index("BEGIN_INPUT_JSON\\n") + len("BEGIN_INPUT_JSON\\n")
end = prompt.index("\\nEND_INPUT_JSON", begin)
input_payload = json.loads(prompt[begin:end])
input_hash = hashlib.sha256(json.dumps(input_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
role = "source_discovery" if "JOBWATCH_SETUP_WORKER_ROLE=source_discovery" in prompt else "preview_ranker"
with Path(os.environ["FAKE_SETUP_LOG"]).open("a") as handle:
    handle.write(json.dumps({"role": role, "prompt": prompt, "args": sys.argv[1:]}) + "\\n")
if role == "source_discovery":
    payload = {
        "schema_version": 1,
        "kind": "jobwatch_source_pack",
        "setup_id": input_payload["setup_id"],
        "input_hash": input_hash,
        "track_terms": ["cryptography", "privacy engineering"],
        "recommended_sources": [{
            "id": "local_careers",
            "name": "Local Careers",
            "url": input_payload["source_seeds"]["career_pages_or_boards"][0],
            "discovery_mode": "html",
            "cadence_group": "every_run",
            "fit_reason": "Official synthetic careers fixture.",
            "confidence": "high"
        }],
        "follow_up_sources": [],
        "dropped_sources": [],
        "url_corrections": [],
        "match_rule_suggestions": [],
        "recommended_source_ids": ["local_careers"],
        "decisions_needed": [],
        "reference_associations": [{"reference_job_id": r["id"], "source_id": "local_careers", "reason": "Official board"}
                                   for r in input_payload.get("reference_jobs", [])],
        "canaries": input_payload.get("canaries", [])
    }
else:
    judgments = []
    for candidate in input_payload["candidates"]:
        judgments.append({
            "candidate_id": candidate["candidate_id"],
            "disposition": "top_match",
            "score": 9.2,
            "recommendation": "apply_now",
            "match_reasons": ["Direct cryptography, Rust, and Europe-remote evidence."],
            "concerns": []
        })
    payload = {
        "schema_version": 1,
        "kind": "jobwatch_preview_result",
        "setup_id": input_payload["setup_id"],
        "input_hash": input_hash,
        "executive_summary": "One strong synthetic match validates the compact setup preview.",
        "recommended_actions": ["Review the synthetic role."],
        "judgments": judgments
    }
serialized = json.dumps(payload)
output = Path(sys.argv[sys.argv.index("--output-last-message") + 1])
output.write_text(serialized)
"""
    )
    path.chmod(0o755)


def test_guided_setup_uses_two_bounded_workers_and_no_model_scaffolding(
    tmp_path: Path, monkeypatch
) -> None:
    real_popen = subprocess.Popen
    def without_expensive_integration(command, *args, **kwargs):
        forbidden = {"start_source_integration.py", "source_integration.py", "integrate_next_source.py", "eval_source_quality.py", "probe_career_source.py"}
        assert not any(Path(str(part)).name in forbidden for part in command), "First digest must not wait for source quality/integration"
        return real_popen(command, *args, **kwargs)
    monkeypatch.setattr(subprocess, "Popen", without_expensive_integration)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _CareersHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        root = tmp_path / "root"
        (root / "shared").mkdir(parents=True)
        shutil.copytree(Path(__file__).resolve().parents[2] / "shared" / "templates", root / "shared" / "templates")
        setup_dir = root / "artifacts" / "setup" / "20260720T155600Z-a1b2c3d4"
        setup_path = setup_dir / "setup.json"
        setup = json.loads((FIXTURES / "setup.json").read_text())
        setup["source_seeds"]["career_pages_or_boards"] = [
            f"http://127.0.0.1:{server.server_port}/careers"
        ]
        setup["reference_jobs"] = [{"id": "interesting", "url": f"http://127.0.0.1:{server.server_port}/jobs/crypto",
            "title": "Senior Cryptography Engineer", "relevance": "Hands-on protocol work"}]
        setup["canaries"] = [{"id": "live_example", "source_id": "local_careers", "reference_job_id": "interesting",
            "url": setup["reference_jobs"][0]["url"], "title": "Senior Cryptography Engineer", "provenance": "user_supplied",
            "availability": "live", "scope": "in_scope", "checked_on": "2026-07-20",
            "evidence_url": setup["reference_jobs"][0]["url"], "evidence_note": "User confirmed the official posting is open."}]
        setup_contracts.write_setup(setup_path, setup)
        fake = tmp_path / "fake-codex"
        log_path = tmp_path / "worker.log"
        _write_fake_provider(fake)
        monkeypatch.setenv("FAKE_SETUP_LOG", str(log_path))

        pack, _ = run_setup_worker.run_worker(
            role="source_discovery",
            input_path=setup_path,
            output_path=setup_dir / "source-pack.json",
            provider="codex",
            agent_bin_value=str(fake),
            model=None,
            reasoning=None,
            timeout_seconds=30,
        )
        confirmed = setup_contracts.apply_source_selection(setup_contracts.load_setup(setup_path), pack)
        setup_contracts.write_setup(setup_path, confirmed)
        assert [json.loads(line)["role"] for line in log_path.read_text().splitlines()] == ["source_discovery"]

        scaffold = scaffold_track.scaffold_track(setup_path, root=root)
        assert scaffold["status"] == "created"
        assert [json.loads(line)["role"] for line in log_path.read_text().splitlines()] == ["source_discovery"]

        preview = run_setup_preview.run_first_preview(
            setup_path,
            root=root,
            today="2026-07-20",
            provider="codex",
            agent_bin=str(fake),
            model=None,
            reasoning=None,
            worker_timeout_seconds=30,
            discovery_timeout_seconds=30,
        )

        invocations = [json.loads(line) for line in log_path.read_text().splitlines()]
        assert [item["role"] for item in invocations] == ["source_discovery", "preview_ranker"]
        args = invocations[1]["args"]
        assert args[args.index("-m") + 1] == "gpt-6.2-sol"
        assert 'model_reasoning_effort="medium"' in args
        assert "Static HTML enumeration" not in invocations[1]["prompt"]
        assert "BEGIN_INPUT_JSON" in invocations[1]["prompt"]
        context = json.loads(Path(preview["preview_context"]).read_text())
        assert context["reference_jobs"][0]["relevance"] == "Hands-on protocol work"
        assert context["reference_jobs"][0]["source_id"] == "local_careers"
        track_dir = root / "tracks/applied_crypto"
        assert json.loads((track_dir / "reference_jobs.json").read_text())["reference_jobs"] == context["reference_jobs"]
        integration = json.loads((track_dir / "source_state.json").read_text())["sources"]["local_careers"]["integration"]
        assert integration["status"] == "pending"  # Expensive quality/integration has not run before the digest.
        assert integration["canaries"][0]["provenance"] == "user_supplied"
        assert preview["candidates_ranked"] == 1
        assert Path(preview["digest_json"]).is_file()
        markdown = Path(preview["digest_markdown"]).read_text()
        assert "Senior Cryptography Engineer" in markdown
        assert "One strong synthetic match" in markdown
        assert (root / "tracks" / "applied_crypto" / "seen_jobs.json").read_text().count("Senior Cryptography Engineer") == 1

        monkeypatch.setattr(subprocess, "Popen", real_popen)
        launcher = Path(__file__).resolve().parents[2] / "scripts/start_source_integration.py"
        launch = subprocess.run([sys.executable, str(launcher), "--track", "applied_crypto", "--limit", "3"],
                                capture_output=True, check=True, timeout=10,
                                env=dict(os.environ, JOB_AGENT_ROOT=str(root), JOB_AGENT_TODAY="2026-07-20",
                                         JOB_AGENT_BIN=str(fake)))
        batch = json.loads(launch.stdout)
        progress = root / "artifacts/maintenance/applied_crypto/batches" / batch["batch_id"] / "progress.json"
        for _ in range(300):
            result = json.loads(progress.read_text())
            if result["status"] == "completed":
                break
            time.sleep(.05)
        assert result["items"]["local_careers"]["matched"] == 1
        summary = subprocess.run([sys.executable, str(launcher), "--track", "applied_crypto",
                                  "--results", batch["batch_id"]], capture_output=True, check=True, timeout=10,
                                 env=dict(os.environ, JOB_AGENT_ROOT=str(root), JOB_AGENT_TODAY="2026-07-20"))
        assert json.loads(summary.stdout)["items"][0]["matched"] == 1
        assert result["used"]["models"] == 0 and Path(preview["digest_markdown"]).read_text() == markdown
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_zero_candidate_preview_skips_ranker_and_renders_empty_digest(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "root"
    (root / "shared").mkdir(parents=True)
    shutil.copytree(Path(__file__).resolve().parents[2] / "shared" / "templates", root / "shared" / "templates")
    setup_dir = root / "artifacts" / "setup" / "20260720T155600Z-a1b2c3d4"
    setup_path = setup_dir / "setup.json"
    setup = setup_contracts.write_setup(setup_path, json.loads((FIXTURES / "setup.json").read_text()))
    pack = json.loads((FIXTURES / "source-pack.json").read_text())
    pack["input_hash"] = setup_contracts.artifact_hash(setup)
    setup_contracts.write_setup(setup_path, setup_contracts.apply_source_selection(setup, pack))
    scaffold_track.scaffold_track(setup_path, root=root)
    discovery_path = root / "artifacts" / "discovery" / "applied_crypto" / "2026-07-20.json"
    discovery_path.parent.mkdir(parents=True)
    discovery_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "track": "applied_crypto",
                "today": "2026-07-20",
                "generated_at": "2026-07-20T10:00:00Z",
                "mode": "discover",
                "sources": [
                    {
                        "source_id": "example_labs",
                        "source": "Example Labs",
                        "source_url": "https://jobs.example.test/careers",
                        "discovery_mode": "html",
                        "cadence_group": "every_3_runs",
                        "last_checked": None,
                        "due_today": True,
                        "status": "complete",
                        "listing_pages_scanned": 1,
                        "search_terms_tried": ["cryptography"],
                        "result_pages_scanned": "1 listing page",
                        "direct_job_pages_opened": 0,
                        "enumerated_jobs": 12,
                        "matched_jobs": 0,
                        "limitations": [],
                        "candidates": [],
                    }
                ],
            }
        )
        + "\n"
    )
    fake = tmp_path / "fake-codex"
    log_path = tmp_path / "worker.log"
    _write_fake_provider(fake)
    monkeypatch.setenv("FAKE_SETUP_LOG", str(log_path))

    preview = run_setup_preview.run_first_preview(
        setup_path,
        root=root,
        today="2026-07-20",
        provider="codex",
        agent_bin=str(fake),
        model=None,
        reasoning=None,
        worker_timeout_seconds=30,
        discovery_timeout_seconds=30,
        discovery_artifact=discovery_path,
    )

    assert not log_path.exists()
    assert preview["candidates_ranked"] == 0
    assert preview["worker"]["status"] == "skipped"
    result = json.loads(Path(preview["preview_result"]).read_text())
    assert result["judgments"] == []
    digest = json.loads(Path(preview["digest_json"]).read_text())
    assert digest["runs"][0]["top_matches"] == []
    assert Path(preview["digest_markdown"]).is_file()
