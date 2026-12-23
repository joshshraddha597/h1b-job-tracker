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
import queue
import re
import threading
import time
from datetime import date, timedelta
from html.parser import HTMLParser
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
COMPANY_SECONDS = 60  # wall-clock budget per company; requests stop once it is spent
MAX_TIMEOUTS = 2  # a company that runs out of time this many times is marked checked anyway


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
    "phenom": r"phenompeople\.com|\.phenom\.com", "avature": r"\.avature\.net", "eightfold": r"\.eightfold\.ai|static\.vscdn\.net|/api/pcsx/|/api/apply/v2/jobs",
    "dayforce": r"dayforcehcm\.com", "teamtailor": r"\.teamtailor\.com", "pinpoint": r"\.pinpointhq\.com",
    "rippling": r"ats\.rippling\.com", "personio": r"\.jobs\.personio\.", "zoho": r"zohorecruit\.",
    "linkedin-only": r"linkedin\.com/company/[^\"']+/jobs", "indeed-only": r"indeed\.com/cmp/",
    # Seen mostly at staffing and consulting firms
    "jobdiva": r"jobdiva\.com", "ceipal": r"ceipal\.com", "bullhorn": r"bullhornstaffing\.com|\.bullhorn\.com",
    "recruiterflow": r"recruiterflow\.com", "manatal": r"careers-page\.com|manatal\.com",
    "crelate": r"crelate\.com", "jobscore": r"careers\.jobscore\.com", "dice-only": r"dice\.com/company",
    # Seen mostly at large employers
    "brassring": r"brassring\.com", "radancy": r"talentbrew\.com|radancy\.(?:com|net)",
    "jibe": r"jibecdn\.com|\.jibeapply\.com", "paycor": r"recruitingbypaycor\.com", "gem": r"jobs\.gem\.com",
    "cornerstone": r"csod\.com",
}
_OTHER_RE = {k: re.compile(v, re.I) for k, v in OTHER_ATS.items()}
_PARKED = re.compile(r"domain (?:is )?for sale|buy this domain|parked free|hugedomains|sedo\.com|dan\.com|"
                     r"godaddy\.com/domainsearch|this domain may be for sale|afternic", re.I)
_CAREER_LINK = re.compile(r"career|jobs|join[- ]?us|join[- ]our[- ]team|work[- ]with[- ]us|opportunit|hiring|openings", re.I)
_ANY_URL = re.compile(r"""https?://[^\s"'<>\\)]+""", re.I)


