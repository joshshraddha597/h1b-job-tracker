"""Find careers pages through Google search results (via a search API).

Name-guessing (discover.py) only finds boards whose slug matches the company name, and it
can never find Workday sites. This step searches Google for "<company> careers jobs",
picks out links to job boards we can read (Greenhouse, Lever, Ashby, SmartRecruiters,
Workable, Workday), and verifies each one through that board's API before using it.
If no readable board turns up, the company's own careers page is still recorded
(careers_url) so you can look at it or add it to config/overrides.json.

Providers (set one in the environment or as GitHub Actions secrets):
  SERPER_API_KEY                   serper.dev: real Google results, free tier available
  GOOGLE_CSE_KEY + GOOGLE_CSE_ID   Google Programmable Search JSON API
We use an API rather than driving a browser on google.com: scripted browsing gets CAPTCHAs
within a few queries (always so from cloud/CI IPs) and is against Google's terms.
"""
from __future__ import annotations

import logging
import os
import re
from urllib.parse import parse_qs, urlparse

from .ats import CLIENTS, TIMEOUT
from .names import tokens

log = logging.getLogger(__name__)


# ---------------------------------------------------------------- providers
class Serper:
    name = "serper (Google)"

    def __init__(self, key: str):
        self.key = key

    def search(self, session, query: str) -> list[str]:
        r = session.post("https://google.serper.dev/search", json={"q": query, "num": 10},
                         headers={"X-API-KEY": self.key}, timeout=TIMEOUT)
        r.raise_for_status()
        return [x["link"] for x in r.json().get("organic", []) if x.get("link")]


class GoogleCSE:
    name = "Google Programmable Search"

    def __init__(self, key: str, cx: str):
        self.key, self.cx = key, cx

    def search(self, session, query: str) -> list[str]:
        r = session.get("https://www.googleapis.com/customsearch/v1",
                        params={"key": self.key, "cx": self.cx, "q": query, "num": 10}, timeout=TIMEOUT)
        r.raise_for_status()
        return [x["link"] for x in r.json().get("items", []) if x.get("link")]


def provider_from_env():
    if os.environ.get("SERPER_API_KEY"):
        return Serper(os.environ["SERPER_API_KEY"])
    if os.environ.get("GOOGLE_CSE_KEY") and os.environ.get("GOOGLE_CSE_ID"):
        return GoogleCSE(os.environ["GOOGLE_CSE_KEY"], os.environ["GOOGLE_CSE_ID"])
    return None


# ---------------------------------------------------------------- URL parsing
_SLUG = r"([A-Za-z0-9][A-Za-z0-9_.-]*)"
_PATTERNS = [
    ("greenhouse", re.compile(r"^(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io$"), 0),
    ("lever", re.compile(r"^jobs(?:\.eu)?\.lever\.co$"), 0),
    ("ashby", re.compile(r"^jobs\.ashbyhq\.com$"), 0),
    ("smartrecruiters", re.compile(r"^(?:jobs|careers)\.smartrecruiters\.com$"), 0),
    ("workable", re.compile(r"^apply\.workable\.com$"), 0),
]
_NOT_SLUGS = {"embed", "api", "v1", "jobs", "j", "o", "search", "en", "en-us"}
_WORKDAY = re.compile(r"^[a-z0-9-]+\.wd\d+\.myworkdayjobs\.com$")


def parse_board_url(url: str) -> dict | None:
    """Job-board link -> board dict we can poll, else None."""
    u = urlparse(url)
    host = (u.hostname or "").lower()
    parts = [p for p in u.path.split("/") if p]
    m = re.search(r"/hcmUI/CandidateExperience/[a-z]{2}(?:-[A-Za-z]{2})?/sites/([A-Za-z0-9_]+)", u.path)
    if host.endswith(".oraclecloud.com") and m:
        return {"ats": "oraclehcm", "host": host, "slug": m.group(1)}
    if _WORKDAY.match(host):
        if parts and re.fullmatch(r"[a-z]{2}-[A-Z]{2}", parts[0]):
            parts = parts[1:]
        if parts and parts[0] not in ("wday", "job"):
            return {"ats": "workday", "url": f"https://{host}/{parts[0]}"}
        return None
    for ats, pattern, idx in _PATTERNS:
        if pattern.match(host):
            if ats == "greenhouse" and "for" in parse_qs(u.query):  # /embed/job_board?for=slug
                return {"ats": ats, "slug": parse_qs(u.query)["for"][0]}
            if len(parts) > idx and re.fullmatch(_SLUG, parts[idx]) and parts[idx].lower() not in _NOT_SLUGS:
                return {"ats": ats, "slug": parts[idx]}
    return None


_AGGREGATORS = ("linkedin.", "indeed.", "glassdoor.", "ziprecruiter.", "builtin", "simplyhired.",
                "monster.", "dice.", "wellfound.", "levels.fyi", "h1bdata", "myvisajobs", "h1bgrader",
                "wikipedia.", "crunchbase.", "bloomberg.", "facebook.", "twitter.", "x.com", "youtube.")


def careers_page(urls: list[str], company: dict) -> str:
    """Best guess at the company's own careers page among search results."""
    words = {w for w in tokens(company["employer_name"]) if len(w) > 2}
    for url in urls:
        u = urlparse(url)
        host = (u.hostname or "").lower()
        if any(a in host for a in _AGGREGATORS):
            continue
        looks_careers = re.search(r"career|jobs|join|opportunit|work-with-us|hiring", host + u.path, re.I)
        if looks_careers and any(w in host for w in words):
            return url
    return ""


# ---------------------------------------------------------------- verification
def verify(session, board: dict) -> dict | None:
    """Confirm the board exists and has openings; returns probe info."""
    if board["ats"] == "workday":
        try:
            jobs = CLIENTS["workday"].fetch(session, board, max_jobs=20)
        except Exception as exc:
            log.debug("workday verify %s failed: %s", board["url"], exc)
            return None
        return {**board, "board_name": "", "job_count": len(jobs)} if jobs else None
    return CLIENTS[board["ats"]].probe(session, board["slug"])


def search_company(session, provider, company: dict) -> dict:
    name = company.get("trade_name") or company["employer_name"]
    query = f'"{name}" careers jobs'
    urls = provider.search(session, query)
    seen = set()
    for url in urls:
        board = parse_board_url(url)
        if not board:
            continue
        ident = (board["ats"], (board.get("slug") or board.get("url")).lower())
        if ident in seen:
            continue
        seen.add(ident)
        try:
            hit = verify(session, board)
        except Exception as exc:
            log.debug("verify %s failed: %s", ident, exc)
            continue
        if hit:
            hit["confidence"] = "search"
            hit["found_via"] = query
            return {"status": "found", "boards": [hit], "careers_url": careers_page(urls, company)}
    return {"status": "not_found", "boards": [], "careers_url": careers_page(urls, company)}
