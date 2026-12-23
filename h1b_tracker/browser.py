"""Find which hiring platform a careers page uses, by loading it in a headless browser.

Many careers pages build their job list with JavaScript, so a plain download of the page
shows no job-board link. A real browser runs that JavaScript; we watch which addresses
the page calls (Greenhouse, Workday, iCIMS, Phenom, JobDiva, ...) and which links and
frames it ends up showing. A readable board is verified and saved like any other find;
other platforms are recorded (with a sample URL) so readers can be built for the most
common ones.

Each careers page is opened once (rechecked after `recheck_days`). robots.txt is honoured
for the page itself, the browser identifies itself honestly, and images, fonts and media
are not downloaded.
"""
from __future__ import annotations

import logging
import os
import time
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlparse

from .ats import USER_AGENT, make_session
from .discover import save_json
from .search import parse_board_url, verify
from .website import _CAREER_LINK, _OTHER_RE, _Robots

log = logging.getLogger(__name__)
PAGE_MS = 25_000      # navigation time-out per page
SETTLE_MS = 6_000     # extra time for scripts to call their job platform
COMPANY_SECONDS = 75  # whole budget per company (up to two pages)
_SKIP_TYPES = {"image", "font", "media"}

_COLLECT_JS = """() => {
  const out = [];
  for (const a of document.querySelectorAll('a[href]')) out.push([a.href, (a.innerText || '').slice(0, 120)]);
  for (const f of document.querySelectorAll('iframe[src], script[src], form[action]'))
    out.push([f.src || f.action, '']);
  return out;
}"""


def platforms_in(urls: list[str]) -> tuple[list[dict], dict[str, str]]:
    """Readable boards and {other platform: sample URL} among the given URLs."""
    boards, others = [], {}
    for url in urls:
        b = parse_board_url(url)
        if b and b not in boards:
            boards.append(b)
        for name, rx in _OTHER_RE.items():
            if name not in others and rx.search(url):
                others[name] = url
    return boards, others


def _open(context, url: str, deadline: float) -> tuple[str, list[str], list[tuple[str, str]]]:
    """Load a page; returns (final url, every URL it requested, [(link, text)])."""
    page = context.new_page()
    requested: list[str] = []
    page.on("request", lambda r: requested.append(r.url))
    try:
        left_ms = max(1000, int((deadline - time.monotonic()) * 1000))
        page.goto(url, wait_until="domcontentloaded", timeout=min(PAGE_MS, left_ms))
        try:
            page.wait_for_load_state("networkidle", timeout=min(SETTLE_MS, left_ms))
        except Exception:
            pass  # busy pages never go idle; what loaded so far is enough
        links = [(h, t) for h, t in page.evaluate(_COLLECT_JS) if h]
        return page.url, requested, links
    finally:
        page.close()


def detect(context, robots: _Robots, start_url: str, seconds: float = COMPANY_SECONDS) -> dict:
    """Open a careers page (and at most one deeper jobs link) and report the platforms seen."""
    deadline = time.monotonic() + seconds
    result = {"boards": [], "platforms": {}, "pages": []}
    todo = [start_url]
    while todo and time.monotonic() < deadline and len(result["pages"]) < 2:
        url = todo.pop(0)
        if not robots.allowed(url):
            result.setdefault("robots_blocked", url)
            continue
        try:
            final, requested, links = _open(context, url, deadline)
        except Exception as exc:
            result.setdefault("error", str(exc).splitlines()[0][:200])
            continue
        result["pages"].append(final)
        boards, others = platforms_in([final, *requested, *(h for h, _ in links)])
        result["boards"] += [b for b in boards if b not in result["boards"]]
        for k, v in others.items():
            result["platforms"].setdefault(k, v)
        if result["boards"] or result["platforms"]:
            break
        # Nothing yet: follow the likeliest "search jobs / open positions" link once.
        site = urlparse(final).netloc
        nxt = [urljoin(final, h) for h, t in links
               if _CAREER_LINK.search(t or "") or _CAREER_LINK.search(urlparse(h).path or "")]
        seen = {_page_key(u) for u in (url, final, *result["pages"])}
        nxt = [u for u in nxt if u.startswith("http") and _page_key(u) not in seen]
        nxt.sort(key=lambda u: (site not in urlparse(u).netloc, len(u)))
        todo = nxt[:1]
    return result


