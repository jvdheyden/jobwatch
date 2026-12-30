"""Small wire examples for HTTP paths which a one-response fixture cannot exercise.

A read credits only jobs independently identifiable and matched by that point.
The fragment selects the route, search term, cursor or POST parameter on the wire.
"""

import json
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError


@dataclass(frozen=True)
class Read:
    role: str
    body: object
    fragment: str = ""
    jobs: tuple[str, ...] = ()
    post: bool = False
    rule: str = ""  # Searchable only after this supplement succeeds.
    browser_trigger: HTTPError | None = None


@dataclass(frozen=True)
class Case:
    reads: list[Read]
    terms: tuple[str, ...] = ("security",)
    url: str = ""
    source: str = ""


@dataclass(frozen=True)
class Pack:
    root: Path
    jobs: tuple[str, ...]
    url: str

    @property
    def html(self):
        return (self.root / "response.html").read_text()

    @property
    def data(self):
        return json.loads((self.root / "response.json").read_text())


def single(pack, monkeypatch):
    body = pack.html if (pack.root / "response.html").exists() else pack.data
    terms = json.loads((pack.root / "contract.json").read_text())["terms"]
    return [Case([Read("listing", body, jobs=pack.jobs)], tuple(terms))]


def ashby_api(p, monkeypatch):
    detail = {"data": {"jobPosting": {"descriptionHtml": "<p>Build secure systems</p>"}}}
    return [Case([Read("listing", p.data, "ApiJobBoardWithTeams", p.jobs, post=True),
                  Read("detail", detail, "job-1", post=True)])]


ashby_html = ashby_api


def auswaertiges_amt_json(p, monkeypatch):
    verification = HTTPError("https://www.auswaertiges-amt.de/.enodia/challenge", 400, "Verification", {}, None)
    return [Case([Read("setup", p.html, "/stellenanzeigen", browser_trigger=verification),
                  Read("listing", p.data, "/ajax/json-filterlist/", p.jobs)])]


def avature_html(p, monkeypatch):
    origin = p.url.split("/careers/")[0].removesuffix("/en_US")
    first = '<div aria-label="2 results"><a href="/careers/JobDetail/Security/1">Security Engineer</a></div>'
    second = '<a href="/careers/JobDetail/Security/2">Security Analyst</a>'
    return [Case([Read("listing", first, "SearchJobs", (origin + "/careers/JobDetail/Security/1",)),
                  Read("page", second, "jobOffset=1", (origin + "/careers/JobDetail/Security/2",))])]


harman_html = avature_html


def bamboohr_api(p, monkeypatch):
    listing = {"result": [{"id": 42, "jobOpeningName": "Security Engineer"},
                          {"id": 43, "jobOpeningName": "Engineer"}]}
    detail = {"result": {"jobOpening": {"description": "Build security tools."}}}
    return [Case([Read("listing", listing, "/list", p.jobs),
                  Read("detail", detail, "/42/detail"),
                  Read("match", detail, "/43/detail", ("https://example.bamboohr.com/careers/43",))])]


def bnd_career_search(p, monkeypatch):
    second = p.html.replace("security-engineer", "analyst").replace("Security Engineer", "Privacy Analyst")
    return [Case([Read("listing", p.html, "security", p.jobs),
                  Read("search", second, "privacy", (p.jobs[0].replace("security-engineer", "analyst"),))],
                 ("security", "privacy"))]


def bosch_autocomplete(p, monkeypatch):
    second = {"found": 1, "hits": [{"document": {"data": {
        "title": "Privacy Analyst", "applicationUrl": "https://jobs.bosch.com/privacy"}}}]}
    return [Case([Read("listing", p.data, "query=security", p.jobs),
                  Read("search", second, "query=privacy", ("https://jobs.bosch.com/privacy",))],
                 ("security", "privacy"))]


