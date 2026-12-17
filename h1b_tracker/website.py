"""Free career-page discovery through each company's own website.

For companies that name-guessing couldn't place, this step:
  1. guesses the company's domain from its name (acme-robotics.com, acmerobotics.com, ...),
  2. confirms it is the right company (the page title must contain a distinctive name word,
     and parked/for-sale domains are rejected),
  3. follows the site's careers/jobs link (one or two pages),
  4. looks in those pages for links to a job board we can read (Greenhouse, Lever, Ashby,
     SmartRecruiters, Workable, Workday, Oracle) and verifies it.
It also records which other hiring platforms the careers pages use (iCIMS, Taleo, ...) so we
know which fetchers are worth building next.

It identifies itself honestly, honours robots.txt and makes a handful of requests per company.
"""
from __future__ import annotations

import html as _html
import logging
import time
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

from .ats import USER_AGENT, make_session
from .discover import save_json
from .names import _SOFT_WORDS, tokens
from .search import parse_board_url, verify

log = logging.getLogger(__name__)
TIMEOUT = 8
MAX_BYTES = 1_500_000
PAGE_SECONDS = 20  # wall-clock cap per page: TIMEOUT alone doesn't stop a server trickling bytes


def _read_capped(r, max_bytes: int = MAX_BYTES, seconds: float = PAGE_SECONDS) -> bytes:
    """Read a streamed response, giving up after max_bytes or `seconds` in total."""
    start, chunks, size = time.monotonic(), [], 0
    try:
        for chunk in r.iter_content(65536):
            chunks.append(chunk)
            size += len(chunk)
            if size >= max_bytes or time.monotonic() - start > seconds:
                break
    finally:
        r.close()
    return b"".join(chunks)[:max_bytes]

# Hiring platforms we can't read yet: recorded so we can see which are worth adding.
OTHER_ATS = {
    "icims": r"\.icims\.com", "taleo": r"\.taleo\.net", "successfactors": r"successfactors\.(?:com|eu)|jobs\.sap\.com",
    "jobvite": r"jobs\.jobvite\.com", "bamboohr": r"\.bamboohr\.com", "paylocity": r"recruiting\.paylocity\.com",
    "adp": r"workforcenow\.adp\.com|myjobs\.adp\.com", "ukg": r"\.ultipro\.com|\.ukg\.net|recruiting\.ultipro",
    "jazzhr": r"\.applytojob\.com", "breezy": r"\.breezy\.hr", "recruitee": r"\.recruitee\.com",
    "phenom": r"phenompeople\.com|\.phenom\.com", "avature": r"\.avature\.net", "eightfold": r"\.eightfold\.ai",
    "dayforce": r"dayforcehcm\.com", "teamtailor": r"\.teamtailor\.com", "pinpoint": r"\.pinpointhq\.com",
    "rippling": r"ats\.rippling\.com", "personio": r"\.jobs\.personio\.", "zoho": r"zohorecruit\.",
    "linkedin-only": r"linkedin\.com/company/[^\"']+/jobs", "indeed-only": r"indeed\.com/cmp/",
}
_OTHER_RE = {k: re.compile(v, re.I) for k, v in OTHER_ATS.items()}
_PARKED = re.compile(r"domain (?:is )?for sale|buy this domain|parked free|hugedomains|sedo\.com|dan\.com|"
                     r"godaddy\.com/domainsearch|this domain may be for sale|afternic", re.I)
_CAREER_LINK = re.compile(r"career|jobs|join[- ]?us|join[- ]our[- ]team|work[- ]with[- ]us|opportunit|hiring|openings", re.I)
_HREF = re.compile(r"""<a\b[^>]*?href\s*=\s*["']([^"'#]+)["'][^>]*>(.*?)</a>""", re.I | re.S)
_ANY_URL = re.compile(r"""https?://[^\s"'<>\\)]+""", re.I)
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_SITE_NAME = re.compile(r"""<meta[^>]+property=["']og:site_name["'][^>]+content=["']([^"']+)""", re.I)


def domain_candidates(company: dict) -> list[str]:
    out: list[str] = []
    for name in (company.get("trade_name") or "", company["employer_name"]):
        words = [w for w in tokens(name) if w != "and"]
        if not words:
            continue
        core = [w for w in words if w not in _SOFT_WORDS] or words
        for parts in (words, core, core[:2], core[:1] if len(core[0]) >= 5 else []):
            if parts:
                for d in ("".join(parts) + ".com", "-".join(parts) + ".com"):
                    if d not in out and len(d) > 6:
                        out.append(d)
    return out[:4]


def _key_words(company: dict) -> set[str]:
    words = set()
    for name in (company.get("trade_name") or "", company["employer_name"]):
        words |= {w for w in tokens(name) if w not in _SOFT_WORDS and len(w) >= 3 and w != "and"}
    return words


class _Robots:
    def __init__(self, session):
        self.session, self.cache = session, {}

    def allowed(self, url: str) -> bool:
        u = urlparse(url)
        base = f"{u.scheme}://{u.netloc}"
        if base not in self.cache:
            rp = RobotFileParser()
            try:
                r = self.session.get(base + "/robots.txt", timeout=TIMEOUT, stream=True)
                ok = r.status_code == 200
                text = _read_capped(r, 500_000, 10).decode(r.encoding or "utf-8", "replace")
                rp.parse(text.splitlines() if ok else [])
            except Exception:
                rp.parse([])
            self.cache[base] = rp
        return self.cache[base].can_fetch(USER_AGENT, url)


