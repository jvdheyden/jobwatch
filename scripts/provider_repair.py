"""Evidence, independent HTTP replay and atomic local provider activation."""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
from hashlib import sha256
import inspect
import json
import os
import re
from pathlib import Path
import sys
import tempfile
import unicodedata
from unittest.mock import patch
from urllib.parse import urljoin, urlsplit

from candidate_reviews import file_fingerprint, fingerprint
from discover import core, helpers, http, runner
from discover.constants import JD_DESCRIPTION_CHAR_BUDGET
from discover.descriptions import description_status, description_text, normalize_for_matching
from discover.helpers import LinkCollector, match_terms
from discover.registry import load_registry
from source_config import read_json_payload, write_json_atomic
from source_evidence import INDEPENDENT_PROVENANCES, check_posting_availability, identity_url, matches_posting
from source_quality import is_allowed_candidate_domain, truncate_text
from source_repair import decide_repair


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def provider_file(mode: str) -> Path:
    function = inspect.unwrap(load_registry()[mode].discover)
    path = Path(function.__code__.co_filename)
    require(path.parent == Path(__file__).parent / "discover/sources" and path.resolve() == path
            and path.is_file() and path.suffix == ".py", "Cannot isolate this provider module.")
    return path


def _request_key(request, options):
    # Headers and POST bodies participate in replay without persisting credentials.
    return fingerprint([request.get_method(), request.full_url, request.header_items(),
                        sha256(request.data or b"").hexdigest(),
                        options.get("json_response", False), options.get("probe", False)])


def record_feed(directory: Path, source, terms, timeout):
    """Observe bounded HTTP responses before filtering or common enrichment."""
    calls = []
    remaining = 4 * 1024 * 1024
    fetch = http._fetch

    def observe(request, *args, **kwargs):
        nonlocal remaining
        key = _request_key(request, kwargs)
        try:
            result = fetch(request, *args, **kwargs)
        except Exception:
            remaining = -1  # Even a provider swallowing a denial cannot claim full acquisition.
            raise
        if remaining > 0:
            body = json.dumps(result, ensure_ascii=False)
            remaining -= len(body.encode())
            if remaining >= 0:
                calls.append({"key": key, "url": request.full_url,
                              "response": json.loads(body)})
        else:
            remaining = -1
        return result

    with patch.object(http, "_fetch", observe):
        coverage = core.discover_source(source, terms, timeout)
    if calls and remaining >= 0 and len(calls) <= 64:
        write_json_atomic(directory / "feed.json", {"calls": calls})
    write_json_atomic(directory / "raw.json", runner.coverage_to_dict(coverage))
    return coverage


class _ListingLinks(LinkCollector):
    def __init__(self):
        super().__init__()
        self.continuations = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag in {"a", "link"} and "next" in (attributes.get("rel") or "").lower().split():
            if attributes.get("href"):
                self.continuations.append(attributes["href"])
            return
        super().handle_starttag(tag, attrs)


_TITLE_KEYS = {"title", "jobtitle", "positiontitle", "postingtitle"}
_URL_KEYS = ("url", "absoluteurl", "hostedurl", "path", "joburl", "applyurl", "positionurl")
_NEXT_KEYS = {"next", "nexturl", "nextpage", "nextpageurl", "nextlink", "@odata.nextlink"}


def _key(name):
    return name.lower().replace("_", "").replace("-", "")


def _json_page(data, base):
    """Collect navigation anywhere, but assign nested job fields to their enclosing row."""
    records, continuations = [], []

    def visit(value, *, entry=False):
        if isinstance(value, list):
            for item in value:
                visit(item, entry=True)
            return
        if not isinstance(value, dict):
            return
        fields = {_key(k): v for k, v in value.items() if isinstance(v, str) and v.strip()}
        link = next((fields[k] for k in _URL_KEYS if k in fields), None)
        url = identity_url(urljoin(base, link)) if link else ""
        # Array entries stand on their own, regardless of labels on the
        # envelope or nested attachments. A department id/name inside a
        # vacancy stays searchable as part of that vacancy.
        item = entry and ("id" in value or "name" in fields or "text" in fields)
        if item or url or _TITLE_KEYS.intersection(fields):
            # A document label is not a second posting. Do not remove any
            # surrounding row or suppress traversal when we see a child.
            envelope = (not entry and "id" not in value and url in {"", identity_url(base)}
                        and any(isinstance(v, list) for v in value.values()))
            if not envelope:
                records.append((url, value))
        for key, child in value.items():
            if _key(key) in _NEXT_KEYS:
                if isinstance(child, dict):
                    child = child.get("href") or child.get("url")
                if isinstance(child, str) and child.strip():
                    continuations.append(child)
            elif isinstance(child, (dict, list)):
                visit(child)

    visit(data)
    return records, continuations


