# Architecture Overview

This repo runs an agent-assisted job-search workflow. Each track combines deterministic Python helpers under `scripts/` with agent-driven skills under `.agents/skills/`. This page explains the main data flow and component responsibilities; agent work modes are defined in [`AGENTS.md`](../AGENTS.md), and per-source detail lives in the auto-generated [`shared/discovery_modes.md`](../shared/discovery_modes.md).

## System at a glance

Each **track** defines where to search and what the user considers relevant. Deterministic discovery collects candidates; agents determine relevance and priority; scripts maintain state and produce the digest.

```mermaid
flowchart LR
  Config[Track sources and retrieval rules] --> Discovery[Deterministic discovery]
  Discovery --> Artifact[Discovery artifact]
  Artifact --> Find[AI: find-jobs]
  Preferences[Track and global preferences, CV] --> Find
  Find --> Rank[AI: rank-jobs]
  Preferences --> Rank
  Rank --> Digest[Structured digest]
  Digest --> Post[Deterministic post-processing]
```

### Component responsibilities

| Component | Responsibility |
| --- | --- |
| Discovery providers | Enumerate and extract postings using configured terms and native filters; report coverage. |
| Optional `match_rules.json` | Apply source-scoped deterministic candidate filtering. |
| `find-jobs` | Assess semantic role/domain fit and hard constraints; deduplicate candidates. |
| `rank-jobs` | Score and recommend among admitted candidates. |
| `run_track.sh` and post-processing scripts | Orchestrate runs, render digests, and maintain source, seen-job, and ranked state. |
| Setup and source-integration workflows | Create and maintain tracks and provider integrations outside scheduled runs. |

Retrieval configuration and semantic preferences are intentionally separate. Source configuration may be reconciled with preferences during explicit maintenance, not as a side effect of scheduled runs. These responsibilities describe the system design; the [reviewing skill](../.agents/skills/reviewing/SKILL.md) defines how to assess changes against it.

## Component map

The flowchart expands the overview into the main implementation workflows. Code review and harness-launched sessions are not separate runtime pipelines. Solid arrows are direct calls or invocations; dashed arrows indicate artifact reads and writes.

```mermaid
flowchart LR
  classDef agent fill:#e6f0ff,stroke:#3366cc,color:#000
  classDef script fill:#fff5e6,stroke:#cc8833,color:#000
  classDef artifact fill:#eef7ee,stroke:#339955,color:#000

  subgraph Skills["Agent skills (.agents/skills/)"]
    SetUp[set-up]:::agent
    ExistingSourceCuration[existing-source-curation]:::agent
    FindJobs[find-jobs]:::agent
    RankJobs[rank-jobs]:::agent
    DiscoverSources[discover-sources]:::agent
    Coding[coding]:::agent
  end

  subgraph Scheduler["Scheduler entry"]
    Cron[(cron / launchd)]
    Sched[scripts/run_scheduled_jobs.sh]:::script
  end

  subgraph TrackRun["Track-run pipeline (scripts/)"]
    RunTrack[run_track.sh]:::script
    Discover[discover_jobs.py]:::script
    Review[candidate_reviews.py]:::script
    Monitor[source_health.py]:::script
    Agent[(agent: claude, codex, or gemini<br/>uses find-jobs / rank-jobs)]:::agent
    UpdState[update_source_state.py]:::script
    Render[render_digest.py]:::script
    Seen[update_seen_jobs.py]:::script
    Ranked[update_ranked_overview.py]:::script
  end

  subgraph SourceCuration["Existing-track source curation"]
    CurateSource[existing-source-curation]:::agent
    RenderSources[scripts/render_sources_md.py]:::script
  end

  subgraph Delivery["Optional delivery"]
    Logseq[sync_to_logseq.sh]:::script
    Email[send_digest_email.py]:::script
    Telegram[send_digest_telegram.py]:::script
  end

  subgraph SourceHealth["Source integration loop (manual/setup-driven)"]
    Integrate[source_integration.py]:::script
    IntegrateNext[integrate_next_source.py]:::script
    Eval[eval_source_quality.py<br/>+ source_quality.review_source_with_llm]:::script
    Coder[(coder agent: claude, codex, or gemini<br/>uses coding skill)]:::agent
  end

  subgraph Artifacts["On-disk artifacts"]
    DiscArt[(artifacts/discovery/&lt;track&gt;/&lt;date&gt;.json)]:::artifact
    HealthStore[(artifacts/source-health/)]:::artifact
    ReviewInput[(Prepared review input)]:::artifact
    Decisions[(Scheduled review decisions)]:::artifact
    StructDigest[(artifacts/digests/&lt;track&gt;/&lt;date&gt;.json)]:::artifact
    MdDigest[(tracks/&lt;track&gt;/digests/&lt;date&gt;.md)]:::artifact
    SrcConfig[(tracks/&lt;track&gt;/sources.json)]:::artifact
    SrcDoc[(tracks/&lt;track&gt;/sources.md)]:::artifact
    SrcState[(tracks/&lt;track&gt;/source_state.json)]:::artifact
    SeenJobs[(tracks/&lt;track&gt;/seen_jobs.json)]:::artifact
    RankedOv[(shared/ranked_jobs/&lt;track&gt;.json<br/>tracks/&lt;track&gt;/ranked_overview.md)]:::artifact
    LogseqGraph[(LOGSEQ_GRAPH_DIR)]:::artifact
    EvalArt[(artifacts/evals/&lt;track&gt;/&lt;source&gt;/&lt;date&gt;.json<br/>eval + embedded integration_ticket)]:::artifact
  end

  Cron --> Sched
  Sched -->|reads .schedule.local| RunTrack
  RunTrack --> Discover
  Discover -.writes.-> DiscArt
  RunTrack --> Monitor
  Monitor -.reads.-> DiscArt
  Monitor -.writes.-> HealthStore
  RunTrack --> Agent
  RunTrack --> Review
  Review -.reads.-> DiscArt
  Review -.prepares.-> ReviewInput
  Agent -.reads.-> ReviewInput
  Agent -.writes.-> Decisions
  Review -.validates.-> Decisions
  Review -.installs.-> StructDigest
  Agent -.reads in fallback.-> DiscArt
  Agent -.writes in fallback.-> StructDigest
  RunTrack --> UpdState
  UpdState -.writes.-> SrcState
  RunTrack --> Render
  Render -.reads.-> StructDigest
  Render -.writes.-> MdDigest
  RunTrack --> Seen
  Seen -.writes.-> SeenJobs
  RunTrack --> Ranked
  Ranked -.writes.-> RankedOv
  RunTrack --> Logseq
  Logseq -.reads.-> MdDigest
  Logseq -.writes.-> LogseqGraph
  RunTrack --> Email
  Email -.reads.-> StructDigest
  RunTrack --> Telegram
  Telegram -.reads.-> StructDigest

  SetUp -.scaffolds.-> SrcState
  SetUp -.starts background verification after first digest.-> IntegrateNext
  SetUp -.queues remaining sources.-> SrcState
  DiscoverSources -.recommends sources to.-> SetUp
  CurateSource -.reads/writes.-> SrcConfig
  CurateSource -.reads.-> SrcDoc
  CurateSource --> RenderSources
  RenderSources -.writes.-> SrcDoc
  Coding -.edits.-> RunTrack

  IntegrateNext -.reads queue from.-> SrcState
  IntegrateNext --> Eval
  IntegrateNext --> Integrate
  Integrate --> Eval
  Eval -.reads.-> DiscArt
  Eval -.writes.-> EvalArt
  Integrate -.reads ticket from.-> EvalArt
  Integrate --> Coder
  Coder -.edits.-> Discover
  Integrate --> Discover
```

