from __future__ import annotations

import json
import re
from html import escape
from urllib.parse import parse_qs, urlparse

import pytest

import discover_jobs
from discover import http as discover_http
from discover.core import enrich_candidate_descriptions
from discover.runner import coverage_to_dict
from discover.sources import bundeswehr as bundeswehr_provider


class FakeLink:
    def __init__(self, href: str, text: str) -> None:
        self._href = href
        self._text = text

    def get_attribute(self, name: str) -> str:
        assert name == "href"
        return self._href

    def inner_text(self) -> str:
        return self._text


class FakeLocator:
    def __init__(self, items: list[FakeLink]) -> None:
        self._items = items

    def count(self) -> int:
        return len(self._items)

    def nth(self, index: int) -> FakeLink:
        return self._items[index]


class FakePage:
    def __init__(self, links: list[FakeLink]) -> None:
        self._links = links

    def locator(self, selector: str) -> FakeLocator:
        assert selector == 'a[href^="/jobs/"]'
        return FakeLocator(self._links)


def test_discover_recruitee_inline_extracts_published_quantum_systems_roles(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Quantum Systems",
        url="https://career.quantum-systems.com/",
        discovery_mode="recruitee_inline",
        last_checked=None,
        cadence_group="every_run",
    )
    payload = {
        "appConfig": {
            "departments": [{"id": 7, "translations": {"en": "Security Engineering"}}],
            "offers": [
                {
                    "status": "published",
                    "slug": "cryptography-engineer",
                    "departmentId": 7,
                    "city": "Munich",
                    "primaryLangCode": "en",
                    "employmentType": "FULL_TIME",
                    "experience": "MID_LEVEL",
                    "education": "PHD",
                    "tags": ["privacy", "protocols"],
                    "translations": {
                        "en": {
                            "title": "Cryptography Engineer",
                            "country": "Germany",
                            "descriptionHtml": "<p>Build privacy-preserving systems.</p>",
                            "requirementsHtml": "<p>Applied cryptography experience.</p>",
                        }
                    },
                },
                {"status": "draft", "slug": "ignored-role"},
            ],
        }
    }
    html = f'<div data-component="PublicApp" data-props="{escape(json.dumps(payload), quote=True)}"></div>'
    monkeypatch.setattr(discover_http, "fetch_text", lambda url, timeout_seconds: html)

    coverage = discover_jobs.discover_recruitee_inline(
        source,
        ["cryptography", "privacy-preserving"],
        timeout_seconds=5,
    )

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 1
    assert coverage.matched_jobs == 1
    candidate = coverage.candidates[0]
    assert candidate.title == "Cryptography Engineer"
    assert candidate.location == "Munich, Germany"
    assert candidate.url == "https://career.quantum-systems.com/o/cryptography-engineer"
    assert candidate.matched_terms == ["cryptography", "privacy-preserving"]


@pytest.mark.parametrize("detail_available", [True, False])
def test_discover_verfassungsschutz_rss_filters_to_relevant_roles(monkeypatch, detail_available):
    source = discover_jobs.SourceConfig(
        source="Verfassungsschutz",
        url="https://www.verfassungsschutz.de/jobs",
        discovery_mode="verfassungsschutz_rss",
        last_checked=None,
        cadence_group="every_run",
    )
    xml_text = """
    <rss><channel>
      <item>
        <title>Referatsleitungen (m/w/d) im Bereich Cyberabwehr</title>
        <link>https://www.verfassungsschutz.de/SharedDocs/stellenangebote/refleitung-cyberabwehr.html</link>
        <description>Fachbereich IT-Sicherheit und Cyberabwehr</description>
        <pubDate>Tue, 01 Apr 2026 08:00:00 GMT</pubDate>
      </item>
      <item>
        <title>Mitarbeiter (m/w/d) Verwaltung</title>
        <link>https://www.verfassungsschutz.de/SharedDocs/stellenangebote/verwaltung.html</link>
        <description>Allgemeine Verwaltung</description>
        <pubDate>Tue, 01 Apr 2026 08:00:00 GMT</pubDate>
      </item>
    </channel></rss>
    """
    detail_pages = {
        "https://www.verfassungsschutz.de/SharedDocs/stellenangebote/refleitung-cyberabwehr.html": """
        <html><head>
          <meta name="description" content="Wir suchen Referatsleitungen (m/w/d) mit Schwerpunkt Cyberabwehr in Berlin und Köln"/>
        </head><body>
          <main>
            <strong class="label">Bewerbungsfrist</strong><span class="value">17. April 2026</span>
            <strong class="label">Laufbahn</strong><span class="value">Höherer Dienst</span>
            <strong class="label">Arbeitszeit</strong><span class="value">Vollzeit, Teilzeit</span>
            <span class="label">Arbeitsort</span><span class="value">Berlin, Köln</span>
            <a href="https://bewerbung.example/refleitung" class="application-link">Zum Bewerbungsportal</a>
            <h2>Ihre Aufgaben</h2>
            <p>Sie leiten ein Team in der Cyberabwehr und beraten zu IT-Sicherheit.</p>
            <h2>Ihr Profil</h2>
            <p>Master in Informatik, Mathematik oder Cybersecurity.</p>
            <h2>Wir bieten</h2>
            <p>Unbefristete Einstellung und E 13 TV EntgO Bund.</p>
          </main>
        </body></html>
        """,
        "https://www.verfassungsschutz.de/SharedDocs/stellenangebote/verwaltung.html": """
        <html><body><main>
          <span class="label">Arbeitsort</span><span class="value">Köln</span>
          <h2>Ihre Aufgaben</h2><p>Allgemeine Verwaltung.</p>
        </main></body></html>
        """,
    }

    requests = []

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        requests.append(url)
        if url == discover_jobs.VERFASSUNGSSCHUTZ_RSS_URL:
            return xml_text
        if not detail_available and url.endswith("/refleitung-cyberabwehr.html"):
            raise TimeoutError("Detail page unavailable")
        return detail_pages[url]

    monkeypatch.setattr(discover_http, "fetch_text", fake_fetch_text)

    coverage = discover_jobs.discover_verfassungsschutz_rss(
        source,
        ["Cyberabwehr", "IT-Sicherheit", "Referent"],
        timeout_seconds=5,
    )

    assert coverage.status == ("complete" if detail_available else "partial")
    assert coverage.enumerated_jobs == 2
    assert coverage.direct_job_pages_opened == 2
    assert coverage.matched_jobs == 1
    candidate = coverage.candidates[0]
    assert candidate.title == "Referatsleitungen (m/w/d) im Bereich Cyberabwehr"
    assert candidate.url.endswith("/refleitung-cyberabwehr.html")
    if not detail_available:
        assert candidate.description == ""
        assert candidate.description_source == "unknown"
        assert "affected roles fall back to feed metadata" in coverage.limitations[0]
        return
    assert candidate.location == "Berlin, Köln"
    assert candidate.alternate_url == "https://bewerbung.example/refleitung"
    assert "Deadline: 17. April 2026" in candidate.notes
    assert "Tasks: Sie leiten ein Team in der Cyberabwehr und beraten zu IT-Sicherheit." in candidate.notes
    assert "Profile: Master in Informatik, Mathematik oder Cybersecurity." in candidate.notes
    enrich_candidate_descriptions(coverage, timeout_seconds=5)

    assert requests == [discover_jobs.VERFASSUNGSSCHUTZ_RSS_URL, *detail_pages]
    assert candidate.description.startswith("Ihre Aufgaben: Sie leiten ein Team in der Cyberabwehr")
    assert "Ihr Profil: Master in Informatik, Mathematik oder Cybersecurity." in candidate.description
    assert "Wir bieten: Unbefristete Einstellung" in candidate.description
    assert "Zum Bewerbungsportal" not in candidate.description
    assert candidate.description_source == "html"


