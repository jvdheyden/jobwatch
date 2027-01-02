# Source health

Source health summarizes repeated discovery checks for each configured source
in a track. It helps distinguish temporary failures from gaps worth investigating.
A healthy check confirms execution of the configured search. It cannot establish
that the search finds every relevant posting.

## Local history and replay

Normal runs update `artifacts/source-health/current/<track>.json` under
`JOB_AGENT_ROOT` after recording discovery. A later review failure leaves
that evidence available. Finalizing a review adds counts for the matching
attempt without counting another check. Assessments are advisory. They leave
discovery, scheduling, review, ranking and source configuration unchanged.

To include saved discovery history for a track named `example`, run

```bash
./.venv/bin/python scripts/source_health.py backfill --track example
./.venv/bin/python scripts/source_health.py rebuild --track example
```

Backfill imports dated discovery snapshots. Rebuild regenerates the current
assessment as of today. Repeating these steps with the same inputs preserves
the same history. Older snapshots may lack earlier attempts, reliable retrieval
settings or description diagnostics.

To simulate a date range without changing files or sending notifications, run

```bash
./.venv/bin/python scripts/source_health.py replay --track example \
  --since 2026-01-01 --as-of 2026-03-31 --compare
```

Omit `--track` to replay across tracks or `--as-of` to end today. Replay reads
recorded observations, including earlier context for streaks. Output is keyed by
track. Each summary counts independent source checks in the inclusive window,
superseded same-day attempts, checks with unverified settings, transitions and
suppressed updates. A suppressed update is another check during an open incident
without a new alert or confirmed recovery.

Each change records its triggering date and run. `detected_after_days` measures
calendar days from the first contributing check to detection of the reported
problem. Worsening uses the new trigger's own timing. `recovered_after_days`
measures days from the first detection in the episode to confirmed recovery.
`--compare` adds a second simulation requiring one extra qualifying check for
each escalation threshold. Recovery requirements stay fixed. Compare how often
problems surface, which disappear and how long detection takes. Check examples
against the original board before changing policy. Replay cannot reconstruct
overwritten attempts or establish actual delivery.

## Reports and follow-up

After an assessment, the **Job site status** report at `tracks/<track>/source_health.md` lists that track's
sources and next steps. For a persistent issue, inspect the last checks for
the affected source. For example, to review source ID `careers` on track
`example`, run

```bash
./.venv/bin/python scripts/source_health.py report --track example --unhealthy
./.venv/bin/python scripts/source_health.py inspect --track example --source careers
```

The local operator overview in `artifacts/source-health/overview.md` and
`overview.json` spans configured tracks. Treat it as private to the operator.
Run `report --unhealthy` without a track to focus on active problems and
stale evidence across tracks. Shared board signals can guide investigation.
Check the source and retrieval scope before attributing a problem to a provider.

Reports are replaceable views. Rebuild the affected track after an interrupted
publication. The overview lock coordinates writers and each file is replaced
atomically. The set of files can briefly reflect different generations.

## Ask about a job site update

Mention the site as it appears in the digest or continue from the issue you've
been discussing. For example, ask “What's going on with IBM?” or “Why are so
many IBM listings missing descriptions?” Jobwatch can explain whether the last
saved search finished, how many of the listings it found were missing details,
and what the saved checks suggest about the cause. The answer uses local
evidence. If several tracks or boards match, name the one you mean.

Say “Snooze IBM for two weeks”, “I've seen this issue”, or “Resume notifications
for IBM”. Jobwatch applies the choice to the current issue in the selected track
and confirms the exact date for a snooze. A request about an older issue stays
with that episode, even if a new problem has since appeared.

## Background site checks

“Check three sites in the background” starts one local worker after the
first preview or an existing-track change. You can keep setting up delivery
or close chat. Keep your machine running. Ask “How did those checks go?”
to read the saved results. A scheduled run never takes over.

