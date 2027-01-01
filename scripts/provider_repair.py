"""Constrained provider edits and independent maintenance verification.

The model selects field extractions. Only this module produces source bytes.
No model-supplied path, Python, test or subprocess argument is ever executed.
"""

from __future__ import annotations

import ast
from hashlib import sha256
import json
import os
import re
from pathlib import Path
import tempfile
import unicodedata
from unittest.mock import patch

from candidate_reviews import file_fingerprint, fingerprint
from discover import core, http, runner
from discover.constants import JD_DESCRIPTION_CHAR_BUDGET
from discover.descriptions import description_status, description_text, normalize_for_matching
from discover.helpers import match_terms
from discover.registry import load_registry
from source_config import read_json_payload, write_json_atomic
from source_evidence import INDEPENDENT_PROVENANCES, check_posting_availability, identity_url, matches_posting
from source_quality import is_allowed_candidate_domain, truncate_text
from source_repair import decide_repair


# An additive lookup on an existing job record cannot change requests, terms,
# pagination, acceptance criteria or status. Restrict both sides of each edit.
FIELDS = {
    "discovery": {"title", "jobTitle", "job_title", "positionTitle", "position_title", "text"},
    "descriptions": {"description", "jobDescription", "job_description", "descriptionHtml",
                     "description_html", "descriptionPlain", "roleDescription", "jobDescriptionHtml"},
}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def provider_file(mode: str) -> Path:
    function = load_registry()[mode].discover
    path = Path(function.__code__.co_filename)
    require(path.parent == Path(__file__).parent / "discover/sources" and path.resolve() == path
            and path.is_file() and path.suffix == ".py", "Cannot isolate this provider module.")
    return path


def record_feed(directory: Path, source, terms, timeout):
    """Observe one bounded JSON listing response in the private maintenance child."""
    calls = []

    def observe(fetch):
        def read(*args, **kwargs):
            result = fetch(*args, **kwargs)
            if not calls:
                body = json.dumps(result, ensure_ascii=True)
                if len(body) <= 2 * 1024 * 1024:
                    calls.append({"method": fetch.__name__, "payload": json.loads(body)})
                else:
                    calls.append(None)
            elif len(calls) == 1:
                calls.append(None)
            return result
        return read

    with (patch.object(http, "fetch_json", observe(http.fetch_json)),
          patch.object(http, "post_json", observe(http.post_json))):
        coverage = core.discover_source(source, terms, timeout)
    if len(calls) == 1 and calls[0] and coverage.status == "complete":
        write_json_atomic(directory / "feed.json", calls[0])
    if (directory / "provider.json").exists():
        # Snapshot before track filtering and common detail enrichment mutate coverage.
        write_json_atomic(directory / "raw.json", runner.coverage_to_dict(coverage))
    return coverage


def _records(data):
    if isinstance(data, list):
        for item in data:
            yield from _records(item)
    elif isinstance(data, dict):
        if any(isinstance(data.get(key), str) for key in ("url", "absolute_url", "hostedUrl")):
            yield data
        for item in data.values():
            if isinstance(item, (list, dict)):
                yield from _records(item)


def _normalize(value):
    # The classifier's ASCII folding is unsuitable for establishing identity.
    return unicodedata.normalize("NFC", " ".join(description_text(value).casefold().split()))


def _includes_role(value, expected):
    return bool(re.search(rf"(?<!\w){re.escape(expected)}(?!\w)", _normalize(value)))


def confirm_roles(directory, inputs, action, pages):
    """Corroborate the exact vacancy, including after the omission goes away."""
    if action == "check":
        if not (directory / "feed.json").exists():
            return
        evaluation = read_json_payload(directory / "evaluation.json")
        ticket = evaluation.get("integration_ticket") or {}
        if ticket.get("suggested_strategy") != "dedicated_provider_logic":
            return
        detail = evaluation["deterministic"].get("description_coverage", {})
        targets = [item for item in detail.get("evidence", []) if item["role_text_source"] == "official posting"]
    else:
        targets = read_json_payload(directory / "role-targets.json")["targets"]
    if targets:
        postings = {}
        for target in targets:
            url = identity_url(target["url"])
            # Once the adapter recovers the field the evaluator stops fetching
            # its page. Only then do we need a separate confirmation probe.
            page = pages.get(url)
            if action == "check":
                require(page is not None, "Missing original detail response.")
            result = check_posting_availability(target, today=inputs["date"], maintenance=True,
                                                include_posting=True, page=page)
            postings[url] = result.get("posting")
        write_json_atomic(directory / "roles.json", postings)


