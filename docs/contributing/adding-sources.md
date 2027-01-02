# Adding Discovery Sources

Discovery source support lives behind `discovery_mode` providers. New source
support should usually be added by creating or extending a provider module under
`scripts/discover/sources/` incl. fixtures and 
contract tests, not by editing the `scripts/discover_jobs.py`
entrypoint.

## Choose A Provider Shape

Prefer a reusable board-family provider when the source is hosted by a known
ATS or job board, such as Greenhouse, Lever, Workday, Ashby, Workable, Personio,
Getro, Eightfold, or Phenom. Add bespoke company-specific providers only when the site
does not expose a reusable board/API shape.

Each provider module should document:

- supported `discovery_mode` values
- expected source URL shape
- supported source `filters`
- known limitations

## Provider Contract

Provider modules export `SOURCE` or `SOURCES` using `SourceAdapter` from
`discover.registry`.

The discover callable must be compatible with:

```python
def discover(source: SourceConfig, terms: list[str], timeout_seconds: int) -> Coverage:
    ...
```

Minimum behavior:

- return one `Coverage` object per source
- use status `complete`, `partial`, or `failed`
- populate listing counts, searched terms, result-page summary, limitations, and
  candidates
- deduplicate candidates by canonical job URL
- include candidate employer, title, URL, source URL, matched terms, and
  provenance notes
- use shared helpers from `discover.helpers` and transport from `discover.http`

The track's `track_terms` and source-specific `search_terms` are retrieval
vocabulary, not a taxonomy of technical or non-technical roles. Once a
provider has enumerated a posting and found at least one configured term in its
searchable payload, it should emit the candidate for downstream track
evaluation. Do not add shared title allowlists or denylists for user-fit policy.
Provider-native filters and source-specific predicates required to enumerate a
board correctly are still appropriate; document and test those as protocol
behavior. Semantic role-family, domain, and exclusion decisions belong to the
active track's preferences and the `find-jobs`/`rank-jobs` stages.

## Request pacing and interrupted discovery

All ordinary HTTP reads, including those in shared helpers and browser adapters,
go through [`discover.http`](../../scripts/discover/http.py). Pass the supplied
timeout and any required headers. Choose the narrowest helper for the response.

| Helper | Use |
| --- | --- |
| `fetch_text` | HTML, XML, RSS or plain text via GET |
| `fetch_text_ipv4` | HTTPS text for an installation with a known IPv6 access problem |
| `fetch_json` | JSON via GET |
| `post_json` | JSON request and response, such as a board search |

