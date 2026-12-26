import pytest

from discover import http
from discover.core import SourceConfig
from discover.sources.static_pages import discover_qedit_inline


@pytest.mark.parametrize(
    ("html", "status", "count"),
    [
        ("<h2>Open Positions</h2><p>We don't have any open positions right now.</p>"
         "<h2>Couldn't find a role?</h2><h3>Cryptography Interns</h3><p>Send your CV.</p>", "complete", 0),
        ("<h2>Join us</h2><p>We hire Cryptography Interns.</p>", "partial", 0),
        ("<h2>Open Positions</h2><p>Something unexpected</p>", "partial", 0),
    ],
)
def test_qedit_only_accepts_explicit_empty_state(monkeypatch, html, status, count):
    monkeypatch.setattr(http, "fetch_text", lambda *_: html)
    source = SourceConfig("QEDIT", "https://qed-it.com/careers", "qedit_inline", None, "every_run")
    coverage = discover_qedit_inline(source, ["cryptography"], 5)
    assert coverage.status == status
    assert coverage.result_pages_scanned == f"inline_roles={count}"
    assert not coverage.candidates


def test_qedit_extracts_multiple_current_roles_and_their_own_descriptions(monkeypatch):
    html = (
        "<h2>Open Positions</h2><h3>Privacy Engineer +</h3><p>Build private computing services.</p>"
        "<h3>Research Scientist</h3><p>Evaluate applied cryptography designs.</p>"
        "<h3>Accountant</h3><p>Coordinate annual reporting.</p>"
        "<h2>Join us</h2><h3>Cryptography Interns</h3><p>Send your CV.</p>"
    )
    monkeypatch.setattr(http, "fetch_text", lambda *_: html)
    source = SourceConfig("QEDIT", "https://qed-it.com/careers", "qedit_inline", None, "every_run")
    coverage = discover_qedit_inline(source, ["privacy", "cryptography"], 5)
    assert coverage.status == "complete"
    assert coverage.result_pages_scanned == "inline_roles=3"
    assert [(job.title, job.description, job.posting_id) for job in coverage.candidates] == [
        ("Privacy Engineer", "Build private computing services.", "privacy-engineer"),
        ("Research Scientist", "Evaluate applied cryptography designs.", "research-scientist"),
    ]
