from __future__ import annotations

import discover_jobs
from discover import http as discover_http


def test_discover_service_bund_search_uses_native_term_queries_and_pagination(monkeypatch):
    page_one = """
    <html><body>
      <a href="IMPORTE/Stellenangebote/editor/Test/2026/04/1.html;jsessionid=E04094E94F0757C468870D022B1171FB.internet592?nn=4642046&amp;type=0&amp;searchResult=true&amp;templateQueryString=Kryptographie">
        <div><h3><em>Stellenbezeichnung</em>Referentin / Referent Kryptographie (w/m/d)</h3>
        <p><em>Arbeitgeber</em> Bundesamt Test</p></div>
        <div><p><em>Veröffentlicht</em> 01.04.26</p></div>
        <div><p><em>Bewerbungsfrist</em> 30.04.26</p></div>
      </a>
      <li class="next" aria-hidden="true">
        <button title="eine Seite weiter" form="form-4642034" class="c-pagination-button" type="submit" name="gtp" value="4642266_list=2">eine Seite weiter</button>
      </li>
    </body></html>
    """
    page_two = """
    <html><body>
      <a href="IMPORTE/Stellenangebote/editor/Test/2026/04/2.html?nn=4642046&amp;type=0&amp;searchResult=true&amp;templateQueryString=Kryptographie">
        <div><h3><em>Stellenbezeichnung</em>IT-Sicherheitsexperte (w/m/d)</h3>
        <p><em>Arbeitgeber</em> Bundesamt Test</p></div>
        <div><p><em>Veröffentlicht</em> 02.04.26</p></div>
        <div><p><em>Bewerbungsfrist</em> 01.05.26</p></div>
      </a>
    </body></html>
    """
    source = discover_jobs.SourceConfig(
        source="Bund",
        url=(
            "https://www.service.bund.de/Content/DE/Stellen/Suche/Formular.html"
            "?view=processForm&nn=4641514&cl2Categories_Laufbahn=laufbahn-hoehererdienst"
        ),
        discovery_mode="service_bund_search",
        last_checked=None,
        cadence_group="every_run",
    )

    seen_urls: list[str] = []

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        seen_urls.append(url)
        if "gtp=4642266_list%3D2" in url:
            return page_two
        return page_one

    monkeypatch.setattr(discover_http, "fetch_text", fake_fetch_text)

    coverage = discover_jobs.discover_service_bund_search(
        source,
        ["Kryptographie", "IT-Sicherheit"],
        timeout_seconds=5,
    )

    assert coverage.status == "complete"
    assert coverage.listing_pages_scanned == 4
    assert coverage.enumerated_jobs == 2
    assert coverage.matched_jobs == 2
    titles = {candidate.title for candidate in coverage.candidates}
    assert titles == {"Referentin / Referent Kryptographie (w/m/d)", "IT-Sicherheitsexperte (w/m/d)"}
    urls_by_title = {candidate.title: candidate.url for candidate in coverage.candidates}
    assert (
        urls_by_title["Referentin / Referent Kryptographie (w/m/d)"]
        == "https://www.service.bund.de/IMPORTE/Stellenangebote/editor/Test/2026/04/1.html"
    )
    listing_urls = [url for url in seen_urls if "Formular.html" in url]
    assert all("cl2Categories_Laufbahn=laufbahn-hoehererdienst" in url for url in listing_urls)


