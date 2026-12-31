from pathlib import Path
import requests
import time
import json
from datetime import date

import pandas as pd
import pytest

from h1b_tracker import ats, check, discover, extract, names
from h1b_tracker.ats import Job


# ---------------------------------------------------------------- names
def test_normalize_merges_variants():
    assert names.normalize("Stripe, Inc.") == names.normalize("STRIPE INC") == "stripe"
    assert names.normalize("Acme Software L.L.C.") == "acme software"
    assert names.normalize("The Home Depot, Inc.") == "home depot"


def test_slug_candidates():
    c = names.slug_candidates("Scale AI, Inc.")
    assert c[:2] == ["scaleai", "scale-ai"] and "scale" in c
    assert names.slug_candidates("Databricks Inc")[0] == "databricks"


# ---------------------------------------------------------------- extract
def _lca_rows():
    base = dict(CASE_STATUS="Certified", VISA_CLASS="H-1B", DECISION_DATE="2026-03-01",
                SOC_CODE="15-1252.00", SOC_TITLE="Software Developers", TOTAL_WORKER_POSITIONS="1",
                TRADE_NAME_DBA=None, EMPLOYER_CITY="SAN FRANCISCO", EMPLOYER_STATE="CA",
                EMPLOYER_FEIN="12-3456789", NAICS_CODE="541511", RECEIVED_DATE="2026-02-01",
                WORKSITE_CITY="SEATTLE", WORKSITE_STATE="WA", WAGE_RATE_OF_PAY_FROM="150000",
                WAGE_RATE_OF_PAY_TO="", WAGE_UNIT_OF_PAY="Year", PW_WAGE_LEVEL="II")
    return [
        {**base, "CASE_NUMBER": "I-1", "EMPLOYER_NAME": "Stripe, Inc.", "JOB_TITLE": "Software Engineer"},
        {**base, "CASE_NUMBER": "I-2", "EMPLOYER_NAME": "STRIPE INC", "JOB_TITLE": "Data Scientist",
         "SOC_CODE": "15-2051.00", "DECISION_DATE": "2026-05-02", "WAGE_RATE_OF_PAY_FROM": "60.00",
         "WAGE_UNIT_OF_PAY": "Hour", "PW_WAGE_LEVEL": "III"},
        {**base, "CASE_NUMBER": "I-3", "EMPLOYER_NAME": "Stripe, Inc.", "JOB_TITLE": "x", "CASE_STATUS": "Denied"},
        {**base, "CASE_NUMBER": "I-4", "EMPLOYER_NAME": "Mate Pty", "JOB_TITLE": "x", "VISA_CLASS": "E-3 Australian"},
        {**base, "CASE_NUMBER": "I-5", "EMPLOYER_NAME": "Clinic LLC", "JOB_TITLE": "Physician",
         "SOC_CODE": "29-1215.00", "EMPLOYER_STATE": "TX"},
        {**base, "CASE_NUMBER": "I-1", "EMPLOYER_NAME": "Stripe, Inc.", "JOB_TITLE": "Software Engineer"},  # dup
    ]


def test_extract_from_xlsx(tmp_path):
    raw = tmp_path / "raw"
    raw.mkdir()
    pd.DataFrame(_lca_rows()).to_excel(raw / "LCA_Disclosure_Data_FY2026_Q4.xlsx", index=False)
    pd.DataFrame([{"CASE_NUMBER": "I-1", "WORKSITE_CITY": "SF"}]).to_excel(
        raw / "LCA_Worksites_FY2026_Q4.xlsx", index=False)

    frames = [df for f in extract.find_input_files(raw) if (df := extract.read_file(f)) is not None]
    assert len(frames) == 1  # worksites file skipped

    companies = extract.build_companies(frames)
    by_key = {c["company_key"]: c for c in companies}
    assert set(by_key) == {"stripe", "clinic"}  # denied + E-3 rows dropped, dup merged
    assert by_key["stripe"]["lca_count"] == 2
    assert by_key["stripe"]["last_decision_date"] == "2026-05-02"
    assert companies[0]["company_key"] == "stripe"

    s = by_key["stripe"]
    assert (s["median_salary"], s["min_salary"], s["max_salary"]) == ("137400", "124800", "150000")
    assert s["wage_levels"] == "II:1 III:1" and s["top_worksites"] == "Seattle, WA"
    assert set(s["top_job_titles"].split(" | ")) == {"Data Scientist (1)", "Software Engineer (1)"}

    _, roles = extract.build_companies(frames, with_roles=True)
    ds = next(r for r in roles if r["job_title"] == "Data Scientist")
    assert ds["median_salary"] == "124800" and ds["common_wage_level"] == "III"
    assert [r["company_key"] for r in roles] == ["stripe", "stripe", "clinic"]

    only_tech = extract.build_companies(frames, soc_prefixes=("15-",))
    assert [c["company_key"] for c in only_tech] == ["stripe"]

    out = tmp_path / "companies.csv"
    extract.write_companies(companies, out)
    assert extract.read_companies(out)[0]["employer_name"] == "Stripe, Inc."


# ---------------------------------------------------------------- fake HTTP
class FakeResp:
    def __init__(self, status, payload=None):
        self.status_code, self._payload = status, payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


class FakeSession:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def get(self, url, params=None, timeout=None):
        self.calls.append(url)
        for prefix, payload in self.routes.items():
            if url == prefix:
                return FakeResp(200, payload)
        return FakeResp(404)

    def post(self, url, json=None, timeout=None):
        return FakeResp(200, self.routes[url](json))


GH = "https://boards-api.greenhouse.io/v1/boards"


def test_discovery_finds_greenhouse_and_checks_name(tmp_path, monkeypatch):
    routes = {
        f"{GH}/stripe/jobs": {"jobs": [{"id": 1}]},
        f"{GH}/stripe": {"name": "Stripe"},
        f"{GH}/apple/jobs": {"jobs": [{"id": 1}]},
        f"{GH}/apple": {"name": "Apple Hospitality REIT"},
    }
    monkeypatch.setattr(discover, "make_session", lambda: FakeSession(routes))
    companies = [
        {"company_key": "stripe", "employer_name": "Stripe, Inc.", "trade_name": ""},
        {"company_key": "apple", "employer_name": "Apple Inc.", "trade_name": ""},
        {"company_key": "nowhere consulting", "employer_name": "Nowhere Consulting LLC", "trade_name": ""},
    ]
    path = tmp_path / "boards.json"
    boards = discover.run_discovery(companies, path, workers=2, today=date(2026, 12, 16))
    assert boards["stripe"]["boards"][0] == {"ats": "greenhouse", "slug": "stripe", "board_name": "Stripe",
                                             "job_count": 1, "confidence": "high"}
    assert boards["apple"]["boards"][0]["confidence"] == "low"  # board name doesn't match
    assert boards["nowhere consulting"]["status"] == "not_found"

    pairs = discover.resolve_boards(companies, boards, {"Nowhere Consulting": [{"ats": "lever", "slug": "nw"}]})
    got = {(c["company_key"], b["slug"]) for c, b in pairs}
    assert got == {("stripe", "stripe"), ("nowhere consulting", "nw")}  # low-confidence apple excluded

    # Second run skips companies already probed.
    discover.run_discovery(companies, path, workers=2, today=date(2026, 12, 17))


def test_lever_ashby_smartrecruiters_workday_parsing():
    s = FakeSession({
        "https://api.lever.co/v0/postings/acme": [
            {"id": "L1", "text": "SWE", "hostedUrl": "u", "createdAt": 1765843200000,
             "categories": {"location": "New York, NY", "team": "Eng"}}],
        "https://api.ashbyhq.com/posting-api/job-board/acme": {"jobs": [
            {"id": "A1", "title": "ML Eng", "location": "Remote", "jobUrl": "u", "publishedAt": "2026-12-01T00:00Z"},
            {"id": "A2", "title": "hidden", "isListed": False}]},
        "https://api.smartrecruiters.com/v1/companies/acme/postings": {"totalFound": 1, "content": [
            {"id": "S1", "name": "Analyst", "location": {"city": "Austin", "region": "TX", "country": "us"}}]},
        "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Careers/jobs": lambda body: {
            "total": 1, "jobPostings": [{"title": "Dev", "externalPath": "/job/x/Dev_R1",
                                         "locationsText": "Seattle, WA", "bulletFields": ["R1"]}]},
    })
    assert ats.CLIENTS["lever"].fetch(s, {"slug": "acme"})[0].posted == "2025-12-16"
    assert [j.id for j in ats.CLIENTS["ashby"].fetch(s, {"slug": "acme"})] == ["A1"]
    assert ats.CLIENTS["smartrecruiters"].fetch(s, {"slug": "acme"})[0].location == "Austin, TX, US"
    wd = ats.CLIENTS["workday"].fetch(s, {"url": "https://acme.wd5.myworkdayjobs.com/en-US/Careers"})
    assert wd[0].id == "R1" and wd[0].url == "https://acme.wd5.myworkdayjobs.com/Careers/job/x/Dev_R1"


# ---------------------------------------------------------------- check
def test_diff_baseline_then_new_jobs():
    company = {"company_key": "stripe", "employer_name": "Stripe, Inc.", "lca_count": "2", "top_job_titles": ""}
    board = {"ats": "greenhouse", "slug": "stripe"}
    j1, j2 = Job("1", "SWE", "SF, CA", "u1"), Job("2", "PM", "NYC", "u2")

    new, seen = check.diff_jobs({"greenhouse:stripe": (company, board, [j1])}, {}, "2026-12-15")
    assert new == []  # first sighting of a board = baseline only
    new, seen = check.diff_jobs({"greenhouse:stripe": (company, board, [j1, j2])}, seen, "2026-12-16")
    assert [j["id"] for j in new] == ["2"]
    # j2 disappears briefly then returns: not new again
    _, seen = check.diff_jobs({"greenhouse:stripe": (company, board, [j1])}, seen, "2026-12-17")
    new, _ = check.diff_jobs({"greenhouse:stripe": (company, board, [j1, j2])}, seen, "2026-12-18")
    assert new == []