class _Page(HTMLParser):
    """Links (href, text), <title> and og:site_name, in one pass.

    Replaces regexes whose run time grew with the square of the page size on pages with
    unclosed <a> tags; this parser's run time grows linearly with the page."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self.title = self.site_name = ""
        self._a: list | None = None
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._close_a()
            href = dict(attrs).get("href") or ""
            if href and not href.startswith("#"):
                self._a = [href.split("#")[0], []]
        elif tag == "title" and not self.title:
            self._in_title = True
        elif tag == "meta":
            a = dict(attrs)
            if (a.get("property") or "").lower() == "og:site_name" and not self.site_name:
                self.site_name = a.get("content") or ""

    def handle_endtag(self, tag):
        if tag == "a":
            self._close_a()
        elif tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._a is not None and sum(map(len, self._a[1])) < 300:
            self._a[1].append(data)
        if self._in_title and len(self.title) < 300:
            self.title += data

    def _close_a(self):
        if self._a is not None:
            self.links.append((self._a[0], " ".join(self._a[1])))
            self._a = None

    def close(self):
        try:
            super().close()
        finally:
            self._close_a()


def _parse(html: str) -> _Page:
    page = _Page()
    try:
        page.feed(html)
        page.close()
    except Exception:  # malformed markup: keep whatever was parsed so far
        page._close_a()
    return page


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
    def __init__(self, session, deadline: float | None = None):
        self.session, self.cache, self.deadline = session, {}, deadline

    def allowed(self, url: str) -> bool:
        u = urlparse(url)
        base = f"{u.scheme}://{u.netloc}"
        if base not in self.cache:
            if _left(self.deadline) <= 0:
                return False
            rp = RobotFileParser()
            try:
                r = self.session.get(base + "/robots.txt", timeout=TIMEOUT, stream=True)
                ok = r.status_code == 200
                text = _read_capped(r, 500_000, min(10, _left(self.deadline))).decode(r.encoding or "utf-8", "replace")
                rp.parse(text.splitlines() if ok else [])
            except Exception:
                rp.parse([])
            self.cache[base] = rp
        return self.cache[base].can_fetch(USER_AGENT, url)


def _left(deadline: float | None) -> float:
    return float("inf") if deadline is None else deadline - time.monotonic()


def _get_html(session, robots: _Robots, url: str) -> tuple[str, str] | None:
    if _left(robots.deadline) <= 0 or not robots.allowed(url):
        return None
    try:
        r = session.get(url, timeout=TIMEOUT, allow_redirects=True, stream=True,
                        headers={"Accept": "text/html,application/xhtml+xml"})
        if r.status_code != 200 or "html" not in r.headers.get("content-type", ""):
            r.close()
            return None
        body = _read_capped(r, seconds=min(PAGE_SECONDS, _left(robots.deadline))).decode(
            r.encoding or "utf-8", "replace")
        return r.url, body
    except Exception:
        return None


def _is_company_site(html: str, company: dict, page: _Page | None = None) -> bool:
    if _PARKED.search(html[:20000]):
        return False
    page = page or _parse(html)
    label = f"{page.title} {page.site_name}"
    return bool(_key_words(company) & set(tokens(label)))


def _scan(page_url: str, html: str, page: _Page | None = None) -> tuple[list[dict], set[str], list[str]]:
    """Readable boards, other platforms, and careers links found on a page."""
    page = page or _parse(html)
    boards, others, careers = [], set(), []
    for url in _ANY_URL.findall(html):
        url = _html.unescape(url)
        b = parse_board_url(url)
        if b and b not in boards:
            boards.append(b)
    for name, rx in _OTHER_RE.items():
        if rx.search(html):
            others.add(name)
    for href, label in page.links:
        href = href.strip()
        if _CAREER_LINK.search(label) or _CAREER_LINK.search(urlparse(href).path or ""):
            full = urljoin(page_url, href)
            b = parse_board_url(full)
            if b and b not in boards:
                boards.append(b)
            elif full.startswith("http") and full not in careers:
                careers.append(full)
    return boards, others, careers


def site_discover(session, company: dict, seconds: float = COMPANY_SECONDS) -> dict:
    deadline = time.monotonic() + seconds
    robots = _Robots(session, deadline)
    result = {"status": "not_found", "boards": [], "website": "", "careers_url": "", "ats_seen": []}
    try:
        return _site_discover(session, company, robots, result)
    finally:
        result["timed_out"] = _left(deadline) <= 0 and result["status"] != "found"


def _site_discover(session, company: dict, robots: _Robots, result: dict) -> dict:
    for domain in domain_candidates(company):
        got = _get_html(session, robots, f"https://www.{domain}/") or _get_html(session, robots, f"https://{domain}/")
        if not got:
            continue
        home_page = _parse(got[1])
        if not _is_company_site(got[1], company, home_page):
            continue
        home_url, home = got
        result["website"] = urlparse(home_url).netloc
        boards, others, careers = _scan(home_url, home, home_page)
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
            if _left(robots.deadline) <= 0:
                break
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


def _run_bounded(fn, items: list, workers: int, end: float):
    """Yield (item, fn(item) or None on error) as results arrive, until `end` (monotonic).

    Uses daemon threads, so work still running at `end` is abandoned rather than awaited."""
    tasks: queue.Queue = queue.Queue()
    results: queue.Queue = queue.Queue()
    for item in items:
        tasks.put(item)
    stop = threading.Event()

    def worker():
        while not stop.is_set():
            try:
                item = tasks.get_nowait()
            except queue.Empty:
                return
            try:
                out = fn(item)
            except Exception as exc:
                log.debug("site discovery failed: %s", exc)
                out = None
            results.put((item, out))

    for _ in range(min(workers, len(items))):
        threading.Thread(target=worker, daemon=True).start()
    try:
        for _ in range(len(items)):
            left = end - time.monotonic()
            if left <= 0:
                return
            try:
                yield results.get(timeout=min(left, 3600))
            except queue.Empty:
                return
    finally:
        stop.set()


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
    session = make_session(retries=1)  # the per-company budget, not retries, bounds slow sites
    found = sites = timeouts = done = 0
    end = deadline or float("inf")
    # Background (daemon) threads: if a site ever hangs past every limit, the run still ends
    # on time instead of waiting for it, and that company is simply retried next run.
    for c, res in _run_bounded(lambda c: site_discover(session, c), todo, workers, end):
        entry = boards[c["company_key"]]
        done += 1
        if res is None:
            continue
        if res.get("timed_out"):
            timeouts += 1
            entry["site_timeouts"] = entry.get("site_timeouts", 0) + 1
            if entry["site_timeouts"] < MAX_TIMEOUTS:
                continue  # ran out of time: try again next run
        entry["site_checked"] = today.isoformat()
        for k in ("website", "careers_url", "ats_seen"):
            if res.get(k):
                entry[k] = res[k]
        sites += bool(res.get("website"))
        if res["status"] == "found":
            entry.update(status="found", boards=res["boards"])
            found += 1
        if done % 50 == 0:
            save_json(boards_path, boards)
            log.info("  %d websites visited, %d boards found", done, found)
    if done < len(todo):
        log.info("  time budget used up after %d of %d websites; continuing next run", done, len(todo))
    save_json(boards_path, boards)
    log.info("Websites: identified %d of %d visited, found readable job boards for %d (%d ran out of time)",
             sites, done, found, timeouts)
    return boards