def _record_text(data):
    """Conservative possible matches, independent of which fields the adapter kept."""
    if isinstance(data, str):
        yield data
        if "<" in data or "&" in data:
            yield helpers.visible_text_from_html(data)
    elif isinstance(data, (int, float)):
        yield str(data)
    elif isinstance(data, list):
        for value in data:
            yield from _record_text(value)
    elif isinstance(data, dict):
        for key, value in data.items():
            if _key(key) not in _NEXT_KEYS:
                yield from _record_text(value)


def _possible_match(record, terms):
    # A provider may combine fields in a different order than the JSON. If the
    # tokens of a phrase occur in one row, treat its omission as uncertain.
    text = helpers.normalize_whitespace(" ".join(_record_text(record)))
    if match_terms(text, terms):
        return True
    for term in terms:
        words = term.split()
        if len(words) > 1 and len(match_terms(text, words)) == len(words):
            return True
    return False


def _page(call):
    """Extract independent posting and navigation evidence from the same response."""
    data, base = call["response"], call["url"]
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            links = _ListingLinks()
            links.feed(data)
            records = []
            for item in links.links:
                if item["text"]:
                    url = helpers.normalize_url_without_fragment(urljoin(base, item["href"]))
                    # Search the actual resolved URL. Identity normalization may
                    # discard query text the registered provider searches.
                    records.append((identity_url(url), {"title": item["text"], "url": url}))
            return records, links.continuations
    return _json_page(data, base)


def listing(feed):
    for call in feed["calls"]:
        yield from _page(call)[0]


def _continuation(feed):
    # A pointer back to a page already read cannot establish completion.
    subsequent = set()
    for call in reversed(feed["calls"]):
        for link in _page(call)[1]:
            url = urljoin(call["url"], link)
            if url not in subsequent and urlsplit(url)[:2] == urlsplit(call["url"])[:2]:
                return url
        subsequent.add(call["url"])
    return None


def _normalize(value):
    # The classifier's ASCII folding is unsuitable for establishing identity.
    return unicodedata.normalize("NFC", " ".join(description_text(value).casefold().split()))


def _listing_title(record):
    # Corroboration is deliberately narrower than what a provider may parse.
    # An arbitrary string (department, category, etc.) is not evidence of a title.
    titles = {_normalize(value) for key, value in record.items()
              if _key(key) in _TITLE_KEYS
              and isinstance(value, str) and value.strip()}
    if not titles:
        titles = {_normalize(record[k]) for k in ("name", "text")
                  if isinstance(record.get(k), str) and record[k].strip()}
    require(len(titles) <= 1, "Conflicting listing titles.")
    return next(iter(titles), "")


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
    for url, record in listing(read_json_payload(directory / "feed.json")):
        observe(url, record.get("id"), record.get("posting_id"))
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


def _parse_failure(row):
    # An HTTP response was acquired but the provider could not decode its schema.
    return (row["status"] == "failed" and not row["candidates"] and len(row["limitations"]) == 1
            and row["limitations"][0].startswith(("ValueError:", "KeyError:", "TypeError:", "AttributeError:")))


