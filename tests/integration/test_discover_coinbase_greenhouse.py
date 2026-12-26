import pytest

from discover import http
from discover.core import SourceConfig, discover_source


@pytest.mark.parametrize("board", ["https://www.coinbase.com/careers/positions", "https://job-boards.greenhouse.io/coinbase"])
def test_coinbase_greenhouse_matches_role_text_without_shared_application_boilerplate(monkeypatch, board):
    site = "https://www.coinbase.com/careers/positions"
    body = "<p>Application Limit: You may submit three applications.</p><p>Data Privacy &amp; Arbitration.</p>"

    def fetch(url, timeout):
        assert url == "https://boards-api.greenhouse.io/v1/boards/coinbase/jobs?content=true"
        return {"jobs": [
            {"id": 101, "title": "Product Engineer", "absolute_url": site + "/101",
             "content": "<p>Build and maintain privacy software.</p>" + body},
            {"id": 102, "title": "Financial Controller", "absolute_url": site + "/102",
             "content": "<p>Coordinate financial reporting.</p>" + body},
        ]}

    monkeypatch.setattr(http, "fetch_json", fetch)
    source = SourceConfig("Coinbase", board, "greenhouse_api", None, "every_run")
    coverage = discover_source(source, ["privacy"], 5)
    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 2
    [job] = coverage.candidates
    assert (job.url, job.posting_id, job.description, job.matched_terms) == (
        site + "/101", "101", "Build and maintain privacy software.", ["privacy"],
    )
