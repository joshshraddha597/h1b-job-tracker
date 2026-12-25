"""Clients for public job-board APIs (no API keys needed).

Each client exposes:
    probe(session, slug) -> dict | None   board info if the slug exists and has jobs
    fetch(session, board) -> list[Job]    current open postings
A "board" is a dict like {"ats": "greenhouse", "slug": "stripe"} or, for Workday,
{"ats": "workday", "url": "https://acme.wd5.myworkdayjobs.com/en-US/Careers"}.
"""
from __future__ import annotations

import logging
import time

import re
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from urllib.parse import urlparse

import requests

TIMEOUT = 20
USER_AGENT = "h1b-job-tracker/1.0 (+https://github.com)"


@dataclass
class Job:
    id: str
    title: str
    location: str
    url: str
    posted: str = ""      # ISO date when the ATS provides one
    department: str = ""
    description: str = ""  # plain text; filled when the job list carries it (else details.py fetches it)

    def to_dict(self) -> dict:
        return asdict(self)


def html_to_text(html: str) -> str:
    """Rough HTML -> text, good enough for keyword matching."""
    if not html:
        return ""
    import html as _html
    text = _html.unescape(html)          # Greenhouse double-escapes its HTML
    text = re.sub(r"<(br|/p|/li|/div|/h\d)[^>]*>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = _html.unescape(text)
    return re.sub(r"[ \t\xa0]+", " ", text).strip()


_CA_VARS = ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "SSL_CERT_FILE")


def _drop_missing_ca_settings() -> None:
    """Ignore certificate-bundle settings that point to a missing file.

    Some installers (e.g. PostgreSQL on Windows) set one of these to a path that later
    disappears; every HTTPS request then fails with "Could not find a suitable TLS CA
    certificate bundle". Without the setting, requests uses its own bundle (certifi)."""
    import os
    for var in _CA_VARS:
        path = os.environ.get(var)
        if path and not os.path.exists(path):
            logging.getLogger(__name__).warning("Ignoring %s: %s does not exist", var, path)
            del os.environ[var]


def make_session(retries: int = 2) -> requests.Session:
    _drop_missing_ca_settings()
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
    adapter = requests.adapters.HTTPAdapter(pool_connections=32, pool_maxsize=32, max_retries=retries)
    s.mount("https://", adapter)
    return s


class _HostThrottle:
    """At most one request per `interval` seconds to each host, across all threads."""

    def __init__(self, interval: float = 0.25):
        import threading
        self.interval, self.lock, self.next_at = interval, threading.Lock(), {}

    def wait(self, url: str) -> None:
        import time
        host = urlparse(url).hostname or ""
        with self.lock:
            now = time.monotonic()
            at = max(now, self.next_at.get(host, 0.0))
            self.next_at[host] = at + self.interval
        if at > now:
            time.sleep(at - now)


THROTTLE = _HostThrottle()


def _request(session, method, url, retries=3, **kw):
    """Throttled request that waits and retries when the site answers 429."""
    import time
    for attempt in range(retries):
        THROTTLE.wait(url)
        r = getattr(session, method)(url, timeout=TIMEOUT, **kw)
        if r.status_code != 429 or attempt == retries - 1:
            return r
        wait = float(r.headers.get("Retry-After") or 0) or 15 * (attempt + 1)
        if wait > 120:
            return r
        time.sleep(wait)
    return r


def _get_json(session, url, **kw):
    r = _request(session, "get", url, **kw)
    if r.status_code in (400, 401, 403, 404, 410, 422):
        return None  # no such board (some ATSes answer 401/403 for unknown accounts)
    r.raise_for_status()
    try:
        return r.json()
    except ValueError:
        return None


def _ms_to_date(ms) -> str:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).date().isoformat()
    except (TypeError, ValueError):
        return ""


# --------------------------------------------------------------------------- Greenhouse
class Greenhouse:
    name = "greenhouse"
    base = "https://boards-api.greenhouse.io/v1/boards"

    def probe(self, session, slug):
        data = _get_json(session, f"{self.base}/{slug}/jobs")
        if not data or not data.get("jobs"):
            return None
        info = _get_json(session, f"{self.base}/{slug}") or {}
        return {"ats": self.name, "slug": slug, "board_name": info.get("name", ""),
                "job_count": len(data["jobs"])}

    def fetch(self, session, board):
        data = _get_json(session, f"{self.base}/{board['slug']}/jobs") or {}
        return [Job(id=str(j["id"]), title=j.get("title", ""),
                    location=(j.get("location") or {}).get("name", ""),
                    url=j.get("absolute_url", ""),
                    posted=(j.get("first_published") or j.get("updated_at") or "")[:10])
                for j in data.get("jobs", [])]