The runner sets the shared deadline. The [request policy](../architecture.md#discovery-request-pacing)
reserves each physical attempt, bounds its timeout and owns spacing, cooldowns,
redirects and retry waits. A nested `request_budget` can narrow the remaining
deadline or request count. Keep the existing policy in scope across pages,
terms, retries and enrichment. Never reset it, add provider sleeps, construct
another client or retry a refused reservation. A 429 with a long `Retry-After`
can suspend all paths on that origin. Other origins can still proceed. A
denial or explicit challenge blocks the path even with different parameters.

Only set `read_only=True` after verifying that replaying the POST is safe.
A search or read-only GraphQL query can qualify. An unknown operation gets a
single attempt. Workday owns its bounded listing retries and deliberately
leaves transport retries off. Microsoft owns its listing 429 queue. Keep one
retry owner for each error and preserve physical attempt accounting.

### What survives an interruption

Use `http.is_suspended(exc)` at the operation that knows what was accepted.
A refused request proves nothing about whether the board is empty.

- **Failed** is appropriate when no usable listing was obtained. A probe that
  cannot establish coverage may report partial with a specific limitation.
- **Partial** means the configured scan is incomplete. Keep accepted vacancies
  from earlier pages, sections and search terms. Record the missing work in
  `limitations`, keep counts and attempted terms truthful, and return the
  candidates even if no more requests can start. A fallback that can omit
  primary evidence cannot establish completion.
- **Complete** requires an authoritative search, including genuinely empty
  results. Only complete coverage advances cadence. An incomplete source
  remains eligible for a fresh scheduled check once admission permits it.

Use explicit posting URLs or a reliable ID-based canonical URL. Never combine
unresolved vacancies under a board link. A suspension that prevents establishing
an identity or evaluating a provider term match requires partial coverage.
Keep any matches that can already be established.

A supplement may add searchable title, location, notes or links to an existing
match. If coverage would otherwise be complete, set
`Candidate.search_evidence_incomplete = True` on **each affected candidate**
when that read is suspended. The marker survives URL deduplication in memory.
The track filter makes the decision. Rejecting even one such candidate leaves
coverage partial, including when other candidates survive. A rule satisfied
from listing evidence, a conclusive rejection of a different job, or no
applicable rules leaves the original status intact. Providers never read track
rules. See [Personio](../../scripts/discover/sources/personio.py) for all three
decisions and [Workable](../../scripts/discover/sources/workable.py) for a
small paginated read-only POST example.

Optional description enrichment runs after filtering. Preserve candidates
and record failed reads without changing completion solely for a missing
description. Preserve stricter provider contracts, including EnBW and Thales
browser description coverage. Phenom manages details within its own scan.

### Description metadata

Use `helpers.set_candidate_description(candidate, text, source=...)` for a
description written by a provider. Set the origin from the acquisition path
that supplied the stored text. The helper also accepts the default `unknown`.
A later body write replaces the provenance and clears prior failure metadata.
Use `helpers.merge_candidate` when deduplicating by URL so diagnostics follow
the retained text.

When a provider exposes separate duties and qualifications, extract their
plain text and pass ordered `(heading, body)` pairs to the section writer.
Use the source's labels or an empty heading for unlabeled text.

```python
helpers.set_candidate_description_sections(
    candidate,
    [("Responsibilities", duties), ("Minimum qualifications", requirements)],
    extra_sections=[("", overview), ("Benefits", benefits)],
    source="listing_api",
)
```

Role sections share the description budget so a long first section leaves
room for qualifications. Optional sections use remaining space in order.
The helper normalizes whitespace, skips empty bodies and keeps the first
copy of repeated text. Clipping or omitting distinct content sets
`description_truncated`. The usual description writer handles provenance.
If role sections are empty, the extras alone can populate the description
and prevent fallback enrichment. Omit those extras when a detail fetch
should take precedence.

When a provider already handles a failed description read and can attribute
it to a candidate, record a bounded `description_failure_reason`.
`http.description_request_failure(exc)` maps typed request outcomes. Leave the
reason unset when no failure was observed or provenance is unavailable.
An empty description on its own does not identify a failed read. Never copy
exceptions, URLs or response text into these fields.

The runner adds quality and coverage after its normal filtering and enrichment
steps. Use these fields for diagnostics. Keep provider execution status and
semantic candidate review on their existing criteria. See the [schema and
vocabulary](../architecture.md#description-diagnostics).

### Browser boundary

Playwright navigation and observing the page's own responses are outside HTTP
pacing. A direct API call through a browser request client is ordinary HTTP
and must use the shared helpers. The architecture test scans the browser
module, every other provider and imported local helpers. Only
`scripts/discover/http.py` opens the underlying HTTP connection. Generic
`browser` includes the GIZ HTTP API. Auswärtiges Amt uses HTTP and has a
specific browser fallback for the Enodia 400 verification page. Neither mode
gets a blanket exception. Document new boundaries and prove each path offline.

## Fixtures And Tests

Add mocked provider fixtures under:

```text
tests/fixtures/sources/<discovery_mode>/
```

Follow the [testing skill](../../.agents/skills/testing/SKILL.md) and
[provider fixture guide](../testing.md#provider-contracts). Every registration
automatically inherits the shared contracts. Add `contract.json` with independently
specified expected jobs and capability evidence, plus nonempty, empty and duplicate
responses. Browser providers supply raw DOM observations at the Playwright boundary.
Missing fixtures fail; declaring a mode non-emitting must describe its actual probe
or coverage-only purpose. Never generate expectations from the extractor output.

### Required pacing evidence

Use one manifest per registered mode. Keep `capabilities.pagination`,
`capabilities.details` and `capabilities.browser` with a concrete `note` and a
`tests` list of suites relative to `tests/`. Explain any unsupported behavior
in the note when the list is empty. Distinguish listing text from a second
HTTP read. Two top-level fields describe the provider's transport and the
union of request roles in its executable fixtures. For example, Workable has

```json
{
  "transport": "http",
  "pacing": ["listing", "page", "post"]
}
```

Choose `http`, `browser` or `mixed`. Use `mixed` even if separate configurations
select different transports. Only a Playwright-only adapter can declare
`"pacing": []`. Supply raw DOM fixtures and browser evidence. The common
post-filter description stage is checked separately for every emitting
mode, including DOM providers.

| Pacing role | Evidence to supply |
| --- | --- |
| `listing` | A board, feed or first search, with expected vacancies |
| `setup` | A prerequisite such as a catalog ID lookup before jobs are knowable |
| `page` | Another listing page with a different vacancy and an earlier match to retain |
| `fallback` | An alternative listing after a failed prerequisite that only gives partial coverage. Also supply a complete primary example. |
| `cursor` | A continuation before vacancies are available, such as another Notion page chunk |
| `search`, `section` | A different term or independently requested part of a listing |
| `identity` | A lookup needed for a distinct job URL alongside a known identity |
| `match` | A vacancy whose retrieval term is available only in the supplement |
| `track` | A rule that needs the supplement, plus a rule satisfied by the listing |
| `detail` | A provider detail read for an accepted job whose failure already makes coverage partial |
| `post` | A read-only POST with bounded recovery after a transient failure |

A single GET with `["listing"]` uses the ordinary response fixture and expected
URLs automatically. For other protocols, add a fixture function named after
the mode in [pacing_cases.py](../../tests/contract/pacing_cases.py). Aliases
can share one function. Return small `Case` examples with `Read` entries
for the physical responses. Match a distinguishing route, query, offset or
POST parameter. Credit each vacancy in `jobs` at the first response that
establishes both its identity and its term match. Set `post=True` for JSON POSTs
and give a `track` read a detail-only `rule` term. For a matching loop include
a second job so the first must survive a suspended detail. Supply a
`browser_trigger` error for a conditional fallback and exercise the browser
extractor with a DOM fixture. Include other configurations when they change
the protocol or the decision a read supports. See
`workable_api`, `personio_page` and `browser`. A named fixture supplies data
to the same registry-driven test. It cannot opt out of interruption checks.

### Contributor checklist

- [ ] Use shared HTTP helpers and confirm POST replay safety.
- [ ] Retain earlier matches, explain incomplete work and test filter exclusions.
- [ ] Declare transport and exercised roles. Supply independent expected URLs,
      empty and duplicate examples, and evidence for each capability.
- [ ] Specify expected quality and provenance for fixture descriptions whose origin is known.
- [ ] Run the focused checks and both offline gates from the checkout root.

```bash
./.venv/bin/python -m pytest -q tests/contract/test_discovery_transport.py
./.venv/bin/python -m pytest -q tests/contract -k workable_api  # substitute the mode
bash scripts/test.sh --fast
bash scripts/test.sh
```

For extraction tests, patch shared helpers or the Playwright boundary.
For pacing tests, supply physical replies below those helpers and use the
controlled clock. Keep request admission, retries, filtering and cadence real.

Add or update provider-specific checks for parsing, URL construction, pagination,
detail failures or native filters. Record their paths and scope in the manifest.
Use the [live assurance procedure](../testing.md#live-source-assurance) for reviewed
count floors, expiring canaries and capturing upstream failures as offline fixtures.

If a site fails with `CERTIFICATE_VERIFY_FAILED: unable to get local issuer
certificate` but opens in a browser, it probably omits an intermediate CA from its
TLS chain. Add that public intermediate (from the leaf's AIA "CA Issuers" URL) to
`scripts/discover/missing_intermediates.pem` with its name, source URL and
SHA-256 fingerprint; never disable verification.

## Source onboarding

Select the official URL and best supported mode using
[`shared/source_curation.md`](../../shared/source_curation.md). Register through
`scaffold_track.py` or `curate_sources.py`, and register user/independent canaries
with `update_source_canary.py --register`. Both paths queue the same evaluation
workflow. Complete execution alone does not establish recall. A missing live,
in-scope posting must be investigated before accepting provider support.

## Live Quality Gate

Contract tests are a mechanical floor. For real source integration, also run a
live canary check through the existing quality workflow:

```bash
./.venv/bin/python scripts/discover_jobs.py --track <track> --source "<Source Name>" --today YYYY-MM-DD --pretty
./.venv/bin/python scripts/eval_source_quality.py --track <track> --source "<Source Name>" --today YYYY-MM-DD --reviewer off --canary-title "<Expected Title>" --canary-url "<Official vacancy URL>"
```

`--timeout-seconds` sets the per-request network timeout for checks,
canary checks, validation fetches, and reviewer context samples.
It defaults to 20 seconds, down from 120 seconds. Set
`--reviewer-timeout-seconds` independently for the reviewer subprocess, which
defaults to 120 seconds. Both options accept positive whole seconds on
`eval_source_quality.py`, `source_integration.py`, and the queued commands
`start_source_integration.py` and `integrate_next_source.py`.
### Migrating from the integration loop

The old `source_integration.py --track T --source "Name" --today D
--canary-title ... --max-attempts 3` command now exits 2 before doing work.
Choose the operation you need.

- To investigate the installed adapter, use the configured ID in
  `tracks/T/sources.json`. Check the current local day. Register durable
  examples with `update_source_canary.py` first.
- To evaluate a saved artifact, use `eval_source_quality.py` as above with
  `--artifact-path PATH`, optional `--output PATH`, `--canary-title`,
  `--canary-url`, accurate `--canary-provenance` and any reviewed
  `--min-detail-fraction`. This may still fetch official pages. Only a
  fresh check can support approval.
- The coder binary override, attempt and coding timeout options are
  retired. Use the configured CLI account and model settings. An approved
  repair allows up to two isolated coding attempts, each limited to 600
  seconds and 90 idle seconds, four independent reviews and six extra GETs.
  A timeout stops the attempt even after apparent progress.
- For a new provider, registry change or unsupported repair, follow the
  ordinary [contributor workflow](../../CONTRIBUTING.md) with the coding
  and testing skills, synthetic fixtures, contracts and a reviewed PR.

```bash
./.venv/bin/python scripts/source_integration.py --maintenance check --track T --source-id S
./.venv/bin/python scripts/source_integration.py --maintenance history --track T --source-id S
```

Check exit 0 means the investigation ran. Inspect `evaluation_status`,
`evaluation_verification`, description evidence and `diagnosis`. Exit 1
signals a failed operation or incomplete report, and 2 signals usage error.
The [maintenance guide](../source-health.md#recheck-one-site) covers approving
an exact change, staging a provider patch and separately activating it.
See `artifacts/maintenance/T/RUN/summary.json` for current results. Old
dated files under `artifacts/evals/` remain historical evidence only.
Never publish private check bundles.
