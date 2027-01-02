# About jobwatch

jobwatch is an open-source, agent-assisted job search tool that helps users discover and prioritize relevant job opportunities while minimizing time spent searching.

Users organize their searches into **tracks**, each with its own goals, preferences, and sources.

The workflow consists of:
1. **Setup:** Understand the user's goals, find relevant sources, and configure a track.
2. **Discovery:** Collect job postings using deterministic scrapers and APIs where possible.
3. **Filtering:** Identify potentially relevant jobs based on track preferences and constraints.
4. **Ranking:** Evaluate jobs against the user's background and preferences.
5. **Reporting:** Deliver a concise digest of the best new opportunities.

Agents also help develop and maintain source integrations when needed.

## Guiding principles

- Optimize for relevant opportunities, not the number of jobs found.
- Minimize the user's time and attention spent searching.
- Base decisions on evidence; make uncertainty explicit.
- Prioritize recall during discovery and precision during ranking.
- Prefer deterministic, reusable solutions over agent-driven ones.
- Keep implementations simple, maintainable, and efficient.
- Protect user data and preserve user control.

## Repo rules

This repository supports six kinds of work:

1. Track runs
2. New-track setup
3. Existing-track source curation
4. Repo development
5. Code review
6. Other non-interactive / harness-launched sessions

Mode selection:
- If you were launched as a non-interactive session — a subprocess invocation, a scheduled run, a Codex `exec` session, a Claude `-p --no-session-persistence` session, or any other single-shot automation where no human is in the loop to take turns with — treat the task as a non-interactive / harness-launched session. 
- In non-interactive / harness-launched mode, your prompt is the contract. Follow it literally. 
- If the runner assigns `mode: track_run`, follow its input and output instructions and apply the selected track's scope and exceptions. Perform the assigned work directly in the current session.
- For an ordinary user request to run a track or produce its current digest, invoke `bash scripts/run_track.sh --track <slug>`. Add delivery only when requested. The scheduler uses the same runner. Reading, editing or discussing a track file alone does not request a run.
- If the prompt asks to create, scaffold, initialize, or set up a new search track, or names the project skill `set-up`, treat the task as track setup.
- In track-setup mode, use the project skill `set-up`.
- For background site checks, progress, results, outstanding decisions (“Which sites need me?”), cancellation or explicit resume, use the early background branch in `existing-source-curation`. Setup offers these checks after the first preview. Status questions stay read-only.
- For an existing **Job site updates** warning, reminder controls, rechecking a configured site, reviewing previous attempts, applying a proposed configuration fix, requesting a local provider repair or activating a verified patch, use the early job site maintenance branch in `existing-source-curation`. This includes follow-ups about a track, site or issue already identified in conversation. Ordinary questions about saved evidence stay read-only.
- If the prompt asks to update an existing track's preferences or reconcile its retrieval configuration (including after manual preference edits), use `existing-source-curation`. This is maintenance, not a normal track run; do not scaffold the track again.
- If the prompt clearly asks to add, evaluate, confirm, or look up a named employer or official source for an existing track, treat it as existing-track source curation. Examples include prompts like `add <company> as a source to <track>` or `evaluate <company> for <track>`.
- Existing-track source curation includes portfolio discovery, coverage reviews, preference/retrieval reconciliation, cadence and source-selection recommendations. Keep named-source requests narrow; preserve confirmed sources and preferences unless changes are authorized.
- In existing-track source-curation mode, use the project skill `existing-source-curation`.
- For bounded employer/board discovery on new or existing tracks, use `discover-sources` through its isolated worker. It recommends sources; setup or curation owns selection and registration.
- If the prompt asks to review a pull request, commit, branch, or local code changes, or to merge a pull request, treat the task as code review. This includes follow-up requests such as "check the changes to PR 24", "did they address the findings?", or "review and merge PR 24 if ready".
- In code-review mode, use the project skill `reviewing`. Review-only work follows that skill's verification and reporting rules.
- If the user also requests fixes, use `reviewing` for the assessment and invoke `coding` before implementing the requested changes.
- Otherwise, treat the task as repo development. When the task is repo development, invoke the coding skill before making any changes.
- Only ask the user which mode they want if the request is genuinely ambiguous.
