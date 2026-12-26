from discover import http
from discover.core import SourceConfig, discover_source


def test_wildtier_reads_vacancy_bodies_and_links_from_their_accordions(monkeypatch):
    site = "https://www.deutschewildtierstiftung.de/ueber-uns/stellenangebote"
    html = """
    <nav><a href="/naturbildung/projekt">Projekt Naturbildung</a></nav>
    <ul class="c-accordion o-list-ui" data-accordion>
      <li class="c-accordion__item" data-accordion-item>
        <a href="#daten" class="c-accordion__button"><h3>Datenanalyst</h3></a>
        <div class="c-accordion__body" id="daten" data-tab-content>
          <h3>Diese Aufgaben erwarten Sie:</h3>
          <ul><li>Erheben und pflegen Sie Daten für das Wildtiermonitoring.</li></ul>
          <p>Die Stellenanzeige finden Sie <a href="/media/stellen/daten.pdf">hier</a>.</p>
        </div>
      </li>
      <li class="c-accordion__item" data-accordion-item>
        <a href="#kommunikation" class="c-accordion__button"><h3>Redakteur</h3></a>
        <div class="c-accordion__body" id="kommunikation" data-tab-content>
          <p>Redigieren Sie Texte und betreuen Sie Medienanfragen.</p>
        </div>
      </li>
    </ul>
    <footer><a href="/sitemap">Sitemap</a></footer>
    """
    monkeypatch.setattr(http, "fetch_text", lambda *_: html)
    source = SourceConfig("Deutsche Wildtier Stiftung", site, "html", None, "every_run")
    coverage = discover_source(source, ["Daten", "Projekt", "IT"], 5)
    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 2
    [job] = coverage.candidates
    assert job.title == "Datenanalyst"
    assert job.url == site + "#daten"
    assert job.alternate_url == "https://www.deutschewildtierstiftung.de/media/stellen/daten.pdf"
    assert "Erheben und pflegen Sie Daten" in job.description
    assert "Medienanfragen" not in job.description
