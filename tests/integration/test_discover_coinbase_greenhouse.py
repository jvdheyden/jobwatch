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
            {"id": 103, "title": "Designer", "absolute_url": site + "/103",
             "content": "Design product icons.\nData Privacy &amp; Arbitration: See our privacy notice."},
        ]}

    monkeypatch.setattr(http, "fetch_json", fetch)
    source = SourceConfig("Coinbase", board, "greenhouse_api", None, "every_run")
    coverage = discover_source(source, ["privacy"], 5)
    assert coverage.status == "complete"
    assert coverage.enumerated_jobs == 3
    [job] = coverage.candidates
    assert (job.url, job.posting_id, job.description, job.matched_terms) == (
        site + "/101", "101", "Build and maintain privacy software.", ["privacy"],
    )


@pytest.mark.parametrize(
    ("payload", "status", "kept", "enumerated"),
    [
        ({"message": "temporarily unavailable"}, "failed", [], 0),
        ([], "failed", [], 0),
        ({"jobs": None}, "failed", [], 0),
        ({"jobs": [None, {}]}, "failed", [], 0),
        ({"jobs": []}, "complete", [], 0),
        ({"jobs": [None, {"id": 102, "title": "Engineer", "content": []},
                   {"id": 101, "title": "Privacy Engineer",
                    "absolute_url": "https://www.coinbase.com/careers/positions/101"}]},
         "partial", ["101"], 1),
    ],
)
def test_coinbase_greenhouse_distinguishes_invalid_and_empty_feeds(monkeypatch, payload, status, kept, enumerated):
    from dataclasses import asdict
    from update_source_state import complete_source_ids

    monkeypatch.setattr(http, "fetch_json", lambda *_: payload)
    source = SourceConfig("Coinbase", "https://www.coinbase.com/careers/positions",
                          "greenhouse_api", None, "every_run", source_id="coinbase")
    coverage = discover_source(source, ["privacy"], 5)
    assert coverage.status == status
    assert coverage.enumerated_jobs == enumerated
    assert [job.posting_id for job in coverage.candidates] == kept
    assert bool(coverage.limitations) is (status != "complete")
    assert complete_source_ids({"sources": [asdict(coverage)]}, {"coinbase"}) == (
        {"coinbase"} if status == "complete" else set()
    )
