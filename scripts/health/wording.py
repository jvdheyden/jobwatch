"""Subscriber wording for job site updates. Operator advice lives in evaluation."""

UPDATES_TITLE = "Job site updates"
ATTENTION = "⚠️"


def guidance(notices: tuple[str, ...]) -> str:
    """Offer next steps once, only for warnings visible in this digest."""
    if any(line.startswith(ATTENTION) for line in notices):
        return (
            "Ask Jobwatch to investigate a site. You can also snooze reminders or mark an issue as seen "
            "using the issue ID in your job site status report."
        )
    return ""


def explanation(code: str, source: dict) -> str:
    """Use only known reasons and validated counts for the affected search."""
    if code == "missing_descriptions":
        # A persistent issue can outlast the sample that triggered it.
        coverage = source["description_coverage"]
        evidence = source["evidence"]
        sample = evidence.get("description_coverage")
        if (
            coverage and coverage["missing"] and coverage["total"] == evidence.get("matched_jobs")
            and isinstance(sample, dict) and all(sample.get(key) == value for key, value in coverage.items())
        ):
            total, missing = coverage["total"], coverage["missing"]
            if missing == total:
                if total == 1:
                    return "We found one listing but couldn't read its description."
                return (
                    f"We found {total} listings but couldn't read any of their descriptions. "
                    "You may be missing relevant jobs."
                )
            return f"We couldn't read the descriptions for {missing} of {total} listings. You may be missing relevant jobs."
        return "Most job descriptions were missing on recent checks. You may be missing relevant jobs."
    return {
        "execution_failed": "We couldn't check this site. We'll try again on the next scheduled check.",
        "partial_no_results": "We couldn't finish checking this site, so we can't tell if there are matching jobs.",
        "partial": "We couldn't finish checking this site. We may have missed some jobs.",
        "low_usable": "Many listings have too little detail to tell whether they're a good match.",
        "recovering": "The latest results look better. We'll check again to confirm.",
        "recovered": "Back to normal. Two checks confirmed the problem has cleared.",
        "stale": "We haven't checked this site recently.",
    }.get(code, "We need another check to confirm how much of this site we can search.")
