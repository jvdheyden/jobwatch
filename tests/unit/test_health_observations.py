"""Discovery evidence stays private, immutable and separate from review state."""

from concurrent.futures import ThreadPoolExecutor
import json
import os

import pytest

import candidate_reviews
from health.observations import backfill, configured_sources, finalize, read_observations, record


DAY = "2030-01-15"
RUN = "1" * 32


def source(**changes):
    return {
        "source_id": "board", "source": "Example", "source_url": "https://example.org/careers?board=secret",
        "discovery_mode": "html", "cadence_group": "every_run", "due_today": True, "status": "complete",
        "enumerated_jobs": 7, "listing_pages_scanned": 1, "matched_jobs": 1,
        "search_terms_tried": ["secret"], "limitations": ["secret diagnostic"],
        "candidates": [{"title": "Secret", "description": "Build a secret platform.", "url": "https://example.org/1"}],
        **changes,
    }


def snapshot(**changes):
    return {
        "schema_version": 1, "track": "demo", "today": DAY, "mode": "discover",
        "generated_at": f"{DAY}T08:30:00.001Z", "sources": [source()], **changes,
    }


def write_snapshot(root, data, name=DAY):
    path = root / "artifacts/discovery/demo" / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    return path


def attempt(root, run_id=RUN, **changes):
    marker = root / "marker"
    marker.touch()
    os.utime(marker, (1, 1))
    metadata = {"run_id": run_id, "sources": {"board": {"duration_ms": 8, "config_fingerprint": "c" * 64}}}
    path = write_snapshot(root, snapshot(source_health=metadata, **changes))
    return path, marker


def test_import_only_dated_snapshots_without_fabricating_scope_or_review(tmp_path):
    full = source(description_coverage={
        "total": 1, "truncated": 1, "usable": 0, "missing": 1, "ambiguous": 0,
        "failure_reasons": {"rate_limited": 1, "secret": 99},
    }, candidates=[{"description": ""}])
    failed = source(source_id="failed", status="failed", matched_jobs=0, candidates=[], listing_pages_scanned="unknown",
                    enumerated_jobs=0, limitations=["HTTP 403 on https://example.org/?secret"])
    legacy = source(source_id="", source="Older")
    unknown = source(source_id="unknown", candidates=[{"url": "secret"}], enumerated_jobs=None)
    data = snapshot(sources=[full, failed, legacy, unknown])
    path = write_snapshot(tmp_path, data)
    original = path.read_bytes()
    write_snapshot(tmp_path, data, "latest")
    write_snapshot(tmp_path, data, "maintenance")
    write_snapshot(tmp_path, snapshot(track="other", today="2030-01-14"), "2030-01-14")
    write_snapshot(tmp_path, snapshot(today="2030-01-13", source_health=None), "2030-01-13")
    write_snapshot(tmp_path, snapshot(today="2030-01-12"), "2030-01-12").write_text("{")
    assert backfill(tmp_path, "demo") == {"imported": 1, "existing": 0, "invalid": 3}
    assert backfill(tmp_path, "demo") == {"imported": 0, "existing": 1, "invalid": 3}
    assert read_observations(tmp_path, "other") == []
    [event] = read_observations(tmp_path, "demo")
    assert event["origin"] == "backfill"
    first, second, third, fourth = event["sources"]
    assert all(s["config_fingerprint"] is None and "review" not in s for s in event["sources"])
    assert first["description_coverage"]["failure_reasons"] == {"rate_limited": 1}
    assert first["reasons"] == ["rate_limited"] and not first["inferred_reasons"]
    assert second["reasons"] == second["inferred_reasons"] == ["access_denied"]
    assert second["listing_pages_scanned"] is None
    assert second["description_coverage"]["usable_fraction"] is None
    assert third["description_derived"] and third["description_coverage"]["usable"] == 1
    assert fourth["description_coverage"] is None and fourth["enumerated_jobs"] is None
    assert path.read_bytes() == original
    assert not (tmp_path / "tracks").exists()
    for artifact in (tmp_path / "artifacts/source-health").rglob("*.json"):
        assert "secret" not in artifact.read_text().lower()