@pytest.mark.parametrize("loc,ok", [
    ("San Francisco, CA", True), ("Toronto, ON, CA", False), ("Vancouver, BC, CA; Seattle, WA", True),
    ("Austin, Texas", True), ("Remote", True), ("Remote - US", True),
    ("Remote, Canada", False), ("Toronto, Canada", False), ("Bengaluru, India", False),
    ("London, UK", False), ("", True), ("New York City", True), ("Chicago", True),
    ("San Francisco", True), ("Dublin", False), ("Singapore", False), ("Remote - India", False),
    ("N/A", True), ("US / Canada", True), ("New York; London", True), ("Toronto, ON", False),
    ("Washington, D.C.", True), ("Indianapolis", True),
])
def test_us_only(loc, ok):
    assert check.is_us_location(loc) is ok


def test_title_filters_are_whole_word():
    f = {"title_include": ["engineer", "data"], "title_exclude": ["intern"]}
    assert check.job_passes({"title": "Data Engineer", "location": ""}, f)
    assert not check.job_passes({"title": "Software Engineer Intern", "location": ""}, f)
    assert check.job_passes({"title": "Internal Tools Data Analyst", "location": ""}, f)
    assert not check.job_passes({"title": "Sales Manager", "location": ""}, f)


def test_cli_end_to_end(tmp_path, monkeypatch):
    from h1b_tracker import cli
    (tmp_path / "data" / "raw").mkdir(parents=True)
    (tmp_path / "config").mkdir()
    pd.DataFrame(_lca_rows()).to_excel(tmp_path / "data" / "raw" / "lca.xlsx", index=False)
    (tmp_path / "config" / "settings.json").write_text(json.dumps({"filters": {"us_only": True}}))
    (tmp_path / "config" / "profile.json").write_text(json.dumps({"enabled": False,
                                                                  "skills": ["Python", "ETL|Airflow"]}))
    monkeypatch.chdir(tmp_path)
    for name, sub in (("DATA", "data"), ("CONFIG", "config"), ("REPORTS", "reports")):
        monkeypatch.setattr(cli, name, tmp_path / sub)
    monkeypatch.setattr(cli, "COMPANIES", tmp_path / "data" / "companies.csv")
    monkeypatch.setattr(cli, "BOARDS", tmp_path / "data" / "boards.json")
    monkeypatch.setattr(cli, "SEEN", tmp_path / "data" / "seen_jobs.json")

    jobs = {"jobs": [{"id": 1, "title": "SWE", "absolute_url": "u1", "location": {"name": "SF, CA"}}]}
    routes = {f"{GH}/stripe/jobs": jobs, f"{GH}/stripe": {"name": "Stripe"}}
    monkeypatch.setattr(discover, "make_session", lambda: FakeSession(routes))
    monkeypatch.setattr(check, "make_session", lambda: FakeSession(routes))
    from h1b_tracker import details
    monkeypatch.setattr(details, "make_session", lambda: FakeSession(routes))
    monkeypatch.setattr(cli, "BIG_CONFIG", tmp_path / "config" / "none.json")
    routes[f"{GH}/stripe/jobs/2"] = {"content": "&lt;p&gt;Build pipelines in Python and Airflow.&lt;/p&gt;"}
    routes[f"{GH}/stripe/jobs/4"] = {"content": "&lt;p&gt;Python. We are unable to sponsor work visas.&lt;/p&gt;"}

    cli.main(["extract"])
    cli.main(["discover"])
    cli.main(["check", "--date", "2026-12-15", "--no-notify"])
    jobs["jobs"] += [{"id": 2, "title": "Data Engineer", "absolute_url": "u2", "location": {"name": "Seattle, WA"}},
                     {"id": 3, "title": "SRE", "absolute_url": "u3", "location": {"name": "Dublin, Ireland"}},
                     {"id": 4, "title": "Backend Engineer", "absolute_url": "u4", "location": {"name": "NYC"}}]
    cli.main(["check", "--date", "2026-12-16", "--no-notify"])

    report = (tmp_path / "reports" / "2026-12-16.md").read_text()
    assert "[Data Engineer](u2) — **Stripe, Inc.** · Seattle, WA" in report and "SRE" not in report
    assert "skills: Python, ETL" in report and "2 H-1B LCAs, median $137,400" in report
    assert (tmp_path / "data" / "company_roles.csv").exists()
    assert "New since last run: **3**, matching your filters: **2**, dropped for red flags: **1**" in report
    assert "Dropped for red flags (1)" in report and "unable to sponsor work visas" in report
    assert report.index("[Data Engineer]") < report.index("Dropped for red flags")
    assert (tmp_path / "data" / "new_jobs_latest.csv").read_text().count("\n") == 2
    assert "unable to sponsor" in (tmp_path / "data" / "dropped_jobs_history.csv").read_text()


def test_discovery_survives_one_ats_failing():
    class Flaky(FakeSession):
        def get(self, url, params=None, timeout=None):
            if "smartrecruiters" in url:
                raise ConnectionError("down")
            return super().get(url, params, timeout)

    s = Flaky({"https://api.lever.co/v0/postings/palantir": [{"id": "x"}]})
    r = discover.discover_company(s, {"employer_name": "Palantir Technologies Inc.", "trade_name": ""})
    assert r["status"] == "found" and r["boards"][0]["slug"] == "palantir"
    r = discover.discover_company(s, {"employer_name": "Nobody LLC", "trade_name": ""})
    assert r["status"] == "error" and r["failed_ats"] == ["smartrecruiters"]
    # Retry only probes the ATS that failed.
    s.calls.clear()
    discover.discover_company(FakeSession({}), {"employer_name": "Nobody LLC", "trade_name": ""},
                              only=["smartrecruiters"])


def test_board_name_noise_and_unverifiable_boards():
    c = {"employer_name": "Rubrik, Inc.", "trade_name": ""}
    assert discover._confidence(c, "rubrik", ["rubrik"], "Rubrik Job Board") == "high"
    assert discover._confidence(c, "rubrik", ["rubrik"], "") == "medium"
    assert discover._confidence({"employer_name": "Boomi L.P."}, "boomi", ["boomi"], "Boomi ") == "high"
    c2 = {"employer_name": "Cannon Design, Inc."}
    assert discover._confidence(c2, "cannondesign", ["cannondesign"], "CannonDesign") == "high"
    assert discover._confidence({"employer_name": "CC Services"}, "cc", ["ccservices", "cc-services", "cc"],
                                "Climate Corps") == "low"


def test_discovery_prefers_busier_board_for_same_slug():
    s = FakeSession({f"{GH}/ramp/jobs": {"jobs": [{"id": 1}]}, f"{GH}/ramp": {"name": "RAMP"},
                     "https://api.ashbyhq.com/posting-api/job-board/ramp": {"jobs": [{"id": i} for i in range(50)]}})
    r = discover.discover_company(s, {"employer_name": "Ramp Business Corporation", "trade_name": "Ramp"})
    assert r["boards"][0]["ats"] == "ashby"


# ---------------------------------------------------------------- Google search step
from h1b_tracker import search


@pytest.mark.parametrize("url,board", [
    ("https://boards.greenhouse.io/stripe/jobs/123", {"ats": "greenhouse", "slug": "stripe"}),
    ("https://job-boards.greenhouse.io/databricks", {"ats": "greenhouse", "slug": "databricks"}),
    ("https://boards.greenhouse.io/embed/job_board?for=acme", {"ats": "greenhouse", "slug": "acme"}),
    ("https://jobs.lever.co/palantir/abc-123", {"ats": "lever", "slug": "palantir"}),
    ("https://jobs.ashbyhq.com/ramp", {"ats": "ashby", "slug": "ramp"}),
    ("https://jobs.smartrecruiters.com/Visa1/7438", {"ats": "smartrecruiters", "slug": "Visa1"}),
    ("https://apply.workable.com/acme-co/j/ABC/", {"ats": "workable", "slug": "acme-co"}),
    ("https://capitalone.wd12.myworkdayjobs.com/en-US/Capital_One/job/Plano/Engineer_R1",
     {"ats": "workday", "url": "https://capitalone.wd12.myworkdayjobs.com/Capital_One"}),
    ("https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite",
     {"ats": "workday", "url": "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite"}),
    ("https://www.linkedin.com/company/stripe/jobs", None),
    ("https://www.amazon.jobs/en/", None),
])
def test_parse_board_url(url, board):
    assert search.parse_board_url(url) == board


class FakeProvider:
    name = "fake"

    def __init__(self, results):
        self.results, self.queries = results, []

    def search(self, session, query):
        self.queries.append(query)
        for name, urls in self.results.items():
            if name in query:
                return urls
        return []