def test_discover_ecb_avature_rss_extracts_digital_euro_roles(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="ECB / EZB",
        url="https://talent.ecb.europa.eu/careers/SearchJobs?jobRecordsPerPage=50",
        discovery_mode="ecb_avature_rss",
        last_checked=None,
        cadence_group="every_run",
    )
    digital_euro_url = (
        "https://talent.ecb.europa.eu/careers/JobDetail/"
        "Market-Infrastructure-Experts-offline-technology-Digital-Euro-Project/14067"
    )
    finance_url = "https://talent.ecb.europa.eu/careers/JobDetail/Finance-Expert/14096"
    xml_text = f"""
    <rss><channel>
      <item>
        <title>Market Infrastructure Experts (offline technology) - Digital Euro Project</title>
        <link>{digital_euro_url}</link>
        <description></description>
        <pubDate>Tue, 19 May 2026 00:00:00 +0000</pubDate>
      </item>
      <item>
        <title>Finance Expert in the Budgeting and Controlling Division</title>
        <link>{finance_url}</link>
        <description></description>
        <pubDate>Mon, 11 May 2026 00:00:00 +0000</pubDate>
      </item>
    </channel></rss>
    """
    detail_html = """
    <html><body>
      <p class="paragraph ">
        <span data-map="item-title"><strong>Role specialisation</strong></span>
        <span data-map="item-value">Market Infrastructure Project Management</span>
      </p>
      <p class="paragraph ">
        <span data-map="item-title"><strong>Place of work</strong></span>
        <span data-map="item-value">Frankfurt am Main, Germany</span>
      </p>
      <p class="paragraph ">
        <span data-map="item-title"><strong>Closing date</strong></span>
        <span data-map="item-value">09.06.2026</span>
      </p>
      <p class="paragraph view__separator">
        <span data-map="item-title"><strong>Your role</strong></span>
        <span data-map="item-value">
          <div><ul>
            <li>Ensure offline use cases incorporate strong privacy protections.</li>
            <li>Collaborate with usability, security and technical experts.</li>
          </ul></div>
        </span>
      </p>
      <p class="paragraph view__separator">
        <span data-map="item-title"><strong>Qualifications, experience and skills</strong></span>
        <span data-map="item-value">
          A master's degree in STEM and experience in applied cryptography or a security-related domain.
        </span>
      </p>
    </body></html>
    """

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        if url.endswith("/careers/SearchJobs/feed/?jobRecordsPerPage=50"):
            return xml_text
        assert url == digital_euro_url
        return detail_html

    monkeypatch.setattr(discover_http, "fetch_text", fake_fetch_text)

    coverage = discover_jobs.discover_ecb_avature_rss(
        source,
        ["Digital Euro", "Market Infrastructure", "offline technology", "privacy", "cryptography", "security"],
        timeout_seconds=5,
    )

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 2
    assert coverage.direct_job_pages_opened == 1
    assert coverage.matched_jobs == 1
    candidate = coverage.candidates[0]
    assert candidate.title == "Market Infrastructure Experts (offline technology) - Digital Euro Project"
    assert candidate.url == digital_euro_url
    assert candidate.location == "Frankfurt am Main, Germany"
    assert "Deadline: 09.06.2026" in candidate.notes
    assert "Tasks: Ensure offline use cases incorporate strong privacy protections." in candidate.notes
    assert "Qualifications: A master's degree in STEM" in candidate.notes


def test_aa_distinguishes_failed_listing_feed_and_explicit_empty_results(monkeypatch):
    from urllib.error import HTTPError

    host = "https://www.auswaertiges-amt.de"
    source = discover_jobs.SourceConfig(
        "Auswärtiges Amt", f"{host}/de/karriere/stellenanzeigen", "auswaertiges_amt_json", None, "every_run",
    )
    endpoint = f"{host}/ajax/json-filterlist/de/karriere/stellenanzeigen/123-123"

    def bad_request(url, timeout):
        raise HTTPError(url, 400, "Bad Request", {}, None)

    monkeypatch.setattr(discover_http, "fetch_text", bad_request)
    failed = discover_jobs.discover_auswaertiges_amt_json(source, ["IT-Sicherheit"], 5)
    assert failed.status == "failed"
    assert "listing page failed: HTTP 400" in failed.limitations[0]

    monkeypatch.setattr(discover_http, "fetch_text", lambda *_: f"<div data-url = '{endpoint}'></div>")
    monkeypatch.setattr(discover_http, "fetch_json", bad_request)
    failed = discover_jobs.discover_auswaertiges_amt_json(source, ["IT-Sicherheit"], 5)
    assert failed.status == "failed"
    assert "JSON feed failed: HTTP 400" in failed.limitations[0]

    seen = []

    def feed(url, timeout):
        seen.append(url)
        return payload

    monkeypatch.setattr(discover_http, "fetch_json", feed)
    payload = {"items": None}
    failed = discover_jobs.discover_auswaertiges_amt_json(source, ["IT-Sicherheit"], 5)
    assert failed.status == "failed"
    assert "items list" in failed.limitations[0]

    payload = {"items": [], "itemsTotal": "0"}
    empty = discover_jobs.discover_auswaertiges_amt_json(source, ["IT-Sicherheit"], 5)
    assert empty.status == "complete"
    assert empty.candidates == []
    assert seen == [endpoint, endpoint]


