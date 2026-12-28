"""Reporting-history hints preserve ambiguity, provenance and every queue entry."""

import json

import pytest

from review_duplicates import duplicate_checks
from source_config import write_json_atomic


TODAY = "2030-01-15"
SEEN = "tracks/demo/seen_jobs.json"
DIGEST = f"artifacts/digests/demo/{TODAY}.json"


def seen(title, url, *, company="Acme", location="Berlin", reported="2030-01-10", **extra):
    return {"date_seen": reported, "company": company, "title": title, "location": location, "url": url, **extra}


def save_seen(root, *jobs):
    write_json_atomic(root / SEEN, {"schema_version": 1, "track": "demo", "jobs": jobs})


def candidate(cid, title, url="", **extra):
    return {"candidate_id": cid, "employer": "Acme", "title": title, "url": url,
            "location": "Berlin", "description": "Unshared listing body", **extra}


def checks(root, *sources):
    return duplicate_checks(root, "demo", TODAY, {"sources": sources})


def data(section):
    return json.loads(section.splitlines()[-1])


def test_uses_both_same_day_runs_and_seen_history_including_watch_and_alternate(tmp_path):
    primary = "https://acme.example/job/a"
    alternate = "https://mirror.example/posting/a"
    second = "https://acme.example/job/b"
    historic = "https://acme.example/job/earlier"
    save_seen(tmp_path, seen("Platform Engineer", primary, reported=TODAY),
              seen("Systems Administrator", historic),
              seen("UNRELATED HISTORY SENTINEL", "https://unrelated.example/jobs/5", company="Unrelated"))
    write_json_atomic(tmp_path / DIGEST, {
        "schema_version": 1, "track": "demo", "date": TODAY,
        "runs": [
            {"kind": "initial", "generated_at": f"{TODAY}T09:00:00", "top_matches": [
                {"company": "Acme", "title": "Platform Engineer", "location": "Berlin", "listing_url": primary,
                 "alternate_url": alternate, "recommendation": "watch", "why_match": ["UNSHARED RANKING TEXT"]},
            ]},
            {"kind": "update", "generated_at": f"{TODAY}T11:00:00", "other_new_roles": [
                {"company": "Acme", "title": "Operations Analyst", "location": "Berlin", "listing_url": second,
                 "recommendation": "watch", "short_note": "UNSHARED RANKING TEXT"},
            ], "filtered_roles": [
                {"company": "Acme", "title": "Technical Writer", "listing_url": "https://acme.example/job/c",
                 "reason_filtered_out": "Synthetic near miss"},
            ]},
        ],
    })
    write_json_atomic(tmp_path / SEEN.replace("/demo/", "/other/"), {
        "schema_version": 1, "track": "other", "jobs": [seen("Database Engineer", "https://acme.example/job/d")],
    })
    write_json_atomic(tmp_path / "tracks/demo/reference_jobs.json",
                      [{"title": "Technical Writer", "url": "https://acme.example/job/c"}])
    source = {"candidates": [
        candidate("a", "Platform Engineer", alternate),
        candidate("b", "Operations Analyst", second),
        candidate("c", "Technical Writer", "https://acme.example/job/c"),
        candidate("d", "Database Engineer", "https://acme.example/job/d"),
        candidate("e", "Systems Administrator", historic),
    ]}
    original = json.dumps(source)
    history = [(tmp_path / name).read_bytes() for name in (SEEN, DIGEST)]
    section = checks(tmp_path, source)
    assert "UNRELATED HISTORY SENTINEL" not in section
    assert "Unshared listing body" not in section
    assert "UNSHARED RANKING TEXT" not in section
    result = data(section)
    assert result["inputs"] == {"seen_jobs": "loaded", "same_day_digest": "loaded"}
    assert result["candidates_checked"] == 5
    assert set(result["prior_matches"]) == {"a", "b", "e"}
    assert result["prior_matches"]["a"] == {"matches": [
        {"reason": "posting_url", "origin": ["same_day_digest", "seen_jobs"], "date": TODAY,
         "company": "Acme", "title": "Platform Engineer", "location": "Berlin", "url": primary},
    ]}
    assert result["prior_matches"]["b"]["matches"][0]["origin"] == ["same_day_digest"]
    assert result["prior_matches"]["e"]["matches"][0]["origin"] == ["seen_jobs"]
    assert json.dumps(source) == original
    assert [(tmp_path / name).read_bytes() for name in (SEEN, DIGEST)] == history