def test_search_finds_workday_and_records_careers_page(tmp_path):
    wd_api = "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/External/jobs"
    session = FakeSession({wd_api: lambda body: {"total": 1, "jobPostings": [
        {"title": "Dev", "externalPath": "/job/x", "locationsText": "Plano, TX", "bulletFields": ["R1"]}]}})
    provider = FakeProvider({
        "Acme Bank": ["https://www.linkedin.com/company/acme/jobs",
                      "https://acme.wd1.myworkdayjobs.com/en-US/External/job/Plano/Dev_R1"],
        "Bigco": ["https://www.indeed.com/cmp/bigco", "https://www.bigco.jobs/en/search"],
    })
    acme = {"company_key": "acme bank", "employer_name": "Acme Bank, N.A.", "trade_name": ""}
    big = {"company_key": "bigco", "employer_name": "Bigco Services LLC", "trade_name": ""}

    r = search.search_company(session, provider, acme)
    assert r["status"] == "found" and r["boards"][0]["ats"] == "workday"
    assert r["boards"][0]["confidence"] == "search"
    r = search.search_company(session, provider, big)
    assert r == {"status": "not_found", "boards": [], "careers_url": "https://www.bigco.jobs/en/search"}

    # Integrated: only companies that name-guessing couldn't place are searched, once.
    path = tmp_path / "boards.json"
    boards = {"acme bank": {"status": "not_found", "boards": [], "checked": "2026-12-16"},
              "bigco": {"status": "not_found", "boards": [], "checked": "2026-12-16"},
              "stripe": {"status": "found", "boards": [{"ats": "greenhouse", "slug": "stripe"}]}}
    discover.make_session, orig = (lambda: session), discover.make_session
    try:
        discover.run_search([acme, big, {"company_key": "stripe", "employer_name": "Stripe"}], boards, path,
                            provider, 10, date(2026, 12, 16), 90)
        assert boards["acme bank"]["status"] == "found" and boards["acme bank"]["searched"] == "2026-12-16"
        assert boards["bigco"]["careers_url"].startswith("https://www.bigco.jobs")
        n = len(provider.queries)
        discover.run_search([acme, big], boards, path, provider, 10, date(2026, 12, 17), 90)
        assert len(provider.queries) == n  # bigco not searched again within 90 days
    finally:
        discover.make_session = orig
    pairs = discover.resolve_boards([acme], boards, {})
    assert pairs[0][1]["ats"] == "workday"


def test_unreachable_ats_gives_up_after_max_attempts(tmp_path, monkeypatch):
    class Down(FakeSession):
        def get(self, url, params=None, timeout=None):
            if "smartrecruiters" in url:
                raise ConnectionError("blocked")
            return super().get(url, params, timeout)

    monkeypatch.setattr(discover, "make_session", lambda: Down({}))
    c = [{"company_key": "nobody", "employer_name": "Nobody LLC", "trade_name": ""}]
    path = tmp_path / "b.json"
    for day in (1, 2):
        b = discover.run_discovery(c, path, workers=1, today=date(2026, 12, day))
        assert b["nobody"]["status"] == "error" and b["nobody"]["attempts"] == day
    b = discover.run_discovery(c, path, workers=1, today=date(2026, 12, 3))
    assert b["nobody"]["status"] == "not_found" and b["nobody"]["unreachable_ats"] == ["smartrecruiters"]


# ---------------------------------------------------------------- big employers
from h1b_tracker import big


def test_big_employers_verify_and_pairs(tmp_path, monkeypatch):
    cfg = tmp_path / "big.json"
    cfg.write_text(json.dumps({"employers": [
        {"name": "Amazon", "employers": ["Amazon.com Services LLC", "Amazon Web Services, Inc."],
         "boards": [{"ats": "amazon", "slug": "amazon"}]},
        {"name": "Acme", "employers": ["Acme Corp"],
         "boards": [{"ats": "workday", "url": "https://acme.wd1.myworkdayjobs.com/Bad"},
                    {"ats": "workday", "url": "https://acme.wd5.myworkdayjobs.com/Good"}]},
        {"name": "Meta", "employers": ["Meta Platforms, Inc"], "boards": []},
    ]}))
    state = tmp_path / "state.json"

    def fake_fetch(self, session, board, max_jobs=None):
        if board["ats"] == "amazon" or board["url"].endswith("Good"):
            return [Job("1", "SDE", "Seattle, WA", "u")]
        raise RuntimeError("404")
    monkeypatch.setattr(ats.Amazon, "fetch", fake_fetch)
    monkeypatch.setattr(ats.Workday, "fetch", fake_fetch)
    monkeypatch.setattr(big, "make_session", lambda: None)

    s = big.verify_big(cfg, state, today=date(2026, 12, 16), pause=0)
    assert s["Amazon"]["status"] == "ok" and s["Acme"]["board"]["url"].endswith("Good")
    assert s["Meta"]["status"] == "not_covered"
    assert big.not_covered(cfg, state) == {"custom": ["Meta"]}
    assert not big.needs_verify(cfg, state, date(2026, 12, 20))
    assert big.needs_verify(cfg, state, date(2026, 12, 24))

    companies = [{"company_key": "amazon com services", "employer_name": "Amazon.com Services LLC", "lca_count": "100", "top_job_titles": ""},
                 {"company_key": "amazon web services", "employer_name": "Amazon Web Services, Inc.", "lca_count": "50", "top_job_titles": ""}]
    pairs = big.big_pairs(companies, cfg, state)
    amazon = next(c for c, b in pairs if b["ats"] == "amazon")
    assert amazon["employer_name"] == "Amazon" and amazon["lca_count"] == "150"

    # A board that worked before is kept through a bad week, marked failing.
    monkeypatch.setattr(ats.Amazon, "fetch", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("429")))
    s = big.verify_big(cfg, state, today=date(2026, 12, 30), pause=0)
    assert s["Amazon"]["status"] == "failing" and s["Amazon"]["board"]["ats"] == "amazon"
    assert big.needs_verify(cfg, state, date(2026, 12, 31))  # failing: retried the next day


def test_google_and_apple_parsers(monkeypatch):
    google_html = ("<script>AF_initDataCallback({key: 'ds:1', hash: '2', data:"
                   + json.dumps([[["123", "Software Engineer III", "x", None, None, None, None, "Google", "en-US",
                                   [["Mountain View, CA, USA"]], None, None, [1797264391, 0]]], None, 1, 20])
                   + ", sideChannel: {}});</script>")
    apple_data = {"loaderData": {"search": {"totalRecords": 1, "searchResults": [
        {"id": "200-1", "positionId": "200", "postingTitle": "ML Engineer", "transformedPostingTitle": "ml-engineer",
         "postDateInGMT": "2026-12-16T00:00:00Z", "locations": [{"name": "Cupertino"}], "team": {"teamName": "AI"}}]}}}
    apple_html = "<script>window.__staticRouterHydrationData = JSON.parse(" + json.dumps(json.dumps(apple_data)) + ");</script>"

    class R:
        def __init__(self, text): self.text, self.status_code, self.headers = text, 200, {}
        def raise_for_status(self): pass

    class Sess:
        def get(self, url, **kw):
            return R(google_html if "google" in url else apple_html)

    monkeypatch.setattr(ats._time, "sleep", lambda s: None)
    g = ats.CLIENTS["google"].fetch(Sess(), {"ats": "google"})
    assert (g[0].id, g[0].location, g[0].posted) == ("123", "Mountain View, CA, USA", "2026-12-14")
    assert g[0].url.endswith("/123-software-engineer-iii")
    a = ats.CLIENTS["apple"].fetch(Sess(), {"ats": "apple"})
    assert (a[0].id, a[0].url) == ("200-1", "https://jobs.apple.com/en-us/details/200/ml-engineer")


def test_get_json_retries_429(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)

    class S:
        n = 0

        def get(self, url, timeout=None, **kw):
            S.n += 1
            return FakeResp(429 if S.n == 1 else 200, {"ok": 1}) if S.n > 1 else type(
                "R", (), {"status_code": 429, "headers": {"Retry-After": "1"}})()
    assert ats._get_json(S(), "https://example.com/x") == {"ok": 1} and S.n == 2


# ---------------------------------------------------------------- profile
from h1b_tracker.profile import Profile, relevant_sponsors


def test_profile_titles_and_sponsors(tmp_path):
    prof = Profile.load(Path(__file__).resolve().parents[1] / "config" / "profile.json")
    yes = ["Senior Software Engineer, Backend", "Full Stack Engineer", "Software Development Engineer II",
           "Machine Learning Engineer - LLM", "Data Engineer III", "Senior Python Developer", "Applied AI Engineer",
           "Senior Software Engineer - Access Management", "Sr Software Dev Engineer, AWS Fintech"]
    no = ["Software Engineering Intern", "Principal Software Engineer", "Engineering Manager, Backend",
          "Account Executive", "Firmware Engineer", "Software Engineer (TS/SCI Clearance)", "Registered Nurse",
          "New Grad Software Engineer"]
    assert all(prof.title_fits(t) for t in yes), [t for t in yes if not prof.title_fits(t)]
    assert not any(prof.title_fits(t) for t in no), [t for t in no if prof.title_fits(t)]

    roles = tmp_path / "roles.csv"
    roles.write_text(
        "company_key,employer_name,job_title,soc_title,lca_count,median_salary,min_salary,max_salary,"
        "common_wage_level,wage_levels,top_worksites,last_decision_date\n"
        "acme,Acme,Software Engineer,Software Developers,3,150000,,,II,II:3,,\n"
        "acme,Acme,Data Engineer,Data Scientists,1,130000,,,II,II:1,,\n"
        "clinic,Clinic,Physician,Family Medicine Physicians,9,250000,,,IV,IV:9,,\n")
    rel = relevant_sponsors(roles, prof)
    assert set(rel) == {"acme"} and rel["acme"]["relevant_lcas"] == 4
    assert rel["acme"]["relevant_levels"] == "II:4"


# ---------------------------------------------------------------- website discovery
import io
from h1b_tracker import website


class WebResp:
    def __init__(self, url, status=200, body="", ctype="text/html; charset=utf-8", payload=None):
        self.url, self.status_code, self.text, self._payload = url, status, body, payload
        self.headers = {"content-type": ctype}
        self.encoding = "utf-8"
        self.raw = io.BytesIO(body.encode())
        self.raw.read = (lambda n=-1, decode_content=True, _r=self.raw: io.BytesIO.read(_r, n))

    def iter_content(self, n):
        data = self.text.encode()
        for k in range(0, len(data), n):
            yield data[k:k + n]

    def close(self):
        pass

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


class WebSession:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def get(self, url, timeout=None, params=None, **kw):
        self.calls.append(url)
        page = self.pages.get(url)
        if page is None:
            return WebResp(url, 404, "")
        if isinstance(page, tuple):  # (json payload,)
            return WebResp(url, 200, "", "application/json", page[0])
        return WebResp(url, 200, page)