def browser(p, monkeypatch):
    monkeypatch.setattr("discover.sources.browser.GIZ_RESULTS_PAGE_SIZE", 1)
    urls = [f"https://jobs.giz.de/{n}" for n in range(1, 4)]

    def result(index, count):
        job = {"PositionURI": urls[index], "PositionTitle": "Security Analyst"}
        return {"SearchResult": {"SearchResultCountAll": count,
                                 "SearchResultItems": [{"MatchedObjectDescriptor": job}]}}

    return [Case([Read("listing", result(0, 2), "security", (urls[0],)),
                  Read("page", result(1, 2), '"FirstItem":2', (urls[1],)),
                  Read("search", result(2, 1), "privacy", (urls[2],)),
                  *(Read("detail", "Location: Berlin. Build secure systems.", url) for url in urls)],
                 ("security", "privacy"), "https://jobs.giz.de/index.php?ac=search_result", "GIZ Career Opportunities")]


def bundeswehr_jobsuche(p, monkeypatch):
    monkeypatch.setattr("discover.sources.bundeswehr.BUNDESWEHR_ODATA_PAGE_SIZE", 1)
    prefix = "https://bewerbung.bundeswehr-karriere.de/erece/portal/index.html?job="

    def page(guid):
        return {"d": {"results": [{"PinstGuid": guid, "Title": "Security Engineer", "SearchCategory": "0021"}]}}

    odata = Case([Read("setup", "2", "/$count"),
                  Read("listing", page("IT"), "$skip=0", (prefix + "IT",)),
                  Read("page", page("WEB"), "$skip=1", (prefix + "WEB",)),
                  *(Read("detail", {"d": {"PinstGuid": guid, "JobDesc": "Maintain services."}},
                         f"PinstGuid='{guid}'") for guid in ("IT", "WEB")),
                  *(Read("section", "0", f"eq '{code}'") for code in ("0026", "0022", "0027", "0023", "0028")),
                  Read("section", "0", "Keywords")])
    # A gateway error in place of the OData count selects the profile catalog.
    # It provides valid posting links but can never certify full enumeration.
    profiles = p.html + '<a class="jobtitle" href="/security-analyst-423">Security Analyst</a>'
    fallback = Case([Read("setup", "<h1>Gateway unavailable</h1>", "/$count"),
                     Read("fallback", profiles, "/jobsuche", (*p.jobs, prefix + "security-analyst-423")),
                     Read("detail", "Build secure systems.", "/security-engineer-417"),
                     Read("detail", "Assess security.", "/security-analyst-423")])
    return [odata, fallback]


def demant_rss(p, monkeypatch):
    later = "https://careers.example.com/Example/job/Privacy/999"
    feed = (f"<rss><channel><item><title>Privacy Analyst</title><link>{later}</link>"
            "<description>Privacy</description></item></channel></rss>")
    return [Case([Read("listing", p.html, "keywords=security", p.jobs),
                  Read("search", feed, "keywords=privacy", (later,))], ("security", "privacy"))]


successfactors_rss = demant_rss


def ecb_avature_rss(p, monkeypatch):
    detail = ('<p class="paragraph"><span data-map="item-title"><strong>Place of work</strong></span>'
              '<span data-map="item-value">Frankfurt</span></p>')
    return [Case([Read("listing", p.html, "/feed/", p.jobs),
                  Read("track", detail, "/14067", rule="frankfurt")])]


def eightfold_api(p, monkeypatch):
    prefix = p.url + "/job/"
    infineon = p.root.name == "infineon_api"

    def result(n, count, title):
        return {"data": {"count": count, "positions": [
            {"id": n, "name": title, "positionUrl": f"/careers/job/{n}"}]}}

    reads = [Read("listing", result(1, 2, "Cryptography Engineer"), "query=cryptography", (prefix + "1",)),
             Read("page", result(2, 2, "Cryptography Analyst"), "start=1", (prefix + "2",)),
             Read("search", result(3, 1, "Security Analyst"), "query=security", (prefix + "3",))]
    if infineon:
        reads.extend(Read("detail", p.html, "/job/" + n) for n in "123")
    cases = [Case(reads, ("cryptography", "security"))]
    if infineon:
        mixed = result(1, 2, "Cryptography Engineer")
        mixed["data"]["positions"].append({"id": 2, "name": "Engineer", "positionUrl": "/careers/job/2"})
        cases.append(Case([Read("listing", mixed, "query=cryptography", p.jobs),
                           Read("detail", p.html, "/job/1"),
                           Read("match", p.html, "/job/2", (prefix + "2",))], ("cryptography",)))
    return cases