def test_comparison_distinguishes_tracking_queries_fragments_and_shared_urls(tmp_path):
    jobs = "https://acme.example/jobs"
    details = "https://acme.example/vacancy"
    shared = "https://acme.example/opportunity-list"
    save_seen(tmp_path,
              seen("Systems Engineer", jobs + "?req=1&utm_source=old"),
              seen("Product Counsel", details + "#position-1"),
              seen("Machine Operator", details + "/reuse"),
              seen("Biologist", shared),
              seen("Technician", "https://acme.example/"),
              seen("Geologist", "https://other.example/job/7", company="Other employer"),
              seen("?", "", company="unknown"),
              seen("Senior Reliability Engineer", details + "/sre", company="Àcme"))
    source = {"source_url": shared, "candidates": [
        candidate("tracking", "Systems Engineer", jobs + "?utm_medium=new&req=1"),
        candidate("req", "Systems Engineer", jobs + "?req=2"),
        candidate("fragment", "Product Counsel", details + "#position-2"),
        candidate("reused", "Research Scientist", details + "/reuse"),
        candidate("board", "Ecologist", shared),
        candidate("home", "Mechanic", "https://acme.example/"),
        candidate("other_employer", "Geologist", details + "/geo"),
        candidate("missing", "", employer="unknown"),
        candidate("seniority", "Reliability Engineer", details + "/sre-2", employer="ACME"),
    ]}
    match = data(checks(tmp_path, source))["prior_matches"]
    assert set(match) == {"tracking", "req", "fragment", "reused", "seniority"}
    assert {cid: row["matches"][0]["reason"] for cid, row in match.items()} == {
        "tracking": "posting_url", "req": "employer_and_title", "fragment": "ambiguous_url",
        "reused": "ambiguous_url", "seniority": "close_title",
    }
    assert "url" not in match["tracking"]["matches"][0]
    assert match["req"]["matches"][0]["url"] == jobs + "?req=1&utm_source=old"
    assert match["fragment"]["matches"][0]["url"] == details + "#position-1"
    assert match["seniority"]["matches"][0]["title"] == "Senior Reliability Engineer"


def test_groups_same_queue_aliases_and_preserves_ambiguity(tmp_path):
    url = "https://acme.example/job/platform"
    mirror = "https://mirror.example/job/9"
    conflicted = "https://external.example/job/link"
    board = "https://site.example/board"
    fragment = "https://site.example/postings"
    first = {"source_url": board, "candidates": [
        candidate("a", "Platform Engineer", url, alternate_url=mirror),
        candidate("c", "Analyst", conflicted, posting_id="32"),
        candidate("e", "Biologist", board),
        candidate("g", "Writer", fragment + "#one", identity_ambiguous=True),
    ]}
    second = {"candidates": [
        candidate("b", "Platform Engineer", mirror, alternate_url=url + "?utm_source=test"),
        candidate("d", "Analyst", conflicted, posting_id="33"),
        candidate("f", "Curator", board),
        candidate("h", "Writer", fragment + "#two"),
    ]}
    result = data(checks(tmp_path, first, second))
    assert result["inputs"] == {"seen_jobs": "missing", "same_day_digest": "missing"}
    assert result["prior_matches"] == {}
    assert result["same_queue_aliases"] == [
        {"candidate_ids": ["a", "b"], "ambiguous": False},
        {"candidate_ids": ["c", "d"], "ambiguous": True},
        {"candidate_ids": ["g", "h"], "ambiguous": True},
    ]
    assert result["candidates_checked"] == 8


@pytest.mark.parametrize("board", [
    "https://jobs.lever.co/acme",
    "https://jobs.eu.lever.co/acme?department=engineering",
    "https://jobs.ashbyhq.com/acme",
    "https://job-boards.greenhouse.io/acme",
])
def test_hosted_board_links_are_shared_even_when_found_on_another_source(tmp_path, board):
    detail = "https://boards.greenhouse.io/acme?gh_jid=14"
    save_seen(tmp_path, seen("Chemist", board), seen("Writer", detail))
    result = data(checks(tmp_path, {
        "source_url": "https://forum.example/hiring",
        "candidates": [
            candidate("a", "Architect", board),
            candidate("b", "Ecologist", board),
            candidate("c", "Writer", detail + "&utm_campaign=forum"),
        ],
    }))
    assert set(result["prior_matches"]) == {"c"}
    assert result["prior_matches"]["c"]["matches"][0]["reason"] == "posting_url"
    assert result["same_queue_aliases"] == []