def test_domain_candidates():
    c = {"employer_name": "Viant Technology LLC", "trade_name": ""}
    assert website.domain_candidates(c)[:3] == ["vianttechnology.com", "viant-technology.com", "viant.com"]


def test_site_discovery_finds_board_via_careers_page():
    gh = "https://boards-api.greenhouse.io/v1/boards"
    pages = {
        "https://acmerobotics.com/robots.txt": "User-agent: *\nDisallow: /private/\n",
        "https://acmerobotics.com/": '<title>Acme Robotics | Home</title><a href="/careers">Careers</a>'
                                     '<a href="/private/jobs">Jobs</a>',
        "https://acmerobotics.com/careers": '<h1>Join us</h1><script src="https://boards.greenhouse.io/embed/'
                                            'job_board/js?for=acmerobotics"></script>',
        f"{gh}/acmerobotics/jobs": ({"jobs": [{"id": 1}]},),
        f"{gh}/acmerobotics": ({"name": "Acme Robotics"},),
    }
    s = WebSession(pages)
    r = website.site_discover(s, {"employer_name": "Acme Robotics, Inc.", "trade_name": ""})
    assert r["status"] == "found" and r["boards"][0]["slug"] == "acmerobotics"
    assert r["boards"][0]["confidence"] == "website" and r["website"] == "acmerobotics.com"
    assert "https://acmerobotics.com/private/jobs" not in s.calls  # robots.txt honoured


def test_site_discovery_records_other_platforms_and_rejects_wrong_sites():
    pages = {
        # parked domain for the first guess
        "https://bigbankcorp.com/": "<title>bigbankcorp.com</title> This domain is for sale!",
        # unrelated company on the second guess
        "https://big-bank-corp.com/": "<title>Totally Different Co</title>",
        "https://bigbank.com/": '<title>BigBank - Banking made easy</title><a href="https://bigbank.com/about/careers">Work with us</a>',
        "https://bigbank.com/about/careers": '<a href="https://careers-bigbank.icims.com/jobs">See openings</a>',
    }
    r = website.site_discover(WebSession(pages), {"employer_name": "BigBank Corp", "trade_name": ""})
    assert r["status"] == "not_found" and r["website"] == "bigbank.com"
    assert r["ats_seen"] == ["icims"] and r["careers_url"] == "https://bigbank.com/about/careers"


def test_parse_oracle_hcm_url():
    assert search.parse_board_url(
        "https://eeho.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_45001/requisitions") == \
        {"ats": "oraclehcm", "host": "eeho.fa.us2.oraclecloud.com", "slug": "CX_45001"}


# ---------------------------------------------------------------- red flags and fit score
from h1b_tracker import fit


@pytest.mark.parametrize("text,kind", [
    ("We are unable to sponsor visas for this role.", "no sponsorship"),
    ("This position does not offer H-1B sponsorship.", "no sponsorship"),
    ("Company will not sponsor applicants for work visas.", "no sponsorship"),
    ("No visa sponsorship is available.", "no sponsorship"),
    ("Sponsorship is not available for this position.", "no sponsorship"),
    ("Must be authorized to work in the US without the need for current or future sponsorship.", "no sponsorship"),
    ("Applicants who require sponsorship now or in the future will not be considered.", "no sponsorship"),
    ("Must be a U.S. citizen.", "US citizens only"),
    ("US citizens only.", "US citizens only"),
    ("This role requires US citizenship.", "US citizens only"),
    ("Open to U.S. citizens or permanent residents.", "US citizens only"),
    ("Must be a U.S. person as defined by ITAR.", "US citizens only"),
    ("Active Secret clearance required.", "security clearance"),
    ("TS/SCI with polygraph.", "security clearance"),
    ("Ability to obtain and maintain a security clearance.", "security clearance"),
    ("Must be able to obtain a government clearance.", "security clearance"),
])
def test_red_flags_found(text, kind):
    flags = fit.red_flags(text)
    assert flags and flags[0].startswith(kind), flags


@pytest.mark.parametrize("text", [
    "We sponsor H-1B visas and support transfers.",
    "Visa sponsorship is available for this role.",
    "We are happy to sponsor visas.",
    "No security clearance required.",
    "We consider all qualified applicants regardless of citizenship status or national origin.",
    "Experience with OAuth and authentication systems.",
    "Build tools for security and compliance teams.",
    "CPF contributions (for Singapore Citizens and Permanent Residents).",
    "",
])
def test_red_flags_not_found(text):
    assert fit.red_flags(text) == []


def test_fit_score_ranks_better_matches_first():
    prof = {"skills": ["Python", "FastAPI|Flask", "AWS", "Kubernetes|Docker"],
            "focus_titles": ["backend"], "preferred_locations": ["Austin"]}
    jobs = [
        {"company": "A", "title": "Software Engineer", "location": "NYC", "description": "Go and Rust.",
         "relevant_lcas": 1},
        {"company": "B", "title": "Senior Backend Engineer", "location": "Austin, TX",
         "description": "Python, FastAPI, AWS, Docker. We sponsor H-1B visas.", "relevant_lcas": 500},
        {"company": "C", "title": "Backend Engineer", "location": "Remote",
         "description": "Python. Unable to sponsor visas.", "relevant_lcas": 50},
    ]
    kept, dropped = fit.screen_and_score(jobs, prof)
    assert [j["company"] for j in kept] == ["B", "A"] and [j["company"] for j in dropped] == ["C"]
    assert kept[0]["fit_score"] > kept[1]["fit_score"]
    assert kept[0]["matched_skills"] == "Python, FastAPI, AWS, Kubernetes"
    assert kept[0]["fit_score"] == min(100, 20 + 20 + 10 + 13 + 5 + 5)


def test_description_fetchers():
    from h1b_tracker import details
    s = FakeSession({
        f"{GH}/acme/jobs/7": {"content": "&lt;p&gt;No sponsorship&lt;/p&gt;"},
        "https://api.smartrecruiters.com/v1/companies/acme/postings/9":
            {"jobAd": {"sections": {"jobDescription": {"text": "<p>Python</p>"}, "qualifications": {"text": "SQL"}}}},
    })
    assert details.fetch_description(s, {"ats": "greenhouse", "slug": "acme"}, {"id": "7"}) == "No sponsorship"
    assert "Python" in details.fetch_description(s, {"ats": "smartrecruiters", "slug": "acme"}, {"id": "9"})
    assert details.fetch_description(s, {"ats": "greenhouse", "slug": "acme"}, {"id": "404"}) == ""
    assert details.fetch_description(s, {"ats": "amazon"}, {"id": "1"}) == ""


def test_retention_keeps_a_week_and_counts_the_rest(tmp_path):
    reports, data = tmp_path / "reports", tmp_path / "data"
    reports.mkdir(); data.mkdir()
    for d in ("2026-12-01", "2026-12-10", "2026-12-11", "2026-12-17"):
        (reports / f"{d}.md").write_text("x")
    (reports / "latest.md").write_text("x")
    rows = [{"date": "2026-12-01", "company": "Acme", "title": "Backend Engineer"},
            {"date": "2026-12-02", "company": "Acme", "title": "Backend Engineer"},
            {"date": "2026-12-15", "company": "Acme", "title": "Data Engineer"}]
    check._write_csv(data / "new_jobs_history.csv", check.CSV_FIELDS, rows)
    check._write_csv(data / "dropped_jobs_history.csv", check.DROPPED_FIELDS,
                     [{"date": "2026-12-01", "company": "Acme", "title": "Cleared Engineer"}])
    r = check.apply_retention(reports, data, "2026-12-17", keep_days=7)
    assert sorted(p.name for p in reports.glob("*.md")) == ["2026-12-11.md", "2026-12-17.md", "latest.md", "stats.md"]
    assert r == {"reports_removed": 2, "rows_archived": 3}
    kept = check._read_rows(data / "new_jobs_history.csv")
    assert [k["title"] for k in kept] == ["Data Engineer"]
    stats = {x["title"]: x for x in check._read_rows(data / "job_stats.csv")}
    assert stats["Backend Engineer"]["found"] == "2" and stats["Backend Engineer"]["first_seen"] == "2026-12-01"
    assert stats["Data Engineer"]["found"] == "1" and stats["Cleared Engineer"]["dropped"] == "1"
    # Running again the same day must not count anything twice.
    check.apply_retention(reports, data, "2026-12-17", keep_days=7)
    assert check._read_rows(data / "job_stats.csv") == list(stats.values())
    assert "| Acme | 3 | 1 |" in (reports / "stats.md").read_text()


def test_watchlist(tmp_path):
    from h1b_tracker import watchlist
    assert watchlist.search_name({"employer_name": "Fidelity Technology Group, LLC d/b/a Fidelity Investments"}) == "Fidelity Investments"
    assert watchlist.search_name({"employer_name": "Meta Platforms, Inc"}) == "Meta"
    assert watchlist.search_name({"employer_name": "COGNIZANT TECHNOLOGY SOLUTIONS US CORP"}) == "Cognizant"
    assert watchlist.search_name({"employer_name": "Cisco Systems, Inc."}) == "Cisco"
    ranked = [({"company_key": "stripe", "employer_name": "Stripe, Inc."}, {"relevant_lcas": 50}),
              ({"company_key": "acme", "employer_name": "ACME SYSTEMS LLC"}, {"relevant_lcas": 9})]
    out = watchlist.write_watchlist(tmp_path / "w.md", ranked, {"stripe": "greenhouse"},
                                    {"acme": {"status": "not_found", "careers_url": "https://acme.com/jobs"}}, {})
    text = (tmp_path / "w.md").read_text()
    assert {k: out[k] for k in ("top", "automatic", "manual")} == {"top": 2, "automatic": 1, "manual": 1}
    assert "| 1 | ACME SYSTEMS LLC | direct | 9 | careers page found" in text and "linkedin" not in text
    assert "[careers](https://acme.com/jobs)" in text and "| Stripe, Inc. | direct | 50 | greenhouse |" in text
    assert out["by_hand"][0]["careers"] == "https://acme.com/jobs"
    # fallbacks: a found job board, then the website, then a web search
    cl = watchlist.careers_link
    big = {"boards": [{"ats": "workday", "url": "https://walmart.wd5.myworkdayjobs.com/WalmartExternal"}]}
    assert cl({}, None, big) == "https://walmart.wd5.myworkdayjobs.com/WalmartExternal"
    assert cl({}, {"website": "www.1finity.com"}, None) == "https://www.1finity.com"
    assert cl({"employer_name": "Acme Systems LLC"}, {}, None) == "https://www.google.com/search?q=Acme+careers+jobs"