infineon_api = eightfold_api


def enbw_phenom(p, monkeypatch):
    first = p.html.replace('"totalHits":1', '"totalHits":2')
    return [Case([Read("listing", first, "keywords=security", p.jobs),
                  Read("page", p.html.replace("23176", "23177"), "from=1",
                       (p.jobs[0].replace("23176", "23177"),)),
                  Read("search", p.html.replace("23176", "23178"), "keywords=privacy",
                       (p.jobs[0].replace("23176", "23178"),))], ("security", "privacy"))]


def factorial(p, monkeypatch):
    listing = ('<a href="/job_posting/security-engineer-123">Apply</a>'
               '<a href="/job_posting/analyst-456">Apply</a>')
    return [Case([Read("setup", listing), Read("match", p.html, "/security-engineer-123", p.jobs),
                  Read("match", p.html.replace("Engineer", "Analyst"), "/analyst-456",
                       ("https://example.factorialhr.com/job_posting/analyst-456",))])]


def getro_api(p, monkeypatch):
    def result(n):
        return {"results": {"count": 2, "jobs": [
            {"id": str(n), "title": "Security Engineer", "url": f"https://example.test/jobs/{n}"}]}}

    return [Case([Read("setup", p.html, "/jobs"),
                  Read("listing", result(1), '"page": 0', ("https://example.test/jobs/1",), post=True),
                  Read("page", result(2), '"page": 1', ("https://example.test/jobs/2",), post=True)])]


def hackernews_jobs(p, monkeypatch):
    more = '<a href="jobs?next=5" class="morelink" rel="next">More</a>'
    second = p.html.replace("security-engineer", "security-analyst").replace('id="1"', 'id="5"')
    return [Case([Read("listing", p.html + more, "/jobs", p.jobs),
                  Read("page", second, "next=5", ("https://example.com/jobs/security-analyst",))])]


def hackernews_whoishiring_api(p, monkeypatch):
    api = "https://hacker-news.firebaseio.com/v0/"
    data = p.data
    data[api + "item/102.json"]["text"] = "Example | Security Engineer | Remote | Full-time"
    return [Case([Read("setup", data[api + route], route)
                  for route in ["user/whoishiring.json", "item/200.json", "item/100.json"]] + [
        Read("listing", data[api + "item/101.json"], "item/101", p.jobs),
        Read("section", data[api + "item/102.json"], "item/102", ("https://news.ycombinator.com/item?id=102",)),
    ], ("cryptography", "security"))]


def html(p, monkeypatch):
    bwi = "https://www.bwi.de/karriere/stellenangebote/job/"
    return [
        *single(p, monkeypatch),
        Case([Read("listing", '<a href="/careers/security/">Security Engineer</a>', "/careers/",
                   ("https://dualitytech.com/careers/security",))], url="https://dualitytech.com/careers/"),
        Case([Read("setup", f'<a href="{bwi}42">Engineer</a><a href="{bwi}43">Analyst</a>'),
              Read("match", "Stellen-ID: 42 Engineer Stellenbeschreibung Security", "/job/42", (bwi + "42",)),
              Read("match", "Stellen-ID: 43 Analyst Stellenbeschreibung Security", "/job/43", (bwi + "43",))],
             url="https://www.bwi.de/karriere/stellenangebote"),
        Case([Read("listing", '<a href="/career/ai-specialist/">More info</a>', "/careers/",
                   ("https://amododesign.com/career/ai-specialist",)),
              Read("track", '<h1>Field Specialist</h1><div class="career-body prose">Build AI hardware.</div>',
                   "/career/ai-specialist", rule="hardware")], ("specialist",), "https://amododesign.com/careers/"),
    ]