```bash
./.venv/bin/python scripts/start_source_integration.py --track T --limit 3 --dry-run
./.venv/bin/python scripts/start_source_integration.py --track T --limit 3
./.venv/bin/python scripts/start_source_integration.py --track T --results
./.venv/bin/python scripts/start_source_integration.py --track T --results decisions
./.venv/bin/python scripts/start_source_integration.py --track T --results BATCH
./.venv/bin/python scripts/start_source_integration.py --track T --status BATCH
./.venv/bin/python scripts/start_source_integration.py --track T --cancel BATCH
./.venv/bin/python scripts/start_source_integration.py --track T --resume BATCH
```

The default is one eligible site in priority order. Use `--all-eligible`
or `--source ID` for a named check. `--force` permits same-day retries.
Use the [manual check](#recheck-one-site) to deliberately replace a pending
decision. The launcher reports `empty` if nothing can start, and exits
nonzero on invalid input or startup failure. A running batch ID confirms
startup only. The output includes private per-site logs under
`logs/source-integration/T/`. Find earlier IDs in `jobs.jsonl` one level up.

**Reading status.** Each item links to its maintenance run. Check the
execution and description counts, evaluation and observed quality separately.
A completed investigation can reveal a problem. Look for `decision_pending`,
errors and `current` before using a result. A successful candidate remains
private until separate activation. After a provider change, request a fresh
batch against the installed code before claiming improved quality. No
maintenance action confirms incident recovery.

**Finding results later.** Ask “How did those checks go?” for the latest
background batch or “Which sites need me?” for outstanding proposals across
batches. These use `--results` and `--results decisions`. Supply a complete
batch ID to revisit older work. Use `--status BATCH` for private operational
details and batches created before result reporting was available.
Reading results leaves the queue, reminders and digest notices alone.

The date describes the work. A check that passed without an independent
example provides basic support. Even an independently verified sample
cannot establish complete coverage. A staged patch still needs separate
approval to install. If the installed code matches a patch, check the site
again to assess that version. A proposal from a previous day has expired.
Newer checks, attempts or changed settings and monitoring evidence can
also invalidate a proposal. Ask to inspect the site or authorize a fresh
check before deciding what to do.

**Scheduled results.** The next scheduled digest with a validated review
includes batches completed by the start of Markdown rendering. Later
finishes wait for the following scheduled digest. This works even when
there are no new jobs. The section groups overlapping work by site and
dates it. A finished batch can include failed checks. **Job site updates**
still owns incident warnings and recovery notices.

The daily Markdown keeps one results section through same-day rerenders.
Logseq mirrors that page. Email and Telegram each include a summary once
on confirmed delivery. A skipped or rejected summary can accompany a later
scheduled delivery to the same channel. A newly added channel gets no
backlog. With a partial send, connection loss after dispatch or interrupted
acknowledgment, delivery may be uncertain. Jobwatch avoids sending those
results again automatically. You can still read them locally or in chat.
Manual runs, previews and fallback digests never take new results from
the next scheduled report.

**Costs and consent.** The default check fetches pages and uses no models.
Only after reviewing the targets, configured reviewer and cost, add
`--reviewer force` to allow up to one sample review per selected site.
This can send search settings, posting samples and canary evidence to the
configured CLI. Preview the paid selection and limits first. After consent
repeat the options with the returned `confirm` fingerprint. Changes to
the selection, inputs, reviewer or limits require a new preview. A blocked
reviewer provides no independent assurance.

```bash
./.venv/bin/python scripts/start_source_integration.py --track T --limit 3 --reviewer force --dry-run
./.venv/bin/python scripts/start_source_integration.py --track T --limit 3 --reviewer force --confirm HASH
```

For each exact change approved after inspecting [the check](#recheck-one-site)
or [provider diagnosis](#automatic-local-repair), use a separate action batch.
Supply the matching check's `approval` for settings or `provider_approval`
for repair. Repeat action options for different sites only.

```bash
./.venv/bin/python scripts/start_source_integration.py --track T --apply-config S CHECK DIGEST
./.venv/bin/python scripts/start_source_integration.py --track T --repair-provider S CHECK DIGEST
```

Each repair allows two coding calls, four independent reviews and six extra
reviewer GETs across both attempts. Ordinary acquisition has separate pacing
and request limits. Lower the aggregate limits with `--max-model-calls N`
and `--max-review-gets N`. Reservations count even on interruption.
A smaller cap can leave verification inconclusive. Activation always uses
the separate manual command and the staged patch's own approval.

**Recovery.** Cancellation asks the owner to stop its workers and remaining
items. An interrupted or uncertain write needs inspection in maintenance
history. Compare current settings or provider bytes and report the recorded
outcome separately. Resume only unstarted, unchanged sites on the same local
day. Spent approvals and linked attempts stay spent. For paid or consequential
work, inspect current status and remaining limits first, then repeat the
remaining action options or `--reviewer force` with `--resume BATCH --confirm HASH`,
using the displayed `confirm` value. This pins what you reviewed. It cannot
renew permission, increase a limit or reactivate an expired check. For stale
work or exhausted budgets, review the outcome before authorizing a new check.

## Recheck one site

“Check IBM again now” starts a fresh search of that site, even when it was
already integrated or is not due. “Can you find out whether this is a
configuration problem?” also requests a fresh diagnosis. Jobwatch may fetch
posting details and check whether known jobs are still available. This uses
the normal request limits. A temporary block can leave the question open.

Ask “What would you change?” to see the proposed change, what it might miss
or add, and how Jobwatch could test it. This uses saved evidence. After
reviewing the proposal, say “Apply the proposed configuration fix” to authorize
one test and a local change if it passes. Jobwatch rechecks known postings
even if they were confirmed earlier today. A closed vacancy or a redirect
to a different listing cannot verify a repair. Sites without a matching
structured vacancy record may need manual review. Confirm the exact official board
before switching URLs. Search terms can be added when a known job is missing.
Narrowing the search, changing preferences and fixing provider code require
separate decisions. A failed or inconclusive test leaves the settings intact.

“What happened when we last tried to fix this?” reads private history. A
successful edit affects the next discovery. It can replace the old warning
because the search changed. Only ordinary monitored checks can establish
recovery. Maintenance never sends a digest or reschedules a site.

For command-line use, take T and S from the selected track's
`source_health.py report --track T --json` view. For an existing warning,
append `--incident I` to both commands with the same episode ID. Direct
checks need no incident. The local day defaults to today.

```bash
./.venv/bin/python scripts/source_integration.py --maintenance check --track T --source-id S
./.venv/bin/python scripts/source_integration.py --maintenance history --track T --source-id S
```

By default evaluation is deterministic. Optional `--reviewer force` on
`check` requests one additional model review using the configured Codex or
Claude reviewer. It can send search settings, posting excerpts, URLs and
known job examples to the model and incur charges. Use it only with informed
permission. Configuration verification always uses deterministic evaluation.

Only the latest check for that source today can be applied. Use its
`run_id` and `approval` value after approving the displayed diff.

```bash
./.venv/bin/python scripts/source_integration.py --maintenance apply-config --track T --source-id S --from-check RUN --approve DIGEST
```

Each attempt has a private `artifacts/maintenance/T/RUN/summary.json`.
The summary distinguishes an unsuccessful test from an applied edit with
failed reports. If a process stopped at `committing`, use history to see
whether current settings match. Do not retry the same approval. After
checking the settings, refresh failed reports with
`scripts/render_sources_md.py --track T` or `scripts/source_health.py rebuild --track T`
using the local Python environment.

## Automatic local repair

Ask “Can you fix this?” to review the saved diagnosis or “Try to repair the
missing descriptions” for a targeted investigation. Jobwatch can offer a
repair when a reader demonstrably missed an in-scope posting or omitted duties
visible on the official vacancy. For instance, a board may have moved job
titles into a different response field or added a second listing page.
A low count, temporary block or missing example alone is insufficient.

You decide whether to use your configured Codex, Claude or Gemini CLI. The
agent can inspect code, run development commands and write Python and a
regression test. Your CLI login, permissions, model choices and normal usage
charges apply. No separate OpenAI key is required. Jobwatch can make up to
two coding calls, repeat the site check and use up to four independent
reviewer calls (120 seconds each) and six additional paced GET requests
across the entire repair. The coding CLI can send source code, search terms,
affected posting details and site samples to its provider. The reviewer
can receive terms, public URLs and full bounded website or API responses.

A missing known posting can prompt an offer to investigate. The reviewer
must confirm it on the board before coding begins. A narrowly demonstrated
description repair with otherwise unchanged results can be checked directly.
Broader changes require independent review, even if discovery reports success.
If review is required and unavailable, the repair stays inconclusive.

The temporary workspace omits your track files, profile, logs and delivery
configuration. **Use a trusted local coding setup.** The CLI and generated
code run on your machine. The workspace does not prevent access to other
files or services available to your account.

For the CLI, start with the latest same-day check's `run_id` and
`provider_approval`. Keep the same `--incident I` on both commands if the
check concerned a particular episode.

```bash
./.venv/bin/python scripts/source_integration.py --maintenance repair-provider --track T --source-id S --from-check RUN --approve DIGEST
```

Ask “What did the repair agent change?” or “Did the repair work?” to review
the result through `history`. Inspect the saved patch and regression test
under `artifacts/maintenance/T/REPAIR/`. Jobwatch checks the original defect,
earlier jobs and descriptions, provider contracts and a fresh sample. A
failed or inconclusive result stays inactive. The private `review.json`, when
present, records citations and additional reads. The `outcome` in history
covers only the examined sample. A passing result is staged.
Review the changes, limitations and other sites sharing the provider before
saying “Apply the verified fix”. Use the **repair** run ID and its distinct
`activation_approval` for this step.

```bash
./.venv/bin/python scripts/source_integration.py --maintenance activate-provider --track T --source-id S --from-repair REPAIR --approve DIGEST
```

Activation installs only the verified provider module, with no new coding
call. All sites using it pick up the change on their next discovery. The
test remains private with the evidence. Both approvals are single use. A
newer check, change of day, changed inputs or conflicting edits can make
the patch stale. An interrupted write may show `committing`. Compare
`provider_matches_now` in history before taking further action. A match
alone cannot tell you who installed the change. The subscription, reminders
and settings stay in place. Scheduled checks confirm recovery. Local repair
publishes nothing.

## Managing incidents

When a problem persists across comparable live checks, Jobwatch opens one
incident for the affected source in that track. A single incident can cover
both failed discovery and missing descriptions. Its ID stays the same as the
problem worsens or begins to recover. A recurrence after confirmed recovery
gets a new ID. On the first day, consecutive adverse checks belong together
if they share an issue. A correction that replaces the problem with an
unrelated one gets a new ID.

In **Job site updates**, ⚠️ means a repeated failure, missing descriptions at the
failure threshold, or persistent partial discovery warrants investigation.
A low fraction of usable descriptions alone stays advisory because the
classifier can be uncertain. The digest offers a next step when the problem
first appears or worsens. Use the source ID for `inspect`. The issue ID in
the job site status report is the incident ID used by the commands below.

For command-line use, list open incidents for the `example` track with
`./.venv/bin/python scripts/source_health.py incidents --track example`.
Add `--all` to include past incidents. Copy the incident ID from that list
and choose one of the following commands. For a snooze, supply a future date.

| Action | Command |
| --- | --- |
| Mark the issue seen until it worsens or resolves | `./.venv/bin/python scripts/source_health.py acknowledge --track example --incident <id>` |
| Pause adverse notices until a particular date | `./.venv/bin/python scripts/source_health.py snooze --track example --incident <id> --until YYYY-MM-DD` |
| Clear an acknowledgment or snooze | `./.venv/bin/python scripts/source_health.py resume --track example --incident <id>` |

These commands affect the selected incident only. They update local reports,
keep checks running and never send a digest. A snooze also covers worsening.
On the day an incident opens, the choice is tied to the issues visible when
you made it. If you snooze both discovery and description problems and a
retry clears just one, the other stays snoozed. If a correction replaces
every issue you snoozed, Jobwatch can tell you about the new problem.
On or after the selected date, the first fresh check that still shows a
problem can trigger one reminder. An empty board provides no new evidence
about missing descriptions. A skipped source or a report rebuild alone cannot
trigger delivery. Confirmed recovery remains visible even when reminders are
muted. As with other health notices, a missed delivery has no separate retry queue.

The local file `artifacts/source-health/incidents/<track>.json` contains
history and reminder choices. Keep it when rebuilding reports. A source
removal or change to the retrieval scope can supersede an incident without
establishing recovery. Historical imports and replay cannot open live
incidents. Replay compares the health policy independently of reminder choices.

## Which checks count

* Each track subscription has its own history. The latest valid attempt for
  that source on each date counts once. A later run that skips the source
  leaves the earlier check intact. A day without a check adds no evidence.
* Changing the board, provider or effective retrieval fingerprint resets the
  sequence, including when reverting to a previous configuration. Replay
  groups consecutive historical checks with unknown settings on the same board
  and provider for diagnosis. Those changes have `configuration_verified` set
  to false. They cannot establish current health or extend a live streak.
* A gap over 62 days makes evidence stale and starts a fresh sequence on the
  next check. This conservative limit allows two monthly intervals. An unknown
  or stale source does not generate a failure or recovery.
* The assessment includes every configured source, even one without checks.
  `last_checked` is the latest observed attempt. `last_complete` tracks
  complete execution in the comparable sequence. `since` dates the current
  assessed state. The evidence includes counts, observed reasons and separately
  identified inferences. Review counts describe workload only.

## Policy version 1

| Evidence on independent dates | Assessment |
| --- | --- |
| Complete execution, including a confirmed empty board | Healthy availability |
| One failure or partial check | Degraded availability |
| Two consecutive checks that failed or were partial with both zero enumerated jobs and zero matches, in any combination | Failing availability |
| Three consecutive partial checks, including a mix with and without results | Persistent degradation unless already failing |
| Two qualifying checks with at least 90% missing descriptions on each | Failing descriptions |
| Three qualifying checks with less than 70% usable descriptions on each | Persistent description degradation unless already failing |

Availability describes whether discovery could complete. Enumeration is healthy
when a complete check reports a count. Incomplete execution can also reflect a
matching problem. Enumeration stays unknown in that case unless a pagination
signal suggests degradation. Enumerating jobs with zero matches still counts
as useful listing evidence.

Description checks require at least five emitted candidates per observation.
The [description classifier](architecture.md#description-diagnostics) supplies
a heuristic, so one weak sample cannot trigger an incident. Smaller samples,
empty boards and absent diagnostics neither confirm nor clear a description
problem. Only qualifying samples advance its streaks.

The most severe supported problem determines overall health. Once a problem
persists, one successful comparable check means recovering and two confirm
recovery. Availability needs complete checks. Descriptions need qualifying
samples with at least 70% usable text. A recovery is reported only after
all persistent problems clear and overall health is healthy.

The current assessment exposes new persistent issues, additional or worsening
issues, eligible reminders and confirmed recoveries for its exact date and
latest discovery attempt. Equivalent same-day transitions belong to the first
triggering attempt. A later correction replaces that day's evidence for
replay and future streaks. An empty rerun cannot repeat an earlier warning.
