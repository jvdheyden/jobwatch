# Scheduled review decisions

When the runner prepares `artifacts/reviews/<track>/<run-id>.json` and calls
an agent, the agent writes one JSON object alongside it as
`<run-id>.decisions.json`. The runner supplies the exact path and run ID in
the prompt. The contract applies to scheduled review decisions. The
[public digest schema](../shared/digest_schema.md) applies to the assembled
daily digest.

## Required fields

| Field | Value |
| --- | --- |
| `schema_version` | Integer `1` |
| `run_id` | Exact run ID from the prepared input |
| `batches` | Array of source acknowledgments, possibly empty |
| `executive_summary` | Non-empty summary of this attempt |
| `top_matches` | Array of newly reportable strongest roles, strongest first |
| `other_new_roles` | Array of newly reportable other roles, strongest first |

Both ranked arrays may be empty. Include `candidate_id`, `fit_score` and
`recommendation` in each ranked row. Scores are numbers from 1 through 10 or
`null` for genuinely unknown fit. Recommendations are `apply_now`, `watch`,
or `skip`. Top matches require `why_match` and may include `concerns`, both
arrays of non-empty strings. They may also supply `team_or_domain`,
`posted_date` or `updated_date` as non-empty strings when supported by the
evidence and missing from the input. Other roles require a non-empty
`short_note`.

When posting evidence warrants correcting a top match's work arrangement,
include `remote_override` with `value` set to `remote`, `hybrid`, `on-site`,
or `unknown`, and a non-empty `evidence` string quoting or summarizing the
relevant posting text. Use `unknown` when the evidence calls the reported
arrangement into question and the correct one is unclear. The digest shows
the replacement value and records the evidence under concerns.

## Batches

Each batch includes exactly one prepared `source_id` and a boolean
`complete`. Use a source at most once.

- A complete batch acknowledges all queued candidates except those in the
  optional `deferred` ID array. Omit `reviewed`.
- A partial batch acknowledges only the candidates in its optional
  `reviewed` and `deferred` ID arrays. The arrays must be disjoint.
- A partial batch may use `"defer_all": true` without either ID array if
  every queued description for that source was inspected and found unusable.
  The runner expands it into exact IDs in the receipt.
- Omitted batches and untouched candidates receive no acknowledgment. Reviewed
  candidates include those that were rejected or previously reported.
- Ranked and explicitly filtered rows must refer to reviewed candidates. Use
  each candidate ID at most once across the role arrays. Run-local IDs can
  appear in this attempt's decisions. Only stable IDs enter review history.

## Optional fields

- `recommended_actions` and `notes_for_next_run` are arrays of non-empty strings.
- `filtered_roles` is an array of rows with `candidate_id` and a non-empty
  `reason_filtered_out`.
- `source_observations` is an array of rows with `source_id` and `limitations`
  as an array of non-empty strings. Use each source at most once. Put
  source-specific audit findings here, including the `Search-quality observation:`
  prefix where applicable. These findings extend the source's coverage notes.

The runner rejects duplicate JSON keys at every level, extra fields, copied
listing metadata, and invalid references. Python takes listing and coverage
fields from the prepared input and applies any supported work arrangement
correction. It stages a receipt and any digest draft. A valid same-day digest gets
an update only when a ranked array contains a new role. Commit validates the
staged artifacts and checks for conflicts before recording acknowledgments.
