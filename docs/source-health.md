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
permission. Verification itself always uses deterministic evaluation.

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

“Can you fix this automatically?” checks whether the saved evidence supports
a repair. “Try to repair the missing descriptions” can start a fresh diagnosis.
Jobwatch first explains the defect, the cost and which other sites could be
affected. You can stop, ask for a verified patch for review, or authorize
installation if it passes.

The first supported cases are JSON feeds where a confirmed job's title or
role text appears in a field that the reader missed. For example, an official
page might describe the duties while the feed puts them under a new field
name. Jobwatch checks the actual vacancy and the information in the feed.
The official page must provide one current structured job record. Conflicting
titles, posting identifiers, redirects to other jobs and closure notices
prevent verification. Existing role text must survive the change.
A low percentage of descriptions, empty search, timeout, temporary block or
uncertain job availability alone cannot start coding. Other parsing problems,
pagination and changes to search settings need separate investigation.

The isolated coder uses the configured Codex coding model through the
[OpenAI API](https://platform.openai.com/docs/overview). It needs a separately
billed API key available as `OPENAI_API_KEY` in the launching environment.
Never send keys in chat or put them in the project. Local agent CLI logins,
Claude and Gemini cannot launch this repair. You can still check a site and
read the local diagnosis. Jobwatch sends field names and small extraction
expressions to the model. It keeps job text, track data and the patch local.
It can make up to two coding calls and repeat the site check for each
attempt. An installed change applies to **all sites using the same provider**
in this installation, starting with their next discovery.

For the CLI, use the latest same-day check's `run_id`. Choose one scope after
reviewing its effects. Use the corresponding value in `provider_approvals`
as DIGEST. Include the same `--incident I` when applicable.

```bash
./.venv/bin/python scripts/source_integration.py --maintenance repair-provider --track T --source-id S --from-check RUN --provider-scope stage --approve DIGEST
```

Use `activate` and its own digest in place of `stage` and its digest only
when installation is authorized. Either attempt consumes the check. A staged
patch remains available in the private run directory for review. The command
cannot replay it or turn it into an installation later. A new automatic
attempt needs a new check and approval.

“What did the repair agent change?” and “Why couldn't Jobwatch fix this?”
use `history`. Check the recorded outcome, each attempt's affected jobs and
the current file match. A partially successful change stays inactive.
A process stopped during installation may leave a `committing` record. Compare
`provider_matches_now` and the saved original before considering another
action. A matching file shows the current contents, not who installed it.
A failed attempt leaves checks and reminders in place. No repair sends a
report upstream, updates your preferences or declares a recovery.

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