def ibm_api(p, monkeypatch):
    monkeypatch.setattr("discover.sources.ibm.IBM_RESULTS_PAGE_SIZE", 1)

    def result(n):
        return {"hits": {"total": {"value": 2}, "hits": [
            {"_id": str(n), "_source": {"title": "Security Engineer", "url": f"https://careers.ibm.com/job/{n}"}}]}}

    return [Case([Read("listing", result(1), '"from": 0', ("https://careers.ibm.com/job/1",), post=True),
                  Read("page", result(2), '"from": 1', ("https://careers.ibm.com/job/2",), post=True)])]


def jobvite_html(p, monkeypatch):
    return [Case([Read("listing", p.html, jobs=p.jobs),
                  Read("detail", "<p>Build secure systems.</p>", p.jobs[0])])]


softgarden_html = jobvite_html


def knds_jobboard(p, monkeypatch):
    prefix = "https://jobs.knds.de/job-invite/"
    return [
        Case([Read("listing", p.html, "/content/search/", p.jobs),
              Read("section", p.html.replace("12345", "12346"), "/viewalljobs/",
                   (p.jobs[0].replace("12345", "12346"),))]),
        Case([Read("setup", "<p>Search</p>", "/content/search/"),
              Read("listing", {"value": [{"jobId": 100, "title": "Security Engineer"}]},
                   "/.*security.*/", (prefix + "100?locale=de_DE",), post=True),
              Read("search", {"value": [{"jobId": 101, "title": "Privacy Analyst"}]},
                   "/.*privacy.*/", (prefix + "101?locale=de_DE",), post=True)], ("security", "privacy")),
    ]


def krisp_html(p, monkeypatch):
    listing = p.html + '<a href="/jobs/senior-engineer/">Engineer</a>'
    return [Case([Read("listing", listing, "/careers", p.jobs),
                  Read("detail", p.html, "/jobs/senior-security-engineer"),
                  Read("match", p.html, "/jobs/senior-engineer", ("https://krisp.ai/jobs/senior-engineer",))])]


def lifeatspotify_api(p, monkeypatch):
    api = "https://api.lifeatspotify.com/wp-json/animal/v1/job"
    return [Case([Read("listing", p.data[api + "/search"], "/search", p.jobs),
                  Read("track", p.data[api + "/single/sec-eng"], "/single/sec-eng", rule="creator platform")])]


def notion_site(p, monkeypatch):
    def chunk(n):
        return {"recordMap": {"block": {f"view-{n}": {"value": {
            "type": "collection_view", "space_id": "space", "collection_id": f"collection-{n}",
            "view_ids": [f"view-{n}"]}}}}}

    def collection(n):
        row = f"aaaaaaaa-0000-0000-0000-00000000000{n}"
        return {"result": {"reducerResults": {"collection_group_results": {"blockIds": [row]}}},
                "recordMap": {"block": {row: {"value": {"properties": {"title": [["Security Engineer"]]}}}}}}

    return [Case([Read("setup", dict(chunk(1), cursor={"stack": ["second"]}), "/loadPageChunk", post=True),
                  Read("cursor", chunk(2), '"second"', post=True),
                  Read("listing", collection(1), "collection-1", p.jobs, post=True),
                  Read("section", collection(2), "collection-2",
                       ("https://example.notion.site/aaaaaaaa000000000000000000000002",), post=True)])]


def partisia_site(p, monkeypatch):
    return [Case([Read("listing", p.html, p.url), Read("section", p.html, "partisiafoundation.com")])]


