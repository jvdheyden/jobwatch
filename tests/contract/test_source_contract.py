from __future__ import annotations

import ast
import json
from functools import cache
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlparse

import pytest

from discover import core, http, runner, track_filters
from discover.pacing import RequestDeferred
from discover.registry import SourceAdapter, load_registry
from discover.sources import browser as browser_provider


TERMS = ["cryptography", "zero-knowledge", "security"]
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "sources"


def _contract(mode):
    path = FIXTURES / mode / "contract.json"
    assert path.is_file(), f"{mode}: add {path} with independently reviewed expected jobs and capability checks"
    return json.loads(path.read_text())


def _fixture_dir(repo_root, mode):
    return FIXTURES / mode


def _source_for_mode(mode):
    return core.SourceConfig(**_contract(mode)["source"], discovery_mode=mode,
                             last_checked=None, cadence_group="every_run")


def _provider_modes() -> list[tuple[str, SourceAdapter]]:
    return sorted(load_registry().items())


class _RaisingChromium:
    def launch(self, headless: bool = True):
        del headless
        raise RuntimeError(
            "BrowserType.launch: Executable doesn't exist at /tmp/chromium/chrome\n"
            "Please run the following command to download new browsers:\n"
            "playwright install"
        )


class _MissingBrowserContext:
    def __enter__(self):
        return type("FakePlaywright", (), {"chromium": _RaisingChromium()})()

    def __exit__(self, exc_type, exc, tb):
        del exc_type, exc, tb
        return False


def _install_missing_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_provider, "load_sync_playwright", lambda: _MissingBrowserContext)


def _install_fixture(monkeypatch: pytest.MonkeyPatch, fixture_dir: Path, stem: str) -> None:
    if "playwright.sync_api" in load_registry()[fixture_dir.name].requires:
        # A browser fixture must exercise the DOM. Ordinary HTTP paths need
        # their own paced scenario even if the adapter also drives a browser.
        def unexpected_http(*args, **kwargs):
            pytest.fail(f"{fixture_dir.name}: add a mixed HTTP scenario for this browser fixture")

        monkeypatch.setattr(http, "urlopen", unexpected_http)
        monkeypatch.setattr(http, "build_opener", unexpected_http)
        from browser_fixtures import install_browser
        path = fixture_dir / f"{stem}.json"
        assert path.is_file(), f"Missing required browser fixture: {path}"
        return install_browser(monkeypatch, json.loads(path.read_text()))
    monkeypatch.setattr(browser_provider, "load_sync_playwright",
                        lambda: pytest.fail("Unexpected browser on the HTTP fixture path"))
    html_path = fixture_dir / f"{stem}.html"
    json_path = fixture_dir / f"{stem}.json"
    installed = False
    if html_path.exists():
        html = html_path.read_text()
        monkeypatch.setattr(http, "fetch_text", lambda url, timeout_seconds, headers=None: html)
        monkeypatch.setattr(http, "fetch_text_ipv4", lambda url, timeout_seconds: html)
        installed = True
    if json_path.exists():
        payload = json.loads(json_path.read_text())
        monkeypatch.setattr(
            http,
            "fetch_json",
            lambda url, timeout_seconds, headers=None, **kwargs: payload[url] if isinstance(payload, dict) and url in payload else payload,
        )
        monkeypatch.setattr(http, "post_json", lambda url, data, timeout_seconds, headers=None, **kwargs: payload)
        installed = True
    if installed:
        return
    pytest.fail(f"Missing required provider fixture: expected {html_path} or {json_path}")