def test_page_reads_are_capped_in_time():
    import time
    from h1b_tracker import website

    class Trickle(WebResp):
        def iter_content(self, n):
            while True:
                time.sleep(0.05)
                yield b"x"

    start = time.monotonic()
    body = website._read_capped(Trickle("https://slow.example/"), seconds=0.3)
    assert 0 < len(body) < 20 and time.monotonic() - start < 2


def test_page_parser_is_linear_on_unclosed_links():
    # The old regex took seconds (and minutes on 1.5 MB pages) on unclosed <a> tags.
    page = ("<a href='/careers'>Careers " + "y" * 60) * 20000  # ~1.7 MB, no </a>
    t = time.monotonic()
    boards, others, careers = website._scan("https://acme.com/", page)
    assert time.monotonic() - t < 5
    assert careers == ["https://acme.com/careers"]


def test_page_parser_reads_title_site_name_and_link_text():
    html = ('<html><head><title>Acme &amp; Co | Home</title>'
            '<meta property="og:site_name" content="Acme Robotics"></head>'
            '<body><a href="/about">About</a><a class="x" href="/x#top"><span>Join our team</span></a>'
            '<a href="#main">Skip</a></body></html>')
    page = website._parse(html)
    assert page.title == "Acme & Co | Home" and page.site_name == "Acme Robotics"
    assert page.links == [("/about", "About"), ("/x", "Join our team")]
    assert website._scan("https://acme.com/", html)[2] == ["https://acme.com/x"]
    assert website._is_company_site(html, {"employer_name": "Acme Robotics Inc", "trade_name": ""})


def test_slow_company_stops_at_its_budget_and_is_retried_once():
    class Slow(WebSession):
        def get(self, url, **kw):
            time.sleep(0.4)
            return super().get(url, **kw)
    pages = {f"https://{d}/": "<title>Other</title>" for d in
             website.domain_candidates({"employer_name": "Slowpoke Analytics LLC", "trade_name": ""})}
    company = {"employer_name": "Slowpoke Analytics LLC", "trade_name": "", "company_key": "slow"}
    t = time.monotonic()
    r = website.site_discover(Slow(pages), company, seconds=1)
    assert time.monotonic() - t < 2.5 and r["timed_out"] and r["status"] == "not_found"


def test_site_discovery_run_ends_on_time_even_if_a_site_hangs(tmp_path, monkeypatch):
    companies = [{"employer_name": f"Co {i}", "trade_name": "", "company_key": f"c{i}"} for i in range(4)]
    boards = {c["company_key"]: {"status": "not_found"} for c in companies}
    calls = {"n": 0}

    def fake(session, c, seconds=60):
        calls["n"] += 1
        if c["company_key"] == "c0":
            time.sleep(30)  # hangs past every limit
        if c["company_key"] == "c1":
            return {"status": "not_found", "timed_out": True}
        return {"status": "not_found", "website": "co.com", "timed_out": False}

    monkeypatch.setattr(website, "site_discover", fake)
    path = tmp_path / "boards.json"
    t = time.monotonic()
    website.run_site_discovery(companies, boards, path, limit=10, workers=4, today=date(2026, 12, 23),
                               deadline=time.monotonic() + 1.5)
    assert time.monotonic() - t < 3
    assert "site_checked" not in boards["c0"]  # abandoned: retried next run
    assert boards["c1"]["site_timeouts"] == 1 and "site_checked" not in boards["c1"]
    assert boards["c2"]["site_checked"] == "2026-12-23" and boards["c2"]["website"] == "co.com"
    # a second time-out marks it checked so it can't block the queue forever
    website.run_site_discovery(companies[1:2], boards, path, limit=10, workers=1, today=date(2026, 12, 23),
                               deadline=time.monotonic() + 5)
    assert boards["c1"]["site_timeouts"] == 2 and boards["c1"]["site_checked"] == "2026-12-23"
    assert json.loads(path.read_text())["c2"]["site_checked"] == "2026-12-23"


def test_subsidiaries_link_to_parent_boards():
    cfg = {e["name"]: e["employers"] for e in json.load(open(Path(__file__).parent.parent / "config" / "big_employers.json"))["employers"]}
    assert {"AUDIBLE, INC.", "Annapurna Labs (U.S.) Inc.", "Amazon Advertising LLC"} <= set(cfg["Amazon"])
    assert {"CVS Pharmacy Inc.", "Caremark LLC", "Aetna Resources LLC"} <= set(cfg["CVS Health"])
    assert "EMC CORPORATION" in cfg["Dell"]


# ---- headless-browser platform detection (skipped when playwright isn't installed) ----

def _fake_web(pages):
    """Playwright route handler serving `pages` {url: html}; everything else is an empty 200."""
    def handler(route):
        url = route.request.url
        body = pages.get(url, "")
        route.fulfill(status=200 if url in pages or "robots.txt" not in url else 404,
                      content_type="text/html", body=body)
    return handler


def test_browser_finds_platform_loaded_by_javascript(tmp_path):
    pytest.importorskip("playwright")
    from playwright.sync_api import sync_playwright
    from h1b_tracker import browser
    pages = {
        # The careers page shows nothing until its script loads the job list from iCIMS.
        "https://acme.com/careers": "<title>Careers</title><div id=jobs></div><script>"
            "fetch('https://careers-acme.icims.com/jobs/search?ss=1&in_iframe=1').catch(()=>{});"
            "</script>",
        # Second company: no platform on the landing page, a 'Search jobs' link leads to Greenhouse.
        "https://beta.com/careers": "<a href='/careers/openings'>Search jobs</a>",
        "https://beta.com/careers/openings": "<body><script>var s=document.createElement('iframe');"
            "s.src='https://boards.greenhouse.io/embed/job_board?for=betaco';document.body.appendChild(s);</script>",
    }
    try:
        with sync_playwright() as pw:
            b, ctx = browser.launch(pw)
            ctx.route("**/*", _fake_web(pages))
            robots = website._Robots(WebSession({}))
            r1 = browser.detect(ctx, robots, "https://acme.com/careers", seconds=30)
            r2 = browser.detect(ctx, robots, "https://beta.com/careers", seconds=30)
            b.close()
    except Exception as exc:  # no browser binary on this machine
        if "Executable doesn't exist" in str(exc):
            pytest.skip("chromium not installed")
        raise
    assert "icims" in r1["platforms"] and "careers-acme.icims.com" in r1["platforms"]["icims"]
    assert r2["boards"] == [{"ats": "greenhouse", "slug": "betaco"}]
    assert r2["pages"] == ["https://beta.com/careers", "https://beta.com/careers/openings"]


def test_browser_respects_robots_and_picks_targets():
    from h1b_tracker import browser
    robots = website._Robots(WebSession({"https://nope.com/robots.txt": "User-agent: *\nDisallow: /\n"}))
    r = browser.detect(None, robots, "https://nope.com/careers", seconds=5)
    assert r["robots_blocked"] and not r["pages"]
    ranked = [{"company_key": k} for k in ("a", "b", "c", "d", "e")]
    boards = {"a": {"careers_url": "https://a.com/jobs"}, "b": {"website": "b.com"},
              "c": {"website": "c.com", "browser_checked": "2026-12-01"}, "d": {}}
    big = {"e": {"careers_url": "https://e.com/careers"}}
    t = browser.targets(ranked, boards, {"b"}, big, date(2026, 12, 23))
    assert [(c["company_key"], u) for c, u in t] == [("a", "https://a.com/jobs"), ("e", "https://e.com/careers")]


def test_company_kind_from_client_placement(tmp_path):
    from h1b_tracker import kind
    over = tmp_path / "types.json"
    over.write_text(json.dumps({"direct": ["Kforce Inc."], "staffing": []}))
    assert kind.company_kind({"employer_name": "Compunnel", "client_placement_pct": "99"}, over) == kind.STAFFING
    assert kind.company_kind({"employer_name": "Google LLC", "client_placement_pct": "0"}, over) == kind.DIRECT
    assert kind.company_kind({"employer_name": "Beacon Hill", "naics_code": "561320"}, over) == kind.STAFFING
    assert kind.company_kind({"employer_name": "Acme Staffing LLC"}, over) == kind.STAFFING
    assert kind.company_kind({"employer_name": "Old Row"}, over) == kind.DIRECT  # column missing
    # a correction in config/company_types.json wins
    assert kind.company_kind({"company_key": "kforce", "employer_name": "KFORCE INC.",
                              "client_placement_pct": "95"}, over) == kind.DIRECT


def test_extract_records_client_placement_share():
    rows = []
    for i, (emp, sec) in enumerate([("Placer Inc", "Yes"), ("Placer Inc", "No"), ("Placer Inc", "Yes"),
                                    ("Placer Inc", "Yes"), ("Direct Co", "No")]):
        rows.append({c: "" for c in extract.COLUMNS} | {
            "CASE_NUMBER": str(i), "CASE_STATUS": "Certified", "VISA_CLASS": "H-1B", "EMPLOYER_NAME": emp,
            "JOB_TITLE": "Engineer", "SECONDARY_ENTITY": sec, "TOTAL_WORKER_POSITIONS": "1"})
    companies = extract.build_companies([pd.DataFrame(rows)])
    pct = {c["employer_name"]: c["client_placement_pct"] for c in companies}
    assert pct == {"Placer Inc": 75, "Direct Co": 0}