def personio_page(p, monkeypatch):
    first, second = (p.url + "job/" + n for n in ("42", "43"))
    jobs = [{"name": "Platform Security Engineer", "office": "Berlin", "id": "42"},
            {"name": "Security Analyst", "office": "Berlin", "id": "43"}]
    feed = "<workzag-jobs>" + "".join(
        f"<position><id>{job['id']}</id><name>{job['name']}</name><office>Berlin</office>"
        "<jobDescriptions><jobDescription><name>Tasks</name><value>Build a sustainability platform.</value>"
        "</jobDescription></jobDescriptions></position>" for job in jobs
    ) + "</workzag-jobs>"

    def listing():
        payload = json.dumps({"jobs": jobs})
        return f"<script>self.__next_f.push([1,{json.dumps(payload)}])</script>"

    track = Case([Read("listing", listing(), jobs=(first, second)),
                  Read("track", feed, "/xml", rule="sustainability")])
    del jobs[1]["id"]
    identity = Case([Read("listing", listing(), jobs=(first,)), Read("identity", feed, "/xml", (second,))])
    jobs[1]["id"] = "43"
    del jobs[1]["office"]
    match = Case([Read("listing", listing(), jobs=(first,)), Read("match", feed, "/xml", (second,))], ("berlin",))
    return [track, identity, match]


def phenom_html(p, monkeypatch):
    def board(n, count):
        jobs = [{"jobId": str(n), "title": "Security Engineer"}] if n else []
        return "phApp.ddo = " + json.dumps({"eagerLoadRefineSearch": {"totalHits": count, "data": {"jobs": jobs}}})

    prefix = "https://careers.bcg.com/global/en/job/"
    first = (prefix + "42/security-engineer",)
    second = (prefix + "43/security-engineer",)
    details = [Read("detail", "<p>Build services.</p>", f"/job/{n}/") for n in (42, 43)]
    return [Case([Read("listing", board(42, 2), "search-results", first),
                  Read("page", board(43, 2), "from=1", second), *details]),
            Case([Read("setup", board(None, 0), "search-results"),
                  Read("listing", board(42, 1), "keywords=security", first),
                  Read("search", board(43, 1), "keywords=privacy", second), *details], ("security", "privacy"))]


def rheinmetall_html(p, monkeypatch):
    link = '<a class="cursor-pointer inline-flex">2</a>'
    return [Case([Read("listing", p.html + link, jobs=p.jobs),
                  Read("page", p.html.replace("123456", "123457"), "page=2",
                       (p.jobs[0].replace("123456", "123457"),))])]


def secunet_jobboard(p, monkeypatch):
    detail = ('<script type="application/ld+json">{"@type":"JobPosting","title":"Security Engineer",'
              '"responsibilities":"Support Linux."}</script>')
    return [Case([Read("listing", p.html, jobs=p.jobs), Read("track", detail, "-j123.html", rule="linux")])]


def _solr(curated_url=""):
    root = "https://service.bund.de/stellenangebote"
    urls = [f"{root}/stellenangebote-detail/{n}" for n in (1, 2, 3)]

    def card(url):
        return (f'<h3 class="results-list__title"><a href="{url}">Security Engineer</a></h3>'
                '<p class="results-list__meta results-list__meta--provider">BSI | Bonn</p>')

    more = '<a class="page-forward" href="?tx_solr%5Bpage%5D=2">Weiter</a>'
    reads = [Read("listing", card(urls[0]) + more, "tx_solr[q]=security", (urls[0],)),
             Read("page", card(urls[1]), "tx_solr[page]=2", (urls[1],))]
    if curated_url:
        landing = f'<a href="{root}?tx_solr%5Bq%5D=security">Stellenangebote</a>'
        reads.insert(0, Read("setup", landing, curated_url))
    else:
        reads.append(Read("search", card(urls[2]), "tx_solr[q]=privacy", (urls[2],)))
    detail = '<script type="application/ld+json">{"@type":"JobPosting","description":"Technical advisory."}</script>'
    reads.extend(Read("detail", detail, url) for url in urls[:2 if curated_url else 3])
    return Case(reads, ("security", "privacy"), curated_url or root)


def service_bund_links(p, monkeypatch):
    return [*single(p, monkeypatch), _solr(p.url)]