def _same_ids(*values):
    return len({str(value) for value in values if value not in (None, "")}) <= 1


def posting_ids(directory, targets, row, result, known):
    """Accumulate comparable IDs by vacancy URL. Absence never erases a known ID."""
    ids = dict(known)
    wanted = {target["url"] for target in targets}
    canaries = [c for c in result["canaries"] if c["availability"] == "live" and c["scope"] == "in_scope"]
    wanted.update(identity_url(c["url"]) for c in canaries if c["url"])

    def observe(url, *values):
        if url not in wanted:
            return
        for value in values:
            if value not in (None, ""):
                require(type(value) in (int, str) and (url not in ids or ids[url] == str(value)),
                        "Conflicting posting IDs for " + url)
                ids[url] = str(value)

    for target in targets:
        observe(target["url"], target["posting_id"])
    for canary in canaries:
        observe(identity_url(canary["url"]), canary["posting_id"], canary.get("confirmed_posting_id"))
    for job in row["candidates"]:
        observe(identity_url(job["url"]), job.get("posting_id"), job.get("job_id"), job.get("requisition_id"))
    if any(t["dimension"] == "descriptions" for t in targets):
        for url, posting in read_json_payload(directory / "roles.json").items():
            if posting:
                observe(url, posting.get("posting_id"))
    for record in _records(read_json_payload(directory / "feed.json")["payload"]):
        for key in ("url", "absolute_url", "hostedUrl"):
            if isinstance(record.get(key), str):
                observe(identity_url(record[key]), record.get("id"), record.get("posting_id"))
    return ids


def validate_roles(directory, targets):
    roles = [target for target in targets if target["dimension"] == "descriptions"]
    if roles:
        postings = read_json_payload(directory / "roles.json")
        for target in roles:
            posting = postings.get(target["url"])
            require(posting and identity_url(posting["url"]) == target["url"]
                    and _normalize(posting["title"]) == _normalize(target["title"])
                    and _same_ids(target["posting_id"], posting["posting_id"])
                    and target["expected"] == _normalize(posting["visible_role"])
                    and _includes_role(posting["description"], target["expected"]),
                    "The official vacancy no longer confirms the affected identity and role text.")
        return fingerprint(postings)
    return None


def _sites(code: str, keys: dict) -> list[dict]:
    sites = []
    for node in ast.walk(ast.parse(code)):
        if not hasattr(node, "lineno") or node.lineno != node.end_lineno:
            continue
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get" and isinstance(node.func.value, ast.Name)
                and node.func.value.id in {"job", "posting", "row", "source_payload", "job_opening"}
                and not node.keywords and len(node.args) in (1, 2)
                and all(isinstance(arg, ast.Constant) and isinstance(arg.value, str) for arg in node.args)
                and (len(node.args) == 1 or node.args[1].value in {"", "unknown"})):
            key = node.args[0].value
            dimension = next((name for name in keys if key in FIELDS[name]), None)
            if not dimension:
                continue
            used = {key}
            receiver = node.func.value.id
        elif (isinstance(node, ast.Assign) and len(node.targets) == 1
              and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "DESCRIPTION_FIELDS"
              and isinstance(node.value, ast.Tuple) and "descriptions" in keys
              and all(isinstance(item, ast.Constant) and isinstance(item.value, str) for item in node.value.elts)):
            dimension, receiver = "descriptions", None
            node = node.value
            used = {item.value for item in node.elts}
        else:
            continue
        choices = sorted(keys[dimension] - used)
        if choices:
            sites.append(dict(line=node.lineno, start=node.col_offset, end=node.end_col_offset,
                              expression=ast.get_source_segment(code, node), receiver=receiver,
                              dimension=dimension, fields=choices))
    return sorted(sites, key=lambda site: (site["line"], site["start"]))


