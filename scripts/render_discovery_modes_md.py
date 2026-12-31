#!/usr/bin/env python3
"""Render registry-backed discovery-mode documentation."""

from __future__ import annotations

import argparse
import difflib
import os
import sys
from pathlib import Path

from discover.registry import load_registry


ROOT = Path(os.environ.get("JOB_AGENT_ROOT", Path(__file__).resolve().parents[1]))
DEFAULT_OUTPUT = ROOT / "shared" / "discovery_modes.md"


MODE_DETAILS = {
    "alphatheta_html": {
        "url_shape": "`https://alphatheta.com/...` careers page.",
        "filters": "none",
        "limitations": "Recognizes the no-open-positions marker as a complete empty result; otherwise falls back to generic static-HTML link enumeration.",
    },
    "apple_jobs": {
        "url_shape": "`https://jobs.apple.com/<locale>/search?...`",
        "filters": "encode Apple keyword/team/location filters in the source URL",
        "limitations": "Parses direct Apple job-detail links and visible search-result summaries from the static search page.",
    },
    "ashby_api": {
        "url_shape": "`https://jobs.ashbyhq.com/<organization>`",
        "filters": "none",
        "limitations": "Uses Ashby public GraphQL job-board data; matched candidates are enriched with task/qualification/compensation sections from the per-posting GraphQL detail query.",
    },
    "ashby_html": {
        "url_shape": "`https://jobs.ashbyhq.com/<organization>`",
        "filters": "none",
        "limitations": "Compatibility alias for the Ashby provider.",
    },
    "asml_browser": {
        "url_shape": "`https://www.asml.com/en/careers/find-your-job`",
        "filters": "none",
        "limitations": "Requires Playwright and installed Chromium browser binaries.",
    },
    "auswaertiges_amt_json": {
        "url_shape": "Auswaertiges Amt careers page exposing an `/ajax/json-filterlist/...` endpoint.",
        "filters": "none",
        "limitations": "Reads the primary JSON-filter list. Requires Playwright and Chromium when the site presents its verification page.",
    },
    "automattic_browser": {
        "url_shape": "`https://automattic.com/work-with-us/`",
        "filters": "none",
        "limitations": "Requires Playwright and extracts visible job-card links only.",
    },
    "avature_html": {
        "url_shape": "`https://<host>/[<locale>/]careers/SearchJobs` Avature search listing; existing query parameters such as a keyword are kept.",
        "filters": "none",
        "limitations": "Pages through `jobOffset` (capped at 40 pages) and matches terms against card title, department, location, and worker type; reports `partial` when fewer jobs are enumerated than the listing's reported total (including none) or when the page shows neither a result count nor job links; only a listing reporting 0 results is a `complete` empty scan. Descriptions come from the shared enrichment step.",
    },
    "bamboohr_api": {
        "url_shape": "`https://<tenant>.bamboohr.com/careers`",
        "filters": "none",
        "limitations": "Uses the tenant careers/list and careers/<id>/detail JSON endpoints; fetches every posting detail before term filtering.",
    },
    "bnd_career_search": {
        "url_shape": "BND advanced career-search form URL.",
        "filters": "encode BND native filters in the source URL",
        "limitations": "Parses native result cards from the rendered HTML response.",
    },
    "bosch_autocomplete": {
        "url_shape": "Bosch careers jobs page.",
        "filters": "none",
        "limitations": "Uses the public autocomplete/search endpoint discovered for Bosch careers.",
    },
    "browser": {
        "url_shape": "Generic browser strategy keyed by source name; currently Google, Meta, and Bosch strategies are implemented.",
        "filters": "`location` and `degree` for Google sources",
        "limitations": "Requires Playwright and installed Chromium browser binaries.",
    },
    "bundeswehr_jobsuche": {
        "url_shape": "Bundeswehr jobsuche portal URL.",
        "filters": "none",
        "limitations": "Combines portal fallback and SAP OData-style discovery where available.",
    },
    "coinbase_browser": {
        "url_shape": "`https://www.coinbase.com/careers`",
        "filters": "none",
        "limitations": "Currently reports partial coverage when Cloudflare or unsupported listing extraction blocks deterministic enumeration.",
    },
    "cybernetica_teamdash": {
        "url_shape": "Cybernetica careers page with `cyber.teamdash.com/p/job/` links.",
        "filters": "none",
        "limitations": "Only direct Teamdash job links visible in the careers-page HTML are enumerated.",
    },
    "demant_rss": {
        "url_shape": "Demant careers page; enumeration uses `careers.demant.com/services/rss/job/` keyword search.",
        "filters": "none",
        "limitations": "One RSS search per track term; postings not matching any searched keyword are not enumerated.",
    },
    "dover_api": {
        "url_shape": "`https://app.dover.com/<company>/careers/<careers-page-uuid>`",
        "filters": "none",
        "limitations": "Uses the Dover careers-page JSON API; unpublished and sample postings are skipped.",
    },
    "ecb_avature_rss": {
        "url_shape": "ECB Avature careers page or its `SearchJobs/feed/` RSS URL.",
        "filters": "none",
        "limitations": "Uses the official Avature RSS feed and opens matched job-detail pages for role sections.",
    },
    "eightfold_api": {
        "url_shape": "Eightfold-hosted careers URL such as Microsoft careers.",
        "filters": "none",
        "limitations": "Provider contains host-specific domain mapping for supported Eightfold boards.",
    },
    "enbw_phenom": {
        "url_shape": "`https://careers.enbw.com/en_US/careers`",
        "filters": "none",
        "limitations": "Parses embedded Phenom search payloads from localized search-result pages.",
    },
    "factorial": {
        "url_shape": "`https://<tenant>.factorialhr.com/` company career page.",
        "filters": "none",
        "limitations": "Enumerates explicit `/job_posting/` links, opens each detail page to recover searchable title, location, and role content, then retains configured term matches; the listing itself exposes only anonymous apply links.",
    },
    "getro_api": {
        "url_shape": "Getro collection jobs URL.",
        "filters": "none",
        "limitations": "Uses Getro collection API pagination and provider-side post-filtering.",
    },
    "greenhouse_api": {
        "url_shape": "`https://job-boards.greenhouse.io/<board>` or the official Coinbase positions URL",
        "filters": "none",
        "limitations": "Matches title, location and visible job text before description truncation. Excludes Coinbase's shared application footer and Cloudflare's 1.1.1.1 promotion from matching.",
    },
    "hackernews_jobs": {
        "url_shape": "`https://news.ycombinator.com/jobs`",
        "filters": "none",
        "limitations": "Enumerates Hacker News jobs pages and external links visible in listing HTML.",
    },
    "hackernews_whoishiring_api": {
        "url_shape": "`https://news.ycombinator.com/user?id=whoishiring`",
        "filters": "none",
        "limitations": "Parses the active Who Is Hiring thread and infers employer/title fields from post text.",
    },
    "harman_html": {
        "url_shape": "`https://jobsearch.harman.com/<locale>/careers/SearchJobs` Avature search listing.",
        "filters": "none",
        "limitations": "Compatibility alias for the `avature_html` provider.",
    },
    "helsing_browser": {
        "url_shape": "`https://helsing.ai/jobs`",
        "filters": "none",
        "limitations": "Requires Playwright and extracts visible job cards from the jobs page.",
    },
    "hibob_api": {
        "url_shape": "`https://<company>.careers.hibob.com` hosted careers page.",
        "filters": "none",
        "limitations": "Reads every published posting from the HiBob `/api/job-ad` JSON endpoint (requires the `companyIdentifier` header derived from the careers subdomain); descriptions come from the same response, so no per-posting fetch is needed.",
    },
    "html": {
        "url_shape": "Any official static careers/listings page with direct job links.",
        "filters": "none",
        "limitations": "Best-effort static link extraction; does not execute JavaScript.",
    },
    "iacr_jobs": {
        "url_shape": "`https://www.iacr.org/jobs/`",
        "filters": "none",
        "limitations": "Parses IACR posting blocks from the jobs page.",
    },
    "ibm_api": {
        "url_shape": "`https://www.ibm.com/careers/search`",
        "filters": "none",
        "limitations": "Uses IBM careers search API with title-scoped query terms.",
    },
    "icims_html": {
        "url_shape": "Official iCIMS or employer careers page exposing static job links.",
        "filters": "none",
        "limitations": "Static HTML fallback only; blocked iCIMS pages may return failed or partial coverage.",
    },
    "infineon_api": {
        "url_shape": "`https://jobs.infineon.com/careers`",
        "filters": "none",
        "limitations": "Infineon-specific Eightfold provider wrapper.",
    },
    "jobvite_html": {
        "url_shape": "`https://jobs.jobvite.com/<company>/...` listing page.",
        "filters": "none",
        "limitations": "Parses jv-job-list rows from the listing HTML and enriches matched candidates from job-detail pages.",
    },
    "krisp_html": {
        "url_shape": "`https://krisp.ai/careers/`",
        "filters": "none",
        "limitations": "Enumerates direct /jobs/<slug> links and enriches from each job-detail page.",
    },
    "kula_rss": {
        "url_shape": "Kula-hosted careers page `https://careers.kula.ai/<company>`; the provider reads its public feed at `/<company>/feed`.",
        "filters": "none",
        "limitations": "Reads the whole board from one RSS request and merges the feed's per-office items by job id. Matches terms against title, department, locations, workplace, and employment type; descriptions come from the feed. A response that is not an RSS feed fails the source; an empty channel is a `complete` empty board; items without a job id are skipped and report `partial`.",
    },
    "leastauthority_careers": {
        "url_shape": "Least Authority careers page.",
        "filters": "none",
        "limitations": "Coverage marker provider; may emit no candidates when no current listing links are exposed.",
    },
    "knds_jobboard": {
        "url_shape": "`https://jobs.knds.de/content/search/?locale=de_DE`",
        "filters": "none",
        "limitations": "Uses visible KNDS job-detail links when static links are present, then falls back to the public Recruiting Solutions search API.",
    },
    "lever_json": {
        "url_shape": "`https://jobs.lever.co/<organization>`",
        "filters": "none",
        "limitations": "Uses Lever public postings JSON.",
    },
    "lifeatspotify_api": {
        "url_shape": "`https://www.lifeatspotify.com/jobs`",
        "filters": "none",
        "limitations": "Uses the public api.lifeatspotify.com job search and detail endpoints; details fetched for matched candidates only.",
    },
    "neclab_jobs": {
        "url_shape": "NEC Laboratories Europe jobs page.",
        "filters": "none",
        "limitations": "Static page provider for visible job links.",
    },
    "notion_site": {
        "url_shape": "Public Notion page `https://<workspace>.notion.site/<Page-Title>-<32-hex-page-id>` that embeds a jobs database.",
        "filters": "none",
        "limitations": "Reads the page and each embedded database through Notion's undocumented public `/api/v3` endpoints (`loadPageChunk`, `queryCollection`, 200 rows per database) and matches terms against the row title and text properties; property values such as deadlines go into notes. Description enrichment reads each matched row's page blocks through `loadPageChunk` (never the JavaScript-only HTML). Both follow the page's `loadPageChunk` cursor for up to 10 chunks; a careers page with more reports `partial`, and posting pages stop at the enrichment deadline. A page response without a `recordMap` fails the source; a database query without a `blockIds` list, or row ids that do not resolve to a readable record, report `partial`.",
    },
    "partisia_site": {
        "url_shape": "Partisia careers/company site URLs.",
        "filters": "none",
        "limitations": "Coverage marker provider for pages that may not expose current job links.",
    },
    "pcd_team": {
        "url_shape": "`https://pcd.team/jd`",
        "filters": "none",
        "limitations": "Static PCD Team provider with detail-section extraction.",
    },
    "personio_page": {
        "url_shape": "`https://<organization>.jobs.personio.de/`",
        "filters": "none",
        "limitations": "Extracts Personio jobs from embedded page payloads, falling back to the tenant /xml feed when the page payload is missing.",
    },
    "phenom_html": {
        "url_shape": "Phenom-hosted `https://<host>/<locale-path>/search-results` page, optionally with `keywords=` and other native query parameters, e.g. `https://careers.bcg.com/global/en/search-results?keywords=BCG%20X`.",
        "filters": "encode `keywords=` and other native Phenom parameters in the source URL",
        "limitations": "Lists the whole board once at up to 500 jobs per page and matches terms locally against title, teaser, skills, category and location; URL keywords act as a scope filter. If that listing is incomplete or needs more than 20 pages, also runs one keyword search per term with a cap of 5 result pages each. Opens matched job-detail pages for the embedded description. Starts to fetch no page after 900 seconds, but a fetch that started in time can still use up its three attempts; jobs left without a description by then make the coverage partial.",
    },
    "pinpoint_api": {
        "url_shape": "`https://<company>.pinpointhq.com/`",
        "filters": "none",
        "limitations": "Reads the board's public `postings.json` feed in one request and matches terms against title, department, division, location, and the posting description. A feed without a `data` list fails the source; matching postings with no URL or path are skipped and reported as `partial`.",
    },
    "qedit_inline": {
        "url_shape": "QEDIT careers page.",
        "filters": "none",
        "limitations": "Static inline careers-page provider.",
    },
    "qusecure_careers": {
        "url_shape": "QuSecure careers page.",
        "filters": "none",
        "limitations": "Coverage marker provider for pages without direct current listing links.",
    },
    "recruitee_inline": {
        "url_shape": "Recruitee-hosted careers page exposing embedded app config.",
        "filters": "none",
        "limitations": "Depends on the page retaining Recruitee embedded data attributes.",
    },
    "rheinmetall_html": {
        "url_shape": "Rheinmetall current jobs page, including encoded native filters in the source URL.",
        "filters": "encode Rheinmetall native filters in the source URL",
        "limitations": "Parses Rheinmetall result-card HTML and pagination.",
    },
    "smartrecruiters_api": {
        "url_shape": "`https://careers.smartrecruiters.com/<CompanyIdentifier>` or `https://jobs.smartrecruiters.com/<CompanyIdentifier>`",
        "filters": "none",
        "limitations": "Pages the public postings API (100 per page, capped at 20 pages) and matches terms against title, function, department, location, level, and custom-field labels; the list API carries no description text. A page without a `content` list and integer `totalFound` fails the source; `partial` when fewer postings are enumerated than `totalFound` or matching postings lack an id.",
    },
    "secunet_jobboard": {
        "url_shape": "secunet careers or `https://jobs.secunet.com/` page with `*-j<id>.html` job links.",
        "filters": "none",
        "limitations": "Only links matching the secunet job-detail URL pattern are enumerated.",
    },
    "sennheiser_rss": {
        "url_shape": "`https://jobs.sennheiser.com/`",
        "filters": "none",
        "limitations": "Reads the full jobs.sennheiser.com RSS feed in a single fetch.",
    },
    "successfactors_rss": {
        "url_shape": "SAP SuccessFactors / Jobs2Web careers URL; the RSS endpoint is derived from its origin.",
        "filters": "encode a non-default `locale` in the source URL query",
        "limitations": "Runs one official RSS keyword search per configured term; each feed may be capped by SuccessFactors.",
    },
    "service_bund_links": {
        "url_shape": "Official employer page exposing `service.bund.de/.../IMPORTE/Stellenangebote/...` links.",
        "filters": "none",
        "limitations": "Enumerates direct service.bund job-detail links from the source page.",
    },
    "service_bund_search": {
        "url_shape": "`https://www.service.bund.de/Content/DE/Stellen/Suche/Formular.html...`",
        "filters": "encode service.bund native filters in the source URL",
        "limitations": "Parses service.bund search results and next-page tokens.",
    },
    "softgarden_html": {
        "url_shape": "`https://<tenant>.softgarden.io/<language>/vacancies`",
        "filters": "`jobcategory`, `location`, and `company`",
        "limitations": "Parses static Softgarden vacancy cards and opens matched detail pages for role-section snippets.",
    },
    "teamtailor_api": {
        "url_shape": "Teamtailor-hosted careers site exposing `/jobs.json` at the site root.",
        "filters": "none",
        "limitations": "Reads the standard Teamtailor jobs.json feed; locations come from embedded jobposting address data.",
    },
    "thales_browser": {
        "url_shape": "`https://careers.thalesgroup.com/global/en/search-results`",
        "filters": "none",
        "limitations": "Requires Playwright; HTML provider is preferred when embedded payloads are available.",
    },
    "thales_html": {
        "url_shape": "`https://careers.thalesgroup.com/global/en/search-results`",
        "filters": "none",
        "limitations": "Parses embedded Phenom-style search payloads and Thales job links.",
    },
    "trailofbits_browser": {
        "url_shape": "`https://trailofbits.com/careers/`",
        "filters": "none",
        "limitations": "Requires Playwright and extracts visible Workable application links.",
    },
    "ultipro_api": {
        "url_shape": "`https://recruiting2.ultipro.com/<tenant>/JobBoard/<board-guid>/...`",
        "filters": "none",
        "limitations": "Pages the LoadSearchResults JSON endpoint (up to 10 pages of 100).",
    },
    "verfassungsschutz_rss": {
        "url_shape": "Verfassungsschutz jobs source; provider reads the official jobs RSS feed.",
        "filters": "none",
        "limitations": "Uses RSS plus detail-page enrichment where reachable.",
    },
    "workable_api": {
        "url_shape": "`https://apply.workable.com/<board>/`",
        "filters": "none",
        "limitations": "Uses the Workable public v3 board endpoint, following `nextPage` tokens (10 jobs per page, capped at 30 pages); reports `partial` when fewer jobs are enumerated than the board total or matching jobs lack a shortcode. A page without a `results` list and integer `total` fails the source.",
    },
    "workday_api": {
        "url_shape": "`https://<tenant>.wd<region>.myworkdayjobs.com/<site>`",
        "filters": "none",
        "limitations": "Supports standard Workday candidate API search; source URL must expose a compatible Workday host. Lists the whole board once when that takes at most 3 pages per configured term (up to 50 pages), otherwise searches per term. The listing scan honors `Retry-After` with a 120-second cooldown allowance and a ceiling of 1,000 physical listing requests per source. Listing and detail requests share origin cooldowns. Previously found vacancies stay available while details wait. Failed pages get bounded recovery, including pages with incomplete rows. Five consecutive failures can pause the scan, and missing pages are reported as `partial`.",
    },
    "yc_jobs_board": {
        "url_shape": "`https://www.ycombinator.com/jobs/role/<role>`",
        "filters": "none",
        "limitations": "Parses the YC jobs Next.js payload for the configured role board.",
    },
}