## Track run, end to end

Manual and scheduled runs both enter through `run_track.sh`. The runner's
`mode: track_run` prompt assigns one agent session and identifies the inputs
and output contract. The track's `AGENTS.md` supplies its purpose and
exceptions. The `find-jobs` and `rank-jobs` skills supply the shared coverage,
admission and ranking rules. Preferences supply detailed fit criteria.

Before discovery, `run_track.sh` resolves and logs the [scheduled agent's model policy](machine_setup.md#agent-model-selection).
When a fresh, validated review input has zero queued candidates, the runner
writes the run-bound receipt and, when needed, an initial digest from the
discovery coverage. A valid same-day digest stays in place. When a prepared
review needs an agent, it runs `find-jobs` and `rank-jobs` in the same session and writes [review
decisions](scheduled_review_decisions.md). The agent can check the decisions
with the read-only `check-decisions` command and correct a format error once
in the same session. After the agent succeeds, the runner independently
validates and assembles the decisions, even if the agent skipped the check.
Python joins listing evidence and source coverage, stages the artifacts, then
validates them at commit before installing a digest or recording acknowledgments.
When no prepared review is available, the runner specifies which discovery
evidence can be used and allows live fallback for affected due sources. In that
case the agent writes the daily JSON using the public digest schema. The runner
handles rendering, state updates and requested delivery.

```mermaid
sequenceDiagram
  autonumber
  participant Cron as cron / launchd
  participant Sched as run_scheduled_jobs.sh
  participant Track as run_track.sh
  participant Disc as discover_jobs.py
  participant Agent as Agent (claude/codex/gemini)
  participant Post as Post-processing scripts
  participant Deliv as Delivery (logseq/email)

  Cron->>Sched: tick (per-minute dispatcher)
  Sched->>Sched: read .schedule.local, find due tracks
  Sched->>Track: run_track.sh --track <slug> [--delivery ...]
  Track->>Disc: discover_jobs.py --track <slug> --today <date>
  Disc-->>Track: artifacts/discovery/<track>/<date>.json
  Track->>Track: prepare review artifact from discovery and track review history
  alt Fresh review input with an empty queue
    Track->>Track: write empty receipt and create an initial digest if needed
  else Prepared review needs an agent
    Track->>Agent: invoke with track instructions and prepared review
    Agent->>Agent: find-jobs and rank-jobs
    Agent->>Agent: check decisions and correct once if needed
    Agent-->>Track: run-bound decisions JSON
    Track->>Track: validate decisions and stage receipt and any draft
  else Discovery fallback
    Track->>Agent: invoke with track instructions and available discovery evidence
    Agent->>Agent: find-jobs and rank-jobs
    Agent-->>Track: structured digest
  end
  opt Prepared review
    Track->>Track: commit digest and record acknowledgments
  end
  Track->>Post: render_digest.py (markdown)
  Track->>Post: update_source_state.py
  Track->>Post: update_seen_jobs.py
  Track->>Post: update_ranked_overview.py
  alt --delivery logseq
    Track->>Deliv: sync_to_logseq.sh
  end
  alt --delivery email
    Track->>Deliv: send_digest_email.py
  end
  alt --delivery telegram
    Track->>Deliv: send_digest_telegram.py
  end
  Track-->>Sched: exit status
```

## Discovery request pacing

Each track run passes `artifacts/discovery-state/` under `JOB_AGENT_ROOT` to
its discovery process. Shared HTTP requests stop starting up to two seconds
before the watchdog deadline to leave time for artifact output. Standalone
discovery uses in-memory timing unless given an explicit runtime directory.
Planning and source lists leave timing files untouched.

The shared HTTP helpers reserve requests by scheme, hostname and effective
port. Ordinary requests start at least 100 milliseconds apart, with the
existing one-second Microsoft listing interval. Throttling increases spacing
up to two seconds. Success and inactivity reduce it. A valid `Retry-After`
delay or date takes precedence over fallback delays, which start at half a
second and double up to four seconds before jitter. Routes that deny access
or present a challenge are skipped for the rest of that invocation. Valid
server cooldowns also apply to other routes on the origin.

Origin timing files record cooldowns and spacing under
`artifacts/discovery-state/origins/`. Track runs for the same origin share
timing across processes. A long cooldown can defer that origin while other
hosts continue. Reservations use the remaining monotonic deadline for
admission and request timeout. Retries and redirect hops count as physical
requests. Snapshot fields `http_requests` and `http_wait_seconds` report
shared HTTP traffic and waits, including enrichment.

GET requests and explicitly read-only POSTs can retry transient failures.
Microsoft keeps its bounded listing recovery for 429 responses. Infineon
keeps per-offset retries in the transport. Workday owns listing POST retries
and uses the shared policy for waits. Generic stages allow ten
seconds of cooldown waiting. Eightfold listings can spend 30 seconds, and
Workday listings retain the 120-second allowance with a ceiling of 1,000
physical listing requests per source attempt. When pacing suspends a listing
request or a request needed to identify or match jobs, adapters retain
accepted matches and report incomplete coverage. A fallback that can omit
searchable information keeps the source partial. For example, Personio XML
can omit secondary offices and Phenom keyword results can omit board matches.
Enumeration starts from the first page on each run. Playwright navigation
uses its existing browser transport.

To roll back, stop active runs and revert the pacing change. Earlier code
ignores the origin timing directory. Retain active cooldown files until
they expire. Snapshots, review history and cadence state live separately.

## Track configuration and information flow

Each track `T` has two independent kinds of input: **retrieval configuration** (`sources.json` and optional `match_rules.json`) and **semantic preferences** (`prefs.md` plus the shared profile). Deterministic discovery does not read the CV or preference files; agents use them *after* retrieval.

```mermaid
flowchart LR
  subgraph Shared["Shared profile"]
    CV["profile/cv.md"]
    GP["profile/prefs_global.md"]
  end
  subgraph Track["tracks/T/"]
    SRC["sources.json<br/>sources, terms, native filters, cadence"]
    RULES["match_rules.json<br/>optional source-scoped rules"]
    STATE["source_state.json<br/>last checked and integration state"]
    PREF["prefs.md<br/>goals, constraints, fit preferences"]
    INSTR["AGENTS.md<br/>track purpose and exceptions"]
    SEEN["seen_jobs.json<br/>previously reported jobs"]
  end
  DISC["discover_jobs.py<br/>deterministic discovery"]
  ART["discovery artifact<br/>candidates, descriptions, coverage"]
  FIND["find-jobs<br/>semantic admission + deduplication"]
  RANK["rank-jobs<br/>scoring + recommendations"]
  DIGEST["structured digest JSON"]
  POST["runner post-processing<br/>state, seen, markdown, overview"]

  SRC --> DISC
  RULES --> DISC
  STATE --> DISC
  DISC --> ART --> FIND --> RANK --> DIGEST --> POST
  ART --> POST
  SRC -.->|coverage audit| FIND
  SEEN --> FIND
  PREF --> FIND
  PREF --> RANK
  GP --> FIND
  GP --> RANK
  CV --> FIND
  CV --> RANK
  INSTR --> FIND
  INSTR --> RANK
  POST -.->|complete sources| STATE
  POST -.->|reported jobs| SEEN
```

| Canonical location | Contents | Consumer |
| --- | --- | --- |
| `profile/cv.md` | Experience and skills | `find-jobs`, `rank-jobs` |
| `profile/prefs_global.md` | Cross-track preferences and constraints | `find-jobs`, `rank-jobs` |
| `tracks/T/prefs.md` | Track goals, role families, domain requirements, exclusions, priorities | `find-jobs`, `rank-jobs`; overrides conflicting global preferences |
| `tracks/T/AGENTS.md` | Track purpose, scope and exceptions | Track agent; `prefs.md` remains authoritative for fit |
| `tracks/T/sources.json` | Sources, cadence, `track_terms`, source `search_terms` (`append`/`override`), native filters | Discovery; `find-jobs` coverage audit |
| `tracks/T/match_rules.json` (optional) | Source-specific deterministic rules | Discovery, before fallback description enrichment |
| `tracks/T/reference_jobs.json` (optional) | Durable posting URLs, user relevance notes and source associations | Setup/curation; finding and ranking calibration |
| `tracks/T/source_state.json` | Last successful source checks, canaries, review history, verification and integration queue state | Discovery cadence; updated by scripts for complete sources |
| `tracks/T/seen_jobs.json` | Previously reported jobs | `find-jobs` deduplication; updated from the digest by scripts |

`tracks/T/sources.md` is generated from `sources.json`; it is not another source of truth. Discovery writes `artifacts/discovery/T/YYYY-MM-DD.json`. The daily structured digest lives at `artifacts/digests/T/YYYY-MM-DD.json`. The runner renders `tracks/T/digests/YYYY-MM-DD.md` and updates `tracks/T/ranked_overview.md` and `shared/ranked_jobs/T.json`.

When a fresh snapshot yields a prepared review that needs an agent, the runner supplies `artifacts/reviews/T/<run-id>.json` to the agent. It retains source coverage and match counts while supplying listing bodies for new candidates and candidates with changed posting evidence or fit criteria. The agent writes candidate judgments and batch acknowledgments to `<run-id>.decisions.json`. The runner validates that file against the prepared input and assembles the run-specific receipt and any new or updated digest. The commit step installs the digest and records reviewed and deferred versions in `tracks/T/candidate_review_history.json`. `seen_jobs.json` continues to control repeat reporting. When no review is prepared, the agent writes the daily digest directly and the runner leaves review history untouched.

**Recall boundary:** A restrictive retrieval term, native filter, or match rule can exclude a job *before* `find-jobs` sees it. A successful scrape therefore proves execution of the configured search, not that the configuration covers every desired role. See [Retrieval maintenance and coverage](#retrieval-maintenance-and-coverage) for the separate audit and reconciliation workflow.

The first setup preview uses a different, bounded `preview-context.json` projection for `preview_ranker`; this diagram covers normal track runs.

## Candidate filtering boundary

Configured `sources.json` `track_terms` and source-specific `search_terms` are
retrieval vocabulary. Providers extract postings and compute generic term
evidence; ordinary candidate admission requires non-empty `matched_terms`, not
shared technical/non-technical role policy. Provider-native filters and narrow
source-protocol predicates remain part of enumeration.

```mermaid
flowchart LR
  Provider[Provider enumeration] --> Terms[Configured term evidence]
  Terms --> Rules[Optional source-scoped track match rules]
  Rules --> Enrich[Description enrichment]
  Enrich --> Artifact[Discovery artifact]
  Artifact --> Find[find-jobs: role + domain + hard-constraint admission]
  Find --> Rank[rank-jobs: holistic score + recommendation]
```

The existing optional `tracks/<track>/match_rules.json` hook runs before
fallback description enrichment and reports deterministic removals through
coverage limitations. A provider detail can supply searchable fields such as
location or notes even after a listing has matched the retrieval terms. If
pacing suspends that read, the provider marks the affected candidates in
memory. A rule that rejects one of them leaves the source partial and due
for a later check. Candidates that still satisfy the rules remain available
for review. Passing every applicable rule, or having none, requires no extra
read. Optional description enrichment reports its own limitations separately.

The source-scoped rules do not replace semantic track
preferences. `find-jobs` reads those preferences and decides candidate
admission by evaluating role-family fit, domain fit, and hard constraints as
separate questions. `rank-jobs` then re-evaluates the surviving candidates and
assigns `apply_now`, `watch`, or `skip`; it does not search for candidates that
were absent from the artifact.

First-preview selection remains capped at 40 unseen, URL-deduplicated
candidates. Candidates with more configured terms matched in their titles are
ordered first, followed by total matched-term count and stable discovery order.
This priority affects bounded selection only, not eligibility or semantic fit.

## Description diagnostics

Discovery classifies each final stored description locally after deterministic
filtering, deduplication and enrichment. The classifier is shared with the
source quality evaluator. It recognizes common English and German role headings
and prose.

| Candidate field | Values and meaning |
| --- | --- |
| `description_quality` | `usable` when the text contains recognized responsibility or qualification evidence, `missing` for empty text and recognizable non-role content, or `ambiguous` for text whose usefulness is uncertain. |
| `description_source` | `listing_api`, `detail_api`, `structured_data` (data embedded in a page), `html` (visible page text), `browser` (rendered page text), `feed` (RSS/XML), or `unknown` when the body has no established origin, including mixed or absent text. |
| `description_failure_reason` | Evidence about why a description is still unfilled. `null` means there is no recorded failure, and `unknown` means an attempted read failed without a more specific reason. |
| `description_truncated` | The existing independent flag. Quality describes the stored portion of the text. |

Known failure reasons are `rate_limited` for an observed HTTP 429,
`access_denied` for a denial or challenge, `timeout` for a reported timeout,
`budget_exhausted` for a reached fetch limit or exhausted enrichment budget,
and `request_deferred` when pacing refused a reservation without reporting a
specific reason. `empty_response` denotes an observed blank response,
`application_shell` an explicitly recognized shell discarded by acquisition,
and `extraction_failed` a read that yielded no description. These fields
contain only bounded values.

Every source snapshot includes `description_coverage`. Its `total` is the
number of emitted candidates before review history is applied. `usable`,
`ambiguous` and `missing` are mutually exclusive and sum to `total`.
`truncated` and `failure_reasons` count independent attributes of the same
population. `failure_reasons` maps each observed, known reason to its count.
`usable_fraction` is `usable / total`, or JSON `null` when `total` is zero.
A complete scan can have no usable descriptions.

These diagnostics do not affect admission, review history, ranking, discovery
status or cadence. Candidate review assesses the actual evidence against track
preferences. Prepared reviews omit the new fields and retain the description
and its truncation flag. Historical discovery artifacts remain readable without
diagnostics. The evaluator still applies its own sampling and acceptance checks.

## Source health observations

The track runner assigns each discovery attempt a random ID. After successful
discovery it checks the dated snapshot's identity and freshness and records
the evidence before preparing the candidate review. A failed or timed-out
discovery contributes no source observations. A failed review leaves discovery
intact. The monitor is best effort and has no role in cadence or ranking.

The local store under `artifacts/source-health/` uses schema version 1.
Each observation and review file is immutable and published atomically under
a track lock. The [health policy](source-health.md) rebuilds a replaceable
assessment at `current/<track>.json` from that history. It measures execution,
enumeration and description quality independently. These assessments have no
effect on the source integration queue.

The same per-track refresh reconciles [incidents](source-health.md#managing-incidents)
under the track lock. `incidents/<track>.json` holds incident history and user
choices across refreshes. The replaceable assessment supplies the current
incident status to reports and digest rendering. The operator overview can
group evidence across subscriptions. Each subscription keeps its own incident
and reminder preferences. A user action updates local health data and reports
without running discovery, delivery, or the integration loop.

- `observations/<track>/<date>/<run_id>.json` records the UTC observation
  time, origin, snapshot fingerprint and one row per attempted source.
  `source_key` identifies the normalized board URL, `provider_id` identifies
  the discovery mode and `subscription_id` identifies the track and source ID.
  IDs outside the health store's bounded identifier format use stable opaque
  tokens. Long, nonprintable or URL-like names fall back to the recorded ID.
  Only opaque fingerprints of URLs and retrieval settings are kept. The scope
  covers the configured URL, mode, effective terms, native filters and applicable
  match rules. The runner captures this scope and duration in the discovery
  snapshot's `source_health` metadata and omits that metadata from agent input.
- Each row retains execution status, available counts, description coverage
  and bounded reason codes. `inferred_reasons` marks hints from provider prose.
  Unknown metrics are null. The store excludes listing bodies and raw errors.
- `reviews/<track>/<date>/<run_id>.json` adds optional counts after a successful
  commit. The runner checks the discovery ID from review preparation and the
  fingerprints of the prepared input and committed receipt. A review has its
  own ID. Counts distinguish skipped, previously deferred, queued, reviewed,
  newly deferred and untouched candidates. No receipt means unknown review
  counts. Repeated attempts on a day have separate records.

To reconstruct available history locally, run
`./.venv/bin/python scripts/source_health.py backfill --track <slug>`.
The command reads dated discovery snapshots only and skips duplicates, invalid
files and known manual scans. Reconstructed observations have `origin: backfill`
and no verified configuration or review counts. Legacy snapshots may omit
source IDs, earlier attempts or the metadata that identifies a manual scan.
Backfill cannot verify the final exit status of a process that wrote a dated
snapshot and then failed. Such a reconstruction remains unverified.
When stored candidates provide sufficient evidence, the same local description
classifier supplies missing coverage and marks it as derived.

## Retrieval maintenance and coverage

`sources.json` owns deterministic retrieval vocabulary and native filters;
`prefs.md`, global preferences and the profile own semantic fit. Per-source
`search_terms` either append to `track_terms` or override them entirely.
Discovery trims and deduplicates terms case-insensitively. These terms are not
automatically compiled from preferences: semantic constraints, exclusions and
ranking signals need not be literal retrieval queries.

`find-jobs` distinguishes two questions:

- **Execution coverage:** did the fresh artifact demonstrate the configured
  work for the due source, accounting for provider strategy and limitations?
  Feed enumeration with local matching counts as term application. Zero matches
  for any or all applied terms can still be complete. Missing execution evidence
  or incomplete enumeration remains a coverage limitation. Unfinished candidate
  review and missing fit evidence must also be reported explicitly.
- **Search quality:** could the configuration miss a requested role family or
  domain? Report a concrete concern in the affected source's existing digest
  `runs[].source_notes[].limitations`, prefixed `Search-quality observation:`.
  Name the requirement, restrictive configuration and possible omission. Missing
  preference words or zero results alone do not establish a gap. Keep otherwise
  successful execution complete; do not claim an actual missed job without evidence.

For example, a source can complete retrieval for `cryptography` while its
limitations note that newly requested privacy engineering roles without that
term may be missed. Observations do not launch maintenance workers, change
configuration or rerun discovery. `rank-jobs` continues scoring the candidates
it receives against semantic preferences.

Users request maintenance with prompts such as "Update my crypto track to
include privacy engineering" or "I edited this track's preferences; reconcile
retrieval." The `existing-source-curation` skill updates semantic preferences when
requested and reviews global terms, all source overrides, native filters and
existing match rules together. Ranking-only changes may require no retrieval
edits. Maintenance reuses source rendering, discovery planning and targeted
checks/canaries where practical, without scaffolding again or overwriting
scheduled artifacts or source state. Configuration changes apply to subsequent
discovery; historical artifacts remain unchanged.

New-track setup reviews alignment before source-pack confirmation, and named
source curation checks the new source's effective terms without silently tuning
unrelated sources. Direct edits to preference files remain unsynchronized until
maintenance is requested; advisory observations cannot guarantee detection or
recall. Existing tracks can selectively adopt the corrected coverage instructions
from the shared template without replacing their custom instructions. No artifact
schema migration is required.

## Guided setup boundary

Guided setup keeps one interactive coordinator but moves costly source discovery and first-preview ranking into two fresh bounded workers. The coordinator persists reviewed decisions under `artifacts/setup/<setup-id>/setup.json`; it does not pass its transcript to either worker.

```mermaid
flowchart LR
  Coordinator[setup_coordinator] --> Setup[setup.json]
  Setup --> SourceWorker[source_discovery]
  SourceWorker --> Pack[source-pack.json]
  Pack --> Confirm[confirm source ids]
  Confirm --> Setup
  Setup --> Scaffold[scaffold_track.py]
  Scaffold --> Track[tracks/slug]
  Track --> Discovery[discover_jobs.py]
  Discovery --> Full[full discovery artifact]
  Full --> Compact[preview-context builder]
  Setup --> Compact
  Compact --> Context[preview-context.json]
  Context --> Ranker[preview_ranker]
  Ranker --> Result[preview-result.json]
  Result --> Assemble[deterministic digest assembly]
  Context --> Assemble
  Assemble --> Digest[standard digest JSON + Markdown]
```

Setup workers communicate through validated, size-bounded JSON artifacts. The coordinator shares only a reviewed projection of the user's profile and track configuration, never the full conversation or credentials. The first-preview context limits the number and size of candidate descriptions to control model cost and context usage; omissions and truncation are recorded explicitly. Worker results are bound to their inputs using hashes and stable identifiers. The precise limits are defined in `scripts/setup_contracts.py`.

A minimal setup artifact has this synthetic shape:

```json
{
  "schema_version": 1,
  "kind": "jobwatch_setup",
  "setup_id": "20260720T155600Z-a1b2c3d4",
  "profile": {
    "user_name": "Example User",
    "seniority": ["senior"],
    "skills": ["Rust"],
    "experience_signals": ["production cryptography"],
    "positive_signals": ["hands-on ownership"],
    "borderline_signals": ["management-heavy roles"],
    "current_or_recent_employers": ["Previous Employer"]
  },
  "track": {
    "slug": "applied_crypto",
    "display_name": "Applied Cryptography",
    "search_area": "Applied cryptography and privacy engineering",
    "goals_or_role_types": ["Applied cryptography engineer"],
    "keep_only_keywords": ["cryptography"],
    "constraints_or_red_flags": ["No mandatory relocation"],
    "geography_or_remote_preferences": ["Europe", "remote"],
    "fit_language": "Hands-on cryptography roles compatible with reviewed location constraints."
  },
  "source_seeds": {
    "employers": [],
    "sectors_or_organizations": [],
    "career_pages_or_boards": []
  },
  "selected_sources": {
    "track_terms": [],
    "sources": [],
    "match_rules": []
  }
}
```

An empty selected source list is valid before confirmation but blocks `scaffold_track.py`. Persisted source entries and match rules use the same canonical schemas as track `sources.json` and `match_rules.json`. For provider-independent strict worker output, native filters arrive as at most 20 `{key, values}` entries; the validator normalizes them into the existing canonical filter map. Older object-shaped filter maps remain readable.

The deterministic assembler joins candidate judgments back to URLs and source coverage, then emits the existing digest schema. The source runner reads the canonical `discover-sources/SKILL.md` and `shared/source_curation.md` and includes their text inline, followed by its supported-mode and output contract. No workspace access or second instruction copy is needed. Runtime provider policy, isolation, hashes, output validation and persistence remain runner-owned. The two workers cannot write the workspace and never resume the coordinator conversation. Source discovery is web-capable; preview ranking is instructed and configured without routine web access. `scaffold_track.py` has no model role because it makes no model call.

Guided setup uses the shared [agent model policy](machine_setup.md#agent-model-selection)
in `scripts/agent_provider.py`.

## Source selection and portfolio maintenance

`set-up` owns interactive new-track onboarding and the first digest.
`discover-sources` recommends a bounded source pack for new or existing tracks.
`existing-source-curation` owns existing-track additions, portfolio reviews and
preference/retrieval reconciliation. Its early job site maintenance branch uses
the track-scoped health CLI for saved evidence and episode-specific reminder
choices. The structured report index checks configured identity and scope against
the saved views. Reminder actions still go through the track's incident ledger.
Shared scripts own registration, evidence,
quality checks and integration. Official-source/mode heuristics and the common
operator procedure live in `shared/source_curation.md`.

`curate_sources.py prepare` combines a reviewed setup-format brief with at most
80 canonical existing source records and stored examples; it fails rather than
silently truncating a larger portfolio. Existing configuration is user context,
not authorization to modify it. The worker may associate examples with existing
IDs but cannot recommend duplicates by ID, normalized URL or exact source name.
`register --setup` adds reviewed selections without recreating tracks, changing
global terms or replacing existing sources. New retrieval vocabulary applies only
to additions. Match-rule changes require separate explicit maintenance. Removal,
cadence and consequential filter recommendations remain subject to user control.

### Source evidence contracts

These are optional extensions to v1 artifacts. Existing setup artifacts retain
their normalized shape/hash when the new input fields are absent. Legacy packs
can omit evidence fields; missing seed accounting is rendered explicitly as
unresolved. New workers receive the extended schema. Strict key/URL/ID checks,
32 KiB setup and 128 KiB source-pack limits still apply.

| Artifact | Added fields / purpose |
| --- | --- |
| `setup.json` | `reference_jobs` (up to 20), `canaries` (up to 40, five/source), optional `existing_sources`, and selected `seed_outcomes` |
| `source-pack.json` | One `reference_associations` record per input example (`reference_job_id`, nullable `source_id`, `reason`); `seed_outcomes` for each employer/official URL seed (`seed`, nullable `source_id`, `reason`); bounded `canaries` |
| `preview-context.json` | Durable `reference_jobs` for calibration, never additional candidates |
| `tracks/T/reference_jobs.json` | `{schema_version: 1, track: T, reference_jobs: [...]}`; survives posting closure |
| `source_state.json` per-source `integration` | `canaries`, `canary_checks`, bounded `canary_history`, `verification`, `quality_level`, existing queue/artifact fields |

A reference has `id`, `url`, optional `title`, `employer`, `relevance`, nullable
`source_id` and `association_reason`. Selection preserves all references,
including examples whose recommended source was not selected, and records that
reason. Supplied canaries remain in the setup decision artifact; only selected
or already configured source IDs enter operational state.

An evidence-registration file can contain:

```json
{
  "reference_jobs": [{
    "id": "interesting_role", "url": "https://careers.example.com/jobs/42",
    "title": "Privacy Engineer", "employer": "Example",
    "relevance": "Hands-on privacy protocol work",
    "source_id": "example", "association_reason": "Official employer board"
  }],
  "canaries": [{
    "id": "posting_42", "source_id": "example", "reference_job_id": "interesting_role",
    "url": "https://careers.example.com/jobs/42", "title": "Privacy Engineer",
    "posting_id": "42", "provenance": "user_supplied", "availability": "live",
    "scope": "in_scope", "checked_on": "2026-11-17", "expires_on": "2026-12-01",
    "evidence_url": "https://careers.example.com/jobs/42",
    "evidence_note": "User independently confirmed the official vacancy is open."
  }]
}
```

Canary provenance is `user_supplied`, `official_page`, `independent_probe`,
`discovery_output` or backward-compatible `legacy`. Availability is `live`,
`expired` or `unknown`; scope is `in_scope`, `out_of_scope` or `unknown` and
refers to intended preferences, so restrictive retrieval cannot excuse a miss.
Confirmed availability requires a dated evidence URL and note. Review deadlines
default to 14 days; they never assert closure. Reference IDs/URLs/source
associations are cross-validated. Evidence files are limited to 64 KiB.

### Verification and evidence lifecycle

The evaluator automatically reads all stored canaries. A current in-scope
canary's absence fails even with plausible, complete results. Posting IDs take
precedence when both sides provide them; otherwise normalized primary/alternate
URLs are compared. Job-defining query parameters are retained; known tracking
parameters and fragments are ignored. Title matching is only allowed when the
canary has no stronger identity.

A same-day explicit observation supplies availability evidence. Older missing,
unknown or stale postings receive a separate bounded official-vacancy check.
HTTP 404/410 or an expired matching JobPosting validity date establishes closure;
a matching current JobPosting with role detail supplies live evidence. Dynamic,
blocked, redirected or ambiguous pages remain inconclusive and can be reviewed
manually. This conservative generic check does not cover all ATSs. Stored
observations are never erased by inconclusive evaluation.

`update_source_canary.py` archives a posting only after independent closure is
confirmed. It then probes official pages before falling back to a discovery
suggestion; every new suggestion requires intended-scope review. A live missing
canary remains a defect. Unknown checks preserve the prior record alongside the
latest observation. Discovery-output/legacy provenance remains weaker even after
availability review. The last 100 archived canary observations are retained;
durable reference jobs are never pruned by rotation.

Evaluation uses the latest dated review, including unknown availability or scope,
while retaining the earlier record as prior evidence. A same-day review is honored;
older unknown observations can be resolved by a fresh independent availability check.

Evaluator `verification` is `unverified`, `inconclusive`, `regression_only`,
`failed` or `independently_verified`. `quality_level` distinguishes `configured`,
`basic_support` and `independently_verified`; verified means a sampled independent
check, never exhaustive coverage. No-canary tracks continue operating normally.
Deterministic track-rule rejections retain up to 100 posting identities for
failure attribution. Enumeration vs search terms/native filters cannot always be
separated from the current artifact; tickets state that uncertainty. Detail
extraction has separate existing quality checks.

Evidence mutations use the existing state lock and atomic replacement. Long
integration runs overlay only their operational result fields; concurrent canary
or cadence changes survive and invalidate a stale verification result. Source
registration locks configuration/reference files, validates before writes and
supports idempotent retries. These files commit individually, not as one database
transaction. Legacy singular `integration.canary` and title/URL fields load as
review-needed evidence; they are migrated lazily when evidence is changed.

## Source integration loop

New sources should be integrated in layers. First choose the best existing `discovery_mode`; then tune source-specific `search_terms` and native `filters` from the user's CV and preferences; then add provider filter support; only then add dedicated provider parsing or enumeration logic. The source integration loop in `scripts/source_integration.py` automates the coding-and-reevaluation part of that process for one source.

Both scaffolding and existing-track registration queue sources in `source_state.json`. The first setup digest completes before expensive verification. `start_source_integration.py` starts bounded background work through `integrate_next_source.py`; explicit maintenance can queue affected sources through `curate_sources.py queue`. The same discovery/evaluator/config-tuning path handles all sources, including those reporting complete execution. Available, in-scope canaries must be found. Inconclusive availability defers integration, and track-rule changes require preference review. This queue is never drained by scheduled track runs.

`scripts/source_repair.py` is the shared boundary between an evaluator ticket and
a source change. `propose_source_config(source, strategy, values, track_terms=...,
supported_modes=...)` returns a detached canonical source record, returns
`None` for a no-op, or raises `SourceConfigError` on invalid or unsupported
values. Values use `source_url` with optional `discovery_mode`, `search_terms`
with append or override semantics, or concrete native `filters`. Append
preserves the source's term mode and prior terms. For mode changes, callers
supply the current registry's mode names.

`decide_repair(source, evaluation, track_terms=..., supported_modes=...,
reviewed_values=...)` returns a `RepairDecision` with a kind, explanatory note,
and optional proposed source. The kinds are `config`, `review`, `provider`,
and `insufficient`. A concrete evaluator suggestion may yield a record for
review. A configuration action requires concrete values reviewed for the current
workflow. Only the queue supplies its queued term or filter values. Inferred
official URLs, missing values, unsupported filters, and match-rule changes go
to review. Provider routing requires a check that shows a defect in emitted
postings or a specific evaluator-recognized reviewer defect supported by
reviewable coverage. Execution failures, empty results, missing canaries and
volume checks on their own do not establish the cause. Both functions operate on the supplied data without writing
configuration or evidence. The caller owns scope checks, verification and writes.

The queue writes an actionable proposal under its existing source lock, renders
the source list, then rediscovers and reevaluates. It applies at most one proposal
per attempt. If it invokes `source_integration.py` for provider work, the child
checks each new evaluator result before launching a coder and scopes the prompt
to the provider. The queue records the child's latest ticket if it needs review.
Direct invocations keep their existing integration workflow.

The reviewer role lives **inside each re-eval cycle**, not as a separate step between attempts. `scripts/eval_source_quality.py` runs a deterministic validator (`source_quality.validate_source_coverage`) and an LLM reviewer (`source_quality.review_source_with_llm`) over the discovery output; if defects remain, the eval emits an `integration_ticket` with a next action such as `config_terms_override`, `config_terms_append`, `config_native_filters`, `provider_filter_support`, or `dedicated_provider_logic`.

```mermaid
sequenceDiagram
  autonumber
  participant Dev as Developer
  participant Integrate as source_integration.py
  participant Eval as eval_source_quality.py<br/>(deterministic + LLM reviewer)
  participant Disc as discover_jobs.py
  participant Coder as Coder agent (claude/codex/gemini)<br/>uses coding skill

  Dev->>Integrate: source_integration.py --track <slug> --source "<Name>" --today <date> --canary-title "..."
  loop until pass / blocked / retry_limit
    Integrate->>Eval: evaluate latest discovery artifact
    Eval-->>Integrate: eval JSON + final_status (+ integration_ticket if integration_needed)
    alt final_status == pass
      Integrate-->>Dev: exit pass
    else final_status == blocked
      Integrate-->>Dev: exit blocked
    else integration_needed and attempts < max
      Integrate->>Coder: prompt built from integration_ticket<br/>(failure_mode, target_outcome, suggested_strategy, likely_file)
      Coder-->>Integrate: edits in working tree
      Integrate->>Disc: rediscover the source
      Disc-->>Integrate: fresh discovery artifact
    else attempts >= max
      Integrate-->>Dev: exit retry_limit
    end
  end
```

### Interactive maintenance

The [curation skill](../.agents/skills/existing-source-curation/SKILL.md#interactive-maintenance)
interprets scope and consent. The [maintenance commands](source-health.md#recheck-one-site)
in `source_integration.py` run before manual integration or coder selection.
They select an exact configured ID, accepting the health view's opaque ID
when unambiguous. The site name must resolve uniquely for discovery and
evaluation. No queue entry is required. A supplied episode must still be
open in the ledger and in an in-memory assessment of current observations
against the configured subscription, provider, board and retrieval scope.

Each check and each approved attempt has its own private directory under
`artifacts/maintenance/<track>/<run-id>/`. The version 1 `summary.json`
records the action, target, time, scope, attempted terms, counts, evidence
references, decision, proposed changes and outcome as available.
`request.json` records start order and target independently of the mutable
summary. A damaged summary cannot restore an older approval.
`inputs.json` holds the selected settings, relevant canary records and
checks, applicable rules, preference fingerprints and health context.
The isolated track files contain only retrieval inputs and canary evidence.
`history` reads summaries for the current scope or a matching applied scope,
optionally restricted to one episode. Interrupted runs stay visible.

`maintenance_evidence.py` runs the existing discovery runner and quality
evaluator in one bounded subprocess. Explicit configuration and rule loaders
read the staged track. Both steps share a request policy, a deadline, and
the usual durable HTTP origin timings. The evaluator's bounded vacancy
probes preserve final URL and HTTP status. Staged verification rechecks live
canaries even when confirmed earlier that day. Both the final vacancy URL
and structured posting URL must match the original normalized identity.
Verification needs a single matching JobPosting with role detail. A closure
notice can contradict retained structured data. Role text alone leaves
availability unconfirmed. Ordinary checks use a sample reviewer only
on explicit request. Provider repair has its own authorized review budget. The coordinator stops the worker process group
on timeout or cancellation. The worker produces `discovery.json`,
`evaluation.json` and `worker.log`. The coordinator validates identities,
inputs, freshness, counts, canaries, ticket and exit status, including
nonzero evaluator exits with useful evidence.

Checks call `decide_repair` without reviewed values. An approval digest
identifies the exact check, inputs, evidence and proposed diff. The user
authorizes it in conversation. Application rederives that proposal with
the reviewed values, claims the check once and stages one new attempt.
The latest check by start time supersedes older proposals. Verification
requires a complete nonempty independently verified sample, all effective
terms, continued evidence for live canaries and retention of previous jobs
and their usable descriptions. A term addition must recover an independent
missing posting matched by a new term. A board correction needs independent
evidence under the reviewed listing root and must remove the domain mismatch
while retaining affected postings. Lower volume and uncertain scope changes
go to preference review.

The coordinator takes the source, state, rule and health locks for input
validation and again for commit. Network work runs between these sections.
After rechecking both evidence sets and current scope it overlays only the
approved fields on the latest raw source record. The atomic replacement of
`sources.json` is the commit point. Rendering `sources.md` and rebuilding
health views can fail separately. A scope change can supersede an episode.
Maintenance never records an observation, updates cadence or seen jobs,
ranks or delivers. Only a separate provider authorization can start coding.

### Local provider repair

[Interactive site maintenance](source-health.md#automatic-local-repair) separates
permission to **attempt** a repair from permission to **activate** a particular
verified change. The curation conversation handles informed consent. Digests
pin versions of local evidence and code. Neither a ticket nor an agent message
grants permission. Scheduled discovery never dispatches a repair.

#### Evidence and scope

The maintenance worker records the raw registered adapter output before track
filtering and common enrichment. It observes successful HTTP calls through
`discover.http`, preserving the ordinary pacing policy. A usable replay needs
the complete sequence within 64 calls and 4 MiB of serialized response data.
Request keys include method, URL, headers, body and decoding mode. Headers and
POST bodies contribute only to the fingerprint. Browser-only navigation or
uncaptured responses cannot establish a passing replay.

`provider_repair.py` uses the evaluator and `source_repair.decide_repair`.
A proposal requires a specific defect with an independently testable outcome.

- An omitted posting needs an independent live in-scope canary matching
  existing terms, without ambiguous rules or native filters. The check can
  offer conditional investigation even when an acquired response failed to
  parse. Before coding, independent observations must confirm the vacancy's
  identity in both the approved and freshly reproduced listing samples.
  A missing canary or failed acquisition alone cannot establish the cause.
- A description needs demonstrated missing duties or qualifications. The
  evaluator and corroboration use the same paced vacancy response. The final
  URL, one current structured JobPosting, title and original Unicode span of
  the omitted section must agree. A closure notice or conflicting posting ID
  stops verification. Known IDs persist across the check, retries and fresh
  probes even if later samples omit them.

`repair-provider` consumes the latest same-day check's `provider_approval`
under the same single-use claim as configuration repair. The check binds
the source, episode, input snapshot, evidence, provider file, CLI selection
and budget. The coordinator revalidates the original authorization and freshly
reproduces the defect before each dispatch. The approval includes both model
selections and budgets. No coding starts after an inconclusive investigation.

#### Trusted local development

Manual integration and repair share the coding command, model policy,
structured handoff, `CodingLoop` watchdog, failure classification and
postmortems. Maintenance has a separate prompt and a maximum of two CLI
invocations, each limited to 600 seconds with a 90-second idle timeout.
A failed focused test, failed contract or remaining eligible omission can
lead to one retry using the previous change and verification feedback.
Handoffs, timeouts, unauthorized paths, changing scope or inconclusive
acquisition stop the attempt. The queue retains its own configuration,
selection and evaluation workflow.

`repair_workspace.py` makes a temporary copy of development files without
a Git directory or push remote. It supplies effective search terms, target
identities and bounded excerpts from the selected site. Track files, settings,
private history, profile, logs and delivery secrets are excluded. Site data,
CLI messages and generated tests are untrusted evidence. The configured
Codex, Claude or Gemini CLI keeps its login and normal coding permissions.
Codex uses workspace-write with the Git repository check disabled for this
copy. Claude uses the configured tools and permission mode. Gemini honors
the configured approval and sandbox settings, including the integration
defaults of automatic approval and no sandbox.

This assumes a trusted local developer, CLI, plugins, Python environment
and generated code. The workspace prevents accidental edits through ordinary
relative paths. It is **not an OS security boundary**. Local commands and
generated Python can access resources permitted by the account, including
credentials and network services. No container or separate API account is
required. Review the diff before installation. Jobwatch neither configures
a publication destination nor commits, pushes or opens a PR.

#### Independent verification and activation

The coordinator compares the workspace with its starting files and accepts
only the registered provider module and a new self-contained pytest. Links,
changed contracts and unrelated edits stop the repair. Verification uses
separate clean copies populated from the installation snapshot. Generated
tests run separately from trusted contracts and discovery.

1. The focused regression must fail on an assertion against the original
   implementation and pass against the proposed one with the same test cases.
   Existing registry, transport and pacing contracts and the capability suites
   declared for the affected modes run with the candidate module.
2. Fresh targeted discovery checks the loaded provider path, bytes and
   registrations, then reevaluates with current vacancy probes. Each worker
   has the usual discovery budget capped at 1,800 seconds and a 40-request
   evaluator budget. Verification compares both raw and enriched results.
3. Independent replay requires every target to fail on the original raw
   adapter and pass on the patch. Original responses take precedence.
   Additional detail or pagination reads use the newly captured responses.
   Replays reject missing requests, unreported interruptions and loss of
   existing jobs, matches or usable role text. The sample must preserve
   retrieval scope, enumeration and known positives. Each candidate must
   report matches from the effective terms.

#### Independent listing investigation

A description-only repair can use deterministic evidence when acquisition
is identical and the original and revised samples agree in all respects
except the affected descriptions. Any missing posting or broader observed
change requires an independent inventory, even after complete execution.
The original evaluator and all deterministic checks retain veto power.

`repair_review.py` uses the existing reviewer CLI selection and login. Each
call starts in a fresh temporary directory. The reviewer receives terms,
the board and complete bounded responses. The coding conversation, program,
provider results and track files stay out of its input. Codex uses ephemeral
read-only mode with shell and search disabled. Claude gets no tools or MCP
servers. Gemini requires a [deny-all tool policy](https://geminicli.com/docs/reference/policy-engine/)
and stops if system policy could prevent enforcement. These restrictions
depend on the trusted local CLI. No fallback to a more permissive command.

The reviewer can request the official board or cited same-origin links,
including API, vacancy and pagination URLs. A citation points to an explicit
URL value in JSON or the href of an indexed anchor. Jobwatch owns GETs through
the shared request policy and origin store. Redirects, denied reads and
oversized evidence stop investigation. Earlier responses, including public
API results, are reused without resending request headers or POST bodies.
The repair shares a ceiling of four 120-second calls (96,000 input bytes
and 48,000 output bytes each) and six extra GETs across both coding attempts.

The reviewer identifies a whole JSON collection or indexed HTML links and
cites title, URL, ID, searchable fields, role excerpts and continuations.
Jobwatch resolves those references within each entry, requires an accounting
of every index or key, computes matches on cited fields and checks actual
continuation reads. An independent GET never substitutes for provider traffic.
It compares the resulting expected identities against fresh raw, enriched
and frozen results. A duty cited in a listing must survive raw replay. Text
available only on a separate vacancy page can arrive through enrichment.
When a validated duty is the sole term match and the provider missed that
vacancy, the applicability of detail matching is uncertain. Stop without
asking the coding agent to expand retrieval scope.
Changed responses require fresh observations. A model
can still overlook a collection, field or continuation. The conclusion
applies only to this sample.

Private `review.json` holds the evidence, observations and reviewer replies.
The coordinator records `pass`, `fail` or `inconclusive` separately from
execution and installation. Only pass can stage. A grounded omission can
guide a retry. Ambiguous evidence, budget exhaustion or a blocked reviewer
ends the repair without staging.

The private repair summary records per-attempt evidence, the original
problem, unresolved targets, proposed bytes and diff, test, other configured
sources sharing the provider, limitations and a distinct `activation_approval`.
It can explain an unsuccessful or inconclusive attempt without any new calls.
A staged patch leaves the installation unchanged.

`activate-provider` uses the repair run ID and this second digest. Under
the input locks and a cross-track provider lock, it checks the latest
same-day evidence, scope, shared impact, verification dependencies,
staged files and current original bytes. It spends a separate claim and
atomically replaces just the provider, preserving file permissions.
It requires no CLI or network. A subsequent discovery uses the new module.
Other editors do not honor advisory locks, so avoid editing during the
final replacement. History links activation to the repair and compares
current bytes even after interruption. These private artifacts are unsuitable
for publication. Neither action updates subscriptions or incident recovery.

### Source integration artifacts

Manual integration loop output lands under `artifacts/evals/<track>/<source_slug>/`:

- `<date>.json` — eval result with embedded `integration_ticket` (the canonical input to the next coder attempt)
- `<date>.source_integration_loop.json` — summary of the entire loop (phases, attempts, final status)
- `<date>.discovery.json` — fresh discovery artifact captured after a coder attempt
- `<date>.attempt<N>.coder.stdout.jsonl` / `.stderr.log` / `.last_message.txt` — per-attempt coder logs
- `<date>.attempt<N>.postmortem.json` — failure analysis written after a blocked attempt; fed back into the next attempt's prompt as prior context

When an integration lands a working fix, push the branch from your fork and open a PR per [`CONTRIBUTING.md`](../CONTRIBUTING.md) — the loop ends at the working-tree fix; upstreaming is the standard fork-and-PR flow.

## Where to read next

- [`AGENTS.md`](../AGENTS.md) — mode routing rules.
- [`README.md`](../README.md) — user-facing setup, manual runs, scheduling, delivery.
- [`shared/discovery_modes.md`](../shared/discovery_modes.md) — auto-generated catalog of every supported provider.
- [`docs/contributing/adding-sources.md`](./contributing/adding-sources.md) — how to add a new discovery source.
- [`CONTRIBUTING.md`](../CONTRIBUTING.md) — fork-and-PR workflow for code or doc contributions.
- Per-skill instructions live under `.agents/skills/<skill>/SKILL.md` (canonical) and mirror to `.claude/skills/<skill>/SKILL.md` via `bash scripts/sync_claude_skills.sh`.
