"""Exercise every HTTP adapter at the physical transport boundary, without sleeping."""

import json
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import date
from email.message import Message
from io import BytesIO
from urllib.error import HTTPError
from urllib.parse import unquote_plus, urlsplit

import pytest

from browser_fixtures import install_browser
from contract import pacing_cases
from contract.test_source_contract import FIXTURES, _contract, _install_fixture, _provider_modes, _source_for_mode
from discover import core, http, pacing, runner, track_filters
from update_source_state import complete_source_ids


class Wire:
    """Serve the healthy prefix, then interrupt the selected read and any fallback."""

    def __init__(self, monkeypatch):
        self.now = 0.0
        self.calls, self.timeouts = [], []
        self.deadline = 4
        self.stop = self.cut = None
        self.policy = pacing.RequestPolicy(wall=self.clock, monotonic=self.clock, sleep=self.advance, jitter=lambda: 1)
        monkeypatch.setattr(http, "ssl_context", lambda: None)
        monkeypatch.setattr(http, "urlopen", self.open)
        monkeypatch.setattr(http, "build_opener", lambda *handlers: self)  # IPv4 opener
        monkeypatch.setattr(http.time, "monotonic", self.clock)

    def clock(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds

    @contextmanager
    def budget(self):
        token = pacing.policy_context.set(self.policy)
        try:
            with pacing.request_budget(deadline=self.deadline):
                yield
        finally:
            pacing.policy_context.reset(token)

    def open(self, request, *, timeout, context=None):
        url = request.full_url
        method = request.get_method()
        body = json.dumps(json.loads(request.data), sort_keys=True) if request.data else ""
        index = len(self.calls)
        self.calls.append((method, url, body))
        self.timeouts.append((timeout, self.deadline - self.now))
        headers = Message()
        if index == self.cut and self.stop == "browser":
            raise self.reads[index].browser_trigger
        if index == self.cut and self.stop == "retry":
            raise HTTPError(url, 503, "Unavailable", headers, None)
        if self.stop == "retry" and index > self.cut:
            index -= 1
        if self.stop in ("429", "403", "challenge") and index >= self.cut:
            if self.stop == "429":
                headers["Retry-After"] = "360"
            if self.stop != "challenge":
                raise HTTPError(url, int(self.stop), "Interrupted", headers, None)
            headers["Cf-Mitigated"] = "challenge"
            payload = "Please wait"
        else:
            if index >= len(self.reads):
                pytest.fail(f"Undeclared HTTP read: {self.calls[-1]}")
            read = self.reads[index]
            if method != ("POST" if read.post else "GET") or read.fragment not in unquote_plus(url) + body:
                pytest.fail(f"Expected {read.role} with {read.fragment!r}, got {self.calls[-1]}")
            payload = read.body if isinstance(read.body, str) else json.dumps(read.body)
            if self.stop == "deadline" and index + 1 == self.cut:
                self.now = self.deadline
        response = BytesIO(payload.encode())
        response.headers = headers
        return response

    def check_refusal(self, url, stop):
        # Probe the policy even for a single-read source with no natural retry.
        # The same path with another query is denied. A 429 also blocks siblings.
        target = urlsplit(url)._replace(query="another=1").geturl()
        if stop == "429":
            target = pacing.origin_key(url) + "/another"
            self.advance(359)
        self.stop = self.cut = None
        self.calls = []
        self.reads = [pacing_cases.Read("listing", "independent", "unrelated.example")]
        self.deadline = self.now + 0.5
        with self.budget():
            with pytest.raises(pacing.RequestDeferred if stop == "429" else pacing.RouteDenied):
                http.fetch_text(target, 5)
            assert http.fetch_text("https://unrelated.example/jobs", 5) == "independent"
        assert len(self.calls) == 1

    def run(self, source, case, stop=None, cut=None):
        self.reads, self.stop, self.cut = case.reads, stop, cut
        self.calls, self.timeouts = [], []
        self.deadline = self.now + (0 if stop == "deadline" and cut == 0 else 4)
        before = self.policy.requests
        with self.budget():
            result = core.discover_source(source, list(case.terms), 5)
        assert self.policy.requests - before == len(self.calls)
        assert all(0 < timeout <= remaining for timeout, remaining in self.timeouts)
        assert self.now <= self.deadline
        return result


def _check(source, result, jobs, status):
    assert result.status in status, (result.status, result.limitations)
    assert result.status == "complete" or result.limitations
    assert {job.url for job in result.candidates} == jobs
    assert result.matched_jobs == len(result.candidates) == len(jobs)
    artifact = {"sources": [runner.coverage_to_dict(result)]}
    advanced = complete_source_ids(artifact, {source.source_id})
    after = replace(source, last_checked="2026-12-01" if advanced else None)
    assert runner.source_due_today(after, date(2026, 12, 2)) == (result.status != "complete")


def _filtered(tmp_path, result, terms):
    track = tmp_path / "demo"
    track.mkdir(exist_ok=True)
    (track / "match_rules.json").write_text(json.dumps({
        "schema_version": 1, "track": "demo", "rules": [{
            "id": "detail", "source_ids": ["board"], "keep_if_any_text_term": terms,
        }],
    }))
    return track_filters.filter_coverage_for_track("demo", deepcopy(result), tmp_path)


def _jobs(reads):
    return {url for read in reads for url in read.jobs}


def _validate_cases(contract, cases, *, dom, emits):
    assert cases and all(case.reads for case in cases)
    assert any(all(read.role != "fallback" for read in case.reads) for case in cases), (
        "A partial fallback needs a separate complete example"
    )
    roles = {read.role for case in cases for read in case.reads}
    assert "post" not in roles, "POST must be demonstrated by a physical request"
    browser = dom or any(read.browser_trigger for case in cases for read in case.reads)
    assert contract["transport"] == ("mixed" if browser else "http"), "Demonstrate both paths for mixed transport"
    if "match" in roles:
        assert any(read.role == "match" and _jobs(case.reads[:cut])
                   for case in cases for cut, read in enumerate(case.reads)), "Suspend after an accepted match"
    assert roles == set(contract["pacing"]) - {"post"}
    for case in cases:
        _validate_reads(case, emits)


def _validate_reads(case, emits):
    jobs = _jobs(case.reads)
    assert bool(jobs) == emits
    for cut, read in enumerate(case.reads):
        retained = _jobs(case.reads[:cut])
        if read.role == "listing":
            assert not retained and (read.jobs or not emits)
        if read.role == "fallback":
            assert cut and case.reads[cut - 1].role == "setup" and read.jobs
        if read.role == "setup":
            assert not read.jobs and not retained and cut + 1 < len(case.reads)
        if read.role == "cursor":
            assert cut and not read.jobs and not retained and read.fragment, "A cursor needs a prior request"
            assert _jobs(case.reads[cut + 1:]), "The continuation must lead to a vacancy"
        if read.role == "section":
            assert cut and read.fragment and any(r.role == "listing" for r in case.reads[:cut]), (
                "A section needs a prior listing"
            )
        if read.role in {"page", "search", "identity", "detail", "track"}:
            assert retained, "Need a previously accepted job"
        if read.role in {"page", "match", "identity"}:
            assert cut and read.fragment and set(read.jobs) - retained, "This read must supply a distinct vacancy"
        if read.role == "search":
            assert len(case.terms) >= 2 and any(term in read.fragment for term in case.terms)
        if read.role == "detail":
            assert not read.jobs, "Use match or identity for required evidence"
        if read.role == "track":
            assert read.rule and retained == jobs


@pytest.mark.parametrize(("role", "transport", "reason"), [
    ("cursor", "http", "cursor needs a prior request"),
    ("section", "http", "section needs a prior listing"),
    ("listing", "mixed", "both paths"),
    ("post", "http", "POST must be demonstrated"),
])
def test_one_get_cannot_certify_additional_requests(role, transport, reason):
    read = pacing_cases.Read(role, "listing", "/jobs", ("https://example.test/jobs/1",))
    with pytest.raises(AssertionError, match=reason):
        _validate_cases({"pacing": [role], "transport": transport}, [pacing_cases.Case([read])],
                        dom=False, emits=True)


def _exercise(tmp_path, monkeypatch, source, case):
    jobs = _jobs(case.reads)
    wire = Wire(monkeypatch)
    healthy = wire.run(source, case)
    expected_status = {"partial"} if any(r.role == "fallback" for r in case.reads) else {"complete"}
    _check(source, healthy, jobs, expected_status)
    calls = wire.calls
    assert len(set(calls)) == len(calls) == len(case.reads), "Each page/search must make a distinct request"

    for cut, read in enumerate(case.reads):
        retained = _jobs(case.reads[:cut])
        if read.browser_trigger:
            # Exercise the actual browser handoff on the specific verification
            # response. The separate DOM integration fixture covers extraction.
            with monkeypatch.context() as mp:
                browser = install_browser(mp, [{}], error=TimeoutError("fixture navigation stopped"))
                mp.setattr(browser.page, "on", lambda *args: None, raising=False)
                fallback = Wire(mp)
                result = fallback.run(source, case, "browser", cut)
                assert fallback.calls == calls[:cut + 1]
                assert browser.page.visited and browser.closed
                _check(source, result, retained, {"failed", "partial"})
        if read.role == "track":
            _check(source, _filtered(tmp_path, healthy, [read.rule]), jobs, {"complete"})
        if calls[cut][0] == "POST":
            retry = Wire(monkeypatch)
            _check(source, retry.run(source, case, "retry", cut), jobs, expected_status)
            assert retry.calls == calls[:cut + 1] + calls[cut:]

        for stop in ("429", "403", "challenge", "deadline"):
            wire = Wire(monkeypatch)
            interrupted = wire.run(source, case, stop, cut)
            prefix = cut if stop == "deadline" else cut + 1
            assert wire.calls[:prefix] == calls[:prefix], (stop, cut, wire.calls)
            if stop == "deadline":
                assert len(wire.calls) == cut
            else:
                # A denial is path scoped. A cooldown covers the entire origin.
                blocked = [(pacing.origin_key(url), "" if stop == "429" else urlsplit(url).path)
                           for _, url, _ in wire.calls[cut:]]
                assert len(set(blocked)) == len(blocked)
            status = {"partial"} if retained else {"failed", "partial"}
            if read.role == "track":
                status = {"complete"}  # No rule needs this evidence yet.
            _check(source, interrupted, retained, status)
            if retained:
                _check(source, _filtered(tmp_path, interrupted, sorted(retained)), retained, status)
            if read.role == "track":
                _check(source, _filtered(tmp_path, interrupted, [read.rule]), set(), {"partial"})
                if len(retained) > 1:
                    keep = min(retained)
                    _check(source, _filtered(tmp_path, interrupted, [read.rule, keep]), {keep}, {"partial"})
            if stop != "deadline":
                wire.check_refusal(calls[cut][1], stop)
            if stop == "429":
                wire.advance(2)
                _check(source, wire.run(source, case), jobs, expected_status)
                assert wire.calls == calls
    return {method for method, _, _ in calls}


@pytest.mark.parametrize(("mode", "adapter"), _provider_modes())
def test_provider_pacing(mode, adapter, monkeypatch, tmp_path):
    # No real browser launch can be a recovery for the ordinary HTTP faults below.
    monkeypatch.setattr("discover.sources.browser.load_sync_playwright",
                        lambda: pytest.fail("Unexpected browser on the HTTP fixture path"))
    contract = _contract(mode)
    source = replace(_source_for_mode(mode), cadence_group="every_month", source_id="board")
    expected = contract.get("response_expected", contract["expected"])
    pack = pacing_cases.Pack(FIXTURES / mode, tuple(job["url"] for job in expected), source.url)
    # A mode-named fixture adds protocol-specific requests without a second registry.
    factory = getattr(pacing_cases, mode, None)
    if not factory and "playwright.sync_api" in adapter.requires:
        assert contract["transport"] == "browser" and contract["pacing"] == []
        return
    cases = (factory or pacing_cases.single)(pack, monkeypatch)
    _validate_cases(contract, cases, dom="playwright.sync_api" in adapter.requires, emits=adapter.emits_candidates)
    methods = set()
    for case in cases:
        variant = replace(source, source=case.source or source.source, url=case.url or source.url)
        methods.update(_exercise(tmp_path, monkeypatch, variant, case))
    assert ("post" in contract["pacing"]) == ("POST" in methods)


@pytest.mark.parametrize("mode", [m for m, adapter in _provider_modes() if adapter.emits_candidates])
def test_suspended_description_enrichment(mode, monkeypatch):
    """The common post-filter stage can use HTTP even after a DOM-only listing."""
    source = replace(_source_for_mode(mode), cadence_group="every_month", source_id="board")
    contract = _contract(mode)
    jobs = {job["url"] for job in contract.get("response_expected", contract["expected"])}
    with monkeypatch.context() as fixtures:
        _install_fixture(fixtures, FIXTURES / mode, "response")
        result = core.discover_source(source, contract["terms"], 5)
    assert jobs and result.status != "failed"
    missing = [job for job in result.candidates if not job.description]
    status = result.status
    notes = len(result.limitations)
    wire = Wire(monkeypatch)
    wire.stop, wire.cut = "429", 0
    with wire.budget():
        core.enrich_candidate_descriptions(result, 5)
    assert len(wire.calls) == wire.policy.requests
    if missing and mode != "phenom_html":  # Phenom owns all details within its scan.
        assert len(result.limitations) > notes
        assert wire.calls and len(wire.calls) == len({pacing.origin_key(url) for _, url, _ in wire.calls})
        assert all(job.description_failure_reason == "request_deferred" for job in missing)
        if mode in {"enbw_phenom", "thales_browser"}:
            status = "partial"  # These two modes require successful description coverage.
    else:
        assert not wire.calls
    _check(source, result, jobs, {status})