@pytest.mark.parametrize(("mode", "adapter"), _provider_modes())
@pytest.mark.parametrize("case", ["response", "empty", "duplicates"])
def test_provider_extraction_contract(mode, adapter, case, repo_root, monkeypatch):
    contract = _contract(mode)
    expected = [] if case == "empty" else contract.get(f"{case}_expected", contract["expected"])
    assert contract["expected"] or not adapter.emits_candidates, f"{mode}: emitting providers need nonempty ground truth"
    browser = _install_fixture(monkeypatch, _fixture_dir(repo_root, mode), case)
    source = _source_for_mode(mode)
    coverage = adapter.discover(source, contract["terms"], 5)
    assert isinstance(coverage, core.Coverage)
    assert coverage.source == source.source
    assert coverage.source_url == source.url
    assert coverage.discovery_mode == mode
    assert coverage.cadence_group == source.cadence_group
    assert coverage.status in {"complete", "partial", "failed"}
    assert coverage.result_pages_scanned
    assert coverage.matched_jobs == len(coverage.candidates)
    assert coverage.enumerated_jobs >= coverage.matched_jobs
    if case == "empty":
        assert coverage.status == contract["empty_status"]
    else:
        assert coverage.status != "failed"
    if coverage.status != "complete":
        assert coverage.limitations
    if adapter.emits_candidates:
        assert coverage.search_terms_tried == contract.get("search_terms_tried", contract["terms"])
    else:
        assert not coverage.candidates
        assert coverage.limitations, "Non-emitting probes must explain their limitations"
    actual = {c.url: c for c in coverage.candidates}
    assert len(actual) == len(coverage.candidates), "Duplicate candidate URLs"
    assert set(actual) == {c["url"] for c in expected}, f"{mode}/{case}: expected vacancies were missed or unexpected links admitted"
    snapshot = runner.coverage_to_dict(coverage)
    serialized = {candidate["url"]: candidate for candidate in snapshot["candidates"]}
    for wanted in expected:
        candidate = actual[wanted["url"]]
        for field, value in wanted.items():
            assert serialized[wanted["url"]][field] == value, f"{mode}/{case}: {field} for {wanted['url']}"
        assert candidate.employer
        assert candidate.source_url == source.url
        assert candidate.matched_terms
        assert set(candidate.matched_terms) <= set(contract["terms"])
        assert candidate.notes
        assert urlparse(candidate.url).scheme in {"http", "https"}
    diagnostics = snapshot["description_coverage"]
    assert snapshot["status"] == coverage.status
    assert diagnostics["total"] == len(expected)
    assert diagnostics["total"] == diagnostics["usable"] + diagnostics["ambiguous"] + diagnostics["missing"]
    assert diagnostics["usable_fraction"] == (diagnostics["usable"] / len(expected) if expected else None)
    assert diagnostics["truncated"] == sum(c.description_truncated for c in coverage.candidates)
    for candidate in snapshot["candidates"]:
        assert candidate["description_quality"] in {"usable", "ambiguous", "missing"}
        assert candidate["description_source"] in {
            "listing_api", "detail_api", "structured_data", "html", "browser", "feed", "unknown",
        }
        assert candidate["description_failure_reason"] in {
            None, "rate_limited", "access_denied", "timeout", "budget_exhausted", "request_deferred",
            "empty_response", "application_shell", "extraction_failed", "unknown",
        }
        if not candidate["description"].strip():
            assert candidate["description_quality"] == "missing"
            assert candidate["description_source"] == "unknown"
    if browser:
        assert browser.page.visited, "Provider must navigate the browser"
        assert browser.closed, "Provider must release the browser"


def test_secunet_jobboard_enriches_kept_candidates_from_jobposting_json_ld(
    monkeypatch: pytest.MonkeyPatch,
):
    listing_html = """
    <html><body>
      <a href="https://jobs.secunet.com/Security-Engineer-de-j123.html">Security Engineer</a>
    </body></html>
    """
    detail_html = """
    <html><body>
      <header>Navigation and employer marketing must not become role detail.</header>
      <script type="application/ld+json">
        {
          "@context": "https://schema.org",
          "@type": "JobPosting",
          "title": "Security Engineer (m/w/d)",
          "description": "&lt;p&gt;Develop high-assurance products for public-sector customers.&lt;/p&gt;",
          "responsibilities": "&lt;ul&gt;&lt;li&gt;Design cryptographic protocols and review security architectures.&lt;/li&gt;&lt;li&gt;Implement secure services in Rust.&lt;/li&gt;&lt;/ul&gt;",
          "qualifications": "&lt;ul&gt;&lt;li&gt;Experience with applied cryptography and embedded security.&lt;/li&gt;&lt;li&gt;Strong software engineering skills.&lt;/li&gt;&lt;/ul&gt;",
          "jobBenefits": "Flexible work and individual professional development."
        }
      </script>
      <footer>Cookie settings and generic careers content.</footer>
    </body></html>
    """
    fetched_urls: list[str] = []

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        assert timeout_seconds == 5
        fetched_urls.append(url)
        if url.endswith("-j123.html"):
            return detail_html
        return listing_html

    monkeypatch.setattr(http, "fetch_text", fake_fetch_text)

    coverage = core.discover_source(_source_for_mode("secunet_jobboard"), TERMS, 5)

    assert coverage.status == "complete"
    assert coverage.direct_job_pages_opened == 1
    assert len(fetched_urls) == 2
    candidate = coverage.candidates[0]
    assert candidate.title == "Security Engineer (m/w/d)"
    assert "Tasks: Design cryptographic protocols and review security architectures." in candidate.notes
    assert "Qualifications: Experience with applied cryptography and embedded security." in candidate.notes
    assert "Develop high-assurance products" in candidate.description
    assert "Implement secure services in Rust." in candidate.description
    assert "employer marketing" not in candidate.description
    assert "Cookie settings" not in candidate.description
    assert "<li>" not in candidate.description


