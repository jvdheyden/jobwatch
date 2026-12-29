---
name: rank-jobs
description: Evaluate and rank previously found candidate roles against the current track preferences and the candidate profile. Use this skill after discovery to score, compare, and prioritize jobs, not to search for new ones.
---

# Skill: Rank Jobs

Use this skill to score and order candidate roles.

This skill is for evaluation and prioritization, not search.

## Input

Use the candidates admitted by `find-jobs` and the CV, preferences and any reference examples supplied by the caller. Use the preferences as the source of truth for fit. Reference examples calibrate rankings, including when those examples have expired.

## Procedure

For each candidate role:

1. Evaluate role-family fit from the title and responsibilities.
2. Evaluate domain fit against the track's stated domain and keyword requirements.
3. Evaluate practical fit, including hard constraints and red flags, against the user's CV and preferences.
4. Score the combined fit holistically on a 1-10 scale.
5. Record concrete reasons and concerns that make the role, domain, and practical fit visible.
6. Assign one recommendation:
   - `apply_now`
   - `watch`
   - `skip`

Then return the roles ordered from strongest to weakest.

The candidates are already downstream of discovery and `find-jobs` admission. Do not search for replacements or try to recover postings absent from that input. Assign `skip`, or omit a weak role when auditability does not require it, if any fit dimension is insufficient.

## What to optimize for

Prefer roles that:
- match the user's strongest skills and experience
- match the current track's priorities
- have clear evidence in the job posting
- are practically viable in terms of seniority, location, and work type

Down-rank roles that:
- are generic
- are weakly aligned
- are too vague
- are poor practical fits

## Evidence discipline

Base the ranking on visible evidence from the posting plus the user's documented profile and preferences.

For each candidate in the discovery artifact, the `description` field holds the
fetched JD body (bounded to a shared character budget; `description_truncated`
marks bodies that were cut). Treat that as the primary fit evidence — read it
before scoring. Do not score from the title and location alone when a
description is present. The `notes` field is enumeration/diagnostic metadata,
not the JD.

If `description` is empty, missing, or unusable (for example, only scripts or
page navigation), record the evidence gap in `concerns` rather than scoring
from that text or the title alone. Missing evidence does not establish poor
fit. If it prevents a recommendation, record that limitation when omitting the
role. Use `likely` or `appears` when you must infer from the title.

Do not overrate a role just because the employer is prestigious.

Treat official first-party API evidence as valid posting evidence when that is the best accessible source.

## Output

Follow the caller's output contract for the scores, recommendations and evidence. Order each group from strongest to weakest. Separate the strongest matches from weaker roles worth noting. Give two to four short evidence-based reasons for a strong match and state any material concerns.

<!-- GENERATED FILE: source of truth is .agents/skills/rank-jobs/SKILL.md -->
<!-- Do not edit here directly. After changing the source, resync mirrored skills. -->
