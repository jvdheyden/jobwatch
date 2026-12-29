---
name: find-jobs
description: Extract and filter plausible candidate roles from discovery artifacts, deduplicate against seen_jobs.json, and return a short high-signal candidate list with coverage notes. Use this skill for extraction and filtering, not for final ranking.
---

# Skill: Find Jobs

Use this skill to search sources and extract plausible candidate roles.

This skill is for discovery and extraction, not final ranking.

## Input

Use the candidate evidence, source scope, fit preferences and reporting history supplied by the caller. In track runs, the runner specifies the discovery input and when live fallback is allowed. A prepared review includes source coverage, original match counts and `review_counts` for queued, previously reviewed (`skipped`) and previously deferred candidates.

Review unseen candidates in manageable batches by source or stable slices.
After deduplication and explicit hard exclusions, read each candidate's description
before deciding fit. Track which batches remain and report incomplete review.

## Execution coverage

Use `tracks/<track>/sources.json` as the source of truth for configured retrieval, not generated `sources.md` prose or terms inferred from preferences, track instructions, or the CV. Resolve each source's effective terms as discovery does:

- Without source `search_terms`, use `track_terms`.
- With `search_terms.mode: append`, combine `track_terms` and the source's terms.
- With `search_terms.mode: override`, use only the source's terms.
- Trim whitespace and deduplicate case-insensitively, preserving the first spelling and order.

Compare the work reported for each due source with its configuration and provider strategy, including native filters and limitations. A provider may enumerate a feed and filter locally; `search_terms_tried` does not necessarily mean separate remote queries. An intentionally empty term list for a provider that does not apply terms is not a missing field. If the strategy is unclear, report uncertainty rather than inventing evidence of execution.

Preserve genuine partial or failed execution and identify any missing configured work. Zero matches for one or all applied terms can still be complete. A source override does not have to apply the global terms it replaces. A source not due this run is not an execution gap.

Keep candidate-review limitations explicit too: name unreviewed candidates or missing descriptions that prevent admission, even when deterministic retrieval completed. Do not describe the whole review as finished just because the scraper finished.

When reviewing a prepared queue, distinguish reviewed, deferred and untouched IDs. Reviewed includes roles rejected on evidence or already reported. Defer an ID only after inspecting its description and finding it unusable. Account for every queued ID before treating the batch as complete, even when there are no new roles.

## Search-quality observations

Separately compare the effective retrieval configuration with requested role families and domains in the current preferences and track instructions. Report only concrete, plausible gaps: name the requirement, the restrictive terms or filters, and the kind of role that may be excluded. Keyword absence alone is insufficient; consider broader terms, source-specific vocabulary, and whether the preference is a ranking signal or an exclusion rather than a retrieval target. If instructions conflict with preferences, report that conflict instead of assuming a new retrieval requirement.

Put an observation in the affected source's existing coverage limitations, prefixed `Search-quality observation:`. Preserve the reported execution limitations as well. Do not downgrade otherwise complete execution solely for a search-quality concern. Say a role *may* be missed unless an actual omission is evidenced; zero results alone do not prove a gap.

Example: `Search-quality observation: Preferences include privacy engineering, but this source retrieves only "cryptography". Privacy roles without that term may be missed. Request retrieval reconciliation for this track.`

Do not edit preferences or retrieval configuration, invoke maintenance or a maintenance subagent, or rerun discovery to investigate these observations during a normal run. Maintenance is user-triggered through `existing-source-curation`; observations are advisory and cannot guarantee recall.

## Extraction

For each plausible role in the artifact, extract:

- employer
- title
- direct job URL
- source URL
- location
- remote / hybrid / onsite status
- posted date, if visible
- short summary of responsibilities
- short summary of requirements
- notes on uncertainty or missing data

Each candidate in the discovery artifact carries a `description` field with the
fetched JD body, bounded to a shared character budget; `description_truncated`
marks bodies that were cut. Base the responsibilities and requirements
summaries on that field. The `notes` field is enumeration/diagnostic metadata;
do not treat it as the JD body.

If `description` is empty, missing, or unusable (for example, only scripts or
page navigation), record the evidence gap. Treat fit
as unknown, not poor, and do not guess responsibilities from the title. If the
gap prevents admission, identify the candidate and missing evidence in coverage
notes rather than silently dropping it.

If a fact is not visible, write `unknown`.

Do not invent details.

## Inclusion rule

Evaluate these questions separately for every candidate, using the active track's preferences as the source of truth:

1. Does the title or the described work plausibly belong to a role family requested by the track?
2. Does the posting satisfy the track's stated domain or keyword requirements?
3. Does a hard constraint or red flag require exclusion?

Include a role only when the combined answers make it a plausible match for the current track. A domain mention alone does not establish role-family fit, and a role-title match alone does not satisfy a required domain constraint. Hard constraints and red flags override otherwise positive evidence.

Use titles and listing snippets only for discovery priority. Do not use a title
keyword allowlist or regex to discard candidates before reading their
descriptions. A missing title keyword is not a rejection reason; assess the
described work against the track's preferences, including equivalent wording.

Exclude generic or weakly related roles after reviewing the evidence. When in doubt, exclude the role from reporting and record any evidence gap that prevented a judgment.

## Deduplication

Use the supplied reporting history to avoid repeats, including the track's `seen_jobs.json` in a track run.

Deduplicate twice:
- when collecting candidate URLs from listings and search results
- again before final output against reporting history

Treat roles as duplicates if the employer and substantially the same title already appear, even if the link or posting date changed. If it is unclear whether a role is new or a repost, treat it as already seen.

## Output

Pass plausible candidates and their available evidence to ranking. Keep the candidate list short and record exclusions, uncertainty and coverage as required by the caller, including in an isolated evaluation. For source audits, record status, listing pages scanned, search terms tried, result pages scanned, direct job pages opened and limitations. Record failed access or parsing as failed. Use partial when required coverage evidence is missing.

<!-- GENERATED FILE: source of truth is .agents/skills/find-jobs/SKILL.md -->
<!-- Do not edit here directly. After changing the source, resync mirrored skills. -->