def repair_targets(directory, inputs, row, result):
    """Return a repair plan only for observed, independently testable omissions."""
    source = inputs["source"]
    ticket = result.get("integration_ticket") or {}
    failures = set(ticket.get("failing_checks", []))
    require(result["final_status"] == "integration_needed" and result["reviewer"]["status"] != "blocked"
            and ticket["suggested_strategy"] == "dedicated_provider_logic" and not ticket["reviewer_defects"]
            and failures and failures <= {"detail_depth", "canary_present", "artifact_nonempty", "execution_complete"}
            and (row["status"] == "complete" and not row["limitations"] or _parse_failure(row))
            and row["search_terms_tried"] == inputs["terms"] and not row["description_coverage"]["failure_reasons"],
            "Need an unblocked search and a demonstrated provider omission.")
    feed = read_json_payload(directory / "feed.json")
    records = list(listing(feed))
    detail = result["deterministic"]["description_coverage"]
    require(not detail["sampled_pages_unavailable"]
            and len(detail["affected_postings"]) == len(detail["evidence"]) == detail["demonstrated_omissions"],
            "Some affected descriptions lack independent role evidence.")
    targets = []

    def add(dimension, item, expected):
        url = identity_url(item["url"])
        require(url and expected and is_allowed_candidate_domain(source["url"], url),
                "Need an identifiable vacancy on the selected board.")
        target = dict(dimension=dimension, url=url, posting_id=item.get("posting_id", ""),
                      title=item["title"], expected=expected)
        if dimension == "discovery":
            matches = [record for key, record in records if key == url]
            if matches:
                require(len(matches) == 1 and _listing_title(matches[0]) == expected,
                        "Missing or conflicting listing title.")
            else:
                target["continuation"] = _continuation(feed)
                require(target["continuation"] and not _parse_failure(row), "A missing canary alone cannot establish a provider defect.")
        targets.append(target)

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
                             corroborated_omission=any(t["dimension"] == "discovery" for t in targets))
    require(decision.kind == "provider", decision.note)
    return targets


def proposal(directory, inputs, row, result, *, known_ids=None):
    targets = repair_targets(directory, inputs, row, result)
    feed = read_json_payload(directory / "feed.json")
    roles = validate_roles(directory, targets)
    path = provider_file(inputs["source"]["discovery_mode"])
    original = path.read_bytes()
    require(read_json_payload(directory / "provider.json") == {
        "path": str(path), "sha256": sha256(original).hexdigest(), "registrations": registrations(path),
    }, "Original provider changed during diagnosis.")
    return {"file": str(path.relative_to(path.parents[3])), "base": sha256(original).hexdigest(),
            "modes": sorted(registrations(path)), "feed": fingerprint(feed), "roles": roles, "targets": targets,
            "posting_ids": posting_ids(directory, targets, row, result, known_ids or {})}


def _indexed(calls):
    seen = Counter()
    for call in calls:
        key = call["key"]
        yield (key, seen[key]), call
        seen[key] += 1


def _replay_calls(original, fresh):
    """Use exactly the same request occurrences for replay and independent expectations."""
    calls = dict(_indexed(fresh))
    prior = dict(_indexed(original))
    require(calls.keys() >= prior.keys(), "A baseline request was lost.")
    calls.update(prior)
    return calls


def verify_listing(baseline, directory, inputs, targets, raw, frozen):
    original = read_json_payload(baseline / "feed.json")["calls"]
    fresh = read_json_payload(directory / "feed.json")["calls"]
    replayed = list(_replay_calls(original, fresh).values())
    prior = dict(_indexed(original))
    details = {t["url"] for t in targets if t["dimension"] == "descriptions"}
    for index, call in _indexed(fresh):
        if index not in prior and identity_url(call["url"]) not in details:
            page, _ = _page(call)
            require(page and all(_listing_title(record) for _, record in page),
                    "No independent listing evidence for the additional page.")
    for calls, sample in ((fresh, raw), (replayed, frozen)):
        _verify_pages(calls, sample, inputs, targets)


def _verify_pages(calls, sample, inputs, targets):
    """A provider can omit jobs even on a previously read page or a rejected response."""
    details = {t["url"] for t in targets if t["dimension"] == "descriptions"}
    pages = [call for call in calls if identity_url(call["url"]) not in details]
    require(not _continuation({"calls": pages}), "Pagination still incomplete.")
    jobs = {identity_url(job["url"]): job for job in sample["candidates"]}
    records = list(listing({"calls": pages}))
    for target in targets:
        if target["dimension"] == "discovery":
            matches = [record for url, record in records if url == target["url"]]
            require(len(matches) == 1 and _listing_title(matches[0]) == target["expected"],
                    "Unconfirmed listing identity.")

    for url, record in records:
        title = _listing_title(record)
        if not _possible_match(record, inputs["terms"]):
            continue
        require(url and title, "Cannot establish the identity of a potentially matching listing.")
        job = jobs.get(url)
        require(job and not job.get("identity_ambiguous") and _normalize(job["title"]) == title
                and _same_ids(record.get("id"), record.get("posting_id"), job.get("posting_id")),
                "Missing or conflicting matching job on a listing page: " + url)


