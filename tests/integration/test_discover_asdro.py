import pytest

from discover import http
from discover.core import SourceConfig, discover_source


@pytest.mark.parametrize("careers_link", [False, True])
def test_asdro_marketing_homepage_is_a_coverage_probe(monkeypatch, careers_link):
    home = "https://asdro.de/"
    listing = '<nav><a href="?page_id=4091">Engineering services</a>'
    listing += '<a href="/karriere/">Karriere</a>' if careers_link else '<span>Karriere</span>'
    listing += '</nav>'
    monkeypatch.setattr(http, "fetch_text", lambda *_: listing)
    source = SourceConfig("ASDRO", home, "html", None, "every_run")
    coverage = discover_source(source, ["engineering"], 5)
    assert coverage.status == "partial"
    assert coverage.enumerated_jobs == 0
    assert not coverage.candidates
    assert any("https://asdro.de/karriere/" in note for note in coverage.limitations) is careers_link
