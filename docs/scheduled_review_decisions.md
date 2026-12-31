# Scheduled review decisions

When the runner prepares `artifacts/reviews/<track>/<run-id>.json` and calls
an agent, the agent writes one JSON object alongside it as
`<run-id>.decisions.json`. The runner supplies the exact path and run ID in
the prompt. This contract applies to prepared reviews in both manual and
scheduled track runs. The [public digest schema](../shared/digest_schema.md)
applies to the assembled daily digest and to agent output in discovery fallback.

## Prepared input order

`review_order` lists queued candidate IDs in one order across the track. Look
up their bodies under `sources[].candidates` and review them in this order.
Every queued ID appears once. Within a group, source and candidate order
are preserved. An empty queue has an empty list. Audit the coverage of all
sources, including those with no queued candidates.

Each queued candidate has a `review_reason` that identifies its group.

| Priority | Reason | Meaning |
| --- | --- | --- |
| First | `new` | No reusable reviewed or deferred history, including run-scoped IDs |
| Second | `deferred_evidence_changed` | Evidence changed since the candidate was deferred |
| Third | `reviewed_evidence_changed` | Evidence changed since the candidate was reviewed |
| Fourth | `criteria_only` | Criteria changed while evidence stayed the same |

If evidence and criteria both changed, use the evidence change group. Evidence
changes can include edits to a title or location and provide no assurance of
better evidence. The `new` reason describes acknowledgment history and makes
no claim about posting age. Priority controls assessment order. Fit determines
scores, recommendations and rankings.

Continue through the full queue when possible. Combine work across slices into
one batch per attempted source. If priority groups remain unfinished, identify
them in the existing summary or observations and leave untouched IDs
unacknowledged. The order and reasons belong to the prepared input. Decisions
and review history retain their existing fields. Older prepared inputs can
omit the order and reasons.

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
evidence and missing from the input. The four keys in Other roles are
`candidate_id`, `fit_score`, `recommendation` and `short_note`. The
`short_note` must be a non-empty string.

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
  The only ID lists are `reviewed` and `deferred`. Omit `inspected`.
- Ranked and explicitly filtered rows must refer to reviewed candidates. Use
  each candidate ID at most once across the role arrays. Run-local IDs can
  appear in this attempt's decisions. Only stable IDs enter review history.

## Optional fields

- `recommended_actions` and `notes_for_next_run` are arrays of non-empty strings.
- `filtered_roles` is an array of rows with `candidate_id` and a non-empty
  `reason_filtered_out`. Use it for useful near misses and required audit explanations.
- `source_observations` is an array of rows with `source_id` and `limitations`
  as an array of non-empty strings. Use each source at most once. Include
  additional findings such as evidence gaps and required source audit findings.
  Retain the `Search-quality observation:` prefix where applicable. Python
  supplies source coverage, deferrals and untouched candidates automatically.

## Example

The IDs and evidence here are synthetic. Replace them with values from the
current prepared review. In this example, the board also has a candidate that
was left untouched, and the archive has one unusable listing.

```json
{
  "schema_version": 1,
  "run_id": "example-run",
  "batches": [
    {"source_id":"lab","complete":true},
    {"source_id":"board","complete":false,"reviewed":["c_b"],"deferred":["c_c"]},
    {"source_id":"archive","complete":false,"defer_all":true}
  ],
  "executive_summary": "Two new roles merit review. The board review is incomplete.",
  "top_matches": [
    {"candidate_id":"c_a","fit_score":8,"recommendation":"watch",
     "why_match":["Relevant systems work."],
     "remote_override":{"value":"hybrid","evidence":"Two office days per week."}}
  ],
  "other_new_roles": [
    {"candidate_id":"c_b","fit_score":6,"recommendation":"watch","short_note":"Adjacent role."}
  ]
}
```

## Checking and publishing

After writing the decisions, run the supplied `check-decisions` command from
the repository root. The prompt includes the resolved Python interpreter,
track, date, run ID and original prepared-review fingerprint. The check runs
assembly validation without staging files or changing state. On a correctable
format error, make one correction and check again in the same session.
Preserve judgments, posting evidence and candidate acknowledgments. Stop and
report unresolved errors or changed inputs.

The runner rejects duplicate JSON keys at every level, extra fields, copied
listing metadata, and invalid references. Python takes listing and coverage
fields from the prepared input and applies any supported work arrangement
correction. After the agent succeeds, the runner independently validates the
decision file and stages a receipt and any digest draft. A valid same-day digest gets
an update only when a ranked array contains a new role. Commit validates the
staged artifacts and checks for conflicts before recording acknowledgments.