def _get_html(session, robots: _Robots, url: str) -> tuple[str, str] | None:
    if not robots.allowed(url):
        return None
    try:
        r = session.get(url, timeout=TIMEOUT, allow_redirects=True, stream=True,
                        headers={"Accept": "text/html,application/xhtml+xml"})
        if r.status_code != 200 or "html" not in r.headers.get("content-type", ""):
            r.close()
            return None
        body = _read_capped(r).decode(r.encoding or "utf-8", "replace")
        return r.url, body
    except Exception:
        return None


def _is_company_site(html: str, company: dict) -> bool:
    if _PARKED.search(html[:20000]):
        return False
    m, s = _TITLE.search(html), _SITE_NAME.search(html)
    label = " ".join(_html.unescape(x.group(1)) for x in (m, s) if x)
    return bool(_key_words(company) & set(tokens(label)))


def _scan(page_url: str, html: str) -> tuple[list[dict], set[str], list[str]]:
    """Readable boards, other platforms, and careers links found on a page."""
    boards, others, careers = [], set(), []
    for url in _ANY_URL.findall(html):
        url = _html.unescape(url)
        b = parse_board_url(url)
        if b and b not in boards:
            boards.append(b)
    for name, rx in _OTHER_RE.items():
        if rx.search(html):
            others.add(name)
    for href, text in _HREF.findall(html):
        href = _html.unescape(href.strip())
        label = re.sub(r"<[^>]+>", " ", text)
        if _CAREER_LINK.search(label) or _CAREER_LINK.search(urlparse(href).path or ""):
            full = urljoin(page_url, href)
            b = parse_board_url(full)
            if b and b not in boards:
                boards.append(b)
            elif full.startswith("http") and full not in careers:
                careers.append(full)
    return boards, others, careers


def site_discover(session, company: dict) -> dict:
    robots = _Robots(session)
    result = {"status": "not_found", "boards": [], "website": "", "careers_url": "", "ats_seen": []}
    for domain in domain_candidates(company):
        got = _get_html(session, robots, f"https://www.{domain}/") or _get_html(session, robots, f"https://{domain}/")
        if not got or not _is_company_site(got[1], company):
            continue
        home_url, home = got
        result["website"] = urlparse(home_url).netloc
        boards, others, careers = _scan(home_url, home)
        # Same-site careers pages first; external ones (e.g. a hosted jobs page) next.
        site = urlparse(home_url).netloc.removeprefix("www.")
        careers.sort(key=lambda u: (site not in (urlparse(u).netloc or ""), len(u)))
        for page in careers[:2]:
            if boards:
                break
            got = _get_html(session, robots, page)
            if not got:
                continue
            result["careers_url"] = result["careers_url"] or got[0]
            b2, o2, deeper = _scan(*got)
            boards += [b for b in b2 if b not in boards]
            others |= o2
            if not boards:  # one more hop, e.g. "Careers" -> "Open positions"
                for nxt in [u for u in deeper if _CAREER_LINK.search(u)][:1]:
                    got = _get_html(session, robots, nxt)
                    if got:
                        b3, o3, _ = _scan(*got)
                        boards += [b for b in b3 if b not in boards]
                        others |= o3
        result["ats_seen"] = sorted(others)
        for board in boards:
            try:
                hit = verify(session, board)
            except Exception:
                hit = None
            if hit:
                hit["confidence"] = "website"
                hit["found_via"] = result["website"]
                result.update(status="found", boards=[hit])
                break
        return result  # right site found: don't try other domain guesses
    return result


def run_site_discovery(companies: list[dict], boards: dict, boards_path: Path, *, limit: int,
                       today: date | None = None, recheck_days: int = 120, workers: int = 32,
                       deadline: float | None = None) -> dict:
    """Visit websites of companies name-guessing couldn't place, most relevant first."""
    today = today or date.today()
    cutoff = (today - timedelta(days=recheck_days)).isoformat()
    todo = [c for c in companies
            if (boards.get(c["company_key"]) or {}).get("status") == "not_found"
            and (boards[c["company_key"]].get("site_checked") or "") < cutoff][:limit]
    if not todo:
        return boards
    log.info("Checking company websites for %d companies", len(todo))
    session = make_session()
    found = sites = 0
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for start in range(0, len(todo), workers * 2):
            if deadline and time.monotonic() > deadline:
                log.info("  time budget used up after %d websites; continuing next run", done)
                break
            futures = {pool.submit(site_discover, session, c): c for c in todo[start:start + workers * 2]}
            for fut in as_completed(futures):
                c = futures[fut]
                entry = boards[c["company_key"]]
                done += 1
                try:
                    res = fut.result()
                except Exception as exc:
                    log.debug("site discovery failed for %s: %s", c["employer_name"], exc)
                    continue
                entry["site_checked"] = today.isoformat()
                for k in ("website", "careers_url", "ats_seen"):
                    if res.get(k):
                        entry[k] = res[k]
                sites += bool(res.get("website"))
                if res["status"] == "found":
                    entry.update(status="found", boards=res["boards"])
                    found += 1
            save_json(boards_path, boards)
    save_json(boards_path, boards)
    log.info("Websites: identified %d of %d visited, found readable job boards for %d", sites, done, found)
    return boards
