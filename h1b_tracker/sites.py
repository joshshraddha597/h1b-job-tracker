"""Readers for hiring platforms that run on a company's own domain.

- **phenom**: Phenom career sites (careers.usbank.com/global/en, careers.fiserv.com/us/en, ...)
  answer the same JSON search request their own pages make.
- **avature**: Avature career sites (bloomberg.avature.net/careers) list 12 jobs per search page.
- **sitemap**: any site whose sitemap lists its job pages (Nike, Radancy sites such as Moody's,
  many iCIMS/Taleo/WordPress sites). The sitemap gives the job IDs; only *new* job pages are
  opened, and their standard schema.org JobPosting block gives title, location, date and text.

Every page these readers open is checked against the site's robots.txt first.
"""
from __future__ import annotations

import json
import logging
import re
import threading
from collections import Counter
from html import unescape
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

from .ats import TIMEOUT, USER_AGENT, Job, _request, html_to_text

log = logging.getLogger(__name__)


class RobotsDisallowed(Exception):
    pass


_robots: dict[str, RobotFileParser] = {}
_robots_lock = threading.Lock()


def allowed(session, url: str) -> bool:
    u = urlparse(url)
    base = f"{u.scheme}://{u.netloc}"
    with _robots_lock:
        rp = _robots.get(base)
    if rp is None:
        rp = RobotFileParser()
        try:
            r = session.get(base + "/robots.txt", timeout=TIMEOUT)
            rp.parse(r.text.splitlines() if r.status_code == 200 else [])
        except Exception:
            rp.parse([])
        with _robots_lock:
            _robots[base] = rp
    return rp.can_fetch(USER_AGENT, url)


def _get(session, url, **kw):
    if not allowed(session, url):
        raise RobotsDisallowed(url)
    r = _request(session, "get", url, **kw)
    r.raise_for_status()
    return r