def test_aa_browser_fallback_uses_public_feed_and_opens_actual_vacancy(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from urllib.error import HTTPError
    from discover.sources import browser as browser_provider

    host = "https://www.auswaertiges-amt.de"
    listing = f"{host}/de/karriere/stellenanzeigen"
    action = "/ajax/json-filterlist/de/karriere/stellenanzeigen/123-123"
    detail = "/de/karriere/it/456-456"
    missing = "/de/karriere/it/789-789"
    source = discover_jobs.SourceConfig("Auswärtiges Amt", listing, "auswaertiges_amt_json", None, "every_run")
    feed = {
        "itemsTotal": "2",
        "items": [{
            "headline": "Referentin für IT-Sicherheit",
            "department": ["Berlin"],
            "link": detail,
            "text": "Short teaser.",
        }, {
            "headline": "Sachbearbeiter für IT-Sicherheit",
            "department": ["Berlin"],
            "link": missing,
        }],
    }
    visits = []

    class Page:
        main_frame = object()

        def __init__(self):
            self.listeners = []

        def on(self, name, listener):
            self.listeners.append(listener)

        def remove_listener(self, name, listener):
            self.listeners.remove(listener)

        def emit(self, url, status, data=None, *, navigation=False):
            response = SimpleNamespace(
                url=url, ok=200 <= status < 300, status=status, json=lambda: data,
                request=SimpleNamespace(is_navigation_request=lambda: navigation), frame=self.main_frame,
            )
            for listener in self.listeners:
                listener(response)
            return response

        def goto(self, url, **kwargs):
            visits.append(url)
            self.url = url
            if url == listing:
                self.emit(f"{host}{action}?limit=10", 200, feed)
                return self.emit(url, 200, navigation=True)
            if url == f"{host}{detail}":
                self.pending_url = url
                self.url = f"{host}/.enodia/challenge"
                return self.emit(self.url, 400, navigation=True)
            return self.emit(url, 404, navigation=True)

        def content(self):
            return f'<form action="{action}"></form>'

        def wait_for_url(self, predicate, **kwargs):
            if self.url.endswith("/.enodia/challenge"):
                self.url = self.pending_url
                self.emit(self.url, 200, navigation=True)
            assert predicate(self.url)

        def locator(self, selector):
            if selector == "main":
                body = "Seite nicht gefunden" if self.url.endswith(missing) else (
                    "Referentin für IT-Sicherheit\nSie untersuchen sicherheitsrelevante Vorfälle."
                )
                return SimpleNamespace(
                    inner_text=lambda **kwargs: body,
                    locator=lambda _: SimpleNamespace(count=lambda: 1),
                )
            return SimpleNamespace(first=SimpleNamespace(wait_for=lambda **kwargs: None))

    def blocked(url, timeout):
        raise HTTPError(f"{host}/.enodia/challenge", 400, "Bad Request", {}, None)

    page = Page()
    browser = SimpleNamespace(new_page=lambda: page, close=lambda: None)
    playwright = SimpleNamespace(chromium=SimpleNamespace(launch=lambda **kwargs: browser))
    monkeypatch.setattr(discover_http, "fetch_text", blocked)
    monkeypatch.setattr(browser_provider, "load_sync_playwright", lambda: lambda: nullcontext(playwright))

    coverage = discover_jobs.discover_auswaertiges_amt_json(source, ["IT-Sicherheit"], 5)
    assert visits == [listing, f"{host}{detail}", f"{host}{missing}"]
    assert coverage.status == "partial"
    assert coverage.direct_job_pages_opened == 1
    assert [(job.employer, job.location, job.url) for job in coverage.candidates] == [
        ("Auswärtiges Amt", "Berlin", f"{host}{detail}"),
        ("Auswärtiges Amt", "Berlin", f"{host}{missing}"),
    ]
    assert "sicherheitsrelevante Vorfälle" in coverage.candidates[0].description
    assert "Short teaser" not in coverage.candidates[0].description
    assert coverage.candidates[1].description == ""


def test_discover_auswaertiges_amt_json_extracts_structured_listings(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Auswärtiges Amt",
        url="https://www.auswaertiges-amt.de/de/karriere/stellenanzeigen",
        discovery_mode="auswaertiges_amt_json",
        last_checked=None,
        cadence_group="every_run",
    )
    html = """
    <form action="/ajax/json-filterlist/de/karriere/stellenanzeigen/2544254-2544254"></form>
    """
    detail_url = f"{source.url}/referent-it-sicherheit/999999"
    detail_html = f"""
    <header>Navigation und Sprachauswahl</header>
    <main>
      <h1>Referent*in IT-Sicherheit im Auswärtigen Dienst</h1>
      <h2>In Berlin arbeiten, weltweit wirken!</h2>
      <p>Willkommen auf der Karriereseite.</p>
      <h3 class="rte__heading3">Ihre Aufgaben</h3>
      <p>Sie prüfen die Sicherheitsarchitektur der Auslandsvertretungen.</p>
      <p>{"Sie dokumentieren technische Änderungen und stimmen die Umsetzung mit den zuständigen Teams ab. " * 20}</p>
      <h3>Schwerpunkte Ihrer Arbeit im Bereich Netzbetrieb:</h3>
      <ul><li>Sie bewerten die Netzwerksegmentierung.</li></ul>
      <h4>Schwerpunkte im Bereich Client &amp; Software:</h4>
      <ul><li>Sie prüfen Softwareupdates vor der Freigabe.</li></ul>
      <h3>Unser Angebot</h3>
      <p>Flexible Arbeitszeiten am Standort.</p>
      <h3>Ihr <em>Profil</em> (erforderlich)</h3>
      <ul><li>Abgeschlossenes Hochschulstudium der Informatik.</li></ul>
      <h3>Wir freuen uns ergänzend über:</h3>
      <p>Erfahrung im Ausland.</p>
      <h3>Haben wir Ihr Interesse geweckt?</h3>
      <p>Informationen zur Bewerbung.</p>
    </main>
    """
    seen_endpoints: list[str] = []
    seen_pages: list[str] = []

    def fake_fetch_json(url: str, timeout_seconds: int):
        seen_endpoints.append(url)
        return {
            "items": [
                {
                    "headline": "Referent*in IT-Sicherheit im Auswärtigen Dienst",
                    "link": "/de/karriere/stellenanzeigen/referent-it-sicherheit/999999",
                    "text": "Beratung zu Cybersecurity und Digitalisierung.",
                    "department": ["Berlin"],
                    "date": "01.04.2026",
                    "closingDate": "30.04.2026",
                },
                {
                    "headline": "Sachbearbeitung Haushalt",
                    "link": "/de/karriere/stellenanzeigen/haushalt/111111",
                    "text": "Haushaltsangelegenheiten",
                    "department": ["Berlin"],
                },
            ]
        }

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        seen_pages.append(url)
        return {source.url: html, detail_url: detail_html}[url]

    monkeypatch.setattr(discover_http, "fetch_text", fake_fetch_text)
    monkeypatch.setattr(discover_http, "fetch_json", fake_fetch_json)

    coverage = discover_jobs.discover_auswaertiges_amt_json(
        source,
        ["IT-Sicherheit", "Cybersecurity", "Referent"],
        timeout_seconds=5,
    )

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 2
    assert coverage.matched_jobs == 1
    assert seen_endpoints == [
        "https://www.auswaertiges-amt.de/ajax/json-filterlist/de/karriere/stellenanzeigen/2544254-2544254"
    ]
    candidate = coverage.candidates[0]
    assert candidate.title == "Referent*in IT-Sicherheit im Auswärtigen Dienst"
    assert candidate.location == "Berlin"
    enrich_candidate_descriptions(coverage, timeout_seconds=5, char_budget=560)

    assert seen_pages == [source.url, detail_url]
    assert candidate.description.startswith("Ihre Aufgaben: Sie prüfen die Sicherheitsarchitektur")
    assert "Schwerpunkte Ihrer Arbeit im Bereich Netzbetrieb: Sie bewerten die Netzwerksegmentierung." in candidate.description
    assert "Schwerpunkte im Bereich Client & Software: Sie prüfen Softwareupdates vor der Freigabe." in candidate.description
    assert "Ihr Profil (erforderlich): Abgeschlossenes Hochschulstudium der Informatik." in candidate.description
    assert "Erfahrung im Ausland" not in candidate.description  # No space after mandatory sections.
    assert "Navigation und Sprachauswahl" not in candidate.description
    assert "Informationen zur Bewerbung." not in candidate.description
    assert candidate.description_source == "html"
    assert candidate.description_truncated
    assert len(candidate.description) <= 560


@pytest.mark.parametrize(("detail_html", "expected_description", "expected_failure"), [
    (
        "<main><h3>Ihr Profil (erforderlich)</h3><p>Studium der Informatik.</p>"
        "<h3>Wir freuen uns ergänzend über:</h3><p>Erfahrung im Ausland.</p>"
        "<h3>Unser Angebot</h3><p>Flexible Arbeitszeiten.</p></main>",
        "Ihr Profil (erforderlich): Studium der Informatik. Wir freuen uns ergänzend über: Erfahrung im Ausland.",
        None,
    ),
    (
        "<main><h1>IT-Sicherheit</h1><h3>Ihre Aufgaben</h3><p> </p>"
        "<h3>Ihr Profil (erforderlich)</h3><p>Sie kennen sichere Netzwerkarchitekturen.</p></main>",
        "Ihr Profil (erforderlich): Sie kennen sichere Netzwerkarchitekturen.",
        None,
    ),
    (
        "<main><h3>Ihre Aufgaben<p>Sie prüfen sichere Konfigurationen.</p></main>",
        "Ihre Aufgaben Sie prüfen sichere Konfigurationen.",
        None,
    ),
    ("   ", "", "empty_response"),
])
def test_aa_http_detail_preserves_partial_or_unstructured_text(
    monkeypatch, detail_html, expected_description, expected_failure,
):
    source_url = "https://www.auswaertiges-amt.de/de/karriere/stellenanzeigen"
    source = discover_jobs.SourceConfig("Auswärtiges Amt", source_url, "auswaertiges_amt_json", None, "every_run")
    endpoint = "/ajax/json-filterlist/de/karriere/stellenanzeigen/123-123"
    detail_path = "/de/karriere/it/456-456"
    pages = {
        source.url: f'<form action="{endpoint}"></form>',
        f"https://www.auswaertiges-amt.de{detail_path}": detail_html,
    }
    monkeypatch.setattr(discover_http, "fetch_text", lambda url, timeout: pages[url])
    monkeypatch.setattr(discover_http, "fetch_json", lambda url, timeout: {"items": [{
        "headline": "Referentin für IT-Sicherheit",
        "link": detail_path,
    }]})

    coverage = discover_jobs.discover_auswaertiges_amt_json(source, ["IT-Sicherheit"], 5)
    enrich_candidate_descriptions(coverage, timeout_seconds=5)

    assert coverage.status == "complete"
    assert coverage.limitations == []
    candidate, = coverage.candidates
    assert candidate.description == expected_description
    assert candidate.description_failure_reason == expected_failure
    assert candidate.description_source == ("html" if expected_description else "unknown")


def test_discover_knds_jobboard_follows_listing_and_rejects_navigation(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="KNDS",
        url="https://jobs.knds.de/content/search/?locale=de_DE",
        discovery_mode="knds_jobboard",
        last_checked=None,
        cadence_group="every_run",
    )
    landing_html = """
    <html><body>
      <a href="/content/mission?locale=de_DE">Die Mission</a>
      <a href="/content/benefits?locale=de_DE">Benefits</a>
      <a href="/viewalljobs/content/search?locale=de_DE">Offene Stellen</a>
    </body></html>
    """
    listing_html = """
    <html><body>
      <a href="/content/application?locale=de_DE">Bewerbung</a>
      <a href="/job/Muenchen-IT-Security-Engineer-12345/12345/?locale=de_DE">IT Security Engineer</a>
      <a href="/job/Kassel-Sachbearbeitung-Personal-67890/67890/?locale=de_DE">Sachbearbeitung Personal</a>
    </body></html>
    """

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        if url == source.url:
            return landing_html
        assert url == "https://jobs.knds.de/viewalljobs/content/search?locale=de_DE"
        return listing_html

    monkeypatch.setattr(discover_http, "fetch_text", fake_fetch_text)

    coverage = discover_jobs.discover_knds_jobboard(
        source,
        ["Kryptographie", "IT-Sicherheit", "IT Security"],
        timeout_seconds=5,
    )

    assert coverage.status == "complete"
    assert coverage.listing_pages_scanned == 2
    assert coverage.enumerated_jobs == 2
    assert coverage.matched_jobs == 1
    candidate = coverage.candidates[0]
    assert candidate.title == "IT Security Engineer"
    assert candidate.url == "https://jobs.knds.de/job/Muenchen-IT-Security-Engineer-12345/12345?locale=de_DE"
    assert candidate.matched_terms == ["IT Security"]


@pytest.mark.parametrize("detail_gap", [None, "timeout", "missing_marker"])
def test_discover_bwi_jobboard_extracts_vacancy_detail_and_rejects_navigation(monkeypatch, detail_gap):
    source = discover_jobs.SourceConfig(
        source="BWI",
        url="https://www.bwi.de/karriere/stellenangebote",
        discovery_mode="html",
        last_checked=None,
        cadence_group="every_run",
    )
    relevant_url = (
        "https://www.bwi.de/karriere/stellenangebote/job/"
        "security-architect-schwerpunkt-zero-trust-m-w-d-68876"
    )
    unrelated_url = "https://www.bwi.de/karriere/stellenangebote/job/experte-datenmanagement-sap-m-w-d-68908"
    listing_html = f"""
    <html><body>
      <nav><a href="/karriere/berufserfahrene/system-engineer">System Engineer</a></nav>
      <a href="{relevant_url}">Security Architect - Schwerpunkt Zero Trust (m/w/d)</a>
      <a href="{unrelated_url}">Experte Datenmanagement SAP (m/w/d)</a>
    </body></html>
    """
    relevant_html = """
    <html><body>
      <nav>Cyber Security Studium Karriere Datenschutz</nav>
      <footer>Kontakt und allgemeine Navigation</footer>
      <main>
        <p>Stellen-ID: 68876 Security Architect - Schwerpunkt Zero Trust (m/w/d)
           ab sofort und in Vollzeit in Bonn, Leipzig oder München.</p>
        <h2>Stellenbeschreibung</h2>
        <p>Wir entwickeln sichere Zero-Trust-Architekturen für die Bundeswehr.</p>
        <h2>Deine Aufgaben:</h2>
        <ul><li>Konzeption von IT-Sicherheit und Zero-Trust-Lösungen.</li></ul>
        <h2>Dein Profil:</h2>
        <ul><li>Mehrjährige Erfahrung mit Sicherheitsarchitekturen.</li></ul>
      </main>
    </body></html>
    """
    unrelated_html = """
    <html><body>
      <nav>Cyber Security Studium Karriere Datenschutz</nav>
      <main>
        <p>Stellen-ID: 68908 Experte Datenmanagement SAP (m/w/d)
           ab sofort und in Vollzeit bundesweit an einem unserer BWI Standorte.</p>
        <h2>Stellenbeschreibung</h2>
        <p>Datenqualität und Data Governance für ERP-Produkte.</p>
        <h2>Deine Aufgaben:</h2><p>Pflege von SAP-Stammdaten.</p>
        <h2>Dein Profil:</h2><p>Erfahrung im Datenmanagement.</p>
      </main>
    </body></html>
    """

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        assert timeout_seconds == 5
        if url == source.url:
            return listing_html
        if url == relevant_url:
            return relevant_html
        if url == unrelated_url:
            if detail_gap == "timeout":
                raise TimeoutError("BWI detail timed out")
            if detail_gap == "missing_marker":
                return "<html><body>Vacancy unavailable</body></html>"
            return unrelated_html
        raise AssertionError(f"unexpected URL: {url}")

    monkeypatch.setattr(discover_http, "fetch_text", fake_fetch_text)

    coverage = discover_jobs.discover_html(
        source,
        ["IT-Sicherheit", "Cyber Security", "Security Architect", "Datenschutz"],
        5,
    )

    assert coverage.status == ("partial" if detail_gap else "complete")
    assert coverage.enumerated_jobs == 2
    assert coverage.direct_job_pages_opened == (1 if detail_gap == "timeout" else 2)
    if detail_gap:
        [limitation] = coverage.limitations
        assert unrelated_url in limitation
    else:
        assert coverage.limitations == []
    assert coverage.matched_jobs == 1
    candidate = coverage.candidates[0]
    assert candidate.url == relevant_url
    assert candidate.title == "Security Architect - Schwerpunkt Zero Trust (m/w/d)"
    assert candidate.location == "Bonn, Leipzig oder München"
    assert candidate.matched_terms == ["IT-Sicherheit", "Security Architect"]
    assert candidate.description.startswith("Stellen-ID: 68876")
    assert "Deine Aufgaben:" in candidate.description
    assert "Dein Profil:" in candidate.description
    assert "allgemeine Navigation" not in candidate.description
    assert "BWI vacancy detail:" in candidate.notes


def test_discover_wuppertal_uses_hr4you_listing_with_onclick_job_links(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Stadt Wuppertal - Stellenangebote",
        url=(
            "https://www.wuppertal.de/rathaus-buergerservice/"
            "ausbildung_stellen/stellenangebote/stellenangebote.php"
        ),
        discovery_mode="html",
        last_checked=None,
        cadence_group="every_3_runs",
    )
    listing_html = """
    <html><body>
      <a class="list-group-item"
         onclick="window.open('https://wuppertal.hr4you.org/job/view/4203?page_lang=',
                  'Wissenschaftliche*r Mitarbeiter*in für die Umweltplanung')">
        Wissenschaftliche*r Mitarbeiter*in für die Umweltplanung
      </a>
      <a class="list-group-item"
         onclick="window.open('https://wuppertal.hr4you.org/job/view/4299?page_lang=',
                  'Gärtner*in im Ressort Grünflächen und Forsten')">
        Gärtner*in im Ressort Grünflächen und Forsten
      </a>
      <a href="/applicant/login">Bewerberlogin</a>
    </body></html>
    """
    seen_urls: list[str] = []

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        seen_urls.append(url)
        assert timeout_seconds == 5
        assert url == "https://wuppertal.hr4you.org/job/listing/external"
        return listing_html

    monkeypatch.setattr(discover_http, "fetch_text", fake_fetch_text)

    coverage = discover_jobs.discover_html(source, ["Umweltplanung"], 5)

    assert seen_urls == ["https://wuppertal.hr4you.org/job/listing/external"]
    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 2
    assert coverage.matched_jobs == 1
    assert coverage.candidates[0].title == "Wissenschaftliche*r Mitarbeiter*in für die Umweltplanung"
    assert coverage.candidates[0].url == "https://wuppertal.hr4you.org/job/view/4203?page_lang="
    assert coverage.candidates[0].matched_terms == ["Umweltplanung"]


def test_discover_wuppertal_reports_partial_for_unrecognized_vacancy_links(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Stadt Wuppertal - Stellenangebote",
        url=(
            "https://www.wuppertal.de/rathaus-buergerservice/"
            "ausbildung_stellen/stellenangebote/stellenangebote.php"
        ),
        discovery_mode="html",
        last_checked=None,
        cadence_group="every_3_runs",
    )
    listing_html = """
    <main>
      <h1>Stellenangebote</h1>
      <a href="/job/view/4203?page_lang=">Wissenschaftliche*r Mitarbeiter*in für die Umweltplanung</a>
    </main>
    """
    monkeypatch.setattr(discover_http, "fetch_text", lambda *_: listing_html)

    coverage = discover_jobs.discover_html(source, ["Umweltplanung"], 5)

    assert coverage.status == "partial"
    assert coverage.listing_pages_scanned == 1
    assert coverage.enumerated_jobs == 0
    assert coverage.candidates == []
    assert coverage.limitations


def test_discover_knds_jobboard_uses_native_api_when_jobs_are_not_static(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="KNDS",
        url="https://jobs.knds.de/content/search/?locale=de_DE",
        discovery_mode="knds_jobboard",
        last_checked=None,
        cadence_group="every_run",
    )
    landing_html = """
    <html><body>
      <a href="/content/mission?locale=de_DE">Die Mission</a>
      <a href="/content/benefits?locale=de_DE">Benefits</a>
      <a href="/viewalljobs/content/search?locale=de_DE">Offene Stellen</a>
    </body></html>
    """
    listing_html = """
    <html><body>
      <a href="/content/application?locale=de_DE">Bewerbung</a>
    </body></html>
    """
    api_searches: list[str] = []

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        if url == source.url:
            return landing_html
        if url == "https://jobs.knds.de/viewalljobs/content/search?locale=de_DE":
            return listing_html
        raise AssertionError(f"unexpected URL: {url}")

    monkeypatch.setattr(discover_http, "fetch_text", fake_fetch_text)

    def fake_post_json(url: str, payload: dict[str, object], timeout_seconds: int, headers: dict[str, str] | None = None, **kwargs):
        assert url == "https://production.api.recruiting-solutions.org/search"
        assert headers is not None
        assert headers["customerId"] == "knds-prod"
        search = str(payload["search"])
        api_searches.append(search)
        if "IT-Security" in search:
            return {
                "@odata.count": 1,
                "value": [
                    {
                        "jobId": "3507",
                        "title": "IT-Security Administrator (m/w/d)",
                        "link": "https://jobs.knds.de/job-invite/3507/?locale=de_DE",
                        "addresses": [{"city": "München"}],
                        "category": ["IT"],
                        "profile": "<p>Netzwerk- und Security-Administration.</p>",
                        "tasks": "<p>Operate protected infrastructure.</p>",
                    }
                ],
            }
        if "Informationssicherheit" in search:
            return {
                "@odata.count": 1,
                "value": [
                    {
                        "jobId": "3615",
                        "title": "Cyber Security Engineer (m/w/d)",
                        "link": "https://jobs.knds.de/job-invite/3615/?locale=de_DE",
                        "addresses": [{"city": "Konstanz"}],
                        "category": ["Entwicklung"],
                        "profile": "<p>Fundierte Kenntnisse in Informationssicherheit und IT-Sicherheit.</p>",
                        "tasks": "<p>Security engineering for protected platforms.</p>",
                    }
                ],
            }
        return {"@odata.count": 0, "value": []}

    monkeypatch.setattr(discover_http, "post_json", fake_post_json)

    coverage = discover_jobs.discover_knds_jobboard(
        source,
        ["Kryptographie", "IT-Sicherheit", "IT Security"],
        timeout_seconds=5,
    )

    assert coverage.status == "complete"
    assert coverage.listing_pages_scanned == 2
    assert coverage.enumerated_jobs == 2
    assert coverage.matched_jobs == 2
    assert "knds_api_queries=6" in coverage.result_pages_scanned
    assert "/.*IT-Security.*/" in api_searches
    assert "/.*Informationssicherheit.*/" in api_searches
    by_title = {candidate.title: candidate for candidate in coverage.candidates}
    assert by_title["IT-Security Administrator (m/w/d)"].matched_terms == ["IT Security"]
    assert by_title["IT-Security Administrator (m/w/d)"].location == "München"
    assert by_title["Cyber Security Engineer (m/w/d)"].matched_terms == ["IT-Sicherheit"]
    assert by_title["Cyber Security Engineer (m/w/d)"].url == "https://jobs.knds.de/job-invite/3615?locale=de_DE"


def test_discover_enbw_phenom_paginates_embedded_search_payload(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="EnBW",
        url="https://careers.enbw.com/en_US/careers",
        discovery_mode="enbw_phenom",
        last_checked=None,
        cadence_group="every_run",
    )
    page_one_payload = {
        "eagerLoadRefineSearch": {
            "hits": 1,
            "totalHits": 2,
            "data": {
                "jobs": [
                    {
                        "jobId": "23176",
                        "title": "Information Security Engineer",
                        "company": "EnBW",
                        "cityStateCountry": "Karlsruhe, Germany",
                        "category": "Security",
                        "descriptionTeaser": "Drive IT-Sicherheit for critical infrastructure.",
                        "jobSeqNo": "EBQEBQGLOBAL23176EXTERNALDEDE",
                    }
                ]
            },
        }
    }
    page_two_payload = {
        "eagerLoadRefineSearch": {
            "hits": 1,
            "totalHits": 2,
            "data": {
                "jobs": [
                    {
                        "jobId": "23177",
                        "title": "Privacy Engineer",
                        "company": "EnBW",
                        "cityStateCountry": "Stuttgart, Germany",
                        "category": "Security",
                        "descriptionTeaser": "Build privacy engineering controls.",
                        "jobSeqNo": "EBQEBQGLOBAL23177EXTERNALDEDE",
                    }
                ]
            },
        }
    }
    seen_urls: list[str] = []

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        seen_urls.append(url)
        payload = page_two_payload if "from=1" in url else page_one_payload
        return f"<script>phApp.ddo = {json.dumps(payload)};</script>"

    monkeypatch.setattr(discover_http, "fetch_text", fake_fetch_text)

    coverage = discover_jobs.discover_enbw_phenom(
        source,
        ["security", "privacy"],
        timeout_seconds=5,
    )

    assert coverage.status == "complete"
    assert coverage.listing_pages_scanned == 4
    assert coverage.enumerated_jobs == 2
    assert coverage.matched_jobs == 2
    assert any("from=1" in url for url in seen_urls)
    urls = {candidate.url for candidate in coverage.candidates}
    assert "https://careers.enbw.com/de/de/job/23176/information-security-engineer" in urls
    assert "https://careers.enbw.com/de/de/job/23177/privacy-engineer" in urls


def bundeswehr_source() -> discover_jobs.SourceConfig:
    return discover_jobs.SourceConfig(
        source="Bundeswehr",
        url="https://bewerbung.bundeswehr-karriere.de/erece/portal/index.html#joblist/none/TwoColumnsMidExpanded",
        discovery_mode="bundeswehr_jobsuche",
        last_checked=None,
        cadence_group="every_run",
    )


def bundeswehr_odata_category_from_url(url: str) -> str:
    filter_expression = bundeswehr_odata_filter_from_url(url)
    assert "Langu eq 'D'" in filter_expression
    for category in discover_jobs.BUNDESWEHR_ODATA_OPPORTUNITY_CATEGORIES:
        if f"SearchCategory eq '{category}'" in filter_expression:
            return category
    raise AssertionError(f"missing Bundeswehr SearchCategory filter: {url}")


def bundeswehr_odata_filter_from_url(url: str) -> str:
    query = parse_qs(urlparse(url).query)
    return query["$filter"][0]


def bundeswehr_odata_keyword_from_url(url: str) -> str | None:
    match = re.search(r"Keywords eq '((?:''|[^'])*)'", bundeswehr_odata_filter_from_url(url))
    if not match:
        return None
    return match.group(1).replace("''", "'")


def test_sap_odata_url_encodes_filters_and_literals():
    literal = discover_jobs.sap_odata_string_literal("O'Neil")
    assert literal == "'O''Neil'"

    url = discover_jobs.build_sap_odata_list_url(
        "https://example.com/odata/",
        "Jobs",
        f"(Name eq {literal})",
        ("Title", "PinstGuid"),
        10,
        20,
    )

    assert "%24filter=" in url
    query = parse_qs(urlparse(url).query)
    assert query["$filter"] == ["(Name eq 'O''Neil')"]
    assert query["$select"] == ["Title,PinstGuid"]
    assert query["$top"] == ["10"]
    assert query["$skip"] == ["20"]
    assert query["$format"] == ["json"]


def test_discover_bundeswehr_jobsuche_uses_sap_odata_with_full_pagination(monkeypatch):
    source = bundeswehr_source()
    monkeypatch.setattr(bundeswehr_provider, "BUNDESWEHR_ODATA_PAGE_SIZE", 1)
    rows_by_category = {
        "0021": [
            {
                "PinstGuid": "GUID-IT",
                "Title": "Einstellung Offizierin / Offizier im Bereich IT-Architektur",
                "BesOrt": "Euskirchen",
                "PostingTxt": "Informationstechnik und IT-Sicherheit im Geschaeftsbereich.",
                "RefCode": "SE-IT-1",
                "SearchCategory": "0021",
                "ApplicationEnd": "30.04.2026",
                "Arbeitszeit": "Vollzeit",
            },
            {
                "PinstGuid": "GUID-KOCH",
                "Title": "Koechin / Koch",
                "BesOrt": "Berlin",
                "PostingTxt": "Verpflegung und Kuechenorganisation.",
                "RefCode": "SE-KOCH-1",
                "SearchCategory": "0021",
            },
        ],
        "0026": [
            {
                "PinstGuid": "GUID-CYBER",
                "Title": "Buerosachbearbeiterin / Buerosachbearbeiter IT-Systempflege",
                "BesOrt": "Koenigswinter",
                "PostingTxt": "Cyber/IT und digitale Netze.",
                "RefCode": "ZIV-IT-1",
                "SearchCategory": "0026",
            }
        ],
        "0022": [],
        "0027": [],
        "0023": [],
        "0028": [],
    }
    details_by_guid = {
        "GUID-IT": {
            "PinstGuid": "GUID-IT",
            "JobDesc": (
                "Sie gestalten IT-Grundschutz und sichere Informationstechnik. "
                + "Sie koordinieren die technische Dokumentation der betreuten IT-Netze. " * 6
                + "Sie erstellen Wiederanlaufpläne für den IT-Betrieb."
            ),
            "RequireDesc": "Erfahrung in IT-Sicherheit ist wuenschenswert.",
            "ContactDesc": "Kontakt ueber das Karrierecenter.",
        },
        "GUID-CYBER": {
            "PinstGuid": "GUID-CYBER",
            "JobDesc": "Sie betreuen Cyber/IT Verfahren.",
            "RequireDesc": "Kenntnisse in Netzen und Systempflege.",
        },
    }
    rows_by_keyword = {"Informationstechnik": [], "IT-Sicherheit": [], "Cyber/IT": []}
    list_requests: list[str] = []

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        assert timeout_seconds == 5
        assert urlparse(url).path.endswith("/Stellensuche_Set/$count")
        keyword = bundeswehr_odata_keyword_from_url(url)
        if keyword is not None:
            return str(len(rows_by_keyword[keyword]))
        return str(len(rows_by_category[bundeswehr_odata_category_from_url(url)]))

    def fake_fetch_json(url: str, timeout_seconds: int):
        assert timeout_seconds == 5
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        if parsed.path.endswith("/Stellensuche_Set"):
            assert query["$top"] == ["1"]
            skip = int(query["$skip"][0])
            keyword = bundeswehr_odata_keyword_from_url(url)
            if keyword is not None:
                rows = rows_by_keyword[keyword][skip : skip + 1]
            else:
                list_requests.append(url)
                category = bundeswehr_odata_category_from_url(url)
                rows = rows_by_category[category][skip : skip + 1]
            return {"d": {"results": rows}}

        match = re.search(r"PinstGuid='([^']+)'", parsed.path)
        assert match, f"unexpected detail URL: {url}"
        query = parse_qs(parsed.query)
        assert query["$format"] == ["json"]
        assert "JobDesc" in query["$select"][0]
        return {"d": details_by_guid[match.group(1)]}

    monkeypatch.setattr(discover_http, "fetch_text", fake_fetch_text)
    monkeypatch.setattr(discover_http, "fetch_json", fake_fetch_json)

    coverage = discover_jobs.discover_bundeswehr_jobsuche(
        source,
        ["Informationstechnik", "IT-Sicherheit", "Cyber/IT"],
        timeout_seconds=5,
    )

    assert coverage.status == "complete"
    assert coverage.listing_pages_scanned == 3
    assert coverage.direct_job_pages_opened == 2
    assert coverage.enumerated_jobs == 3
    assert coverage.matched_jobs == 2
    assert "0021:2p/2of2" in coverage.result_pages_scanned
    assert "0026:1p/1of1" in coverage.result_pages_scanned
    assert len(list_requests) == 3
    urls = {candidate.url for candidate in coverage.candidates}
    assert urls == {
        "https://bewerbung.bundeswehr-karriere.de/erece/portal/index.html?job=GUID-IT",
        "https://bewerbung.bundeswehr-karriere.de/erece/portal/index.html?job=GUID-CYBER",
    }
    candidate = next(candidate for candidate in coverage.candidates if candidate.url.endswith("GUID-IT"))
    assert candidate.location == "Euskirchen"
    assert candidate.matched_terms == ["IT-Sicherheit", "Informationstechnik"]
    assert "RefCode: SE-IT-1" in candidate.notes
    assert "Job: Sie gestalten IT-Grundschutz" in candidate.notes
    assert "Requirements: Erfahrung in IT-Sicherheit" in candidate.notes
    assert "Wiederanlaufpläne" not in candidate.notes

    enrich_candidate_descriptions(coverage, 5)
    serialized = next(row for row in coverage_to_dict(coverage)["candidates"] if row["url"] == candidate.url)
    assert "Sie erstellen Wiederanlaufpläne für den IT-Betrieb." in serialized["description"]
    assert "Erfahrung in IT-Sicherheit ist wuenschenswert." in serialized["description"]
    assert coverage.limitations == []


def test_discover_bundeswehr_jobsuche_marks_partial_when_odata_detail_fails(monkeypatch):
    source = bundeswehr_source()
    rows_by_category = {category: [] for category in discover_jobs.BUNDESWEHR_ODATA_OPPORTUNITY_CATEGORIES}
    rows_by_category["0021"] = [
        {
            "PinstGuid": "GUID-IT",
            "Title": "Referentin / Referent Informationstechnik",
            "BesOrt": "Bonn",
            "PostingTxt": "IT-Sicherheit und digitale Netze.",
            "RefCode": "SE-IT-2",
            "SearchCategory": "0021",
        }
    ]
    rows_by_keyword = {"Informationstechnik": []}

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        assert urlparse(url).path.endswith("/Stellensuche_Set/$count")
        keyword = bundeswehr_odata_keyword_from_url(url)
        if keyword is not None:
            return str(len(rows_by_keyword[keyword]))
        return str(len(rows_by_category[bundeswehr_odata_category_from_url(url)]))

    def fake_fetch_json(url: str, timeout_seconds: int):
        parsed = urlparse(url)
        if parsed.path.endswith("/Stellensuche_Set"):
            keyword = bundeswehr_odata_keyword_from_url(url)
            if keyword is not None:
                return {"d": {"results": rows_by_keyword[keyword]}}
            return {"d": {"results": rows_by_category[bundeswehr_odata_category_from_url(url)]}}
        raise TimeoutError("detail unavailable")

    monkeypatch.setattr(discover_http, "fetch_text", fake_fetch_text)
    monkeypatch.setattr(discover_http, "fetch_json", fake_fetch_json)

    coverage = discover_jobs.discover_bundeswehr_jobsuche(source, ["Informationstechnik"], timeout_seconds=5)

    assert coverage.status == "partial"
    assert coverage.matched_jobs == 1
    assert coverage.direct_job_pages_opened == 0
    assert "detail enrichment failed for 1 matched candidate" in coverage.limitations[-1]
    assert coverage.candidates[0].url.endswith("?job=GUID-IT")


def test_discover_bundeswehr_jobsuche_keyword_pass_extracts_detail_only_matches(monkeypatch):
    source = bundeswehr_source()
    rows_by_category = {category: [] for category in discover_jobs.BUNDESWEHR_ODATA_OPPORTUNITY_CATEGORIES}
    rows_by_category["0021"] = [
        {
            "PinstGuid": "GUID-LIST",
            "Title": "Expertin / Experte Informationstechnik",
            "BesOrt": "Koeln",
            "PostingTxt": "Informationstechnik im militaerischen Kontext.",
            "RefCode": "SE-LIST",
            "SearchCategory": "0021",
        },
        {
            "PinstGuid": "GUID-HIDDEN",
            "Title": "Sachbearbeitung Infrastruktur",
            "BesOrt": "Bonn",
            "PostingTxt": "Koordination und Dokumentation.",
            "RefCode": "SE-HIDDEN",
            "SearchCategory": "0021",
        },
    ]
    rows_by_keyword = {
        "Informationstechnik": [],
        "IT-Sicherheit": [rows_by_category["0021"][0], rows_by_category["0021"][1]],
    }
    details_by_guid = {
        "GUID-LIST": {
            "PinstGuid": "GUID-LIST",
            "JobDesc": "Sie bearbeiten technische Anforderungen.",
        },
        "GUID-HIDDEN": {
            "PinstGuid": "GUID-HIDDEN",
            "JobDesc": "Sie koordinieren IT-Sicherheit fuer digitale Infrastruktur.",
            "RequireDesc": "Kenntnisse sicherer Netze sind wuenschenswert.",
        },
    }
    detail_requests: list[str] = []

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        assert urlparse(url).path.endswith("/Stellensuche_Set/$count")
        keyword = bundeswehr_odata_keyword_from_url(url)
        if keyword is not None:
            return str(len(rows_by_keyword[keyword]))
        return str(len(rows_by_category[bundeswehr_odata_category_from_url(url)]))

    def fake_fetch_json(url: str, timeout_seconds: int):
        parsed = urlparse(url)
        if parsed.path.endswith("/Stellensuche_Set"):
            keyword = bundeswehr_odata_keyword_from_url(url)
            query = parse_qs(parsed.query)
            skip = int(query["$skip"][0])
            top = int(query["$top"][0])
            if keyword is not None:
                return {"d": {"results": rows_by_keyword[keyword][skip : skip + top]}}
            category = bundeswehr_odata_category_from_url(url)
            return {"d": {"results": rows_by_category[category][skip : skip + top]}}

        match = re.search(r"PinstGuid='([^']+)'", parsed.path)
        assert match, f"unexpected detail URL: {url}"
        detail_requests.append(match.group(1))
        return {"d": details_by_guid[match.group(1)]}

    monkeypatch.setattr(discover_http, "fetch_text", fake_fetch_text)
    monkeypatch.setattr(discover_http, "fetch_json", fake_fetch_json)

    coverage = discover_jobs.discover_bundeswehr_jobsuche(
        source,
        ["Informationstechnik", "IT-Sicherheit"],
        timeout_seconds=5,
    )

    assert coverage.status == "complete"
    assert coverage.listing_pages_scanned == 2
    assert coverage.direct_job_pages_opened == 2
    assert coverage.enumerated_jobs == 2
    assert coverage.matched_jobs == 2
    assert detail_requests == ["GUID-LIST", "GUID-HIDDEN"]
    assert "keywords[Informationstechnik:0p/0of0, IT-Sicherheit:1p/2of2]" in coverage.result_pages_scanned
    candidates_by_url = {candidate.url: candidate for candidate in coverage.candidates}
    list_candidate = candidates_by_url["https://bewerbung.bundeswehr-karriere.de/erece/portal/index.html?job=GUID-LIST"]
    hidden_candidate = candidates_by_url[
        "https://bewerbung.bundeswehr-karriere.de/erece/portal/index.html?job=GUID-HIDDEN"
    ]
    assert list_candidate.matched_terms == ["IT-Sicherheit", "Informationstechnik"]
    assert hidden_candidate.matched_terms == ["IT-Sicherheit"]
    assert "Job: Sie koordinieren IT-Sicherheit" in hidden_candidate.notes


def test_discover_bundeswehr_jobsuche_keeps_category_results_when_keyword_search_fails(monkeypatch):
    source = bundeswehr_source()
    rows_by_category = {category: [] for category in discover_jobs.BUNDESWEHR_ODATA_OPPORTUNITY_CATEGORIES}
    rows_by_category["0021"] = [
        {
            "PinstGuid": "GUID-IT",
            "Title": "Expertin / Experte Informationstechnik",
            "BesOrt": "Bonn",
            "PostingTxt": "Informationstechnik und digitale Netze.",
            "RefCode": "SE-IT",
            "SearchCategory": "0021",
        }
    ]

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        assert urlparse(url).path.endswith("/Stellensuche_Set/$count")
        if bundeswehr_odata_keyword_from_url(url) is not None:
            raise TimeoutError("keyword count unavailable")
        return str(len(rows_by_category[bundeswehr_odata_category_from_url(url)]))

    def fake_fetch_json(url: str, timeout_seconds: int):
        parsed = urlparse(url)
        if parsed.path.endswith("/Stellensuche_Set"):
            return {"d": {"results": rows_by_category[bundeswehr_odata_category_from_url(url)]}}
        return {"d": {"PinstGuid": "GUID-IT", "JobDesc": "Informationstechnik fuer digitale Netze."}}

    monkeypatch.setattr(discover_http, "fetch_text", fake_fetch_text)
    monkeypatch.setattr(discover_http, "fetch_json", fake_fetch_json)

    coverage = discover_jobs.discover_bundeswehr_jobsuche(source, ["Informationstechnik"], timeout_seconds=5)

    assert coverage.status == "partial"
    assert coverage.matched_jobs == 1
    assert coverage.direct_job_pages_opened == 1
    assert "Informationstechnik:failed" in coverage.result_pages_scanned
    assert "keyword search for 'Informationstechnik' failed" in coverage.limitations[-1]


def test_discover_bundeswehr_jobsuche_falls_back_to_profile_catalog_when_odata_fails(monkeypatch):
    source = bundeswehr_source()
    html = """
    <html><body>
      <a class="jobtitle" href="/soldatin-soldat-in-der-informationstechnik-417">Soldatin / Soldat in der Informationstechnik</a>
      <a class="jobtitle" href="/koch-123">Köchin / Koch</a>
    </body></html>
    """
    detail_html = """
    <html><body>
      <h2>Ihre Aufgaben</h2>
      <ul>
        <li>Betreiben sicherer IT-Systeme.</li>
        <li>Unterstuetzung bei der Abwehr von Cyberangriffen.</li>
      </ul>
      <h2>Was fuer uns zaehlt</h2>
      <p>Interesse an Informationstechnik und belastbare technische Grundlagen.</p>
      <h2>Was fuer Sie zaehlt</h2>
      <p>Besoldung nach dem Soldatengesetz sowie unentgeltliche truppenaerztliche Versorgung.</p>
    </body></html>
    """

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        assert timeout_seconds == 5
        if url.startswith(discover_jobs.BUNDESWEHR_ODATA_SERVICE_ROOT):
            raise TimeoutError("gateway unavailable")
        if url == discover_jobs.BUNDESWEHR_JOBSUCHE_URL:
            return html
        if url == "https://www.bundeswehrkarriere.de/soldatin-soldat-in-der-informationstechnik-417":
            return detail_html
        raise AssertionError(f"unexpected fetch: {url}")

    monkeypatch.setattr(discover_http, "fetch_text", fake_fetch_text)

    coverage = discover_jobs.discover_bundeswehr_jobsuche(
        source,
        ["Informationstechnik", "Cyberabwehr"],
        timeout_seconds=5,
    )

    assert coverage.status == "partial"
    assert "SAP OData discovery failed" in coverage.limitations[0]
    assert coverage.direct_job_pages_opened == 1
    assert coverage.enumerated_jobs == 2
    assert coverage.matched_jobs == 1
    candidate = coverage.candidates[0]
    assert candidate.title == "Soldatin / Soldat in der Informationstechnik"
    assert candidate.url == "https://bewerbung.bundeswehr-karriere.de/erece/portal/index.html?job=soldatin-soldat-in-der-informationstechnik-417"
    assert candidate.alternate_url == "https://www.bundeswehrkarriere.de/soldatin-soldat-in-der-informationstechnik-417"
    assert "Tasks: Betreiben sicherer IT-Systeme." in candidate.notes
    assert "Qualifications: Interesse an Informationstechnik" in candidate.notes
    assert "Compensation: Besoldung nach dem Soldatengesetz" in candidate.notes
    enrich_candidate_descriptions(coverage, 5)
    [serialized] = coverage_to_dict(coverage)["candidates"]
    assert "Betreiben sicherer IT-Systeme." in serialized["description"]
    assert "Interesse an Informationstechnik" in serialized["description"]
    assert not any("JD fetch failed" in message for message in coverage.limitations)


def test_discover_bundeswehr_profile_fallback_keeps_allowlisted_portal_url_when_detail_fetch_fails(monkeypatch):
    source = bundeswehr_source()
    html = """
    <html><body>
      <a class="jobtitle" href="/soldatin-soldat-in-der-informationstechnik-417">Soldatin / Soldat in der Informationstechnik</a>
    </body></html>
    """

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        assert timeout_seconds == 5
        if url.startswith(discover_jobs.BUNDESWEHR_ODATA_SERVICE_ROOT):
            raise TimeoutError("gateway unavailable")
        if url == discover_jobs.BUNDESWEHR_JOBSUCHE_URL:
            return html
        if url == "https://www.bundeswehrkarriere.de/soldatin-soldat-in-der-informationstechnik-417":
            raise TimeoutError("detail fetch blocked")
        raise AssertionError(f"unexpected fetch: {url}")

    monkeypatch.setattr(discover_http, "fetch_text", fake_fetch_text)

    coverage = discover_jobs.discover_bundeswehr_jobsuche(
        source,
        ["Informationstechnik"],
        timeout_seconds=5,
    )

    assert coverage.direct_job_pages_opened == 0
    assert coverage.matched_jobs == 1
    candidate = coverage.candidates[0]
    assert candidate.url == "https://bewerbung.bundeswehr-karriere.de/erece/portal/index.html?job=soldatin-soldat-in-der-informationstechnik-417"
    assert candidate.alternate_url == "https://www.bundeswehrkarriere.de/soldatin-soldat-in-der-informationstechnik-417"
    assert candidate.notes == "Bundeswehr jobsuche profile catalog fallback; Bewerbungsportal returned a generic error page in automation"


def test_discover_rheinmetall_html_extracts_structured_ssr_cards(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Rheinmetall",
        url="https://www.rheinmetall.com/de/karriere/aktuelle-stellenangebote",
        discovery_mode="rheinmetall_html",
        last_checked=None,
        cadence_group="every_run",
    )
    html = """
    <div class="gap-4 md:gap-6 flex flex-col">
      <div class="flex gap-0.5 group">
        <a href="/de/job/privacy_engineer__m_w_d_/123456" target="_blank" rel="noreferrer" class="print-avoid-page-break hidden"></a>
        <div class="flex flex-col flex-grow overflow-hidden relative p-4 bg-neutral text-secondary transition duration-300 hover:bg-neutral-dark border-l-8">
          <a href="/de/job/privacy_engineer__m_w_d_/123456" target="_blank" rel="noreferrer" class="print-avoid-page-break flex-grow pr-8">
            <div class="text-sm font-bold mb-4"><div class="flex">Job</div></div>
            <div class="text-sm font-bold md:text-xl mb-2">Privacy Engineer (m/w/d)</div>
          </a>
          <div class="flex justify-between items-end text-sm font-bold">
            <div class="flex flex-col md:flex-row md:flex-wrap md:items-end">
              <div class="flex flex-wrap mr-6">Rheinmetall Electronics GmbH | Bremen</div>
            </div>
          </div>
        </div>
      </div>
      <div class="flex gap-0.5 group">
        <a href="/de/job/office_manager__m_w_d_/999999" target="_blank" rel="noreferrer" class="print-avoid-page-break hidden"></a>
        <div class="flex flex-col flex-grow overflow-hidden relative p-4 bg-neutral text-secondary transition duration-300 hover:bg-neutral-dark border-l-8">
          <a href="/de/job/office_manager__m_w_d_/999999" target="_blank" rel="noreferrer" class="print-avoid-page-break flex-grow pr-8">
            <div class="text-sm font-bold mb-4"><div class="flex">Job</div></div>
            <div class="text-sm font-bold md:text-xl mb-2">Office Manager (m/w/d)</div>
          </a>
          <div class="flex justify-between items-end text-sm font-bold">
            <div class="flex flex-col md:flex-row md:flex-wrap md:items-end">
              <div class="flex flex-wrap mr-6">Rheinmetall AG | Düsseldorf</div>
            </div>
          </div>
        </div>
      </div>
    </div>
    """
    monkeypatch.setattr(discover_http, "fetch_text", lambda url, timeout_seconds: html)

    coverage = discover_jobs.discover_rheinmetall_html(
        source,
        ["privacy", "cryptography", "IT-Sicherheit"],
        timeout_seconds=5,
    )

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 2
    assert coverage.matched_jobs == 1
    candidate = coverage.candidates[0]
    assert candidate.title == "Privacy Engineer (m/w/d)"
    assert candidate.employer == "Rheinmetall Electronics GmbH"
    assert candidate.location == "Bremen"
    assert candidate.url == "https://www.rheinmetall.com/de/job/privacy_engineer__m_w_d_/123456"
    assert candidate.matched_terms == ["privacy"]


def test_discover_softgarden_html_filters_cards_and_enriches_details(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="Bundesdruckerei",
        url="https://bundesdruckerei.softgarden.io/de/vacancies",
        discovery_mode="softgarden_html",
        last_checked=None,
        cadence_group="every_run",
    )
    listing_html = """
    <html><body>
      <div class="matchElement" id="job_id_101">
        <div target="_blank" class="matchValue title">
          <a href="../job/101/Information-Security-Expert-m-w-d-?jobDbPVId=1&amp;l=de" target="_blank">Information Security Expert (m/w/d)</a>
        </div>
        <div class="matchValue jobcategory">IT - Informationssicherheit / Cyber Security</div>
        <div class="matchValue ProjectGeoLocationCity"><span class="location-view-item">Bonn</span></div>
      </div><div class="matchElement" id="job_id_102">
        <div target="_blank" class="matchValue title">
          <a href="../job/102/DevOps-Engineer-m-w-d-?jobDbPVId=2&amp;l=de" target="_blank">DevOps Engineer (m/w/d)</a>
        </div>
        <div class="matchValue jobcategory">IT - DevOps</div>
        <div class="matchValue ProjectGeoLocationCity"><span class="location-view-item">Berlin</span></div>
      </div><div class="matchElement" id="job_id_103">
        <div target="_blank" class="matchValue title">
          <a href="../job/103/DevSecOps-Engineer-m-w-d-?jobDbPVId=3&amp;l=de" target="_blank">DevSecOps Engineer (m/w/d)</a>
        </div>
        <div class="matchValue jobcategory">IT - DevOps</div>
        <div class="matchValue ProjectGeoLocationCity"><span class="location-view-item">Berlin</span></div>
      </div>
    </body></html>
    """
    security_detail = """
    <html><body>
      <h1>Information Security Expert (m/w/d)</h1>
      <h2>Ihr Aufgabenbereich</h2>
      <p>Design controls for high-security information systems.</p>
      <h2>Ihr Profil</h2>
      <p>Experience with security engineering and incident response.</p>
      <h2>Ihre Vorteile</h2>
      <p>Modern equipment.</p>
    </body></html>
    """
    devsecops_detail = """
    <html><body>
      <h1>DevSecOps Engineer (m/w/d)</h1>
      <h2>Ihr Aufgabenbereich</h2>
      <p>Integrate security practices into CI/CD pipelines.</p>
      <h2>Ihr Profil</h2>
      <p>Experience with DevSecOps practices and container security.</p>
    </body></html>
    """

    def fake_fetch_text(url: str, timeout_seconds: int) -> str:
        assert timeout_seconds == 5
        if url == source.url:
            return listing_html
        if "/job/101/" in url:
            return security_detail
        if "/job/103/" in url:
            return devsecops_detail
        raise AssertionError(f"unexpected fetch: {url}")

    monkeypatch.setattr(discover_http, "fetch_text", fake_fetch_text)

    coverage = discover_jobs.discover_softgarden_html(
        source,
        ["Information Security", "Cyber Security", "DevSecOps"],
        timeout_seconds=5,
    )

    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 3
    assert coverage.direct_job_pages_opened == 2
    assert [candidate.title for candidate in coverage.candidates] == [
        "Information Security Expert (m/w/d)",
        "DevSecOps Engineer (m/w/d)",
    ]
    assert coverage.candidates[0].location == "Bonn"
    assert coverage.candidates[0].url.endswith("?jobDbPVId=1&l=de")
    assert "Tasks: Design controls" in coverage.candidates[0].notes
    assert "Qualifications: Experience with security engineering" in coverage.candidates[0].notes
    assert coverage.candidates[1].matched_terms == ["DevSecOps"]


def test_extract_helsing_jobs_filters_visible_cards():
    page = FakePage(
        [
            FakeLink(
                "/jobs/4334849101",
                "Security Engineer\nApplied AI\nFull Time\nBerlin, Germany",
            ),
            FakeLink(
                "/jobs/9999999999",
                "Office Manager\nOperations\nFull Time\nBerlin, Germany",
            ),
        ]
    )
    source = discover_jobs.SourceConfig(
        source="Helsing",
        url="https://helsing.ai/jobs",
        discovery_mode="helsing_browser",
        last_checked=None,
        cadence_group="every_run",
    )

    result = discover_jobs.extract_helsing_jobs(
        page,
        source,
        term="catalog",
        terms=["security", "privacy", "cyber"],
        page_num=1,
    )

    assert result.visible_results == 2
    assert len(result.raw_ids) == 2
    assert len(result.candidates) == 1
    candidate = result.candidates[0]
    assert candidate.title == "Security Engineer"
    assert candidate.location == "Berlin, Germany"
    assert candidate.url == "https://helsing.ai/jobs/4334849101"
    assert candidate.matched_terms == ["security"]


def test_discover_bnd_career_search_extracts_native_result_cards(monkeypatch):
    source = discover_jobs.SourceConfig(
        source="BND",
        url="https://www.bnd.bund.de/SiteGlobals/Forms/Suche/erweiterte_Karrieresuche_Formular.html?nn=415896#sprg415980",
        discovery_mode="bnd_career_search",
        last_checked=None,
        cadence_group="every_run",
    )
    html = """
    <html><body>
      <a href="SharedDocs/Stellenangebote/DE/Stellenangebote/AS-2026-038-ma-it-anforderungsmanagement-pullach.html?nn=415896" class="c-career-item__link">
        <strong class="c-career-item__title">Mitarbeiter / Mitarbeiterin (w/m/d) für IT-Anforderungsmanagement und Requirements Engineering</strong>
        <span class="c-career-item__bubbles">
          <span class="c-bubble">Pullach</span>
          <span class="c-bubble">IT und Informatik</span>
          <span class="c-bubble">Technik und Ingenieurwissenschaft</span>
          <span class="c-bubble">Bachelor/FH-Diplom</span>
        </span>
      </a>
      <a href="SharedDocs/Stellenangebote/DE/Stellenangebote/AS-2026-020-sicherungsangestellte-rheinhausen.html?nn=415896" class="c-career-item__link">
        <strong class="c-career-item__title">Sicherungsangestellte bzw. Fachkräfte (w/m/d) für Schutz und Sicherheit</strong>
        <span class="c-career-item__bubbles">
          <span class="c-bubble">Rheinhausen</span>
          <span class="c-bubble">Berufsausbildung</span>
        </span>
      </a>
    </body></html>
    """
    from urllib.error import HTTPError

    seen_urls: list[str] = []
    fail_one_term = False

    def fake_fetch_text(url: str, timeout_seconds: int, headers=None) -> str:
        assert headers == {"User-Agent": "jobwatch"}
        seen_urls.append(url)
        if fail_one_term and "templateQueryString=Referent" in url:
            raise HTTPError(url, 403, "Forbidden", {}, None)
        return html

    monkeypatch.setattr(discover_http, "fetch_text", fake_fetch_text)

    coverage = discover_jobs.discover_bnd_career_search(
        source,
        ["IT-Sicherheit", "Referent", "engineering"],
        timeout_seconds=5,
    )

    assert coverage.status == "complete"
    assert coverage.listing_pages_scanned == 3
    assert coverage.enumerated_jobs == 2
    assert coverage.matched_jobs == 1
    assert all("templateQueryString=" in url for url in seen_urls)
    candidate = coverage.candidates[0]
    assert candidate.title == "Mitarbeiter / Mitarbeiterin (w/m/d) für IT-Anforderungsmanagement und Requirements Engineering"
    assert candidate.location == "Pullach"
    assert candidate.url == "https://www.bnd.bund.de/SharedDocs/Stellenangebote/DE/Stellenangebote/AS-2026-038-ma-it-anforderungsmanagement-pullach.html?nn=415896"
    assert candidate.matched_terms == ["engineering"]

    fail_one_term = True
    partial = discover_jobs.discover_bnd_career_search(source, ["IT-Sicherheit", "Referent", "engineering"], 5)
    assert partial.status == "partial"
    assert partial.listing_pages_scanned == 2
    assert [job.url for job in partial.candidates] == [candidate.url]


def test_bnd_rejects_all_failed_queries_but_keeps_successful_empty_page(monkeypatch):
    from urllib.error import HTTPError

    source = discover_jobs.SourceConfig(
        "BND",
        "https://www.bnd.bund.de/SiteGlobals/Forms/Suche/erweiterte_Karrieresuche_Formular.html?cl2Categories_Abschluss=master",
        "bnd_career_search", None, "every_run",
    )
    empty_listing = '''
    <div class="l-content-wrapper btn-color--lila btn-txt-color--gold" id="sprg415980">
      <div class="row align-center">
        <div class="column small-12 large-8 text-center">
          <h2></h2>
          <p class="subheadline"></p>
        </div>
      </div>
    </div>
    '''
    queried = []

    def fetch(url, timeout, headers=None):
        params = parse_qs(urlparse(url).query)
        assert headers == {"User-Agent": "jobwatch"}
        assert params["cl2Categories_Abschluss"] == ["master"]
        term = params["templateQueryString"][0]
        queried.append(term)
        if term == "Störung":
            raise HTTPError(url, 403, "Forbidden", {}, None)
        if term == "Wartung":
            return "<main>Temporary maintenance</main>"
        return empty_listing

    monkeypatch.setattr(discover_http, "fetch_text", fetch)

    failed = discover_jobs.discover_bnd_career_search(source, ["Störung", "Wartung"], 5)
    assert failed.status == "failed"
    assert failed.listing_pages_scanned == 0
    assert "HTTP 403" in failed.limitations[0]
    assert queried == ["Störung", "Wartung"]

    partial = discover_jobs.discover_bnd_career_search(source, ["Kryptographie", "Wartung"], 5)
    assert partial.status == "partial"
    assert partial.listing_pages_scanned == 1
    assert partial.result_pages_scanned == "Kryptographie:1p/0"

    empty = discover_jobs.discover_bnd_career_search(source, ["Kryptographie"], 5)
    assert empty.status == "complete"
    assert empty.candidates == []


@pytest.mark.parametrize("scenario", ["complete", "repeated", "request_error"])
def test_rheinmetall_keeps_first_and_late_page_results(monkeypatch, scenario):
    from urllib.parse import parse_qs, urlsplit

    source = discover_jobs.SourceConfig("Rheinmetall", "https://www.rheinmetall.com/de/jobs?filter=it",
                                       "rheinmetall_html", None, "every_run")
    pages_requested = []

    def fetch(url, timeout):
        params = parse_qs(urlsplit(url).query)
        assert params["filter"] == ["it"]
        page = int(params.get("page", ["1"])[0])
        pages_requested.append(page)
        if scenario == "request_error" and page == 2:
            raise TimeoutError("page unavailable")
        card = 1 if scenario == "repeated" and page == 2 else page
        title = "Privacy Engineer" if card in (1, 21, 22) else "Office Manager"
        return (
            f'<div class="flex gap-0.5 group">'
            f'<a href="/de/job/vacancy/{card}" class="print-avoid-page-break flex-grow pr-8">'
            f'<div class="text-sm font-bold md:text-xl mb-2">{title}</div></a></div>'
            '<a class="cursor-pointer inline-flex">22</a>'
        )

    monkeypatch.setattr(discover_http, "fetch_text", fetch)
    coverage = discover_jobs.discover_rheinmetall_html(source, ["privacy"], 5)
    assert pages_requested == list(range(1, 23))
    assert {c.url.rsplit("/", 1)[-1] for c in coverage.candidates} == {"1", "21", "22"}
    assert coverage.enumerated_jobs == (22 if scenario == "complete" else 21)
    assert coverage.status == ("complete" if scenario == "complete" else "partial")