def proposal(directory, inputs, row, result, *, known_ids=None):
    """Return a repair plan only for observed, independently testable omissions."""
    source = inputs["source"]
    ticket = result.get("integration_ticket") or {}
    failures = set(ticket.get("failing_checks", []))
    require(result["final_status"] == "integration_needed" and result["reviewer"]["status"] != "blocked"
            and ticket["suggested_strategy"] == "dedicated_provider_logic" and not ticket["reviewer_defects"]
            and failures and failures <= {"detail_depth", "canary_present"}
            and row["status"] == "complete" and row["candidates"] and row["search_terms_tried"] == inputs["terms"]
            and not row["limitations"] and not row["description_coverage"]["failure_reasons"],
            "Need a complete, unblocked search and an isolated field extraction problem.")
    feed = read_json_payload(directory / "feed.json")
    records = list(_records(feed["payload"]))
    detail = result["deterministic"]["description_coverage"]
    require(not detail["sampled_pages_unavailable"]
            and len(detail["affected_postings"]) == len(detail["evidence"]) == detail["demonstrated_omissions"],
            "Some affected descriptions lack independent role evidence.")
    targets = []
    keys = {}

    def add(dimension, item, expected):
        url = identity_url(item["url"])
        matches = [record for record in records if any(
            isinstance(record.get(key), str) and identity_url(record[key]) == url
            for key in ("url", "absolute_url", "hostedUrl"))]
        require(url and len(matches) == 1 and is_allowed_candidate_domain(source["url"], url),
                "No unambiguous listing record for the affected vacancy.")
        record = matches[0]
        if dimension == "discovery":
            require(not record.get("title") and not any(matches_posting(j, item) for j in row["candidates"]),
                    "Cannot attribute this omission to title extraction.")
        fields = {key for key in FIELDS[dimension] if isinstance(record.get(key), str)
                  and (expected == _normalize(record[key]) if dimension == "discovery"
                       else _includes_role(record[key], expected))}
        require(expected and fields, "The feed does not corroborate the missing field.")
        keys.setdefault(dimension, set()).update(fields)
        targets.append(dict(dimension=dimension, url=url, posting_id=item.get("posting_id", ""),
                            title=item["title"], expected=expected, fields=sorted(fields)))

    # The folded evaluator sample proves an omission. Only the independent
    # vacancy probe can supply the actual text to recover.
    official = read_json_payload(directory / "roles.json") if detail["affected_postings"] else {}
    for posting, sample in zip(detail["affected_postings"], detail["evidence"], strict=True):
        vacancy = official.get(identity_url(posting["url"]))
        require(vacancy, "No current structured vacancy confirms the affected role.")
        observed = vacancy["visible_role"]
        require(observed and truncate_text(normalize_for_matching(observed), 200) == sample["role_text_excerpt"],
                "Cannot reconcile the official role with the evaluator's omitted section.")
        expected = _normalize(observed)
        require(sample["url"] == posting["url"] and sample["role_text_source"] == "official posting"
                and len(expected) <= JD_DESCRIPTION_CHAR_BUDGET and description_status(expected) == "usable",
                "Need independently observed role text within the description budget for every target.")
        add("descriptions", dict(posting, title=sample["title"]), expected)
    roles = validate_roles(directory, targets)
    for positive, resolved in zip(ticket["canary_results"], result["canaries"], strict=True):
        require(positive["diagnosis"] != "inconclusive", "Uncertain vacancy evidence.")
        if positive["status"] == "fail":
            require(positive["provenance"] in INDEPENDENT_PROVENANCES and positive["title"]
                    and positive["scope"] == "in_scope" and positive["availability"] == "live"
                    and match_terms(positive["title"], inputs["terms"]) and not source["filters"]
                    and not inputs["rules"], "Check retrieval settings or independent evidence first.")
            add("discovery", resolved, _normalize(positive["title"]))
    require(targets and len({t["url"] for t in targets}) == len(targets), "Missing or ambiguous repair targets.")
    decision = decide_repair(source, result, track_terms=inputs["track_terms"],
                             corroborated_title_omission="discovery" in keys)
    require(decision.kind == "provider", decision.note)
    path = provider_file(source["discovery_mode"])
    original = path.read_bytes()
    sites = _sites(original.decode(), keys)
    require(all(any(s["dimension"] == t["dimension"] and set(s["fields"]).intersection(t["fields"])
                    for s in sites) for t in targets), "No supported additive extraction edit for this provider.")
    modes = sorted(mode for mode, adapter in load_registry().items()
                   if adapter.discover.__code__.co_filename == str(path))
    return {"file": str(path.relative_to(path.parents[3])), "base": sha256(original).hexdigest(),
            "modes": modes, "feed": fingerprint(feed), "roles": roles, "targets": targets, "sites": sites,
            "posting_ids": posting_ids(directory, targets, row, result, known_ids or {})}


