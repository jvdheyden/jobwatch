from __future__ import annotations

import sys
from types import ModuleType

import pytest

import discover_jobs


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
        assert selector == "a.search-results__item"
        return FakeLocator(self._links)


class FakeTextLocator:
    def __init__(self, texts: list[str], missing_reads: list[str]) -> None:
        self._texts = texts
        self._missing_reads = missing_reads

    @property
    def first(self):
        return self

    def inner_text(self) -> str:
        if not self._texts:
            self._missing_reads.append("waited for absent element")
            raise TimeoutError("Playwright would wait 30 seconds here")
        return self._texts[0]

    def all_inner_texts(self) -> list[str]:
        return self._texts


class FakeStructuredLink(FakeLink):
    def __init__(self, heading: str | None, fields: list[str]) -> None:
        super().__init__(
            "/en/careers/find-your-job/cryptography-engineer-j00330001",
            "NEW\nCryptography Engineer\nVeldhoven, Netherlands\nSecurity",
        )
        self.heading = heading
        self.fields = fields
        self.missing_reads: list[str] = []

    def locator(self, selector: str) -> FakeTextLocator:
        if selector == "ul.search-results__fields li":
            texts = self.fields
        elif self.heading in [part.strip() for part in selector.split(",")]:
            texts = ["Cryptography Engineer"]
        else:
            texts = []
        return FakeTextLocator(texts, self.missing_reads)


@pytest.mark.parametrize("heading", ["h3", "h2", None])
def test_asml_title_variants_and_missing_headings_never_wait_for_absent_elements(heading):
    link = FakeStructuredLink(heading, ["Veldhoven, Netherlands", "Security"])
    source = discover_jobs.SourceConfig(
        source="ASML",
        url="https://www.asml.com/en/careers/find-your-job",
        discovery_mode="asml_browser",
        last_checked=None,
        cadence_group="every_3_runs",
    )

    result = discover_jobs.extract_asml_jobs(FakePage([link]), source, ["cryptography"], page_num=1)

    assert link.missing_reads == []
    assert result.visible_results == 1
    assert len(result.candidates) == 1
    assert result.candidates[0].title == "Cryptography Engineer"
    assert result.candidates[0].location == "Veldhoven, Netherlands"


def test_asml_missing_metadata_is_unknown_without_waiting():
    link = FakeStructuredLink("h3", [])
    source = discover_jobs.SourceConfig(
        source="ASML",
        url="https://www.asml.com/en/careers/find-your-job",
        discovery_mode="asml_browser",
        last_checked=None,
        cadence_group="every_3_runs",
    )

    result = discover_jobs.extract_asml_jobs(FakePage([link]), source, ["cryptography"], page_num=1)

    assert link.missing_reads == []
    assert result.candidates[0].location == "unknown"


def test_extract_asml_jobs_extracts_and_filters_visible_result_cards():
    page = FakePage(
        [
            FakeLink(
                "https://www.asml.com/en/careers/find-your-job/cryptography-engineer-j00330001",
                "NEW\nCryptography Engineer\nVeldhoven, Netherlands\nSecurity",
            ),
            FakeLink(
                "https://www.asml.com/en/careers/find-your-job/service-business-manager-sales-j00334655",
                "Service Business Manager Sales\nVeldhoven, Netherlands\nSales",
            ),
        ]
    )
    source = discover_jobs.SourceConfig(
        source="ASML",
        url="https://www.asml.com/en/careers/find-your-job",
        discovery_mode="asml_browser",
        last_checked=None,
        cadence_group="every_3_runs",
    )

    result = discover_jobs.extract_asml_jobs(
        page,
        source,
        terms=["cryptography", "privacy", "security"],
        page_num=1,
    )

    assert result.visible_results == 2
    assert len(result.raw_ids) == 2
    assert len(result.candidates) == 1
    candidate = result.candidates[0]
    assert candidate.title == "Cryptography Engineer"
    assert candidate.location == "Veldhoven, Netherlands"
    assert candidate.url == "https://www.asml.com/en/careers/find-your-job/cryptography-engineer-j00330001"
    assert candidate.matched_terms == ["cryptography", "security"]
    assert candidate.notes == "ASML browser enumeration page=1; team=Security"


class _RaisingChromium:
    def launch(self, headless: bool = True):
        del headless
        raise RuntimeError(
            "BrowserType.launch: Executable doesn't exist at /tmp/chromium/chrome\n"
            "Looks like Playwright was just installed or updated.\n"
            "Please run the following command to download new browsers:\n"
            "playwright install"
        )


class _PlaywrightContext:
    def __enter__(self):
        return type("FakePlaywright", (), {"chromium": _RaisingChromium()})()

    def __exit__(self, exc_type, exc, tb):
        del exc_type, exc, tb
        return False


def test_discover_trailofbits_browser_reports_missing_browser_binaries_as_partial(monkeypatch):
    playwright_module = ModuleType("playwright")
    playwright_module.__path__ = []  # type: ignore[attr-defined]
    sync_api_module = ModuleType("playwright.sync_api")
    sync_api_module.sync_playwright = lambda: _PlaywrightContext()
    playwright_module.sync_api = sync_api_module  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright", playwright_module)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api_module)

    source = discover_jobs.SourceConfig(
        source="Trail of Bits",
        url="https://trailofbits.com/careers/",
        discovery_mode="trailofbits_browser",
        last_checked=None,
        cadence_group="every_run",
    )

    result = discover_jobs.discover_source(source, ["cryptography"], timeout_seconds=20)

    assert result.status == "partial"
    assert result.limitations == [
        "Playwright browser binaries are not installed; run ./.venv/bin/python -m playwright install chromium"
    ]



def test_asml_reaches_page_after_thirty_and_reconciles_final_count(monkeypatch):
    import json
    from browser_fixtures import install_browser
    from contract.test_source_contract import FIXTURES, _source_for_mode

    fixture = json.loads((FIXTURES / "asml_browser" / "response.json").read_text())
    card = fixture[0]["a.search-results__item"][0]
    next_selector = 'nav[aria-label="Pagination"] li.pagination-next button[role="link"]'
    active_selector = 'nav[aria-label="Pagination"] li.pagination-link.active button[role="link"]'
    pages = []
    for index in range(1, 32):
        pages.append({
            'a.search-results__item': [dict(card, href=f'/en/careers/find-your-job/security-engineer-{index}')],
            '.pagination-results strong': [{'text': '31'}],
            next_selector: [{'disabled': index == 31}],
            active_selector: [{'text': str(index)}],
        })
    fake = install_browser(monkeypatch, pages)
    coverage = discover_jobs.discover_source(_source_for_mode('asml_browser'), ['security'], 1)
    assert coverage.status == 'complete', coverage.limitations
    assert coverage.result_pages_scanned == 'all_jobs=31p/31of31'
    assert any(c.url.endswith('/security-engineer-31') for c in coverage.candidates)
    assert fake.closed
