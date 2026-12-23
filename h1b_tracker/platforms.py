"""Turn "uses Phenom / Avature / has a job sitemap" into a board the daily check can read.

Runs over the top relevant sponsors that are not read automatically yet. A board is kept
only if it returns at least one job, and is saved in boards.json like any other find
(confidence "platform").
"""
from __future__ import annotations

import logging
import re
import time
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlparse

from .ats import CLIENTS, make_session
from .discover import save_json
from .sites import find_job_sitemap

log = logging.getLogger(__name__)
_PHENOM_LOCALE = re.compile(r"^/([a-z]{2,6})/([a-z]{2})(?=/|$)")


def phenom_base(url: str) -> list[str]:
    """Candidate Phenom site roots for a careers URL, e.g. https://careers.fiserv.com/us/en."""
    u = urlparse(url)
    origin = f"{u.scheme or 'https'}://{u.netloc}"
    m = _PHENOM_LOCALE.match(u.path or "")
    if m:
        return [origin + m.group(0)]
    return [origin + "/us/en", origin + "/global/en"]


def avature_base(url: str) -> str:
    u = urlparse(url)
    first = next((p for p in u.path.split("/") if p), "careers")
    return f"https://{u.netloc}/{first}"


def candidates(entry: dict, careers_url: str = "") -> list[dict]:
    seen = set(entry.get("ats_seen", []))
    urls = entry.get("platform_urls") or {}
    page = careers_url or entry.get("careers_url") or ""
    out = []
    if "phenom" in seen and page:
        out += [{"ats": "phenom", "url": b} for b in phenom_base(page)]
    if "avature" in seen:
        src = urls.get("avature") or page
        if src and "avature.net" in src:
            out.append({"ats": "avature", "url": avature_base(src)})
        elif page:
            out.append({"ats": "avature", "url": avature_base(page)})
    return out


def _works(session, board: dict) -> int:
    try:
        return len(CLIENTS[board["ats"]].fetch(session, {**board, "max_jobs": 200}))
    except Exception as exc:
        log.debug("platform %s %s: %s", board["ats"], board.get("url"), exc)
        return 0


def connect_platforms(todo: list[tuple[dict, str]], boards: dict, boards_path: Path, *,
                      today: date | None = None, deadline: float | None = None,
                      recheck_days: int = 30) -> dict:
    """todo: (company, careers/home URL). Tries platform readers, then a job sitemap."""
    today = today or date.today()
    cutoff = (today - timedelta(days=recheck_days)).isoformat()
    session = make_session(retries=1)
    stats = {"tried": 0, "found": 0, "by": {}}
    for c, url in todo:
        if deadline and time.monotonic() > deadline:
            log.info("  time budget used up after %d companies; continuing next run", stats["tried"])
            break
        entry = boards.setdefault(c["company_key"], {"status": "not_found"})
        basis = sorted(entry.get("ats_seen", []))
        if (entry.get("platform_checked") or "") >= cutoff and entry.get("platform_basis") == basis:
            continue  # tried recently and nothing new has been learned about the site since
        stats["tried"] += 1
        found = None
        for board in candidates(entry, url):
            n = _works(session, board)
            if n:
                found = {**board, "job_count": n}
                break
        if not found:
            site = url or (f"https://{entry['website']}/" if entry.get("website") else "")
            if site:
                try:
                    found = find_job_sitemap(session, site)
                except Exception as exc:
                    log.debug("sitemap %s: %s", site, exc)
                if found and not _works(session, found):
                    found = None
        entry["platform_checked"] = today.isoformat()
        entry["platform_basis"] = basis
        if found:
            found.update(confidence="platform", found_via=url)
            entry.update(status="found", boards=[found])
            stats["found"] += 1
            stats["by"][found["ats"]] = stats["by"].get(found["ats"], 0) + 1
            log.info("  %s: reading %s (%s jobs)", c["employer_name"], found["ats"], found.get("job_count"))
        if stats["tried"] % 20 == 0:
            save_json(boards_path, boards)
    save_json(boards_path, boards)
    log.info("Platforms: tried %d companies, connected %d (%s)", stats["tried"], stats["found"],
             ", ".join(f"{k} {v}" for k, v in stats["by"].items()) or "none")
    return stats
