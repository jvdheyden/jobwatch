# jobwatch
jobwatch helps technical job seekers find relevant roles from direct sources before they are buried on large job boards.

It monitors company career pages and other unaggregated sources you choose, reads the full job description, and matches jobs against your CV and preferences. Instead of noisy keyword alerts, you get a short digest of opportunities that are actually worth your attention.

Example:

![Example daily digest email showing ranked job matches.](docs/images/digest_email.png)

<!--
jobwatch finds the roles. Trackers manage the ones you already found; writers draft applications you haven't decided on yet. This is the step before both.
-->
### Quick start:
1. `git clone git@github.com:jvdheyden/jobwatch.git && cd "$(basename "$_" .git)"`
2. `bash scripts/bootstrap_machine.sh --agent {claude,codex,gemini}`
3. Optional: run `bash scripts/start_setup_agent.sh --agent {claude,codex,gemini}` only if bootstrap did not start guided setup automatically or was invoked with `--no-start-setup-agent`.

For a more detailed set-up guide, see [New User Setup](#new-user-setup).

## Why use it?

- **Find roles earlier:** track company pages and other direct sources, not just aggregators.
- **Better matching:** evaluate the full job description against your CV and preferences, not just keywords.
- **Stay focused:** get a concise digest by email, Telegram, or as Markdown.

## Who is it for?

jobwatch is a good fit if you:

- are comfortable using the command line
- want more control than standard job alerts provide

It is probably **not** a good fit if you:

- do not have access to a supported coding-agent CLI account or API key
- do not want to use a CLI tool
- are on Windows (we support MacOS and most Linux distributions)

<!-- 
*How much will this cost me in tokens?*

Since most of the functionality is deterministic code, the daily checks will be very cheap (< 100k tokens). One-time set-up might be more expensive due to the need to integrate new sources.
-->
## New User Setup

This repository runs an agent-assisted job-search workflow with per-track discovery, ranking, digest generation, and optional delivery to Logseq, email, or Telegram. Scheduled automation supports Codex CLI, Claude Code CLI, and Gemini CLI.

Each track run produces local JSON and Markdown artifacts first. Delivery is a separate opt-in step.

1. Requirements:
   - Python 3
   - the Codex CLI, Claude Code CLI, or Gemini CLI
   - for Claude, run Claude Code login locally before scheduled runs
   - for Gemini, authenticate Gemini CLI locally before scheduled runs
   - on Linux with Codex, `bwrap` if you want Codex sandboxing backed by Bubblewrap
2. From the repo root, choose the automation agent and bootstrap the checkout for local use:

   ```bash
   bash scripts/bootstrap_machine.sh --agent claude
   # or
   bash scripts/bootstrap_machine.sh --agent codex
   # or
   bash scripts/bootstrap_machine.sh --agent gemini
   ```

   This writes machine-local config, creates local profile placeholders, bootstraps the repo-local virtualenv, installs `pdftotext` (Poppler) for CV extraction when needed, and generates scheduler artifacts under `.scheduler/`. In an interactive terminal, bootstrap offers to start the guided setup agent; in non-interactive runs, pass `--start-setup-agent` to launch it automatically.

   <details><summary>What the bootstrap script writes</summary>
   Machine-local config lives in `.env.local`, which is gitignored. `setup_machine.sh` writes:

   - `JOB_AGENT_ROOT`
   - `JOB_AGENT_PROVIDER`
   - `JOB_AGENT_BIN`
   - optional `LOGSEQ_GRAPH_DIR`
   - optional `JOB_AGENT_SECRETS_FILE` plus non-secret `JOB_AGENT_SMTP_*` placeholders for email delivery

   Local profile data lives in `profile/`, which is also gitignored. Setup creates default placeholders:

   - `profile/cv.md`: the primary agent-readable CV context
   - `profile/prefs_global.md`: durable preferences that apply across tracks

   Before or during your first track setup, replace those placeholders with your own information. You can also copy a PDF CV into `profile/`; if `profile/cv.md` is still the default, the setup agent can help turn the PDF into Markdown. The Markdown CV remains the canonical file the agent reads.

   If you only need to regenerate machine-local config later, run:

   ```bash
   bash scripts/setup_machine.sh --agent claude
   # or
   bash scripts/setup_machine.sh --agent codex
   # or
   bash scripts/setup_machine.sh --agent gemini
   ```
   </details>

3. On Ubuntu with Codex, use the distribution’s `bubblewrap` package and existing AppArmor profile. No jobwatch-specific profile is needed when the standard profile works. Do not install an additional profile attached to `/usr/bin/bwrap`. See [Linux sandbox verification](docs/machine_setup.md#linux-bubblewrap-and-apparmor).

4. Run the guided setup agent to create your first search track:

   ```bash
   bash scripts/start_setup_agent.sh --agent claude
   # or
   bash scripts/start_setup_agent.sh --agent codex
   # or
   bash scripts/start_setup_agent.sh --agent gemini
   ```

   Setup optionally collects interesting job links as durable reference examples and live canary evidence. The setup flow fills local profile files, stores reviewed decisions as bounded JSON under `artifacts/setup/<setup-id>/`, discovers sources in a fresh economical worker, creates the track with a deterministic no-model scaffolder, and ranks the first preview from a compact context in a second fresh worker. Source verification stays queued until the first digest is ready and can run in the background. It then asks which delivery methods you want, configures scheduling if requested, and validates the track. Ordinary scheduled runs remain unchanged.

   Track-specific preferences live in `tracks/<track-slug>/prefs.md`. They are still required even when `profile/cv.md` and `profile/prefs_global.md` are filled, because each track can have narrower goals, keywords, constraints, and red flags.

5. Let the setup agent configure delivery and scheduling.

   The setup agent asks whether you want scheduled runs, how often they should run, and at what local time. It then writes `.schedule.local` with `scripts/configure_schedule.py` and installs the shared scheduler with `bash scripts/install_scheduler.sh`.

   Supported schedule choices:

   - daily at `HH:MM`
   - weekly on `mon`, `tue`, `wed`, `thu`, `fri`, `sat`, or `sun` at `HH:MM`
   - monthly on day `1` through `31` at `HH:MM`

   On Linux, scheduler install updates your user crontab with a checkout-specific per-minute dispatcher. On macOS, it installs a checkout-specific LaunchAgent. If you skip scheduling during setup, you can still run tracks manually.


## Update a track's preferences

Ask your agent, for example: "Update my crypto track to also include privacy engineering." The `existing-source-curation` skill updates the preferences and reviews retrieval terms, source overrides and filters together. Changes that only affect ranking may need no retrieval edits.

If you edit `tracks/<track-slug>/prefs.md` directly, ask: "Reconcile this track's retrieval configuration with its updated preferences." File edits do not automatically synchronize retrieval. Normal runs may report possible gaps as search-quality observations in coverage notes; they do not change configuration. Updated retrieval applies to the next discovery run.

See [agent model selection](docs/machine_setup.md#agent-model-selection) for the tiers, role defaults, and overrides used by Jobwatch launchers.

## Manual Run

Use the same runner for a manual run and a scheduled run. When asking your agent to run a track, name the track and specify any delivery targets. To launch the run directly, use:

```bash
bash scripts/run_track.sh --track <track-slug>
```

By default, this leaves the local JSON and Markdown artifacts in the repository and does not deliver them anywhere else.

Optional delivery targets can be requested per run:

```bash
bash scripts/run_track.sh --track <track-slug> --delivery logseq
bash scripts/run_track.sh --track <track-slug> --delivery email
bash scripts/run_track.sh --track <track-slug> --delivery telegram
bash scripts/run_track.sh --track <track-slug> --delivery logseq --delivery email
bash scripts/run_track.sh --track <track-slug> --delivery logseq --delivery telegram
```

### Job site status

Each fresh search updates the **Job site status** report in
`tracks/<track-slug>/source_health.md`. It shows whether Jobwatch could check
each site, finish searching its listings and read the descriptions of matching
jobs. If a digest shows **Job site updates**, you can ask Jobwatch “What's going
on with IBM?” or “Why are so many IBM listings missing descriptions?” Jobwatch
explains what it found in saved checks. You can also say “Snooze IBM for two
weeks”, “I've seen this issue”, or “Resume notifications for IBM”. Site checks
continue while reminders are paused.

For a fresh investigation, say “Check IBM again now” or “Can you find out
whether this is a configuration problem?” Jobwatch rechecks just that site.
Ask “What would you change?” to see the proposed settings and how they could
affect which jobs you find. “Apply the proposed configuration fix” lets
Jobwatch test the agreed change privately and save it only if verification
succeeds. Ask “What happened when we last tried to fix this?” to review
[previous attempts](docs/source-health.md#recheck-one-site) without another search.

Ask “Can you fix this?” or “Try to repair the missing descriptions.” When
Jobwatch can demonstrate a problem with the site reader, you can authorize
your configured Codex, Claude or Gemini CLI to work on a private copy. It can
run commands, write Python and add a regression test using your existing
login and quota. Before you agree, Jobwatch explains the potential cost of
up to two coding calls and four independent reviews. The reviewer can inspect
public listing and vacancy responses through Jobwatch's paced requests.
Jobwatch checks the change and explains which other sites could be affected. Review the [saved result](docs/source-health.md#automatic-local-repair)
and say “Apply the verified fix” to install it locally. Scheduled checks
never start coding and remain responsible for confirming recovery.

For command-line use, see the [reminder commands](docs/source-health.md#managing-incidents).
Use the issue ID from the report to manage its reminders.

```bash
./.venv/bin/python scripts/source_health.py report --track <track-slug>
./.venv/bin/python scripts/source_health.py report --unhealthy
./.venv/bin/python scripts/source_health.py incidents --track <track-slug>
./.venv/bin/python scripts/source_health.py inspect --track <track-slug> --source <source-id>
```

The operator overview in `artifacts/source-health/overview.md` and `overview.json`
shows affected tracks and shared board signals. `--unhealthy` focuses on active
problems, recovery checks and stale evidence and includes a count of unknown sources.
`inspect` shows saved counts, observed and inferred causes, and comparable attempts
for one source. These commands read local data.

Use `rebuild --track <track-slug>` to regenerate assessments and reports from local
evidence. Use `replay --since YYYY-MM-DD` to see how the health policy would have
classified saved observations. Add `--track <track-slug>` to limit replay to one track.
See [source health](docs/source-health.md) for historical imports and alert thresholds.

## Check job sites in the background

After your first preview or a change to an existing track, ask “Check the
next three sites while we set up delivery.” Jobwatch returns a batch ID and
log paths. You can close the conversation and ask how the checks went later.
The local computer must stay on. Scheduled runs never start or resume this work.

Setup checks progress once before wrapping up. When a batch finishes,
look for **Job site integration results** in the next scheduled digest,
even on a day with no new jobs. If you skip scheduling, ask “How did
those site checks go?” or “Which sites need me?” in a new chat. You
don't need the batch ID. There is no separate completion message.

```bash
./.venv/bin/python scripts/start_source_integration.py --track T --limit 3
./.venv/bin/python scripts/start_source_integration.py --track T --results
./.venv/bin/python scripts/start_source_integration.py --track T --results decisions
./.venv/bin/python scripts/start_source_integration.py --track T --status BATCH
```

Checks use the installed provider, your search settings and available examples.
They make no model calls by default. A site may return jobs yet miss a known
vacancy. Jobwatch reports listing and description coverage separately.
You decide whether to request additional review, approve specific settings,
stage a repair or activate a verified patch. See [batch controls](docs/source-health.md#background-site-checks)
and the [manual CLI migration guide](docs/contributing/adding-sources.md#migrating-from-the-integration-loop).

<!--

## Agent Provider

Select the provider explicitly during setup. The setup scripts write the selected provider and executable path into `.env.local`.

For Codex:

```bash
export JOB_AGENT_PROVIDER=codex
export JOB_AGENT_BIN=/absolute/path/to/codex
```

For Claude Code:

```bash
export JOB_AGENT_PROVIDER=claude
export JOB_AGENT_BIN=/absolute/path/to/claude
```

`scripts/setup_machine.sh --agent claude` writes those values when `claude` is discoverable on `PATH`. Claude runs use `claude -p` noninteractively with scoped allowed tools and normal project context loading; `--bare` is not used by default.

For Gemini CLI:

```bash
export JOB_AGENT_PROVIDER=gemini
export JOB_AGENT_BIN=/absolute/path/to/gemini
```

`scripts/setup_machine.sh --agent gemini` writes those values when `gemini` is discoverable on `PATH`. Scheduled Gemini runs use headless mode with `--output-format stream-json`, `--approval-mode yolo`, and `GEMINI_SANDBOX=false` by default. Override with `JOB_AGENT_GEMINI_APPROVAL_MODE`, `JOB_AGENT_GEMINI_SCHEDULED_APPROVAL_MODE`, or `JOB_AGENT_GEMINI_SANDBOX` if your local Gemini configuration needs stricter policy.

## Scheduled Runs

The setup agent normally manages `.schedule.local`. For manual maintenance, use the helper rather than editing scheduler syntax by hand:

```bash
./.venv/bin/python scripts/configure_schedule.py --track <track-slug> --cadence daily --time 08:00
./.venv/bin/python scripts/configure_schedule.py --track <track-slug> --cadence weekly --weekday mon --time 08:00 --delivery logseq
./.venv/bin/python scripts/configure_schedule.py --track <track-slug> --cadence monthly --month-day 1 --time 08:00 --delivery email
./.venv/bin/python scripts/configure_schedule.py --track <track-slug> --cadence weekly --weekday fri --time 18:00 --delivery telegram
bash scripts/install_scheduler.sh
```

`configure_schedule.py` keeps one active schedule entry per track, replaces that track's old entry, and preserves other scheduled tracks.

## Job site updates in digests

Markdown, email and Telegram digests flag persistent source problems when they
first appear or worsen, and report confirmed recoveries. Each digest shows up to
three changes for its own track and a count of any others. Under **Job site
updates**, ⚠️ flags a problem to investigate, ℹ️ indicates an advisory and
✅ marks a return to normal. You can ask Jobwatch to investigate a site or
[mark an issue as seen or snooze reminders](docs/source-health.md#managing-incidents).
Muted sites keep their normal check schedule and remain in
`tracks/<track-slug>/source_health.md`.
After a snooze, a fresh check can trigger one reminder if the problem persists.

These notices require a fresh monitored run. Historical exports and custom inputs
omit them. The operator overview across tracks stays local. Health checks never
trigger a separate delivery or change which jobs are ranked.

## Email Digest

Daily digest emails are rendered from the structured digest JSON and ranked overview JSON, not from the Logseq/Markdown output.

When a run with `--delivery email` fails (for example because the agent CLI login expired, or a later delivery target failed after the email went out), `run_track.sh` sends a short failure alert to the same recipients, with the likely cause, which targets were delivered, and the last log lines of that attempt. The alert gives up after 60 seconds (`JOB_AGENT_ALERT_TIMEOUT_SECS`) so an unresponsive SMTP server cannot stall the scheduler.

Preview an email without sending it:

```bash
./.venv/bin/python scripts/send_digest_email.py --track <track-slug> --date YYYY-MM-DD --dry-run
```

To send through SMTP, keep only non-secret SMTP config in `.env.local`. Put the real app password or SMTP token either behind `JOB_AGENT_SMTP_PASSWORD_CMD` in `.env.local` or as `export JOB_AGENT_SMTP_PASSWORD=...` in the external shell snippet named by `JOB_AGENT_SECRETS_FILE`. For common providers, you can start with `JOB_AGENT_EMAIL_PROVIDER` plus `JOB_AGENT_EMAIL_ACCOUNT`; explicit `JOB_AGENT_SMTP_*` values still override the provider defaults.

```text
JOB_AGENT_EMAIL_PROVIDER
JOB_AGENT_EMAIL_ACCOUNT
JOB_AGENT_SECRETS_FILE
JOB_AGENT_SMTP_HOST
JOB_AGENT_SMTP_PORT
JOB_AGENT_SMTP_FROM
JOB_AGENT_SMTP_TO
JOB_AGENT_SMTP_CC
JOB_AGENT_SMTP_USERNAME
JOB_AGENT_SMTP_PASSWORD_CMD
JOB_AGENT_SMTP_TLS
```

Current provider presets cover Gmail, Fastmail, Outlook.com/Hotmail, and Proton business SMTP. For Proton, `JOB_AGENT_EMAIL_PROVIDER=proton` assumes Proton's business SMTP flow: use a custom-domain sending address in `JOB_AGENT_EMAIL_ACCOUNT`, authenticate with a Proton-generated SMTP token, and keep real secrets outside the repo. Proton Mail Bridge is still out of scope for the preset path. Do not put SMTP passwords in tracked files, `.env.local`, or chat transcripts. Plaintext repo-local `JOB_AGENT_SMTP_PASSWORD` is no longer supported; use `JOB_AGENT_SMTP_PASSWORD_CMD` or put `export JOB_AGENT_SMTP_PASSWORD=...` in the external file named by `JOB_AGENT_SECRETS_FILE`. After `.env.local` is filled and a digest JSON exists, run the dry-run command first, then test the same command without `--dry-run` or use `--delivery email` on `run_track.sh`.

Provider-specific credential notes:

- Gmail: `JOB_AGENT_EMAIL_PROVIDER=gmail` fills `smtp.gmail.com`, port `587`, and `STARTTLS`. Google only exposes app passwords for accounts with 2-Step Verification enabled. Put the generated app password in your password store and point `JOB_AGENT_SMTP_PASSWORD_CMD` at it, or put `export JOB_AGENT_SMTP_PASSWORD=...` in `JOB_AGENT_SECRETS_FILE`.
- Fastmail: `JOB_AGENT_EMAIL_PROVIDER=fastmail` fills `smtp.fastmail.com`, port `587`, and `STARTTLS`. Fastmail requires app passwords for third-party SMTP clients; keep that app password outside the repo and retrieve it via `JOB_AGENT_SMTP_PASSWORD_CMD` or `JOB_AGENT_SECRETS_FILE`.
- Outlook.com / Hotmail: `JOB_AGENT_EMAIL_PROVIDER=outlook` or `hotmail` fills `smtp-mail.outlook.com`, port `587`, and `STARTTLS`. Microsoft documents Modern Auth / OAuth2 as the preferred path, so use this preset only when your account has a working app password or SMTP credential for SMTP AUTH. Store that secret outside the repo the same way.
- Proton business SMTP: `JOB_AGENT_EMAIL_PROVIDER=proton` fills `smtp.protonmail.ch`, port `587`, and `STARTTLS`. Use a custom-domain sending address in `JOB_AGENT_EMAIL_ACCOUNT` and store the Proton-generated SMTP token outside the repo. Proton Mail Bridge remains out of scope for this preset path.

## Telegram Delivery

Telegram delivery reuses the concise digest body rendered from the structured digest JSON and ranked overview JSON. Long digests are split across multiple Telegram messages automatically.

Preview the Telegram messages without sending them:

```bash
./.venv/bin/python scripts/send_digest_telegram.py --track <track-slug> --date YYYY-MM-DD --dry-run
```

For real Telegram delivery, keep the non-secret chat id in `.env.local` and keep the bot token outside the repo:

```text
JOB_AGENT_SECRETS_FILE
JOB_AGENT_TELEGRAM_CHAT_ID
JOB_AGENT_TELEGRAM_BOT_TOKEN_CMD
```

If you prefer a password manager, point `JOB_AGENT_TELEGRAM_BOT_TOKEN_CMD` at it. If you prefer a static token, put `export JOB_AGENT_TELEGRAM_BOT_TOKEN=...` only in the external file named by `JOB_AGENT_SECRETS_FILE`. After a digest JSON exists, run the dry run first, then use `--delivery telegram` on `run_track.sh` or test `scripts/send_digest_telegram.py` without `--dry-run`.

## Logseq Delivery

Logseq delivery copies the rendered daily digest and ranked overview into a Logseq graph.
When the current track report is available, the same sync updates the stable
`<Track Name> Source Health` page with the job site status report. Only the digest gets a journal entry.
The health page includes a checksum in an HTML comment. Sync leaves existing
personal pages and edited reports untouched. To resume updates, move the page
with your notes to a different name before the next run.

Set `LOGSEQ_GRAPH_DIR` in `.env.local`, either by rerunning setup:

```bash
bash scripts/setup_machine.sh --agent claude --logseq-graph-dir /absolute/path/to/logseq
# or
bash scripts/setup_machine.sh --agent codex --logseq-graph-dir /absolute/path/to/logseq
# or
bash scripts/setup_machine.sh --agent gemini --logseq-graph-dir /absolute/path/to/logseq
```

or by editing `.env.local` locally:

```bash
export LOGSEQ_GRAPH_DIR=/absolute/path/to/logseq
```

Then run `scripts/run_track.sh` with `--delivery logseq`.

-->
## Development Checks

To run the full offline regression suite (also run by PR CI):

```bash
bash scripts/test.sh
```

Use `bash scripts/test.sh --fast` for unit tests and provider contracts during
development. See [Testing Jobwatch](docs/testing.md) for fixture requirements,
isolation, and separate live-source and model evaluations.

## Contributing

For an architecture overview see [`docs/architecture.md`](./docs/architecture.md). For the fork-and-PR workflow see [`CONTRIBUTING.md`](./CONTRIBUTING.md).
