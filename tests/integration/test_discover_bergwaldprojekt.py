from discover import http
from discover.core import SourceConfig, discover_source


def test_bergwaldprojekt_extracts_current_sections_instead_of_navigation(monkeypatch):
    site = "https://www.bergwaldprojekt.de/ueber-uns/stellen"
    html = """
    <nav><a href="/projekt/software">Software project</a><a href="/team">IT staff</a></nav>
    <main>
      <section data-component-id="bwp:layout" id="foej">
        <h3 class="headline-text--title__title">Freiwilliges Ökologisches Jahr (FÖJ)</h3>
      </section>
      <section data-component-id="bwp:layout">
        <div class="headline-text__content text-formatted"><p>Unterstütze die Feldarbeit im Moor.</p></div>
        <h3 class="headline-text--title__title"><em>Bewerbungsverfahren</em></h3>
      </section>
      <section data-component-id="bwp:layout" id="software-werkstudent">
        <h3 class="headline-text--title__title">Werkstudent Software</h3>
        <div class="headline-text__content text-formatted"><p>Pflege Daten zur Wiederbewaldung.</p></div>
        <h3 class="headline-text--title__title">Bewerbungsverfahren</h3>
      </section>
      <section data-component-id="bwp:layout" id="projekt">
        <h3 class="headline-text--title__title">Software Projekt</h3>
        <div class="headline-text__content text-formatted"><p>Ein Projekt aus der Vereinsgeschichte.</p></div>
      </section>
    </main>
    <footer><a href="/spenden/foej">FÖJ Spenden</a></footer>
    """
    monkeypatch.setattr(http, "fetch_text", lambda *_: html)
    source = SourceConfig("Bergwaldprojekt", site, "html", None, "every_run")
    coverage = discover_source(source, ["software", "FÖJ"], 5)
    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 2
    assert [(job.url, job.description) for job in coverage.candidates] == [
        (site + "#foej", "Unterstütze die Feldarbeit im Moor."),
        (site + "#software-werkstudent", "Pflege Daten zur Wiederbewaldung."),
    ]