@pytest.mark.parametrize("changes", [
    {"track": "other"}, {"mode": "plan_only"}, {"today": "2030-01-14"}, {"generated_at": "yesterday"},
    {"sources": [source(), source()]}, {"sources": [source(due_today=False)]},
    {"sources": [source(matched_jobs=0)]}, {"sources": [source(enumerated_jobs=-1)]},
    {"sources": [source(matched_jobs=True)]}, {"sources": [source(source=None)]},
])
def test_record_rejects_wrong_or_invalid_input(tmp_path, changes):
    _, marker = attempt(tmp_path, **changes)
    with pytest.raises(ValueError):
        record(tmp_path, "demo", DAY, RUN, marker)
    assert not (tmp_path / "artifacts/source-health").exists()


def test_unusual_labels_preserve_other_sources_and_keep_queries_private(tmp_path):
    rows = [source(), source(source_id="which", source="Which?"),
            source(source_id="équipe/ops", source="https://example.org/?secret"),
            source(source_id="long", source="Employer " * 20)]
    directory = tmp_path / "tracks/demo"
    directory.mkdir(parents=True)
    (directory / "sources.json").write_text(json.dumps({
        "schema_version": 1, "track": "demo", "track_terms": [],
        "sources": [{"id": row["source_id"], "name": row["source"], "url": row["source_url"],
                     "discovery_mode": "html", "cadence_group": "every_run"} for row in rows],
    }))
    config = configured_sources(tmp_path, "demo")
    assert [row["source"] for row in config[:2]] == ["Example", "Which?"]
    assert config[2]["source"] == config[2]["source_id"]
    assert config[3]["source"] == "long"
    assert "secret" not in json.dumps(config)

    path, marker = attempt(tmp_path, sources=rows)
    assert backfill(tmp_path, "demo")["imported"] == 1
    record(tmp_path, "demo", DAY, RUN, marker)
    rid, fingerprint = candidate_reviews.prepare(tmp_path, "demo", DAY, path)
    _, receipt_path = candidate_reviews.review_paths(tmp_path, "demo", rid)
    receipt = {"run_id": rid, "digest_unchanged": False, "batches": []}
    receipt_path.write_text(json.dumps(receipt))
    finalize(tmp_path, "demo", DAY, RUN, rid, fingerprint, candidate_reviews.fingerprint([RUN, receipt]))
    [event] = read_observations(tmp_path, "demo")
    assert [row["source_id"] for row in event["sources"]] == [row["source_id"] for row in config]
    assert all(row["review"]["untouched"] == 1 for row in event["sources"])
    assert "secret" not in json.dumps(event)


def test_stale_mismatched_and_concurrent_attempts(tmp_path):
    path, marker = attempt(tmp_path)
    for run_id, after in ((RUN, path), ("f" * 32, marker), ("../unsafe", marker)):
        with pytest.raises(ValueError):
            record(tmp_path, "demo", DAY, run_id, after)
    with pytest.raises(ValueError):
        backfill(tmp_path, "../demo")
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: record(tmp_path, "demo", DAY, RUN, marker), range(8)))
    [first] = read_observations(tmp_path, "demo")
    assert first["origin"] == "live"
    assert first["sources"][0]["config_fingerprint"] == "c" * 64
    assert backfill(tmp_path, "demo")["existing"] == 1
    attempt(tmp_path, sources=[])
    with pytest.raises(ValueError):
        record(tmp_path, "demo", DAY, RUN, marker)
    # UUID lexical order would produce the opposite result.
    _, marker = attempt(tmp_path, "0" * 32, generated_at=f"{DAY}T08:30:00.002Z")
    assert backfill(tmp_path, "demo")["imported"] == 1
    record(tmp_path, "demo", DAY, "0" * 32, marker)
    previous, current = read_observations(tmp_path, "demo")
    assert previous == first
    assert current["run_id"] == "0" * 32 and current["origin"] == "live"