def test_discover_service_bund_search_enriches_candidate_detail_fields(monkeypatch):
    listing_html = """
    <html><body>
      <a href="/IMPORTE/Stellenangebote/interamt/2026/05/1452343.html;jsessionid=abc?nn=4642046&amp;searchResult=true&amp;templateQueryString=ZITiS">
        <div><h3><em>Stellenbezeichnung</em>Se&shy;ni&shy;or Soft&shy;wa&shy;re&shy;ent&shy;wick&shy;le&shy;rin (w/m/d) für Backend</h3>
        <p><em>Arbeitgeber</em> Zen&shy;tra&shy;le Stel&shy;le für In&shy;for&shy;ma&shy;ti&shy;ons&shy;tech&shy;nik im Si&shy;cher&shy;heits&shy;be&shy;reich</p></div>
        <div><p><em>Veröffentlicht</em> 28.05.26</p></div>
        <div><p><em>Bewerbungsfrist</em> 21.06.26</p></div>
      </a>
    </body></html>
    """
    detail_html = """
    <html><body>
      <dl>
        <dt>Ort</dt><dd>München</dd>
      </dl>
      <p><strong>DEINE AUFGABEN SIND U. A.:</strong></p>
      <p>Sie entwickeln Backend-Services für IT-Sicherheit und Kryptographie.</p>
      <p><strong>DIESE QUALIFIKATIONEN SIND EIN MUSS:</strong></p>
      <p>Erforderlich sind Erfahrung in Softwareentwicklung und sichere Kommunikation.</p>
      <p><strong>DAS IST FINANZIELL FÜR DICH DRIN:</strong></p>
      <p>Entgeltgruppe E 13 TVöD Bund.</p>
      <p><strong>SO GEHT ES WEITER:</strong></p>
      <p>Bitte nutzen Sie das Bewerbungsportal.</p>
    </body></html>
    """
    detail_url = "https://www.service.bund.de/IMPORTE/Stellenangebote/interamt/2026/05/1452343.html"
    source = discover_jobs.SourceConfig(
        source="ZITiS",
        url="https://www.service.bund.de/Content/DE/Stellen/Suche/Formular.html?templateQueryString=ZITiS",
        discovery_mode="service_bund_search",
        last_checked=None,
        cadence_group="every_run",
    )

    seen_urls: list[str] = []

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        seen_urls.append(url)
        if url == detail_url:
            return detail_html
        return listing_html

    monkeypatch.setattr(discover_http, "fetch_text", fake_fetch_text)

    coverage = discover_jobs.discover_service_bund_search(source, ["ZITiS", "IT-Sicherheit"], timeout_seconds=5)

    assert coverage.status == "complete"
    assert coverage.direct_job_pages_opened == 1
    assert coverage.enumerated_jobs == 1
    assert coverage.matched_jobs == 1
    assert seen_urls[-1] == detail_url
    candidate = coverage.candidates[0]
    assert candidate.title == "Senior Softwareentwicklerin (w/m/d) für Backend"
    assert candidate.employer == "Zentrale Stelle für Informationstechnik im Sicherheitsbereich"
    assert candidate.location == "München"
    assert set(candidate.matched_terms) == {"IT-Sicherheit", "ZITiS"}
    assert "Tasks: Sie entwickeln Backend-Services für IT-Sicherheit und Kryptographie." in candidate.notes
    assert "Qualifications: Erforderlich sind Erfahrung in Softwareentwicklung und sichere Kommunikation." in candidate.notes
    assert "Compensation: Entgeltgruppe E 13 TVöD Bund." in candidate.notes


def test_discover_service_bund_links_filters_to_real_job_links(monkeypatch):
    html = """
    <html><body>
      <a href="https://www.service.bund.de/Content/DE/Stellen/Suche/Formular.html?jobsrss=true">RSS - Newsfeed</a>
      <a href="https://www.service.bund.de/IMPORTE/Stellenangebote/editor/BVA-BSI/2026/03/6450395.html">
        Referentin/Referent (w/m/d) im Bereich Attack Surface Management BSI-2026-027
      </a>
      <a href="https://www.example.org/not-a-job">Weitere Informationen</a>
    </body></html>
    """
    source = discover_jobs.SourceConfig(
        source="BSI",
        url="https://www.bsi.bund.de/DE/Karriere/Stellenangebote/stellenangebot_node.html",
        discovery_mode="service_bund_links",
        last_checked=None,
        cadence_group="every_run",
    )

    monkeypatch.setattr(discover_http, "fetch_text", lambda url, timeout_seconds: html)

    coverage = discover_jobs.discover_service_bund_links(
        source,
        ["Referent", "IT-Sicherheit", "Kryptographie"],
        timeout_seconds=5,
    )

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 1
    assert coverage.matched_jobs == 1
    candidate = coverage.candidates[0]
    assert candidate.employer == "BSI"
    assert candidate.title == "Referentin/Referent (w/m/d) im Bereich Attack Surface Management BSI-2026-027"
    assert candidate.url == "https://www.service.bund.de/IMPORTE/Stellenangebote/editor/BVA-BSI/2026/03/6450395.html"


