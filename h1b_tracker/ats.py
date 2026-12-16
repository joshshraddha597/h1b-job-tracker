"""Clients for public job-board APIs (no API keys needed).

Each client exposes:
    probe(session, slug) -> dict | None   board info if the slug exists and has jobs
    fetch(session, board) -> list[Job]    current open postings
A "board" is a dict like {"ats": "greenhouse", "slug": "stripe"} or, for Workday,
{"ats": "workday", "url": "https://acme.wd5.myworkdayjobs.com/en-US/Careers"}.
"""
from __future__ import annotations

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

    def to_dict(self) -> dict:
        return asdict(self)


def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
    adapter = requests.adapters.HTTPAdapter(pool_connections=32, pool_maxsize=32, max_retries=2)
    s.mount("https://", adapter)
    return s


def _get_json(session, url, **kw):
    r = session.get(url, timeout=TIMEOUT, **kw)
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
                            department=cat.get("team") or ""))
        return jobs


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
                            department=j.get("department") or ""))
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
class Workday:
    """Workday career sites can't be guessed from a name; add them to config/overrides.json."""
    name = "workday"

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
        jobs, offset = [], 0
        while offset < max_jobs:
            r = session.post(api, json={"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": ""},
                             timeout=TIMEOUT)
            r.raise_for_status()
            data = r.json()
            postings = data.get("jobPostings") or []
            for j in postings:
                path = j.get("externalPath", "")
                req = (j.get("bulletFields") or [path])[0]
                jobs.append(Job(id=req or path, title=j.get("title", ""),
                                location=j.get("locationsText", ""),
                                url=f"{host}/{site}{path}", posted=j.get("postedOn", "")))
            offset += 20
            if not postings or offset >= (data.get("total") or 0):
                break
        return jobs


CLIENTS = {c.name: c for c in (Greenhouse(), Lever(), Ashby(), SmartRecruiters(), Workable(), Workday())}
# Order matters: discovery tries these in turn for each slug guess. Workable is left out:
# it answers bulk probing with HTTP 429, so Workable boards are found via the search step.
DISCOVERABLE = ["greenhouse", "lever", "ashby", "smartrecruiters"]


def board_id(board: dict) -> str:
    return f"{board['ats']}:{board.get('slug') or board.get('url')}"