# --------------------------------------------------------------------------- Lever
class Lever:
    name = "lever"
    base = "https://api.lever.co/v0/postings"

    def probe(self, session, slug):
        data = _get_json(session, f"{self.base}/{slug}", params={"mode": "json"})
        if not isinstance(data, list) or not data:
            return None
        return {"ats": self.name, "slug": slug, "board_name": "", "job_count": len(data)}

    def fetch(self, session, board):
        data = _get_json(session, f"{self.base}/{board['slug']}", params={"mode": "json"}) or []
        jobs = []
        for j in data:
            cat = j.get("categories") or {}
            loc = cat.get("location") or ", ".join(cat.get("allLocations") or [])
            jobs.append(Job(id=j["id"], title=j.get("text", ""), location=loc,
                            url=j.get("hostedUrl", ""), posted=_ms_to_date(j.get("createdAt")),
                            department=cat.get("team") or "", description=_lever_text(j)))
        return jobs


def _lever_text(j: dict) -> str:
    parts = [j.get("descriptionPlain") or ""]
    for item in j.get("lists") or []:
        parts += [item.get("text") or "", html_to_text(item.get("content") or "")]
    parts.append(j.get("additionalPlain") or "")
    return "\n".join(p for p in parts if p)


# --------------------------------------------------------------------------- Ashby
class Ashby:
    name = "ashby"
    base = "https://api.ashbyhq.com/posting-api/job-board"

    def probe(self, session, slug):
        data = _get_json(session, f"{self.base}/{slug}")
        if not data or not data.get("jobs"):
            return None
        return {"ats": self.name, "slug": slug, "board_name": "", "job_count": len(data["jobs"])}

    def fetch(self, session, board):
        data = _get_json(session, f"{self.base}/{board['slug']}") or {}
        jobs = []
        for j in data.get("jobs", []):
            if j.get("isListed") is False:
                continue
            locs = [j.get("location") or ""] + [s.get("location", "") for s in j.get("secondaryLocations") or []]
            jobs.append(Job(id=j["id"], title=j.get("title", ""),
                            location="; ".join(l for l in locs if l),
                            url=j.get("jobUrl", ""), posted=(j.get("publishedAt") or "")[:10],
                            department=j.get("department") or "",
                            description=j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml") or "")))
        return jobs


# --------------------------------------------------------------------------- SmartRecruiters
class SmartRecruiters:
    name = "smartrecruiters"
    base = "https://api.smartrecruiters.com/v1/companies"

    def probe(self, session, slug):
        data = _get_json(session, f"{self.base}/{slug}/postings", params={"limit": 1})
        if not data or not data.get("totalFound"):
            return None
        content = data.get("content") or [{}]
        return {"ats": self.name, "slug": slug,
                "board_name": (content[0].get("company") or {}).get("name", ""),
                "job_count": data["totalFound"]}

    def fetch(self, session, board, max_jobs=2000):
        jobs, offset = [], 0
        while offset < max_jobs:
            data = _get_json(session, f"{self.base}/{board['slug']}/postings",
                             params={"limit": 100, "offset": offset}) or {}
            content = data.get("content") or []
            for j in content:
                loc = j.get("location") or {}
                jobs.append(Job(
                    id=str(j["id"]), title=j.get("name", ""),
                    location=", ".join(x for x in (loc.get("city"), loc.get("region"), (loc.get("country") or "").upper()) if x),
                    url=f"https://jobs.smartrecruiters.com/{board['slug']}/{j['id']}",
                    posted=(j.get("releasedDate") or "")[:10],
                    department=(j.get("department") or {}).get("label", "")))
            offset += 100
            if not content or offset >= data.get("totalFound", 0):
                break
        return jobs


# --------------------------------------------------------------------------- Workable
class Workable:
    name = "workable"
    base = "https://apply.workable.com/api/v1/widget/accounts"

    def probe(self, session, slug):
        data = _get_json(session, f"{self.base}/{slug}")
        if not data or not data.get("jobs"):
            return None
        return {"ats": self.name, "slug": slug, "board_name": data.get("name", ""),
                "job_count": len(data["jobs"])}

    def fetch(self, session, board):
        data = _get_json(session, f"{self.base}/{board['slug']}") or {}
        return [Job(id=j.get("shortcode") or j.get("id") or j.get("url"), title=j.get("title", ""),
                    location=", ".join(x for x in (j.get("city"), j.get("state"), j.get("country")) if x),
                    url=j.get("url") or j.get("shortlink", ""), posted=(j.get("published_on") or "")[:10],
                    department=j.get("department") or "")
                for j in data.get("jobs", [])]


# --------------------------------------------------------------------------- Workday
class PartialJobs(list):
    """Jobs from a light read that stopped at jobs already seen: the site has more."""
    partial = True


def light_read_day(bid: str, today: str) -> bool:
    """True on the one weekday (fixed per site, spread across sites) for a full read."""
    import hashlib
    from datetime import date as _date
    return int(hashlib.md5(bid.encode()).hexdigest(), 16) % 7 != _date.fromisoformat(today).weekday()


def with_known(board: dict, known, today: str) -> dict:
    """Board for a light Workday read: stop at jobs already seen, except on its weekly full-read
    day or when nothing is known yet (the first read must see every job)."""
    if board.get("ats") != "workday" or not known or not light_read_day(board_id(board), today):
        return board
    return {**board, "_known": set(known)}


def _old_posting(posted: str) -> bool:
    return "30+" in (posted or "")


class Workday:
    """Workday career sites can't be guessed from a name; add them to config/overrides.json."""
    name = "workday"
    STOP_PAGES = 2

    @staticmethod
    def parse_url(url: str):
        u = urlparse(url)
        tenant = u.hostname.split(".")[0]
        parts = [p for p in u.path.split("/") if p]
        # Drop a locale prefix like "en-US".
        if parts and len(parts[0]) == 5 and parts[0][2] == "-":
            parts = parts[1:]
        site = parts[0] if parts else "External"
        return f"https://{u.hostname}", tenant, site

    def probe(self, session, slug):
        return None

    def fetch(self, session, board, max_jobs=2000):
        host, tenant, site = self.parse_url(board["url"])
        api = f"{host}/wday/cxs/{tenant}/{site}/jobs"
        max_jobs = board.get("max_jobs", max_jobs)
        jobs, offset, total = [], 0, None
        # Workday lists newest jobs first: a light read stops after STOP_PAGES pages in a row
        # holding only jobs seen before, so a daily read is usually 1-3 pages, not up to 100.
        # It also stops at a page holding only jobs "Posted 30+ Days Ago": those are never new.
        known, stale = board.get("_known"), 0
        while offset < max_jobs:
            body = {"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": ""}
            r = _request(session, "post", api, retries=board.get("_retries", 3), json=body)
            r.raise_for_status()
            data = r.json()
            postings = data.get("jobPostings") or []
            if total is None:  # Workday reports the total on the first page only (0 afterwards)
                total = data.get("total") or 0
            page_new = False
            for j in postings:
                path = j.get("externalPath", "")
                req = (j.get("bulletFields") or [path])[0]
                jobs.append(Job(id=req or path, title=j.get("title", ""),
                                location=j.get("locationsText", ""),
                                url=f"{host}/{site}{path}", posted=j.get("postedOn", "")))
                page_new |= known is not None and jobs[-1].id not in known
            offset += 20
            if not postings or offset >= total:
                break
            if all(_old_posting(j.get("postedOn", "")) for j in postings):
                return PartialJobs(jobs)
            if known is not None:
                stale = 0 if page_new else stale + 1
                if stale >= self.STOP_PAGES:
                    return PartialJobs(jobs)
            if board.get("_page_pause"):
                time.sleep(board["_page_pause"])
        return jobs


# --------------------------------------------------------------------------- Big employers
# These run their own career sites. Their APIs are unofficial and can change without notice;
# config/big_employers.json lists them and `verify-big` re-tests them weekly.
# They hold thousands of jobs, so we read only the newest `max_jobs` (sorted newest first),
# which is plenty to catch postings that appeared since yesterday.
import json as _json
import re as _re
import time as _time

def _browser_get(session, url, *, retries=2, pause=1.0, **kw):
    """GET with our own honest User-Agent, a pause between pages, and Retry-After on 429."""
    headers = {"Accept-Language": "en-US,en;q=0.9", **kw.pop("headers", {})}
    for attempt in range(retries):
        THROTTLE.wait(url)
        r = session.get(url, headers=headers, timeout=TIMEOUT, **kw)
        if r.status_code == 429 and attempt < retries - 1:
            wait = float(r.headers.get("Retry-After") or 30)
            if wait > 120:  # the site wants us gone for a while: give up until tomorrow
                break
            _time.sleep(wait)
            continue
        r.raise_for_status()
        _time.sleep(pause)  # be polite: these are single big sites
        return r
    r.raise_for_status()


class Amazon:
    """amazon.jobs: one board for every Amazon entity (Amazon.com Services, AWS, ...)."""
    name = "amazon"
    url = "https://www.amazon.jobs/en/search.json"

    def probe(self, session, slug):
        return None

    def fetch(self, session, board, max_jobs=None):
        max_jobs = max_jobs or board.get("max_jobs", 3000)
        jobs, offset = [], 0
        while offset < max_jobs:
            data = _browser_get(session, self.url, pause=0.3, headers={"Accept": "application/json"},
                                params={"result_limit": 100, "offset": offset, "sort": "recent",
                                        "country[]": board.get("country", "USA")}).json()
            page = data.get("jobs") or []
            for j in page:
                try:
                    posted = datetime.strptime(j.get("posted_date", ""), "%B %d, %Y").date().isoformat()
                except ValueError:
                    posted = ""
                jobs.append(Job(id=str(j.get("id_icims") or j["id"]), title=j.get("title", ""),
                                location=j.get("normalized_location") or j.get("location", ""),
                                url="https://www.amazon.jobs" + j.get("job_path", ""), posted=posted,
                                department=j.get("company_name") or j.get("job_category") or "",
                                description=html_to_text("\n".join(j.get(k) or "" for k in (
                                    "description", "basic_qualifications", "preferred_qualifications")))))
            offset += 100
            if len(page) < 100:
                break
        return jobs


class Apple:
    name = "apple"
    url = "https://jobs.apple.com/en-us/search"
    _DATA = _re.compile(r"window\.__staticRouterHydrationData\s*=\s*JSON\.parse\((\".*?\")\);", _re.S)

    def probe(self, session, slug):
        return None

    def fetch(self, session, board, max_jobs=None):
        max_jobs = max_jobs or board.get("max_jobs", 600)
        jobs, page, seen = [], 1, set()
        while len(jobs) < max_jobs:
            html = _browser_get(session, self.url, pause=0.5,
                                params={"sort": "newest", "location": board.get("location", "united-states-USA"),
                                        "page": page}).text
            m = self._DATA.search(html)
            if not m:
                raise ValueError("Apple page layout changed: job data not found")
            search = _json.loads(_json.loads(m.group(1)))["loaderData"]["search"]
            results = search.get("searchResults") or []
            for j in results:
                locs = "; ".join(l.get("name", "") for l in j.get("locations") or [] if l.get("name"))
                if j["id"] in seen:
                    continue
                seen.add(j["id"])
                jobs.append(Job(id=j["id"], title=j.get("postingTitle", ""), location=locs,
                                url=f"https://jobs.apple.com/en-us/details/{j.get('positionId')}/{j.get('transformedPostingTitle', '')}",
                                posted=(j.get("postDateInGMT") or "")[:10],
                                department=(j.get("team") or {}).get("teamName", ""),
                                description=j.get("jobSummary") or ""))
            page += 1
            if not results or page > int(search.get("totalRecords") or 0) / 20 + 1:
                break
        return jobs


class Google:
    """google.com/about/careers: job data is embedded as a positional array in the page."""
    name = "google"
    url = "https://www.google.com/about/careers/applications/jobs/results"
    _CB = _re.compile(r"AF_initDataCallback\(\{key: 'ds:1'.*?data:(.*?), sideChannel", _re.S)

    def probe(self, session, slug):
        return None

    def fetch(self, session, board, max_jobs=None):
        max_jobs = max_jobs or board.get("max_jobs", 600)
        jobs, page = [], 1
        while len(jobs) < max_jobs:
            html = _browser_get(session, self.url, pause=0.5,
                                params={"sort_by": "date", "location": board.get("location", "United States"),
                                        "page": page}).text
            m = self._CB.search(html)
            if not m:
                raise ValueError("Google page layout changed: job data not found")
            data = _json.loads(m.group(1))
            rows, total = data[0] or [], data[2] or 0
            for j in rows:
                title = j[1] or ""
                locs = "; ".join(l[0] for l in (j[9] or []) if l and l[0])
                slug = _re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
                ts = (j[12] or [None])[0] if len(j) > 12 else None
                posted = datetime.fromtimestamp(ts, tz=timezone.utc).date().isoformat() if ts else ""
                jobs.append(Job(id=str(j[0]), title=title, location=locs, posted=posted,
                                url=f"https://www.google.com/about/careers/applications/jobs/results/{j[0]}-{slug}",
                                department=j[7] or "", description=_google_text(j)))
            page += 1
            if not rows or len(jobs) >= total:
                break
        return jobs


def _google_text(row) -> str:
    out = []
    def walk(x):
        if isinstance(x, str) and len(x) > 80:
            out.append(html_to_text(x))
        elif isinstance(x, list):
            for y in x:
                walk(y)
    walk(row[2:])
    return "\n".join(out)


class Eightfold:
    """Eightfold 'PCS' career sites, e.g. Microsoft: {"ats": "eightfold", "host": ..., "slug": domain}."""
    name = "eightfold"

    def probe(self, session, slug):
        return None

    def fetch(self, session, board, max_jobs=None):
        max_jobs = max_jobs or board.get("max_jobs", 300)
        host, domain = board["host"], board["slug"]
        jobs, start = [], 0
        while start < max_jobs:
            data = _browser_get(session, f"https://{host}/api/pcsx/search", pause=2.0,
                                headers={"Accept": "application/json"},
                                params={"domain": domain, "query": "", "location": board.get("location", ""),
                                        "start": start, "sort_by": "timestamp"}).json()
            positions = ((data.get("data") or {}).get("positions")) or []
            for j in positions:
                locs = j.get("standardizedLocations") or j.get("locations") or []
                ts = j.get("postedTs") or j.get("creationTs")
                jobs.append(Job(id=str(j.get("displayJobId") or j["id"]), title=j.get("name", ""),
                                location="; ".join(locs) if isinstance(locs, list) else str(locs),
                                url=f"https://{host}/careers/job/{j['id']}",
                                posted=datetime.fromtimestamp(int(ts), tz=timezone.utc).date().isoformat() if ts else "",
                                department=j.get("department") or ""))
            start += len(positions)
            if not positions or start >= int((data.get("data") or {}).get("count") or 0):
                break
        return jobs


class OracleHCM:
    """Oracle Recruiting Cloud: {"ats": "oraclehcm", "host": "xxx.fa.us2.oraclecloud.com", "slug": siteNumber}."""
    name = "oraclehcm"

    def probe(self, session, slug):
        return None

    def fetch(self, session, board, max_jobs=None):
        max_jobs = max_jobs or board.get("max_jobs", 2000)
        host, site = board["host"], board["slug"]
        jobs, offset = [], 0
        while offset < max_jobs:
            data = _browser_get(session, f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions",
                                pause=0.3, headers={"Accept": "application/json"},
                                params={"onlyData": "true", "expand": "requisitionList.secondaryLocations",
                                        "finder": f"findReqs;siteNumber={site},sortBy=POSTING_DATES_DESC,"
                                                  f"limit=200,offset={offset}"}).json()
            item = (data.get("items") or [{}])[0]
            reqs = item.get("requisitionList") or []
            for j in reqs:
                jobs.append(Job(id=str(j["Id"]), title=j.get("Title", ""), location=j.get("PrimaryLocation", ""),
                                url=board.get("job_url", f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{{id}}")
                                .format(id=j["Id"]),
                                posted=(j.get("PostedDate") or "")[:10], department=j.get("JobFamily") or ""))
            offset += 200
            if len(reqs) < 200 or offset >= int(item.get("TotalJobsCount") or 0):
                break
        return jobs


CLIENTS = {c.name: c for c in (Greenhouse(), Lever(), Ashby(), SmartRecruiters(), Workable(), Workday(),
                                Amazon(), Apple(), Google(), Eightfold(), OracleHCM())}
from .sites import READERS as _SITE_READERS  # noqa: E402  (Phenom, Avature, sitemap readers)
CLIENTS.update(_SITE_READERS)
# Order matters: discovery tries these in turn for each slug guess. Workable is left out:
# it answers bulk probing with HTTP 429, so Workable boards are found via the search step.
DISCOVERABLE = ["greenhouse", "lever", "ashby", "smartrecruiters"]


def board_id(board: dict) -> str:
    return f"{board['ats']}:{board.get('slug') or board.get('url')}"


def fetch_board(session, board: dict) -> list[Job]:
    return CLIENTS[board["ats"]].fetch(session, board)