def _solr_listing(*slugs, total, next_page=""):
    cards = "".join(
        f'<h3 class="results-list__title"><a href="/stellenangebote/stellenangebote-detail/{slug}">'
        f'{slug.title()} IT-Sicherheit</a></h3>'
        '<p class="results-list__meta results-list__meta--provider">ZITiS | München</p>'
        for slug in slugs
    )
    return f'<span class="result-count">{total} Angebote</span>{cards}{next_page}'


def test_solr_search_preserves_filters_pagination_and_job_text(monkeypatch):
    from html import escape
    from urllib.error import HTTPError
    from urllib.parse import parse_qs, urlencode, urlsplit

    root = "https://service.bund.de/stellenangebote"
    filters = ["careerLevel:höherer Dienst", "employerOrganisation:ZITiS"]
    query = urlencode([("tx_solr[filter][]", value) for value in filters])
    next_page = escape(f"{root}?{query}&tx_solr%5Bq%5D=ZITiS&tx_solr%5Bpage%5D=2")
    source = discover_jobs.SourceConfig("ZITiS", f"{root}?{query}", "service_bund_search", None, "every_run")
    detail_urls = []
    fail_later = False

    def fetch(url, timeout):
        params = parse_qs(urlsplit(url).query)
        if url.startswith(f"{root}/stellenangebote-detail/"):
            detail_urls.append(url)
            return '''<script type="application/ld+json">
            {"@type":"JobPosting","description":"<p>Sie prüfen verschlüsselte Verbindungen.</p>"}
            </script>'''
        assert params["tx_solr[q]"] == ["ZITiS"]
        assert params["tx_solr[filter][]"] == filters
        if params.get("tx_solr[page]") == ["2"]:
            if fail_later:
                raise HTTPError(url, 503, "Unavailable", {}, None)
            return _solr_listing("erste", "zweite", total=2)
        return _solr_listing(
            "erste", total=2,
            next_page=f'<a class="page-link page-forward solr-ajaxified" href="{next_page}">Weiter</a>',
        )

    monkeypatch.setattr(discover_http, "fetch_text", fetch)
    found = discover_jobs.discover_service_bund_search(source, ["ZITiS"], 5)
    assert found.status == "complete"
    assert found.listing_pages_scanned == 2
    assert [(job.title, job.employer, job.location, job.url) for job in found.candidates] == [
        ("Erste IT-Sicherheit", "ZITiS", "München", f"{root}/stellenangebote-detail/erste"),
        ("Zweite IT-Sicherheit", "ZITiS", "München", f"{root}/stellenangebote-detail/zweite"),
    ]
    assert detail_urls == [job.url for job in found.candidates]
    assert all("prüfen verschlüsselte Verbindungen" in job.description for job in found.candidates)
    from discover.core import enrich_candidate_descriptions
    enrich_candidate_descriptions(found, 5)
    assert detail_urls == [job.url for job in found.candidates]

    fail_later = True
    partial = discover_jobs.discover_service_bund_search(source, ["ZITiS"], 5)
    assert partial.status == "partial"
    assert partial.listing_pages_scanned == 1
    assert [job.url for job in partial.candidates] == [f"{root}/stellenangebote-detail/erste"]
    assert "HTTP 503" in partial.limitations[0]