def model_input(plan, retry):
    # No raw response, URL, job text, track identity, credentials or paths.
    sites = [{"lookup": ast.unparse(ast.parse(site["expression"], mode="eval")),
              "dimension": site["dimension"], "fields": site["fields"]} for site in plan["sites"]]
    return ("Repair missing job fields by adding JSON fallbacks to these Python extraction sites. "
            "Return only JSON of the form {\"edits\":[{\"site\":0,\"field\":\"jobTitle\"}]}. "
            "Use each zero-based site at most once and only its listed fields. "
            "Cover every defect. Return a complete proposal on retry. If blocked, respond with "
            "SOURCE_INTEGRATION_HANDOFF: followed by a JSON object with reason and next_edit.\n"
            + json.dumps({"sites": sites, "defects": [
                {"dimension": t["dimension"], "fields": t["fields"]} for t in plan["targets"]
            ], "previous": retry}))


def candidate(original: bytes, plan: dict, response: dict) -> bytes:
    require(sha256(original).hexdigest() == plan["base"], "Provider changed since diagnosis.")
    require(isinstance(response, dict) and set(response) == {"edits"} and isinstance(response["edits"], list)
            and 0 < len(response["edits"]) <= len(plan["sites"]), "Expected only supported field edits.")
    lines = original.splitlines(keepends=True)
    changes = {}
    for edit in response["edits"]:
        require(isinstance(edit, dict) and set(edit) == {"site", "field"} and type(edit["site"]) is int
                and 0 <= edit["site"] < len(plan["sites"]) and edit["site"] not in changes,
                "Invalid or repeated edit site.")
        site = plan["sites"][edit["site"]]
        key = edit["field"]
        require(key in site["fields"] and key in FIELDS[site["dimension"]], "Unapproved extraction field.")
        old, receiver = site["expression"], site["receiver"]
        if receiver:
            lookup = f'{receiver}.get("{key}")'
            fallback = f'({lookup} if isinstance({lookup}, str) else None)'
            call = ast.parse(old, mode="eval").body
            primary = f'{receiver}.get("{call.args[0].value}")'
            default = f" or {call.args[1].value!r}" if len(call.args) > 1 else ""
            new = f'({primary} or {fallback}{default})'
        else:
            # Keep original role fields ahead of additions under the character
            # budget. Only trailing benefits are lower priority than role text.
            fields = list(ast.literal_eval(old))
            fields.insert(len(fields) - 1 if fields[-1:] == ["benefits"] else len(fields), key)
            new = "(" + ", ".join(json.dumps(field) for field in fields) + ")"
        changes[edit["site"]] = new.encode()
    for index in sorted(changes, reverse=True):
        site = plan["sites"][index]
        line, start, end = site["line"] - 1, site["start"], site["end"]
        require(lines[line][start:end] == site["expression"].encode(), "Source location changed.")
        lines[line] = lines[line][:start] + changes[index] + lines[line][end:]
    result = b"".join(lines)
    compile(result, plan["file"], "exec")
    return result


def target_results(jobs, targets):
    results = {}
    for target in targets:
        matches = [job for job in jobs if matches_posting(job, target)
                   and identity_url(job["url"]) == target["url"] and not job.get("identity_ambiguous")]
        passed = False
        if len(matches) == 1:
            job = matches[0]
            if target["dimension"] == "descriptions":
                passed = (description_status(job.get("description")) == "usable"
                          and _includes_role(job["description"], target["expected"]))
            else:
                passed = target["expected"] == _normalize(job["title"]) and bool(job["matched_terms"])
        results.setdefault(target["dimension"], {})[target["url"]] = passed
    return results