def service_bund_search(p, monkeypatch):
    more = '<li class="next"><button name="gtp" value="second"></button></li>'
    urls = [p.jobs[0].replace("/1.html", f"/{n}.html") for n in (1, 2, 3)]
    legacy = Case([Read("listing", p.html + more, "security", (urls[0],)),
                  Read("page", p.html.replace("/1.html", "/2.html"), "gtp=second", (urls[1],)),
                  Read("search", p.html.replace("/1.html", "/3.html"), "privacy", (urls[2],)),
                  *(Read("detail", "Build secure systems.", url) for url in urls)], ("security", "privacy"))
    return [legacy, _solr()]


def smartrecruiters_api(p, monkeypatch):
    monkeypatch.setattr("discover.sources.smartrecruiters.PAGE_SIZE", 1)

    def result(n):
        return {"totalFound": 2, "content": [{"id": str(n), "name": "Security Engineer"}]}

    return [Case([Read("listing", result(6000000001), "offset=0", p.jobs),
                  Read("page", result(6000000002), "offset=1",
                       ("https://jobs.smartrecruiters.com/Example/6000000002-security-engineer",))])]


def thales_html(p, monkeypatch):
    monkeypatch.setattr("discover.sources.thales.THALES_RESULTS_PAGE_SIZE", 1)
    detail = '<script type="application/ld+json">{"@type":"JobPosting","description":"Build systems."}</script>'
    return [Case([Read("listing", p.html.replace('"totalHits":1', '"totalHits":2'), "keywords=security", p.jobs),
                  Read("page", p.html.replace("123", "124"), "from=1", (p.jobs[0].replace("123", "124"),)),
                  Read("search", p.html.replace("123", "125"), "keywords=privacy", (p.jobs[0].replace("123", "125"),)),
                  *(Read("detail", detail, f"/job/{n}/") for n in (123, 124, 125))], ("security", "privacy"))]


def ultipro_api(p, monkeypatch):
    monkeypatch.setattr("discover.sources.ultipro.ULTIPRO_PAGE_SIZE", 1)

    def result(n):
        return {"totalCount": 2, "opportunities": [{"Id": f"op-{n}", "Title": "Security Engineer"}]}

    return [Case([Read("listing", result(1), '"Skip": 0', p.jobs, post=True),
                  Read("page", result(2), '"Skip": 1', (p.jobs[0].replace("op-1", "op-2"),), post=True)])]


def verfassungsschutz_rss(p, monkeypatch):
    return [Case([Read("listing", p.html, jobs=p.jobs),
                  Read("detail", "<p>Engineering</p>", "security-engineer.html"),
                  Read("match", '<meta name="description" content="Security role">', "verwaltung.html",
                       ("https://www.verfassungsschutz.de/SharedDocs/stellenangebote/verwaltung.html",))])]


def workable_api(p, monkeypatch):
    return [Case([Read("listing", dict(p.data, total=2, nextPage="second"), "/jobs", p.jobs, post=True),
                  Read("page", {"total": 2, "results": [{"shortcode": "SEC124", "title": "Security Analyst"}]},
                       '"token": "second"', ("https://apply.workable.com/example/j/SEC124",), post=True)])]


def workday_api(p, monkeypatch):
    monkeypatch.setattr("discover.sources.workday.WORKDAY_RESULTS_PAGE_SIZE", 1)

    def result(n, count):
        return {"total": count, "jobPostings": [{"title": "Security Engineer", "externalPath": f"/job/{n}"}]}

    first, second = (p.url + "/job/" + str(i) for i in (123, 124))
    detail = {"jobPostingInfo": {"jobDescription": "Build secure systems."}}
    details = [Read("detail", detail, f"/job/{n}") for n in (123, 124)]
    return [Case([Read("listing", result(123, 2), '"offset": 0', (first,), post=True),
                  Read("page", result(124, 2), '"offset": 1', (second,), post=True), *details]),
            Case([Read("listing", result(123, 50), '"searchText": ""', (first,), post=True),
                  Read("search", result(123, 1), '"searchText": "security"', post=True),
                  Read("search", result(124, 1), '"searchText": "privacy"', (second,), post=True),
                  *details], ("security", "privacy"))]
