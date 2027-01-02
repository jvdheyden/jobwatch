"""Private development copies and the two files a local repair may return."""

from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import subprocess
from urllib.parse import urlsplit

from candidate_reviews import fingerprint
from source_config import read_json_payload, write_json_atomic


REGRESSION = "tests/test_provider_regression.py"
GUIDES = (".agents/skills/testing/SKILL.md", "docs/testing.md", "docs/contributing/adding-sources.md")
AUTH = {
    "codex": ("CODEX_HOME", "CODEX_API_KEY", "OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_ORG_ID"),
    "claude": ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY",
               "ANTHROPIC_BASE_URL", "CLAUDE_CODE_EFFORT_LEVEL", "ANTHROPIC_MODEL"),
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT",
               "GOOGLE_CLOUD_LOCATION", "GOOGLE_GENAI_USE_VERTEXAI", "GEMINI_SANDBOX", "GEMINI_CLI_HOME", "GEMINI_MODEL"),
}


def coder_env(env, provider, workspace):
    """Retain local CLI login, model and permissions without passing the track environment."""
    keys = {"HOME", "PATH", "USER", "LANG", "TERM", "SHELL", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
            "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS",
            "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS",
            "JOB_AGENT_CODER_TIER", *AUTH[provider]}
    prefix = f"JOB_AGENT_{provider.upper()}_"
    child = {k: v for k, v in env.items() if k in keys or k.startswith(prefix)}
    child.update(JOB_AGENT_ROOT=str(workspace), JOB_AGENT_PROVIDER=provider, PYTHONDONTWRITEBYTECODE="1",
                 PYTEST_ADDOPTS="-p no:cacheprovider")
    return child


def development_files(root: Path):
    """Snapshot public code and tests. Exclude local helpers, caches and untracked files."""
    if (root / ".git").exists():
        names = subprocess.check_output(
            ["git", "-C", str(root), "ls-files", "-z", "--", "scripts", "tests", *GUIDES],
            text=True, timeout=10,
        ).split("\0")
    else:
        # Source distribution or temporary test installation.
        names = [str(p.relative_to(root)) for folder in ("scripts", "tests")
                 for p in (root / folder).rglob("*") if p.is_file()]
        names.extend(name for name in GUIDES if (root / name).is_file())
    files = {}
    for name in names:
        if not name or {"local", "tmp", "__pycache__", ".pytest_cache"}.intersection(Path(name).parts):
            continue
        if name not in GUIDES and not name.startswith("tests/fixtures/sources/") and not name.endswith((".py", ".pem")):
            continue
        path = root / name
        if path.resolve() != path or not path.is_file() or name == REGRESSION:
            raise ValueError(f"Unexpected development file: {name}")
        files[name] = path.read_bytes()
    return files


def capabilities(files, modes):
    suites = {"tests/contract/test_discovery_transport.py"}
    for mode in modes:
        contract = json.loads(files[f"tests/fixtures/sources/{mode}/contract.json"])
        for capability in contract["capabilities"].values():
            suites.update("tests/" + path for path in capability["tests"])
    return sorted(suites)


def dependencies(files, modes):
    # Other unit tests, guides and unrelated scripts need not invalidate a verified repair.
    suites = capabilities(files, modes)
    prefixes = ("scripts/discover/", "scripts/health/", "tests/contract/", "tests/offline/",
                *(f"tests/fixtures/sources/{mode}/" for mode in modes))
    direct = {"scripts/repair_review.py", "scripts/agent_provider.py",
              "scripts/maintenance_evidence.py", "scripts/provider_repair.py", "scripts/repair_workspace.py",
              "scripts/source_integration.py", "scripts/source_repair.py", "scripts/source_config.py",
              "scripts/source_evidence.py", "scripts/source_quality.py", "scripts/eval_source_quality.py",
              "scripts/sap_odata.py", "scripts/update_source_state.py", "scripts/candidate_reviews.py",
              "tests/conftest.py", "tests/browser_fixtures.py", *suites}
    return fingerprint({name: sha256(value).hexdigest() for name, value in files.items()
                        if name.startswith(prefixes) or name in direct})


def populate(workspace, files):
    for name, body in files.items():
        path = workspace / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)


def _manifest(workspace):
    entries = {}
    for path in workspace.rglob("*"):
        if path.is_symlink() or not (path.is_dir() or path.is_file()) or path.is_file() and path.stat().st_nlink != 1:
            raise ValueError("Unexpected link or special file in repair workspace.")
        if path.is_dir() or {".pytest_cache", "__pycache__"}.intersection(path.parts):
            continue
        entries[str(path.relative_to(workspace))] = (path.stat().st_mode, sha256(path.read_bytes()).hexdigest())
    return entries


def _samples(calls, targets):
    """Show the response shape and windows around the omitted jobs, never whole large feeds."""
    samples = []
    for call in calls:
        text = call["response"]
        if not isinstance(text, str):
            text = json.dumps(text, ensure_ascii=False)
        excerpts = []
        for target in targets:
            for marker in (target["url"], urlsplit(target["url"]).path, target["title"]):
                if marker and marker != "/" and (at := text.find(marker)) >= 0:
                    excerpts.append(text[max(0, at - 1000):at + 2000])
                    break
        if excerpts or not samples:
            samples.append({"path": urlsplit(call["url"]).path, "start": text[:500],
                            "excerpts": list(dict.fromkeys(excerpts))[:5]})
        if len(samples) >= 8:
            break
    return samples


def prepare(workspace, files, plan, baseline, previous):
    # Never clone a checkout or mount the live track, history or test environment.
    suites = capabilities(files, plan["modes"])
    populate(workspace, {k: v for k, v in files.items() if k in suites or k.startswith(
        ("scripts/discover/", "tests/contract/", "tests/fixtures/sources/", "tests/unit/"))
        or k in (*GUIDES, "tests/conftest.py", "tests/browser_fixtures.py", "tests/offline/sitecustomize.py",
                 "scripts/source_config.py", "scripts/source_evidence.py", "scripts/sap_odata.py",
                 "scripts/update_source_state.py")})
    if previous:
        populate(workspace, previous)
    inputs = read_json_payload(baseline / "inputs.json")
    feed = read_json_payload(baseline / "feed.json")
    # Keep only public response samples. No request headers, cookies, POST data or canary notes.
    samples = _samples(feed["calls"], plan["targets"])
    write_json_atomic(workspace / "evidence.json", {
        "mode": inputs["source"]["discovery_mode"], "terms": inputs["terms"],
        "targets": plan["targets"], "requests": samples,
    })
    return _manifest(workspace)


def collect(workspace, before, plan):
    after = _manifest(workspace)
    allowed = {plan["file"], REGRESSION}
    changed = {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)}
    if changed - allowed or not allowed <= after.keys() or not changed:
        raise ValueError("Expected only the registered provider and a new focused regression test.")
    result = {key: (workspace / key).read_bytes() for key in allowed}
    for key, body in result.items():
        if not body.strip() or len(body) > 512 * 1024:
            raise ValueError(f"Empty or oversized {key}.")
        body.decode()
    if sha256(result[plan["file"]]).hexdigest() == plan["base"]:
        raise ValueError("The provider was not changed.")
    return result