def _page_key(url: str) -> str:
    """Same page despite a different query or trailing slash (e.g. after a redirect)."""
    u = urlparse(url)
    return f"{u.netloc.lower().removeprefix('www.')}{u.path.rstrip('/')}"


def launch(playwright):
    """Chromium, using CHROMIUM_PATH when set (e.g. a preinstalled browser)."""
    exe = os.environ.get("CHROMIUM_PATH")
    browser = playwright.chromium.launch(**({"executable_path": exe} if exe else {}))
    context = browser.new_context(user_agent=USER_AGENT, locale="en-US",
                                  viewport={"width": 1280, "height": 900})
    context.route("**/*", lambda route: route.abort() if route.request.resource_type in _SKIP_TYPES
                  else route.continue_())
    return browser, context


def targets(ranked: list[dict], boards: dict, covered: set[str], big_by_key: dict[str, dict],
            today: date, top: int = 500, recheck_days: int = 60) -> list[tuple[dict, str]]:
    """(company, page to open) for top-ranked companies not read automatically yet."""
    cutoff = (today - timedelta(days=recheck_days)).isoformat()
    out = []
    for c in ranked[:top]:
        k = c["company_key"]
        e = boards.get(k) or {}
        if k in covered or (e.get("browser_checked") or "") >= cutoff:
            continue
        big = big_by_key.get(k) or {}
        url = big.get("careers_url") or e.get("careers_url") or (f"https://{e['website']}/" if e.get("website") else "")
        if url:
            out.append((c, url))
    return out


def run_browser_detection(todo: list[tuple[dict, str]], boards: dict, boards_path: Path, *,
                          today: date | None = None, deadline: float | None = None, playwright=None) -> dict:
    """Open each page in turn until the time budget runs out; saves boards.json as it goes."""
    today = today or date.today()
    if not todo:
        return {"checked": 0, "found": 0, "platforms": {}}
    if playwright is None:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            return run_browser_detection(todo, boards, boards_path, today=today, deadline=deadline, playwright=pw)
    log.info("Opening %d careers pages in a headless browser", len(todo))
    browser, context = launch(playwright)
    session = make_session(retries=1)
    robots = _Robots(session)
    stats = {"checked": 0, "found": 0, "platforms": {}}
    try:
        for c, url in todo:
            if deadline and time.monotonic() > deadline:
                log.info("  time budget used up after %d pages; continuing next run", stats["checked"])
                break
            res = detect(context, robots, url)
            entry = boards.setdefault(c["company_key"], {"status": "not_found"})
            entry["browser_checked"] = today.isoformat()
            if res["platforms"]:
                entry["platform_urls"] = res["platforms"]
                entry["ats_seen"] = sorted(set(entry.get("ats_seen", [])) | set(res["platforms"]))
            if res.get("robots_blocked") and not res["pages"]:
                entry["browser_note"] = "robots.txt disallows"
            elif res.get("error") and not res["pages"]:
                entry["browser_note"] = res["error"]
            for b in res["boards"]:
                try:
                    hit = verify(session, b)
                except Exception:
                    hit = None
                if hit:
                    hit.update(confidence="browser", found_via=url)
                    entry.update(status="found", boards=[hit])
                    stats["found"] += 1
                    break
            for p in res["platforms"]:
                stats["platforms"][p] = stats["platforms"].get(p, 0) + 1
            stats["checked"] += 1
            if stats["checked"] % 10 == 0:
                save_json(boards_path, boards)
                log.info("  %d pages opened, %d readable boards found", stats["checked"], stats["found"])
    finally:
        save_json(boards_path, boards)
        context.close()
        browser.close()
    log.info("Browser: opened %d careers pages, found %d readable boards; other platforms: %s",
             stats["checked"], stats["found"],
             ", ".join(f"{k} {v}" for k, v in sorted(stats["platforms"].items(), key=lambda kv: -kv[1])) or "none")
    return stats