def test_report_splits_direct_and_staffing(tmp_path):
    jobs = [{"title": "Backend Engineer", "url": "u1", "company": "Stripe", "fit_score": 80, "company_type": "direct"},
            {"title": "Java Developer", "url": "u2", "company": "Compunnel", "fit_score": 90, "company_type": "staffing"},
            {"title": "Data Engineer", "url": "u3", "company": "Old", "fit_score": 70}]
    stats = {"boards": 3, "errors": 0, "jobs": 10, "new_total": 3}
    (tmp_path / "d").mkdir()
    text = check.write_outputs(jobs, {}, stats, tmp_path / "r", tmp_path / "d", "2026-12-23")
    d, s = text.index("## Direct employers (2)"), text.index("## Staffing & consulting (1)")
    assert d < text.index("Backend Engineer") < text.index("Data Engineer") < s < text.index("Java Developer")
    assert "1. **90** · [Java Developer]" in text


# ---- platform readers on company domains (Phenom, Avature, sitemap + JobPosting) ----
from h1b_tracker import details, platforms, sites


class SiteSession:
    """GET/POST fake: pages = {url: body or (json,)}; posts = {url: fn(json_body) -> payload}."""
    def __init__(self, pages, posts=None):
        self.pages, self.posts, self.calls = pages, posts or {}, []
        sites._robots.clear()
        sites._site_params.clear()

    def get(self, url, timeout=None, params=None, **kw):
        key = url + ("?" + "&".join(f"{k}={v}" for k, v in params.items()) if params else "")
        self.calls.append(key)
        page = self.pages.get(key, self.pages.get(url))
        if page is None:
            return WebResp(url, 404, "")
        if isinstance(page, tuple):
            return WebResp(url, 200, "", "application/json", page[0])
        return WebResp(url, 200, page)

    def post(self, url, timeout=None, json=None, **kw):
        self.calls.append(url)
        return WebResp(url, 200, "", "application/json", self.posts[url](json))


def _phenom_site():
    jobs = [{"jobId": f"R-{i}", "title": f"Software Engineer {i}", "cityStateCountry": "Austin, TX, United States",
             "postedDate": "2026-12-20T00:00:00.000+0000", "category": "Technology"} for i in range(150)]

    def widgets(body):
        if body["ddoKey"] == "jobDetail":
            return {"jobDetail": {"data": {"job": {"description": "&lt;p&gt;We will not sponsor visas.&lt;/p&gt;"}}}}
        assert body["lang"] == "en_us" and body["country"] == "us"
        page = jobs[body["from"]:body["from"] + body["size"]]
        return {"refineSearch": {"totalHits": len(jobs), "data": {"jobs": page}}}
    pages = {"https://careers.bank.com/robots.txt": "User-agent: *\nDisallow: */apply\n",
             "https://careers.bank.com/us/en/search-results":
                 '<script>phApp.ddo = {"locale":"en_us","country":"us","refNum":"BANKUS"}</script>'}
    return SiteSession(pages, {"https://careers.bank.com/widgets": widgets})


def test_phenom_reader_pages_through_jobs_and_reads_descriptions():
    s = _phenom_site()
    board = {"ats": "phenom", "url": "https://careers.bank.com/us/en"}
    jobs = ats.fetch_board(s, board)
    assert len(jobs) == 150 and jobs[0].url == "https://careers.bank.com/us/en/job/R-0"
    assert jobs[0].location == "Austin, TX, United States" and jobs[0].posted == "2026-12-20"
    desc = sites.Phenom.description(s, board, jobs[0].to_dict())
    assert "will not sponsor" in desc


def test_avature_reader():
    art = ('<article class="article article--result"><h3><a class="link" '
           'href="https://co.avature.net/careers/JobDetail/Backend-Engineer/{i}"> Backend Engineer {i} </a></h3>'
           '<span class="list-item-location">New York, New York, United States</span></article>')
    pages = {"https://co.avature.net/robots.txt": "User-agent: *\nAllow: /careers\n",
             "https://co.avature.net/careers/SearchJobs/?jobOffset=0": "".join(art.format(i=i) for i in range(12)),
             "https://co.avature.net/careers/SearchJobs/?jobOffset=12": "".join(art.format(i=i) for i in range(12, 15)),
             "https://co.avature.net/careers/SearchJobs/?jobOffset=15": "<p>No results</p>"}
    jobs = ats.fetch_board(SiteSession(pages), {"ats": "avature", "url": "https://co.avature.net/careers"})
    assert [j.id for j in jobs] == [str(i) for i in range(15)]
    assert jobs[3].title == "Backend Engineer 3" and jobs[3].location.startswith("New York")


_POSTING = ('<script type="application/ld+json">{"@context":"https://schema.org","@type":"JobPosting",'
            '"title":"Senior Python Engineer","datePosted":"2026-12-21","description":"&lt;p&gt;Build APIs.&lt;/p&gt;",'
            '"jobLocation":[{"@type":"Place","address":{"@type":"PostalAddress","addressLocality":"Austin",'
            '"addressRegion":"TX","addressCountry":"US"}}]}</script>')


def test_sitemap_reader_dedupes_languages_and_fills_details_from_jobposting():
    pages = {
        "https://careers.shoe.com/robots.txt": "User-agent: *\nDisallow:\nSitemap: https://careers.shoe.com/sitemap.xml",
        "https://careers.shoe.com/sitemap.xml": "<sitemapindex><sitemap><loc>https://careers.shoe.com/sitemap-1-de.xml</loc>"
            "</sitemap><sitemap><loc>https://careers.shoe.com/sitemap-1-en.xml</loc></sitemap></sitemapindex>",
        "https://careers.shoe.com/sitemap-1-en.xml": "<urlset>"
            "<url><loc>https://careers.shoe.com/senior-python-engineer/job/R-12345</loc></url>"
            "<url><loc>https://careers.shoe.com/de/senior-python-engineer/job/R-12345</loc></url>"
            "<url><loc>https://careers.shoe.com/retail-associate/job/R-99999</loc></url>"
            "<url><loc>https://careers.shoe.com/about-us</loc></url></urlset>",
        "https://careers.shoe.com/senior-python-engineer/job/R-12345": "<html>" + _POSTING + "</html>",
    }
    s = SiteSession(pages)
    board = {"ats": "sitemap", "url": "https://careers.shoe.com/sitemap.xml", "match": "/job/"}
    jobs = ats.fetch_board(s, board)
    assert [(j.id, j.title) for j in jobs] == [("R-12345", "Senior Python Engineer"), ("R-99999", "Retail Associate")]
    assert not any("sitemap-1-de" in c for c in s.calls)  # English sitemap only
    job = jobs[0].to_dict()
    assert details.fetch_description(s, board, job) == "Build APIs."
    assert job["location"] == "Austin, TX, US" and job["posted"] == "2026-12-21" and job["_refilter"]
    assert sites.find_job_sitemap(s, "https://careers.shoe.com/") is None  # only 2 jobs: too few to trust


def test_readers_honour_robots():
    s = SiteSession({"https://x.avature.net/robots.txt": "User-agent: *\nDisallow: /careers\n"})
    with pytest.raises(sites.RobotsDisallowed):
        ats.fetch_board(s, {"ats": "avature", "url": "https://x.avature.net/careers"})


def test_connect_platforms_saves_working_reader(tmp_path):
    s = _phenom_site()
    boards = {"bank": {"status": "not_found", "ats_seen": ["phenom"], "careers_url": "https://careers.bank.com/us/en/home"}}
    path = tmp_path / "boards.json"
    import h1b_tracker.platforms as plat
    orig = plat.make_session
    plat.make_session = lambda retries=1: s
    try:
        out = platforms.connect_platforms([({"company_key": "bank", "employer_name": "Bank"},
                                            "https://careers.bank.com/us/en/home")], boards, path,
                                          today=date(2026, 12, 23))
    finally:
        plat.make_session = orig
    assert out["found"] == 1
    b = boards["bank"]["boards"][0]
    assert boards["bank"]["status"] == "found" and b["ats"] == "phenom" and b["url"] == "https://careers.bank.com/us/en"
    assert b["confidence"] == "platform" and json.loads(path.read_text())["bank"]["status"] == "found"
    assert platforms.phenom_base("https://careers.usbank.com/global/en") == ["https://careers.usbank.com/global/en"]


# ---- Workday paging + reading Workday on your own computer ----
from h1b_tracker import local


def test_workday_reads_past_the_first_two_pages():
    calls = []

    class S:
        def post(self, url, timeout=None, json=None, **kw):
            calls.append(json["offset"])
            n = 0 if json["offset"] >= 65 else min(20, 65 - json["offset"])
            posts = [{"title": f"Job {json['offset'] + i}", "externalPath": f"/job/x/{json['offset'] + i}",
                      "bulletFields": [f"R{json['offset'] + i}"], "locationsText": "Austin, TX"} for i in range(n)]
            # Like real Workday: the total is only on the first page.
            return WebResp(url, 200, "", "application/json",
                           {"total": 65 if json["offset"] == 0 else 0, "jobPostings": posts})
    jobs = ats.CLIENTS["workday"].fetch(S(), {"ats": "workday", "url": "https://acme.wd1.myworkdayjobs.com/Ext"})
    assert len(jobs) == 65 and calls == [0, 20, 40, 60]


def test_rebaseline_records_jobs_without_reporting_them():
    company = {"employer_name": "Acme", "company_key": "acme"}
    board = {"ats": "workday", "url": "u"}
    results = {"workday:u": (company, board, [ats.Job("1", "Engineer", "", "u1"), ats.Job("2", "Engineer", "", "u2")])}
    seen = {"workday:u": {"1": "2026-12-01"}}
    new, seen = check.diff_jobs(results, seen, "2026-12-23", rebaseline={"workday:u"})
    assert new == [] and set(seen["workday:u"]) == {"1", "2"}
    new, _ = check.diff_jobs(results, {"workday:u": {"1": "2026-12-01"}}, "2026-12-23")
    assert [j["id"] for j in new] == ["2"]