# --------------------------------------------------------------------------- JobPosting (schema.org)
_LD = re.compile(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", re.S | re.I)


def _place(p) -> str:
    if not isinstance(p, dict):
        return str(p or "")
    a = p.get("address") or {}
    if isinstance(a, str):
        return a
    parts = []
    for k in ("addressLocality", "addressRegion", "addressCountry"):
        v = a.get(k)
        v = v.get("name", "") if isinstance(v, dict) else v
        if v and str(v).strip() and str(v) not in parts:
            parts.append(str(v).strip())
    return ", ".join(parts)


def job_posting(html: str) -> dict | None:
    """The page's schema.org JobPosting as {title, location, posted, description}, if any."""
    for block in _LD.findall(html[:3_000_000]):
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue
        items = data if isinstance(data, list) else data.get("@graph", [data]) if isinstance(data, dict) else []
        for x in items:
            if not isinstance(x, dict):
                continue
            kind = x.get("@type")
            if kind == "JobPosting" or (isinstance(kind, list) and "JobPosting" in kind):
                locs = x.get("jobLocation") or []
                locs = locs if isinstance(locs, list) else [locs]
                where = "; ".join(filter(None, (_place(p) for p in locs)))
                if str(x.get("jobLocationType", "")).upper() == "TELECOMMUTE":
                    where = f"Remote; {where}" if where else "Remote"
                return {"title": unescape(str(x.get("title") or "")).strip(), "location": where,
                        "posted": _date(str(x.get("datePosted") or "")),
                        "description": html_to_text(unescape(str(x.get("description") or "")))}
    if 'itemprop="title"' in html or "itemprop='title'" in html:
        return _microdata(html)
    return None


class _Itemprops(HTMLParser):
    """Text (or content="...") of elements carrying schema.org itemprop attributes."""
    WANT = {"title", "description", "addressLocality", "addressRegion", "addressCountry", "datePosted"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.found: dict[str, str] = {}
        self._open: list[list] = []  # [tag, prop, text parts, depth of same-name tags inside]

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        prop = a.get("itemprop")
        if prop in self.WANT and prop not in self.found:
            if a.get("content") is not None:
                self.found[prop] = a["content"]
            elif tag not in ("meta", "link", "br", "img", "input"):
                self._open.append([tag, prop, [], 0])
                return
        if self._open:
            if tag == self._open[-1][0]:
                self._open[-1][3] += 1  # e.g. a <span> inside the description <span>
            if tag in ("br", "p", "li", "div", "h1", "h2", "h3", "h4", "tr"):
                self._open[-1][2].append("\n")

    def handle_endtag(self, tag):
        if self._open and self._open[-1][0] == tag and self._open[-1][3]:
            self._open[-1][3] -= 1
        elif self._open and self._open[-1][0] == tag:
            _, prop, parts, _ = self._open.pop()
            self.found.setdefault(prop, " ".join("".join(parts).split(" ")).strip())
            if self._open:
                self._open[-1][2].extend(parts)

    def handle_data(self, data):
        if self._open and sum(map(len, self._open[-1][2])) < 60000:
            self._open[-1][2].append(data)


def _microdata(html: str) -> dict | None:
    p = _Itemprops()
    try:
        p.feed(html[:3_000_000])
        p.close()
    except Exception:
        pass
    f = p.found
    if not f.get("title"):
        return None
    where = ", ".join(v.strip() for v in (f.get(k, "") for k in ("addressLocality", "addressRegion", "addressCountry"))
                      if v and v.strip())
    desc = re.sub(r"[ \t]+", " ", f.get("description", ""))
    desc = re.sub(r"\s*\n\s*", "\n", desc).strip()
    return {"title": f["title"].strip(), "location": where, "posted": _date(f.get("datePosted", "")),
            "description": desc}


def _date(text: str) -> str:
    """ISO date from '2026-12-02...' or 'Wed Dec 02 02:01:00 UTC 2026'."""
    text = (text or "").strip()
    if re.match(r"\d{4}-\d{2}-\d{2}", text):
        return text[:10]
    from datetime import datetime
    for fmt in ("%a %b %d %H:%M:%S %Z %Y", "%b %d, %Y", "%d %b %Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            pass
    return ""


_OG_TITLE = re.compile(r"""<meta[^>]+property=["']og:title["'][^>]*content=["']([^"']{1,300})["']""", re.I)
_MAIN = re.compile(r"<main\b.*?</main>", re.S | re.I)


def page_fallback(html: str) -> dict | None:
    """No JobPosting data: og:title and the page's main text."""
    m = _OG_TITLE.search(html[:200000])
    if not m:
        return None
    main = _MAIN.search(html[:3_000_000])
    text = html_to_text(main.group(0) if main else html[:3_000_000])
    return {"title": unescape(m.group(1)).strip(), "location": "", "posted": "", "description": text[:30000]}


# --------------------------------------------------------------------------- Phenom
_site_params: dict[str, dict] = {}


def _phenom_params(session, base: str) -> dict:
    """locale, country and refNum, read from the site's own search page."""
    if base not in _site_params:
        html = _get(session, f"{base}/search-results").text
        g = lambda k: (re.search(r'"%s":"([^"]+)"' % k, html) or [None, ""])[1]
        _site_params[base] = {"lang": g("locale") or "en_us", "country": g("country") or "us",
                              "refNum": g("refNum")}
    return _site_params[base]


def _origin(url: str) -> str:
    u = urlparse(url)
    return f"{u.scheme}://{u.netloc}"


class Phenom:
    name = "phenom"

    def probe(self, session, slug):
        return None

    def fetch(self, session, board, max_jobs=3000):
        base = board["url"].rstrip("/")
        p = _phenom_params(session, base)
        widgets = _origin(base) + "/widgets"
        if not allowed(session, widgets):
            raise RobotsDisallowed(widgets)
        jobs, seen, start = [], set(), 0
        max_jobs = board.get("max_jobs", max_jobs)
        while start < max_jobs:
            body = {"lang": p["lang"], "deviceType": "desktop", "country": p["country"],
                    "pageName": "search-results", "ddoKey": "refineSearch", "sortBy": "Most recent",
                    "subsearch": "", "from": start, "jobs": True, "counts": False, "all_fields": [],
                    "size": 100, "clearAll": False, "jdsource": "facets", "isSliderEnable": False,
                    "siteType": "external", "keywords": "", "global": True, "selected_fields": {},
                    "locationData": {}}
            r = _request(session, "post", widgets, json=body)
            r.raise_for_status()
            rs = r.json().get("refineSearch") or {}
            page = (rs.get("data") or {}).get("jobs") or []
            for j in page:
                jid = str(j.get("jobId") or j.get("reqId") or "")
                if not jid or jid in seen:
                    continue
                seen.add(jid)
                jobs.append(Job(id=jid, title=j.get("title", ""),
                                location=j.get("cityStateCountry") or j.get("location") or "",
                                url=f"{base}/job/{jid}", posted=str(j.get("postedDate") or "")[:10],
                                department=j.get("category", "") or ""))
            start += 100
            if not page or start >= (rs.get("totalHits") or 0):
                break
        return jobs

    @staticmethod
    def description(session, board, job) -> str:
        base = board["url"].rstrip("/")
        p = _phenom_params(session, base)
        body = {"lang": p["lang"], "deviceType": "desktop", "country": p["country"], "pageName": "job",
                "ddoKey": "jobDetail", "jobId": job["id"], "refNum": p["refNum"], "siteType": "external"}
        r = _request(session, "post", _origin(base) + "/widgets", json=body)
        if r.status_code != 200:
            return ""
        d = ((r.json().get("jobDetail") or {}).get("data") or {}).get("job") or {}
        return html_to_text(unescape(d.get("description") or ""))


# --------------------------------------------------------------------------- Avature
_AV_ARTICLE = re.compile(r"<article\b")
_AV_LINK = re.compile(r'href="([^"]*/JobDetail/[^"]*?/(\d+))"[^>]*>([^<]{1,300})<')
_AV_LOC = re.compile(r'class="[^"]*list-item-location[^"]*"[^>]*>([^<]{0,300})<')


class Avature:
    name = "avature"

    def probe(self, session, slug):
        return None

    def fetch(self, session, board, max_jobs=2000):
        base = board["url"].rstrip("/")
        jobs, seen, offset = [], set(), 0
        max_jobs = board.get("max_jobs", max_jobs)
        while offset < max_jobs:
            html = _get(session, f"{base}/SearchJobs/", params={"jobOffset": offset}).text
            found = 0
            for chunk in _AV_ARTICLE.split(html)[1:]:
                chunk = chunk[:20000]
                m = _AV_LINK.search(chunk)
                if not m or m.group(2) in seen:
                    continue
                seen.add(m.group(2))
                found += 1
                loc = _AV_LOC.search(chunk)
                jobs.append(Job(id=m.group(2), title=unescape(m.group(3)).strip(),
                                location=unescape(loc.group(1)).strip() if loc else "",
                                url=urljoin(base + "/", unescape(m.group(1)))))
            if not found:
                break
            offset += found
        return jobs

    @staticmethod
    def description(session, board, job) -> str:
        html = _get(session, job["url"]).text
        jp = job_posting(html)
        if jp and jp["description"]:
            return jp["description"]
        m = re.search(r'<main\b.*?</main>', html, re.S) or re.search(r'<body\b.*</body>', html, re.S)
        return html_to_text(m.group(0))[:20000] if m else ""


# --------------------------------------------------------------------------- Sitemap + JobPosting
_LOC = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>")
_LOCALE = re.compile(r"^[a-z]{2}(?:[-_][a-zA-Z]{2})?$")
_EN_MAP = re.compile(r"[-_/.]en(?:[-_]us)?\.xml$", re.I)
_ID = re.compile(r"[A-Za-z0-9_-]*\d[A-Za-z0-9_-]*")


def _job_id(url: str, match: str) -> str:
    parts = [p for p in urlparse(url).path.split("/") if p]
    for p in reversed(parts):
        if _ID.fullmatch(p) and sum(ch.isdigit() for ch in p) >= 3:
            return p
    return urlparse(url).path


def _slug_title(url: str, jid: str) -> str:
    parts = [p for p in urlparse(url).path.split("/") if p and p != jid and not _LOCALE.fullmatch(p)]
    words = max(parts, key=lambda p: (p.count("-") + p.count("_"), len(p)), default="")
    return re.sub(r"[-_]+", " ", unescape(words)).strip().title()


def _foreign_locale(url: str) -> bool:
    first = next((p for p in urlparse(url).path.split("/") if p), "")
    return bool(_LOCALE.fullmatch(first)) and first.lower() not in ("en", "en-us", "en_us", "us")


class Sitemap:
    name = "sitemap"

    def probe(self, session, slug):
        return None

    def urls(self, session, board, limit=40) -> list[str]:
        """Job-page URLs listed in the sitemap (following a sitemap index one level)."""
        match = board.get("match", "/job")
        text = _get(session, board["url"]).text
        locs = _LOC.findall(text)
        if "<sitemapindex" in text[:2000]:
            maps = [unescape(u) for u in locs]
            english = [u for u in maps if _EN_MAP.search(u)]
            jobby = [u for u in maps if re.search(r"job|career|position|posting", u, re.I)]
            maps = english or jobby or maps
            locs = []
            for m in maps[:limit]:
                try:
                    locs += _LOC.findall(_get(session, m).text)
                except Exception as exc:
                    log.debug("sitemap %s: %s", m, exc)
        return [unescape(u) for u in locs if match in u]

    def fetch(self, session, board, max_jobs=5000):
        match = board.get("match", "/job")
        best: dict[str, str] = {}
        for u in self.urls(session, board):
            jid = _job_id(u, match)
            if jid.startswith("/"):
                continue  # no job ID in the address: a listing page, not a job
            if jid not in best or (_foreign_locale(best[jid]) and not _foreign_locale(u)):
                best[jid] = u
        jobs = [Job(id=jid, title=_slug_title(u, jid), location="", url=u)
                for jid, u in list(best.items())[:board.get("max_jobs", max_jobs)]]
        # Addresses like /job_details/123/ carry no title: leave it blank so the daily check
        # reads new jobs' pages before filtering by title.
        common = max(Counter(j.title for j in jobs).values(), default=0)
        if jobs and common > max(3, len(jobs) * 0.3):
            for j in jobs:
                j.title = ""
        return jobs

    @staticmethod
    def description(session, board, job) -> str:
        """Open the job page; its JobPosting block fills in title, location and date too."""
        html = _get(session, job["url"]).text
        jp = job_posting(html) or page_fallback(html)
        if not jp:
            return ""
        job["title"] = jp["title"] or job["title"]
        job["location"] = jp["location"] or job.get("location", "")
        job["posted"] = jp["posted"] or job.get("posted", "")
        job["_refilter"] = True  # title/location were guesses until now: filter again
        return jp["description"]


def find_job_sitemap(session, site: str) -> dict | None:
    """A sitemap on `site` (from robots.txt, else /sitemap.xml) that lists job pages."""
    origin = _origin(site)
    candidates = []
    try:
        r = session.get(origin + "/robots.txt", timeout=TIMEOUT)
        if r.status_code == 200:
            candidates = re.findall(r"(?im)^\s*sitemap:\s*(\S+)", r.text)
    except Exception:
        pass
    candidates = candidates or [origin + "/sitemap.xml"]
    reader = Sitemap()
    for sm in candidates[:3]:
        for match in ("/job/", "/jobs/", "/job-", "/position"):
            board = {"ats": "sitemap", "url": sm, "match": match}
            try:
                urls = reader.urls(session, board, limit=10)
            except Exception:
                break
            ids = {_job_id(u, match) for u in urls}
            if len(ids) >= 3:
                return {**board, "job_count": len(ids)}
    return None


READERS = {"phenom": Phenom(), "avature": Avature(), "sitemap": Sitemap()}