def test_solr_repeated_final_page_does_not_satisfy_declared_total(monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    root = "https://service.bund.de/stellenangebote"
    source = discover_jobs.SourceConfig("Bund", root, "service_bund_search", None, "every_run")
    slugs = [f"vacancy-{number}" for number in range(15)]
    later_page = '<a class="page-link page-forward" href="?tx_solr%5Bpage%5D=2">Weiter</a>'

    def fetch(url, timeout):
        parsed = urlsplit(url)
        if "/stellenangebote-detail/" in parsed.path:
            return '<script type="application/ld+json">{"@type":"JobPosting","description":"Sie prüfen sichere Verbindungen."}</script>'
        if parse_qs(parsed.query).get("tx_solr[page]") == ["2"]:
            return _solr_listing(*(f"{slug}?ref=page2" for slug in slugs), total=30)
        return _solr_listing(*slugs, total=30, next_page=later_page)

    monkeypatch.setattr(discover_http, "fetch_text", fetch)
    coverage = discover_jobs.discover_service_bund_search(source, ["IT-Sicherheit"], 5)

    assert coverage.status == "partial"
    assert coverage.listing_pages_scanned == 2
    assert coverage.result_pages_scanned == "IT-Sicherheit:2p/15"
    assert coverage.enumerated_jobs == 15
    assert [job.url for job in coverage.candidates] == [f"{root}/stellenangebote-detail/{slug}" for slug in slugs]
    assert any("15 of 30" in limitation for limitation in coverage.limitations)


def test_solr_distinguishes_empty_results_from_missing_listing(monkeypatch):
    source = discover_jobs.SourceConfig(
        "Bund", "https://service.bund.de/stellenangebote", "service_bund_search", None, "every_run",
    )
    monkeypatch.setattr(discover_http, "fetch_text", lambda *_: "<h1>Wartung</h1>")
    failed = discover_jobs.discover_service_bund_search(source, ["Kryptographie"], 5)
    assert failed.status == "failed"
    assert failed.listing_pages_scanned == 0

    monkeypatch.setattr(
        discover_http, "fetch_text",
        lambda *_: "<p>Für Ihre Suchanfrage wurden leider keine Stellenangebote gefunden.</p>",
    )
    empty = discover_jobs.discover_service_bund_search(source, ["Kryptographie"], 5)
    assert empty.status == "complete"
    assert empty.listing_pages_scanned == 1
    assert empty.candidates == []


def test_bsi_follows_official_search_link_and_keeps_job_when_detail_is_gone(monkeypatch):
    from urllib.error import HTTPError

    root = "https://service.bund.de/stellenangebote"
    source = discover_jobs.SourceConfig(
        "BSI", "https://www.bsi.bund.de/karriere", "service_bund_links", None, "every_run",
    )
    search = f"{root}?tx_solr%5Bq%5D=%22BSI-2026%22"

    def fetch(url, timeout):
        if url == source.url:
            return f'<a href="{search}">Stellenangebote des BSI</a>'
        if url == search:
            return _solr_listing("aktuell", "abgelaufen", total=2)
        if url.endswith("/aktuell"):
            return '<script type="application/ld+json">{"@type":"JobPosting","description":"Sie analysieren Schadsoftware."}</script>'
        raise HTTPError(url, 404, "Not Found", {}, None)

    monkeypatch.setattr(discover_http, "fetch_text", fetch)
    coverage = discover_jobs.discover_service_bund_links(source, ["IT-Sicherheit"], 5)
    assert coverage.status == "partial"
    assert [(job.employer, job.url, job.description) for job in coverage.candidates] == [
        ("BSI", f"{root}/stellenangebote-detail/aktuell", "Sie analysieren Schadsoftware."),
        ("BSI", f"{root}/stellenangebote-detail/abgelaufen", ""),
    ]