def test_local_workday_file_is_used_by_github_run(tmp_path, monkeypatch):
    board = {"ats": "workday", "url": "https://walmart.wd5.myworkdayjobs.com/WalmartExternal"}
    bid = ats.board_id(board)
    company = {"company_key": "wal mart associates", "employer_name": "Walmart",
               "member_keys": ["wal mart associates"], "big": "Walmart"}

    def fake_fetch(session, b, max_jobs=2000):
        return [ats.Job("R1", "Senior Software Engineer", "Bentonville, AR", "https://x/1"),
                ats.Job("R2", "Store Associate", "Dallas, TX", "https://x/2")]
    monkeypatch.setattr(ats.CLIENTS["workday"], "fetch", fake_fetch)
    out = tmp_path / "workday.json"
    described = []
    data = local.run_local([(company, [board])], {}, lambda j: "Engineer" in j["title"], out, pause=0,
                           describe=lambda s, b, j: described.append(j["id"]) or "We sponsor H-1B.")
    assert described == ["R1"] and data["sites"][bid]["status"] == "ok"
    fresh = local.load_fresh(out)
    assert bid in fresh
    # too old -> ignored, so the GitHub run reads Workday itself
    from datetime import datetime, timedelta, timezone
    assert local.load_fresh(out, now=datetime.now(timezone.utc) + timedelta(hours=31)) == {}
    # a big employer GitHub can't read (no verified board) becomes a pair from the PC's data
    companies = [{"company_key": "wal mart associates", "employer_name": "WAL-MART ASSOCIATES, INC.", "lca_count": "1588"}]
    pairs = local.local_pairs(fresh, companies, have=set())
    assert len(pairs) == 1 and pairs[0][0]["employer_name"] == "Walmart" and pairs[0][1]["_local"]
    # fetch_all uses the saved jobs (with their descriptions) instead of asking Workday
    monkeypatch.setattr(ats.CLIENTS["workday"], "fetch", lambda *a, **k: pytest.fail("should not fetch"))
    results, errors = check.fetch_all(pairs, workers=1, local=fresh)
    jobs = results[bid][2]
    assert not errors and [j.id for j in jobs] == ["R1", "R2"] and jobs[0].description == "We sponsor H-1B."


def test_consulting_titles_count_only_with_a_tech_word():
    from h1b_tracker.profile import Profile
    p = Profile({"title_include": ["software engineer", "programmer analyst", "technology lead"],
                 "title_exclude": ["manager", "clearance"], "title_include_if_tech": ["consultant", "associate"],
                 "title_tech_words": ["java", "data", "software", "engineering"]})
    assert p.title_fits("Programmer Analyst") and p.title_fits("Technology Lead - Java")
    assert p.title_fits("Java Consultant") and p.title_fits("Senior Associate - Software Engineering")
    assert not p.title_fits("Sales Associate") and not p.title_fits("Management Consultant")
    assert not p.title_fits("Data Consultant Manager")  # excludes still win


def test_email_sections_subject_and_once_a_day(tmp_path, monkeypatch):
    from h1b_tracker import notify
    jobs = [{"title": "Backend Engineer", "url": "https://x/1", "company": "Stripe", "location": "Remote",
             "fit_score": 70, "company_type": "direct", "matched_skills": "Python"},
            {"title": "Java Developer", "url": "https://x/2", "company": "Compunnel", "location": "NJ",
             "fit_score": 88, "company_type": "staffing"}]
    by_hand = [{"company": "Meta", "kind": "direct", "relevant_lcas": 3270, "why": "own site",
                "careers": "https://www.metacareers.com/jobs"}]
    subj, text, html_doc = notify.build_email(jobs, "2026-12-23", {"boards": 10, "errors": 1, "jobs": 99,
                                                                   "dropped": [{}]}, by_hand)
    assert subj == "2 new H-1B jobs — top: Java Developer at Compunnel (88)"
    assert html_doc.index("Direct employers (1)") < html_doc.index("Staffing &amp; consulting (1)")
    assert "Check by hand today" in html_doc and "1 more were dropped for red flags" in text
    assert "href='https://www.metacareers.com/jobs'>careers site</a>" in html_doc

    sent = []

    class FakeSMTP:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def starttls(self): pass
        def login(self, u, p): pass
        def send_message(self, m): sent.append(m["Subject"])
    monkeypatch.setattr(notify.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("EMAIL_TO", "me@example.com")
    state = tmp_path / "notify.json"
    notify.send_all([], "", "2026-12-23", state_path=state)          # quiet day: still one email
    notify.send_all([], "", "2026-12-23", state_path=state)          # second run, nothing new: none
    notify.send_all(jobs, "", "2026-12-23", state_path=state)        # second run with jobs: an update
    assert sent == ["No new matching H-1B jobs today — 2026-12-23",
                    "+2 more H-1B jobs — top: Java Developer at Compunnel (88)"]


def test_jobposting_microdata_and_page_fallback():
    html = ('<span itemprop="title">Data Engineer</span><span itemprop="jobLocation">'
            '<meta itemprop="addressLocality" content="New York"><meta itemprop="addressRegion" content="NY">'
            '<meta itemprop="addressCountry" content="US"></span>'
            '<meta itemprop="datePosted" content="Wed Dec 02 02:01:00 UTC 2026">'
            '<span itemprop="description"><p>Build <span>pipelines</span>.</p><p>No sponsorship.</p></span>')
    jp = sites.job_posting(html)
    assert jp["title"] == "Data Engineer" and jp["location"] == "New York, NY, US" and jp["posted"] == "2026-12-02"
    assert "pipelines" in jp["description"] and "No sponsorship." in jp["description"]  # not cut at the inner span
    fb = sites.page_fallback('<meta property="og:title" content="Java Developer"><main><p>Design APIs</p></main>')
    assert fb["title"] == "Java Developer" and "Design APIs" in fb["description"]


def test_sitemap_with_untitled_addresses_leaves_titles_blank():
    locs = "".join(f"<url><loc>https://c.com/profile/job_details/{1000 + i}/</loc></url>" for i in range(10))
    pages = {"https://c.com/robots.txt": "", "https://c.com/sitemap.xml": f"<urlset>{locs}"
             "<url><loc>https://c.com/profile/job_details/</loc></url></urlset>"}
    jobs = ats.fetch_board(SiteSession(pages), {"ats": "sitemap", "url": "https://c.com/sitemap.xml",
                                                "match": "/job_details/"})
    assert len(jobs) == 10 and all(j.title == "" for j in jobs)


def test_local_workday_waits_out_429_and_skips_sites_that_refuse(tmp_path, monkeypatch):
    def http_error(code):
        resp = requests.Response()
        resp.status_code = code
        return requests.HTTPError(f"{code} Client Error", response=resp)

    calls = []
    answers = {"busy": [429, 429, 429, "ok"], "slow": [429, "ok"], "wall": [422]}

    def fake_fetch(session, b, max_jobs=2000):
        name = b["url"].rsplit("/", 1)[-1]
        calls.append(name)
        assert b["_page_pause"] == 0
        a = answers[name].pop(0) if len(answers[name]) > 1 else answers[name][0]
        if a != "ok":
            raise http_error(a)
        return [ats.Job("R1", "Engineer", "", "u")]
    monkeypatch.setattr(ats.CLIENTS["workday"], "fetch", fake_fetch)
    monkeypatch.setattr(local.time, "sleep", lambda s: None)
    targets = [({"company_key": n, "employer_name": n}, [{"ats": "workday", "url": f"https://x.wd1.myworkdayjobs.com/{n}"}])
               for n in ("busy", "slow", "wall")]
    out = tmp_path / "workday.json"
    data = local.run_local(targets, {}, lambda j: False, out, pause=0, page_pause=0)
    st = {s["employer_name"]: s["status"] for s in data["sites"].values()}
    # busy and slow: put off on their first 429, then read in the end-of-run pass; wall: refuses programs
    assert st == {"busy": "ok", "slow": "ok", "wall": "blocked"}
    assert calls[:3] == ["busy", "slow", "wall"]  # the first pass never waits on a busy site
    assert calls.count("wall") == 1  # not retried
    calls.clear()
    local.run_local(targets, {}, lambda j: False, out, pause=0, page_pause=0)
    assert "wall" not in calls  # skipped for a week
    from datetime import datetime, timedelta, timezone
    calls.clear()
    local.run_local(targets, {}, lambda j: False, out, pause=0, page_pause=0,
                    now=datetime.now(timezone.utc) + timedelta(days=8))
    assert "wall" in calls  # tried again after a week


def test_local_workday_stops_starting_sites_after_time_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(ats.CLIENTS["workday"], "fetch", lambda s, b, max_jobs=2000: [ats.Job("R1", "Engineer", "", "u")])
    targets = [({"company_key": n, "employer_name": n}, [{"ats": "workday", "url": f"https://x.wd1.myworkdayjobs.com/{n}"}])
               for n in ("a", "b")]
    data = local.run_local(targets, {}, lambda j: False, tmp_path / "w.json", pause=0, page_pause=0, minutes=0)
    assert data["sites"] == {}  # nothing started; the GitHub run reads them itself


def test_missing_ca_bundle_setting_is_ignored(monkeypatch, tmp_path):
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(tmp_path / "gone" / "ca-bundle.crt"))
    real = tmp_path / "ca.crt"
    real.write_text("x")
    monkeypatch.setenv("SSL_CERT_FILE", str(real))
    ats.make_session()
    import os
    assert "REQUESTS_CA_BUNDLE" not in os.environ and os.environ["SSL_CERT_FILE"] == str(real)