def test_receipt_must_match_exact_run_and_committed_content(tmp_path):
    path, marker = attempt(tmp_path)
    record(tmp_path, "demo", DAY, RUN, marker)
    rid, fingerprint = candidate_reviews.prepare(tmp_path, "demo", DAY, path)
    _, receipt_path = candidate_reviews.review_paths(tmp_path, "demo", rid)
    receipt = {"run_id": rid, "digest_unchanged": False, "batches": []}
    receipt_path.write_text(json.dumps(receipt))
    valid = candidate_reviews.fingerprint([RUN, receipt])
    receipt_path.write_text(json.dumps({**receipt, "batches": [{"source_id": "board", "complete": True}]}))
    with pytest.raises(ValueError):
        finalize(tmp_path, "demo", DAY, RUN, rid, fingerprint, valid)
    receipt_path.write_text(json.dumps(receipt))
    for other in ("0" * 32, "../demo"):
        with pytest.raises((ValueError, FileNotFoundError)):
            finalize(tmp_path, "demo", DAY, RUN, other, fingerprint, valid)
    _, marker = attempt(tmp_path, "0" * 32, generated_at=f"{DAY}T08:30:00.002Z")
    record(tmp_path, "demo", DAY, "0" * 32, marker)
    with pytest.raises(ValueError):
        finalize(tmp_path, "demo", DAY, "0" * 32, rid, fingerprint, valid)
    finalize(tmp_path, "demo", DAY, RUN, rid, fingerprint, valid)
    first, latest = read_observations(tmp_path, "demo")
    assert first["sources"][0]["review"]["untouched"] == 1
    assert "review" not in latest["sources"][0]
    facts = tmp_path / f"artifacts/source-health/reviews/demo/{DAY}/{RUN}.json"
    facts.write_text("{")
    assert "review" not in read_observations(tmp_path, "demo")[0]["sources"][0]
    event_path = tmp_path / f"artifacts/source-health/observations/demo/{DAY}/{RUN}.json"
    event = json.loads(event_path.read_text())
    event["sources"][0]["candidates"] = [{"description": "secret"}]
    event_path.write_text(json.dumps(event))
    assert "secret" not in json.dumps(read_observations(tmp_path, "demo"))


def test_shared_board_private_subscription_and_effective_scope(tmp_path):
    def identity(track, terms, *, filter_value="Berlin", rule_for="board", rule_term="engineer"):
        directory = tmp_path / "tracks" / track
        directory.mkdir(parents=True, exist_ok=True)
        config = {
            "schema_version": 1, "track": track, "track_terms": terms,
            "sources": [{"id": "board", "name": "Example", "discovery_mode": "html",
                         "url": "https://example.org/board?tenant=secret", "cadence_group": "every_month",
                         "filters": {"office": [filter_value]}, "search_terms": {"mode": "override", "terms": ["secret"]}}],
        }
        rules = {"schema_version": 1, "track": track, "rules": [
            {"id": "rule", "source_ids": [rule_for], "keep_if_any_text_term": [rule_term]},
        ]}
        (directory / "sources.json").write_text(json.dumps(config))
        (directory / "match_rules.json").write_text(json.dumps(rules))
        return configured_sources(tmp_path, track)[0]

    one = identity("one", ["unused"])
    other = identity("two", ["different"])
    assert one["source_key"] == other["source_key"]
    assert one["subscription_id"] != other["subscription_id"]
    assert one["config_fingerprint"] == other["config_fingerprint"]
    assert one["config_fingerprint"] != identity("one", [], filter_value="Paris")["config_fingerprint"]
    assert one["config_fingerprint"] != identity("one", [], rule_term="security")["config_fingerprint"]
    assert one["config_fingerprint"] != identity("one", [], rule_for="other")["config_fingerprint"]
    assert "secret" not in json.dumps(one)