def _markdown_cell(value: str) -> str:
    return value.replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ").strip()


def render_discovery_modes_markdown() -> str:
    registry = load_registry()
    missing_details = sorted(set(registry) - set(MODE_DETAILS))
    if missing_details:
        raise RuntimeError("Missing discovery-mode docs for: " + ", ".join(missing_details))

    lines = [
        "# Discovery Modes",
        "",
        "> Generated read-only summary. Do not edit this file directly.",
        "> Run `./.venv/bin/python scripts/render_discovery_modes_md.py` after changing provider registry entries.",
        "",
        "Discovery source support lives behind `discovery_mode` provider adapters registered under `scripts/discover/sources/`.",
        "New source support should usually add or extend one of these provider modules rather than editing `scripts/discover_jobs.py`.",
        "",
        "## Modes",
        "",
    ]

    for mode, adapter in sorted(registry.items()):
        module = adapter.discover.__module__
        function = adapter.discover.__name__
        requirements = ", ".join(f"`{requirement}`" for requirement in adapter.requires) or "none"
        fixture_path = ROOT / "tests" / "fixtures" / "sources" / mode
        fixtures = f"`tests/fixtures/sources/{mode}/`" if fixture_path.exists() else "none"
        details = MODE_DETAILS[mode]
        lines.extend(
            [
                f"### `{_markdown_cell(mode)}`",
                "",
                f"- Provider: `{_markdown_cell(module)}` / `{_markdown_cell(function)}`",
                f"- Emits candidates: {'yes' if adapter.emits_candidates else 'no'}",
                f"- URL/source shape: {details['url_shape']}",
                f"- Supported filters/options: {details['filters']}",
                f"- Contract fixtures: {fixtures}",
                f"- Requirements: {requirements}",
                f"- Known limitations: {details['limitations']}",
                "",
            ]
        )
    lines.append("")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT), help="Markdown output path")
    parser.add_argument("--check", action="store_true", help="Fail if the output file is stale")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    output_path = Path(args.output)
    rendered = render_discovery_modes_markdown()
    if args.check:
        current = output_path.read_text() if output_path.exists() else ""
        if current == rendered:
            return 0
        diff = "\n".join(
            difflib.unified_diff(
                current.splitlines(),
                rendered.splitlines(),
                fromfile=str(output_path),
                tofile="generated",
                lineterm="",
            )
        )
        print(f"Discovery mode docs are out of date. Run: ./.venv/bin/python scripts/render_discovery_modes_md.py\n{diff}", file=sys.stderr)
        return 1

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