def test_thales_html_enriches_kept_candidates_from_detail_pages(monkeypatch: pytest.MonkeyPatch):
    listing_html = """
    <html><body>
      <a href="/global/en/job/123/security-engineer">Security Engineer</a>
      <script>window.__DATA__ = {"eagerLoadRefineSearch":{"hits":1,"totalHits":1,"data":{"jobs":[{"reqId":"123","jobSeqNo":"THALES123","title":"Security Engineer","cityStateCountry":"Munich, Germany","descriptionTeaser":"Build cryptography systems.","category":"Security"}]}}};</script>
    </body></html>
    """
    detail_html = """
    <html><body>
      <script type="application/ld+json">
        {
          "@context": "https://schema.org",
          "@type": "JobPosting",
          "description": "&lt;h2&gt;Responsibilities&lt;/h2&gt;&lt;p&gt;Design cryptography services for secure identity products.&lt;/p&gt;&lt;h2&gt;Qualifications&lt;/h2&gt;&lt;p&gt;Experience with applied security engineering and production cryptography.&lt;/p&gt;&lt;h2&gt;Benefits&lt;/h2&gt;&lt;p&gt;Competitive salary and flexible benefits.&lt;/p&gt;&lt;h2&gt;About Thales&lt;/h2&gt;&lt;p&gt;This company overview should not be copied into notes.&lt;/p&gt;"
        }
      </script>
    </body></html>
    """
    fetched_urls: list[str] = []

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        assert timeout_seconds == 5
        fetched_urls.append(url)
        if "/global/en/job/123/" in url:
            return detail_html
        return listing_html

    monkeypatch.setattr(http, "fetch_text", fake_fetch_text)

    coverage = core.discover_source(_source_for_mode("thales_html"), ["cryptography"], 5)

    assert coverage.status == "complete"
    assert coverage.direct_job_pages_opened == 1
    assert len(fetched_urls) == 2
    candidate = coverage.candidates[0]
    assert candidate.title == "Security Engineer"
    assert "Tasks: Design cryptography services for secure identity products." in candidate.notes
    assert "Qualifications: Experience with applied security engineering and production cryptography." in candidate.notes
    assert "Compensation: Competitive salary and flexible benefits." in candidate.notes
    assert "<p>" not in candidate.notes
    assert "company overview" not in candidate.notes


@pytest.mark.parametrize(("mode", "_adapter"), _provider_modes())
@pytest.mark.parametrize("error", [URLError("fixture network failure"), ValueError("malformed response: invalid JSON/XML")], ids=["network", "decode"])
def test_provider_transport_failure_is_truthful(mode, _adapter, monkeypatch, error):
    monkeypatch.setattr("time.sleep", lambda seconds: None)  # provider pauses between refused requests
    if "playwright.sync_api" in _adapter.requires:
        from browser_fixtures import install_browser
        install_browser(monkeypatch, [{}], error=error)

    def raise_url_error(url: str, timeout_seconds: int, headers: dict[str, str] | None = None, **kwargs):
        del url, timeout_seconds, headers
        raise error

    monkeypatch.setattr(http, "fetch_text", raise_url_error)
    monkeypatch.setattr(http, "fetch_json", raise_url_error)
    monkeypatch.setattr(http, "post_json", lambda url, data, timeout_seconds, headers=None, **kwargs: raise_url_error(url, timeout_seconds))

    coverage = core.discover_source(_source_for_mode(mode), TERMS, 5)

    assert coverage.status in {"failed", "partial"}
    assert coverage.matched_jobs == 0
    assert coverage.candidates == []
    assert coverage.limitations