def retain_jobs(original, row):
    for sample in (original, row):
        urls = {identity_url(job["url"]) for job in sample["candidates"]}
        require("" not in urls and len(urls) == len(sample["candidates"]), "Ambiguous sample identities.")
    by_url = {identity_url(job["url"]): job for job in row["candidates"]}
    for previous in original["candidates"]:
        job = by_url.get(identity_url(previous["url"]))
        require(job and not job.get("identity_ambiguous") and not previous.get("identity_ambiguous")
                and matches_posting(job, previous) and job["title"] == previous["title"]
                and (not previous.get("posting_id") or job.get("posting_id") == previous["posting_id"]),
                "A previous vacancy was lost or changed.")
        if description_status(previous.get("description")) == "usable":
            require(description_status(job.get("description")) == "usable"
                    and _normalize(previous["description"]) in _normalize(job["description"]),
                    "Previously usable role text was lost.")


def validate_sample(before, after, inputs):
    """Require the same retrieval scope and all previously known positives."""
    original, old = before
    row, result = after
    require(row["status"] == "complete" and row["candidates"] and row["search_terms_tried"] == inputs["terms"]
            and not row["limitations"] and not row["description_coverage"]["failure_reasons"]
            and row["enumerated_jobs"] >= original["enumerated_jobs"]
            and len(row["candidates"]) >= len(original["candidates"]), "Incomplete, blocked or smaller sample.")
    retain_jobs(original, row)
    for prior, current, confirmed in zip(old["deterministic"]["canary_results"],
                                         result["deterministic"]["canary_results"], result["canaries"], strict=True):
        require(current["diagnosis"] != "inconclusive" and (prior["status"] == "skip"
                or current["status"] != "skip" and (prior["status"] != "pass" or current["status"] == "pass")),
                "A previously known posting is no longer confirmed.")
        if current["status"] == "pass":
            require(current["url"] and any(identity_url(j["url"]) == identity_url(current["url"])
                    and matches_posting(j, current) and _same_ids(j.get("posting_id"), current["posting_id"],
                                                               confirmed.get("confirmed_posting_id"))
                    for j in row["candidates"]), "Canary identity changed.")


def activate(path, original, proposed):
    """One module, one atomic commit point. Caller serializes across tracks."""
    require(path.resolve() == path and path.is_file() and path.stat().st_nlink == 1,
            "Refusing to replace a linked provider.")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(proposed)
            handle.flush()
            os.fchmod(handle.fileno(), path.stat().st_mode & 0o777)
            os.fsync(handle.fileno())
            require(path.resolve() == path and path.read_bytes() == original, "Conflicting local provider edit.")
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def attest(directory, mode):
    path = provider_file(mode)
    write_json_atomic(directory / "provider.json", {"path": str(path), "sha256": file_fingerprint(path)})


def replay(directory: Path):
    """Run the actual registered adapter on a frozen listing, without enrichment."""
    from discover.track_filters import filter_coverage_for_track

    inputs = read_json_payload(directory / "inputs.json")
    feed = read_json_payload(directory / "feed.json")
    source, = runner.load_track_config(inputs["track"], directory)[0]
    calls = []

    def fixture(*args, **kwargs):
        require(not calls, "Regression requested an unexpected second response.")
        calls.append(True)
        return feed["payload"]

    require(feed["method"] in {"fetch_json", "post_json"}, "Unsupported regression transport.")
    with (patch.object(http, feed["method"], fixture),
          patch.object(http, "_fetch", side_effect=ValueError("Unexpected regression request."))):
        coverage = load_registry()[source.discovery_mode].discover(source, inputs["terms"], 10)
    require(calls and coverage.status == "complete" and coverage.search_terms_tried == inputs["terms"],
            "Regression could not reproduce provider execution.")
    filtered = filter_coverage_for_track(inputs["track"], coverage, rules=inputs["rules"])
    print(json.dumps({"provider": file_fingerprint(provider_file(source.discovery_mode)),
                      "sample": runner.coverage_to_dict(filtered)}))


if __name__ == "__main__":
    replay(Path.cwd())
