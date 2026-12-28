#!/usr/bin/env python3
"""Prepare private shared context for a scheduled candidate review."""

from __future__ import annotations

import argparse
from datetime import date
import json
from pathlib import Path
import re
import sys

from candidate_reviews import COVERAGE_FIELDS, ROOT, load_prepared_review
from discover.runner import load_track_config, normalize_terms, source_due_today
from review_duplicates import duplicate_checks


SKILL_SECTIONS = {
    "find-jobs": (
        "Execution coverage", "Search-quality observations", "Extraction", "Inclusion rule",
        "Exclude early", "Deduplication", "Failure handling",
    ),
    "rank-jobs": ("Procedure", "What to optimize for", "Evidence discipline"),
}
LEVEL_TWO_HEADING = re.compile(r" {0,3}##[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$")
FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")


def extract_skill(markdown: str, required: tuple[str, ...]) -> str:
    """Keep the introduction and selected level-two sections in document order."""
    lines = markdown.splitlines(keepends=True)
    if lines and lines[0].rstrip("\r\n") == "---":
        end = next((i for i in range(1, len(lines)) if lines[i].rstrip("\r\n") == "---"), None)
        if end is None:
            raise ValueError("Unclosed skill front matter")
        lines = lines[end + 1:]

    headings = []
    fence = ""
    for index, line in enumerate(lines):
        line = line.rstrip("\r\n")
        marker = FENCE.fullmatch(line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
            continue
        if marker:
            fence = marker[1]
            continue
        heading = LEVEL_TWO_HEADING.fullmatch(line)
        if heading:
            headings.append((index, heading[1]))

    names = [name for _, name in headings]
    if any(names.count(name) != 1 for name in required):
        raise ValueError("Required skill sections must appear exactly once as level-two headings")

    sections = ["".join(lines[:headings[0][0]]).strip()]
    for (start, name), (end, _) in zip(headings, [*headings[1:], (len(lines), "")]):
        if name in required:
            sections.append("".join(lines[start:end]).strip())
    return "\n\n".join(sections)


def compact(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def reported_coverage(record: dict, effective: list[str] | None) -> list[str]:
    counts = record["review_counts"]
    lines = [
        f"- Reported mode: {record.get('discovery_mode', 'unknown')}. "
        f"Reported status: {record.get('status', 'unknown')}. Matches: {record.get('matched_jobs', 'unknown')}.",
        f"- Review queue: {counts['queued']} queued, {counts['skipped']} previously reviewed, "
        f"{counts['deferred']} previously deferred.",
    ]
    tried = record.get("search_terms_tried")
    tried_text = "same as configured" if tried == effective and tried else compact(tried)
    lines.append(
        f"- Reported work: listing pages={compact(record.get('listing_pages_scanned'))}, "
        f"terms tried={tried_text}, result pages={compact(record.get('result_pages_scanned'))}, "
        f"direct pages opened={compact(record.get('direct_job_pages_opened'))}, "
        f"jobs enumerated={compact(record.get('enumerated_jobs'))}."
    )
    if record.get("limitations"):
        lines.append(f"- Recorded limitations: {compact(record['limitations'])}")
    without_description = sum(not (candidate.get("description") or "").strip()
                              for candidate in record["candidates"])
    if without_description:
        lines.append(f"- Candidate evidence gap: {without_description} queued without a description.")
    missing = [field for field in (*COVERAGE_FIELDS, "result_pages_scanned", "matched_jobs")
               if record.get(field) is None]
    if missing:
        lines.append(f"- Missing coverage fields: {', '.join(missing)}.")
    if tried and effective:
        applied = {term.lower() for term in normalize_terms(tried, None)}
        unreported = [term for term in effective if term.lower() not in applied]
        if unreported:
            lines.append(f"- Configured terms absent from the reported term list: {compact(unreported)}.")
    elif tried == [] and effective:
        lines.append("- No terms reported. Check whether this provider's strategy applies configured terms.")
    return lines


def source_coverage(root: Path, track: str, today: date, review: dict) -> str:
    sources, track_terms, rules = load_track_config(track, root)
    common = normalize_terms(track_terms, None)
    recorded = {source["source_id"]: source for source in review["sources"]}
    lines = [
        "## Prepared retrieval configuration and coverage",
        f"Common configured terms: {compact(common)}.",
        "Source status and work below come from discovery. Terms can reflect local filtering; "
        "the term list alone does not establish that work succeeded. Native filters describe configuration. "
        "Assess search quality separately against the supplied preferences.",
    ]
    not_due = []
    for source in sources:
        source_id = source.source_id
        record = recorded.pop(source_id, None)
        due = source_due_today(source, today)
        label = f"{source.source} (`{source_id}`)"
        if not due and record is None:
            not_due.append(label)
            continue

        rule = rules.get(source_id) or rules.get(source.source)
        terms = normalize_terms(track_terms, rule)
        if rule and rule.mode == "override":
            term_config = f"override with {compact(terms)}"
        elif terms != common:
            term_config = f"common plus {compact(terms[len(common):])}"
        else:
            term_config = "common"
        due_text = "due" if due else "not due under current state, but present in the artifact"
        lines.extend((
            f"\n### {label} — {due_text}",
            f"- Configured mode: {source.discovery_mode}. Terms: {term_config}. "
            f"Native filters: {compact(source.filters)}.",
        ))
        if record is None:
            lines.append("- Due source missing from the prepared artifact. No execution or queue evidence. "
                         "Use notes_for_next_run for this gap; there is no corresponding decision source ID.")
            continue
        lines.extend(reported_coverage(record, terms))
        if record.get("discovery_mode") != source.discovery_mode:
            lines.append("- Reported discovery mode differs from current configuration.")
        if record.get("filters") != source.filters and ("filters" in record or source.filters):
            lines.append(f"- Artifact filters differ from current configuration: {compact(record.get('filters'))}.")

    for source_id, record in recorded.items():
        lines.append(f"\n### {record.get('source', source_id)} (`{source_id}`) — no current configuration")
        if record.get("filters"):
            lines.append(f"- Artifact filters: {compact(record['filters'])}.")
        lines.extend(reported_coverage(record, None))
    if not_due:
        lines.append(f"\nNot due and absent from the artifact: {', '.join(not_due)}.")
    return "\n".join(lines)


def build_review_context(root: Path, track: str, review_date: str, run_id: str, fingerprint: str) -> str | None:
    review = load_prepared_review(root, track, review_date, run_id, fingerprint)
    if review["review_counts"]["queued"] == 0:
        return None
    paths = (f"tracks/{track}/AGENTS.md", "profile/cv.md", "profile/prefs_global.md", f"tracks/{track}/prefs.md")
    sections = [f"## {path}\n\n{(root / path).read_bytes().decode('utf-8')}" for path in paths]
    for skill, required in SKILL_SECTIONS.items():
        markdown = (root / ".agents" / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")
        try:
            sections.append(extract_skill(markdown, required))
        except ValueError as exc:
            raise ValueError(f"Invalid {skill} skill: {exc}") from exc
    sections.append(source_coverage(root, track, date.fromisoformat(review_date), review))
    sections.append(duplicate_checks(root, track, review_date, review))
    return "\n\n".join(sections) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--track", required=True)
    parser.add_argument("--date", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--fingerprint", required=True)
    args = parser.parse_args()
    try:
        context = build_review_context(args.root, args.track, args.date, args.run_id, args.fingerprint)
        if context is None:
            return 3
        sys.stdout.buffer.write(context.encode("utf-8"))
    except (OSError, ValueError, AttributeError, TypeError, KeyError) as exc:
        # Exception messages can carry values from private inputs.
        print(f"review_context.py: could not prepare context ({type(exc).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