@pytest.mark.parametrize("mode", [mode for mode, adapter in _provider_modes() if "playwright.sync_api" not in adapter.requires])
def test_suspension_cannot_silently_remove_fixture_matches(mode, tmp_path, monkeypatch):
    """Interrupt each HTTP read, including the ones after initial term matching."""
    contract = _contract(mode)
    source = _source_for_mode(mode)
    expected = {job["url"] for job in contract.get("response_expected", contract["expected"])}
    _install_fixture(monkeypatch, FIXTURES / mode, "response")
    calls = []
    limit = None

    def bounded(fetch):
        def request(url, *args, **kwargs):
            if len(calls) == limit:
                raise RequestDeferred("Fixture deadline reached")
            calls.append(url)
            return fetch(url, *args, **kwargs)
        return request

    for name in ("fetch_text", "fetch_text_ipv4", "fetch_json", "post_json"):
        monkeypatch.setattr(http, name, bounded(getattr(http, name)))

    healthy = core.discover_source(source, contract["terms"], 5)
    assert calls and healthy.status != "failed"
    if len(calls) > 1:
        assert set(contract["pacing"]) - {"listing", "post"}, "Declare and exercise the additional reads"
    assert {job.url for job in healthy.candidates} == expected
    # In addition to the manifest identities, check that a rule satisfied by
    # the full searchable text cannot silently lose a job on a shorter read.
    if expected:
        (tmp_path / "demo").mkdir()
        (tmp_path / "demo" / "match_rules.json").write_text(json.dumps({
            "schema_version": 1, "track": "demo", "rules": [{
                "id": "full-evidence", "source_names": [source.source],
                "keep_if_any_text_term": [track_filters.candidate_searchable_text(c) for c in healthy.candidates],
            }],
        }))

    for limit in range(len(calls)):
        calls.clear()
        result = core.discover_source(source, contract["terms"], 5)
        assert len(calls) == limit
        if result.status == "complete":
            assert {job.url for job in result.candidates} == expected
        track_filters.filter_coverage_for_track("demo", result, tmp_path)
        if result.status == "complete":
            assert limit > 0
            assert {job.url for job in result.candidates} == expected
        else:
            assert result.status in {"partial", "failed"} and result.limitations


@pytest.mark.parametrize(
    ("mode", "adapter"),
    [(mode, adapter) for mode, adapter in _provider_modes() if "playwright.sync_api" in adapter.requires],
)
def test_browser_provider_missing_browser_binaries_returns_partial(
    mode: str,
    adapter: SourceAdapter,
    monkeypatch: pytest.MonkeyPatch,
):
    _install_missing_browser(monkeypatch)

    coverage = adapter.discover(_source_for_mode(mode), TERMS, 5)

    assert coverage.status == "partial"
    assert coverage.matched_jobs == 0
    assert coverage.candidates == []
    assert coverage.limitations == [
        "Playwright browser binaries are not installed; run ./.venv/bin/python -m playwright install chromium"
    ]


@cache
def _test_module(path):
    tests = FIXTURES.parents[1]
    suite = (tests / path).resolve()
    return (suite.is_relative_to(tests) and suite.is_file() and suite.match("test_*.py")
            and any(isinstance(node, ast.FunctionDef) and node.name.startswith("test_")
                    for node in ast.walk(ast.parse(suite.read_text()))))


@pytest.mark.parametrize(("mode", "adapter"), _provider_modes())
def test_registered_provider_has_explicit_capability_evidence(mode, adapter):
    contract = _contract(mode)
    capabilities = contract["capabilities"]
    assert set(capabilities) == {"pagination", "details", "browser"}
    for capability, evidence in capabilities.items():
        assert isinstance(evidence["note"], str) and evidence["note"].strip(), f"{mode}: explain {capability}"
        assert isinstance(evidence["tests"], list)
        for path in evidence["tests"]:
            assert _test_module(path), f"{mode}: missing {capability} regression suite {path}"

    transport = contract["transport"]
    roles = contract["pacing"]
    assert transport in {"http", "browser", "mixed"}
    assert isinstance(roles, list) and len(roles) == len(set(roles))
    assert set(roles) <= {"listing", "setup", "page", "cursor", "search", "section", "fallback",
                          "identity", "match", "track", "detail", "post"}
    assert bool(roles) == (transport != "browser")
    assert bool(capabilities["browser"]["tests"]) == (transport != "http")
    if "playwright.sync_api" in adapter.requires:
        assert transport in {"browser", "mixed"}
    else:
        assert transport != "browser"
    if roles:
        assert bool(capabilities["pagination"]["tests"]) == bool({"page", "cursor"} & set(roles))
        if {"match", "identity", "track", "detail"} & set(roles):
            assert capabilities["details"]["tests"]
    if contract["empty_status"] != "complete":
        assert contract["empty_reason"], f"{mode}: explain why an empty fixture is not authoritative"