def test_light_workday_read_stops_at_known_jobs_and_keeps_memory():
    calls = []
    total = 200

    class S:  # newest first: R0 is the newest job
        def post(self, url, timeout=None, json=None, **kw):
            calls.append(json["offset"])
            o = json["offset"]
            posts = [{"title": f"Job {o + i}", "externalPath": f"/job/x/{o + i}", "bulletFields": [f"R{o + i}"],
                      "locationsText": "Austin, TX"} for i in range(min(20, total - o))]
            return WebResp(url, 200, "", "application/json", {"total": total if o == 0 else 0, "jobPostings": posts})

    board = {"ats": "workday", "url": "https://acme.wd1.myworkdayjobs.com/Ext"}
    bid = ats.board_id(board)
    known = {f"R{i}": "2026-12-01" for i in range(5, 200)}  # R0-R4 are new today
    light_day = next(d for d in ("2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24", "2026-12-25",
                                 "2026-12-26", "2026-12-27") if ats.light_read_day(bid, d))
    full_day = next(d for d in ("2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24", "2026-12-25",
                                "2026-12-26", "2026-12-27") if not ats.light_read_day(bid, d))
    jobs = ats.CLIENTS["workday"].fetch(S(), ats.with_known(board, known, light_day))
    # page 1 has new jobs, pages 2 and 3 only known ones -> stop
    assert calls == [0, 20, 40] and len(jobs) == 60 and jobs.partial
    calls.clear()
    assert ats.with_known(board, known, full_day) is board and ats.with_known(board, {}, light_day) is board
    assert len(ats.CLIENTS["workday"].fetch(S(), ats.with_known(board, known, full_day))) == 200 and len(calls) == 10
    # the light read reports only the new jobs and keeps remembering the old ones it didn't reach
    seen = {bid: dict(known, R150="2026-08-01")}
    new, seen = check.diff_jobs({bid: ({"company_key": "acme", "employer_name": "Acme"}, board, jobs)},
                                seen, light_day)
    assert sorted(j["id"] for j in new) == [f"R{i}" for i in range(5)]
    assert "R150" in seen[bid] and "R199" in seen[bid]
    # local file keeps the partial flag
    site = {"jobs": [j.to_dict() for j in jobs], "partial": True}
    assert getattr(local.local_jobs(site), "partial", False)


def test_workday_read_stops_at_pages_of_old_jobs():
    calls = []

    class S:
        def post(self, url, timeout=None, json=None, **kw):
            o = json["offset"]
            calls.append(o)
            posted = "Posted Today" if o < 40 else "Posted 30+ Days Ago"
            posts = [{"title": f"Job {o + i}", "externalPath": f"/job/x/{o + i}", "bulletFields": [f"R{o + i}"],
                      "postedOn": posted} for i in range(20)]
            return WebResp(url, 200, "", "application/json", {"total": 2000 if o == 0 else 0, "jobPostings": posts})

    jobs = ats.CLIENTS["workday"].fetch(S(), {"ats": "workday", "url": "https://acme.wd1.myworkdayjobs.com/Ext"})
    assert calls == [0, 20, 40] and len(jobs) == 60 and jobs.partial


def _history(tmp_path, rows):
    import csv as _csv
    p = tmp_path / "hist.csv"
    with p.open("w", newline="") as fh:
        w = _csv.DictWriter(fh, fieldnames=["date", "fit_score", "company", "title", "location", "url", "ats",
                                            "company_key", "id"])
        w.writeheader()
        for r in rows:
            w.writerow(r)
    return p


def test_apply_queue_picks_best_fresh_jobs_and_skips_done(tmp_path):
    from h1b_tracker import apply
    def row(i, fit, day, ck="acme", title=None):
        return {"date": day, "fit_score": fit, "company": "Acme Inc.", "title": title or f"Engineer {i}",
                "location": "", "url": f"https://x/{i}", "ats": "greenhouse", "company_key": ck, "id": str(i)}
    hist = _history(tmp_path, [
        row(1, 90, "2026-12-26"), row(2, 49, "2026-12-26"),                      # 2: fit too low
        row(3, 95, "2026-12-10"),                                                # 3: too old
        row(4, 80, "2026-12-26", title="Engineer 1"),                            # 4: same role as 1
        row(5, 85, "2026-12-26"), row(6, 84, "2026-12-26"), row(7, 83, "2026-12-26"),  # 7: 4th at Acme
        row(8, 70, "2026-12-26", ck="beta"), row(9, 99, "2026-12-26", ck="beta"),
        row(10, 92, "2026-12-22", ck="gamma"),                                   # 4 days old: 92-12=80
    ])
    tracker = {"beta|9": {"Job ID": "9", "Company key": "beta", "Role": "Engineer 9", "Status": "applied"}}
    q = apply.build_queue("2026-12-26", hist, tracker)
    assert [j["job_id"] for j in q] == ["1", "5", "6", "10", "8"]
    assert q[0]["resume"] == "Resume_Acme_Engineer-1"
    assert len(apply.build_queue("2026-12-26", hist, tracker, max_jobs=2)) == 2


RESUME = {"headline": "Senior Software Engineer", "summary": "Builds things – reliably.",
          "skills": [{"category": "Languages", "items": ["Python", "Java"]}],
          "experience": [{"title": "Engineer", "company": "Org", "location": "Remote", "dates": "2023 - now",
                          "bullets": ["Did a thing “well”", "Another"]}],
          "projects": [], "education": [{"degree": "MS CS", "school": "Uni", "dates": "2024"}],
          "gap_note": "Kafka is not in the bank."}


def test_resume_run_queue_job_text_build_and_tracker(tmp_path):
    from h1b_tracker import apply
    hist = _history(tmp_path, [
        {"date": "2026-12-26", "fit_score": 90, "company": "Acme", "title": "Dev", "location": "",
         "url": "https://x/1", "ats": "", "company_key": "acme", "id": "1"},
        {"date": "2026-12-26", "fit_score": 80, "company": "Acme", "title": "QA", "location": "",
         "url": "https://x/2", "ats": "", "company_key": "acme", "id": "2"},
        {"date": "2026-12-26", "fit_score": 70, "company": "Beta", "title": "Ops", "location": "",
         "url": "https://x/3", "ats": "", "company_key": "beta", "id": "3"}])
    text_dir, ad, root = tmp_path / "job_text", tmp_path / "apply", tmp_path / "drive"
    # the daily run keeps fit-50+ descriptions; the PC reads the page only when there is none
    assert apply.save_job_text([{"company_key": "acme", "id": "1", "fit_score": 90, "description": "D" * 400},
                                {"company_key": "x", "id": "9", "fit_score": 40, "description": "low"}],
                               text_dir, "2026-12-26") == 1
    q = apply.build_queue("2026-12-26", hist, {})
    fetched = []
    apply.write_queue(q, "2026-12-26", ad, text_dir,
                      fetch=lambda url: fetched.append(url) or ("P" * 500 if url.endswith("2") else ""))
    assert fetched == ["https://x/2", "https://x/3"]
    assert [j["has_text"] for j in q] == [True, True, False]
    assert "D" * 400 in Path(q[0]["job_file"]).read_text()
    Path(q[0]["content_file"]).write_text(json.dumps(RESUME))           # job 1: good
    Path(q[1]["content_file"]).write_text(json.dumps({"headline": ""}))  # job 2: unusable
    import pytest as _pytest
    with _pytest.raises(SystemExit):
        apply.build("2026-12-26", ad, root)  # no profile yet
    (ad / "profile.json").write_text(json.dumps({"name": "A. Person", "email": "a@example.com"}))
    r = apply.build("2026-12-26", ad, root)
    assert r["counts"] == {apply.READY: 1, apply.FAILED: 1, apply.NO_TEXT: 1}
    day = root / "2026-12-26"
    assert (day / "Resume_Acme_Dev.pdf").stat().st_size > 1000 and (day / "Resume_Acme_Dev.docx").exists()
    assert "Kafka" in (day / "index.md").read_text()
    rows = apply.load_tracker(root / apply.TRACKER_NAME)
    assert rows["acme|1"]["Status"] == apply.READY and rows["acme|2"]["Status"] == apply.FAILED
    # you mark job 1 applied in the tracker; tomorrow only the failed job 2 comes back
    rows["acme|1"]["Status"] = "applied"
    rows["acme|1"]["Your notes"] = "referral"
    apply.save_tracker(rows, root / apply.TRACKER_NAME)
    q2 = apply.build_queue("2026-12-27", hist, apply.load_tracker(root / apply.TRACKER_NAME))
    assert [j["job_id"] for j in q2] == ["2"]
    apply.write_queue(q2, "2026-12-27", ad, text_dir, fetch=lambda url: "P" * 500)
    apply.build("2026-12-27", ad, root)
    rows = apply.load_tracker(root / apply.TRACKER_NAME)
    assert rows["acme|1"]["Status"] == "applied" and rows["acme|1"]["Your notes"] == "referral"
    apply.prune_job_text(text_dir, "2026-12-27")
    assert not list(text_dir.glob("*.json"))


def test_excluded_companies_and_by_hand_total(monkeypatch):
    from h1b_tracker import cli, notify
    ex = {"microsoft", "oracle"}
    assert cli.is_excluded({"company_key": "x", "employer_name": "Oracle America, Inc."}, ex)
    assert cli.is_excluded({"company_key": "msft", "member_keys": ["microsoft"]}, ex)
    assert not cli.is_excluded({"company_key": "jpmorgan chase", "employer_name": "JPMorgan Chase"}, ex)
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    hand = [{"company": "Acme", "relevant_lcas": 5, "careers": "https://acme.example/careers"}]
    _, text, html_doc = notify.build_email([], "2026-12-31", {"by_hand_total": 40}, hand)
    assert "top 1 of 40" in text and "reports/watchlist.md" in html_doc and "blob/main/reports/latest.md" in html_doc