def test_placeholder_hiring_metadata_cannot_supply_a_text_match(tmp_path):
    base = "https://forum.example/item?id="
    save_seen(tmp_path, seen("Hiring post", base + "1"), seen("Engineer", base + "7", company="HN employer"))
    result = data(checks(tmp_path, {"candidates": [
        candidate("a", "Hiring post", base + "2"),
        candidate("b", "Engineer", base + "8", employer="HN employer"),
    ]}))
    assert result["candidates_checked"] == 2
    assert result["prior_matches"] == {}


def test_ranks_and_caps_matches_in_stable_order(tmp_path):
    base = "https://acme.example/job/"
    jobs = [seen("Platform Engineer", base + url, reported=day) for url, day in
            [("a", "2030-01-11"), ("b", "2030-01-11"), ("c", "2030-01-12"), ("z", "2030-01-01")]]
    jobs += [seen("Lead Platform Engineer", base + "lead", reported=TODAY)]
    source = {"candidates": [candidate("a", "Platform Engineer", base + "z")]}
    save_seen(tmp_path, *jobs)
    section = checks(tmp_path, source)
    save_seen(tmp_path, *reversed(jobs))
    assert checks(tmp_path, source) == section
    row = data(section)["prior_matches"]["a"]
    assert row["omitted"] == 2
    assert [match.get("url") for match in row["matches"]] == [None, base + "c", base + "a"]
    assert "targeted history lookup" in section


def test_invalid_or_wrong_track_digest_leaves_seen_matches_available(tmp_path):
    url = "https://acme.example/job/1"
    save_seen(tmp_path, seen("Engineer", url))
    write_json_atomic(tmp_path / DIGEST, {"schema_version": 1, "track": "other", "date": TODAY, "runs": []})
    result = data(checks(tmp_path, {"candidates": [candidate("a", "Engineer", url)]}))
    assert result["inputs"] == {"seen_jobs": "loaded", "same_day_digest": "invalid"}
    assert result["prior_matches"]["a"]["matches"][0]["origin"] == ["seen_jobs"]


@pytest.mark.parametrize("seen_content", [b'{"PRIVATE malformed JSON"', b'\xffPRIVATE', None])
def test_seen_failures_restore_history_reads_without_leaking_details(tmp_path, seen_content, capsys):
    path = tmp_path / SEEN
    path.parent.mkdir(parents=True)
    if seen_content is None:
        path.mkdir()  # Unreadable as a file, even when running as root.
    else:
        path.write_bytes(seen_content)
    result = checks(tmp_path, {"candidates": [candidate("a", "Engineer")]})
    assert "Lookup unavailable (history or lookup error)" in result
    assert "file-based history checks" in result
    assert "PRIVATE" not in result and capsys.readouterr() == ("", "")


def test_one_malformed_seen_row_invalidates_the_lookup(tmp_path):
    url = "https://acme.example/job/1"
    save_seen(tmp_path, seen("Engineer", url), {"title": ["Unexpected row shape"]})
    section = checks(tmp_path, {"candidates": [candidate("a", "Engineer", url)]})
    assert "file-based history checks" in section
    assert "Engineer" not in section and "Unexpected row shape" not in section


def test_byte_overflow_replaces_the_whole_section(tmp_path):
    url = "https://acme.example/job/1"
    source = {"candidates": [candidate("a", "Engineer", url)]}
    save_seen(tmp_path, seen("Engineer", url, location="東京"))
    assert "東京" in checks(tmp_path, source)
    save_seen(tmp_path, seen("Engineer", url, location="東" * 3000))
    section = checks(tmp_path, source)
    assert "Lookup unavailable (section size limit)" in section
    assert "file-based history checks" in section
    assert "Engineer" not in section and "東" not in section and "prior_matches" not in section