def validate_matches(sample, terms):
    for job in sample["candidates"]:
        require(job["matched_terms"] and set(job["matched_terms"]) <= set(terms),
                "A candidate has missing or unconfigured search-term matches.")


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
                and set(previous["matched_terms"]) <= set(job["matched_terms"])
                and (not previous.get("posting_id") or job.get("posting_id") == previous["posting_id"]),
                "A previous vacancy was lost or changed.")
        if description_status(previous.get("description")) == "usable":
            require(description_status(job.get("description")) == "usable"
                    and _normalize(previous["description"]) in _normalize(job["description"]),
                    "Previously usable role text was lost.")


def validate_sample(before, after, inputs, *, reproducing=False):
    """Require the same retrieval scope and all previously known positives."""
    original, old = before
    row, result = after
    require((row["status"] == "complete" and not row["limitations"]
             or reproducing and _parse_failure(original) and _parse_failure(row))
            and (row["candidates"] or reproducing) and row["search_terms_tried"] == inputs["terms"]
            and not row["description_coverage"]["failure_reasons"]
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
            # Timestamp-based .pyc validation only checks integer seconds and size.
            stamp = int(path.stat().st_mtime)
            if len(original) == len(proposed) and stamp == int(temp.stat().st_mtime):
                os.utime(temp, (stamp + 1, stamp + 1))
            require(path.resolve() == path and path.read_bytes() == original, "Conflicting local provider edit.")
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def registrations(path):
    return {mode: {"requires": list(adapter.requires), "emits_candidates": adapter.emits_candidates,
                   "options": {k: v.__name__ for k, v in (adapter.options_schema or {}).items()}}
            for mode, adapter in load_registry().items() if inspect.unwrap(adapter.discover).__code__.co_filename == str(path)}


def attest(directory, mode):
    path = provider_file(mode)
    write_json_atomic(directory / "provider.json", {
        "path": str(path), "sha256": file_fingerprint(path), "registrations": registrations(path),
    })


def replay(directory: Path, extra: Path | None):
    """Replay the original calls, supplementing only genuinely new requests."""
    from discover.pacing import RequestDeferred

    inputs = read_json_payload(directory / "inputs.json")
    source, = runner.load_track_config(inputs["track"], directory)[0]
    original = read_json_payload(directory / "feed.json")["calls"]
    calls = read_json_payload(extra / "feed.json")["calls"] if extra else original
    expected = Counter(c["key"] for c in calls)
    replies = _replay_calls(original, calls)

    def run(interrupt=None):
        used = Counter()

        def fixture(request, *args, **kwargs):
            key = _request_key(request, kwargs)
            occurrence = key, used[key]
            used[key] += 1
            if occurrence == interrupt:
                raise RequestDeferred("Verification interrupted a page request.")
            return deepcopy(replies[occurrence]["response"])

        with patch.object(http, "_fetch", fixture):
            result = core.discover_source(source, inputs["terms"].copy(), 10)
        return used, result

    used, coverage = run()
    sample = runner.coverage_to_dict(coverage)
    require(used == expected and coverage.search_terms_tried == inputs["terms"]
            and (coverage.status == "complete" and not coverage.limitations
                 or not extra and _parse_failure(sample)), "Incomplete or inconsistent replay.")
    if extra:
        # Include reads introduced by the repair, beyond the standard fixture contracts.
        for key in replies:
            _, interrupted = run(key)
            require(interrupted.status in {"partial", "failed"},
                    "Provider concealed an interrupted request.")
    print(json.dumps({"provider": file_fingerprint(provider_file(source.discovery_mode)),
                      "sample": sample}))


if __name__ == "__main__":
    replay(Path.cwd(), Path(sys.argv[1]) if len(sys.argv) > 1 else None)
