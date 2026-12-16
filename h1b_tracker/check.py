"""Daily check: fetch open jobs for every known board and report the new ones."""
from __future__ import annotations

import csv
import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path

from .ats import CLIENTS, board_id, make_session

log = logging.getLogger(__name__)


US_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois",
    "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon",
    "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
    "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia",
    "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}
# State codes must be upper-case to count ("IN", "OR", "ME" are also English words).
_US_CODES = re.compile(r"\b(" + "|".join(US_STATES) + r"|US|USA|U\.S\.A?\.?)\b")
_US_WORDS = re.compile(r"\b(" + "|".join(map(re.escape, US_STATES.values()))
                       + r"|United States|America|Bay Area|NYC|Silicon Valley)\b", re.I)
_NON_US = re.compile(r"\b(Canada|India|UK|United Kingdom|Mexico|Brazil|Germany|Ireland|Poland|"
                     r"Netherlands|Spain|France|Singapore|Australia|Japan|Philippines|Argentina|"
                     r"Colombia|Israel|China|Portugal|Romania|Ukraine|EMEA|APAC|LATAM|Europe)\b", re.I)


def is_us_location(loc: str) -> bool:
    if not loc:
        return True  # unknown: keep rather than miss a job
    if _US_CODES.search(loc) or _US_WORDS.search(loc):
        return True
    # Plain "Remote" with no other country named.
    return bool(re.search(r"\bremote\b", loc, re.I)) and not _NON_US.search(loc)


def _matches(text: str, needles: list[str]) -> bool:
    """Case-insensitive whole-word match ("US" does not match "Austin")."""
    text = text or ""
    return any(re.search(r"(?<!\w)" + re.escape(n) + r"(?!\w)", text, re.I) for n in needles)


def job_passes(job: dict, filters: dict) -> bool:
    title, loc = job["title"], job["location"]
    if filters.get("title_include") and not _matches(title, filters["title_include"]):
        return False
    if filters.get("title_exclude") and _matches(title, filters["title_exclude"]):
        return False
    if filters.get("us_only") and not is_us_location(loc):
        return False
    if filters.get("location_include") and loc and not _matches(loc, filters["location_include"]):
        return False
    if filters.get("location_exclude") and _matches(loc, filters["location_exclude"]):
        return False
    return True


def fetch_all(pairs, workers: int = 16):
    session = make_session()
    results, errors = {}, {}

    def work(board):
        return CLIENTS[board["ats"]].fetch(session, board)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(work, b): (c, b) for c, b in pairs}
        for fut in as_completed(futures):
            company, board = futures[fut]
            try:
                results[board_id(board)] = (company, board, fut.result())
            except Exception as exc:
                errors[board_id(board)] = (company, f"{type(exc).__name__}: {exc}"[:200])
    return results, errors


def diff_jobs(results: dict, seen: dict, today: str, prune_days: int = 60):
    """Return (new_jobs, updated_seen). seen = {board_id: {job_id: first_seen_date}}."""
    new_jobs = []
    cutoff = (date.fromisoformat(today) - timedelta(days=prune_days)).isoformat()
    for bid, (company, board, jobs) in results.items():
        first_run = bid not in seen
        known = seen.get(bid, {})
        current = {}
        for job in jobs:
            current[job.id] = known.get(job.id, today)
            if job.id not in known and not first_run:
                new_jobs.append({**job.to_dict(), "company": company["employer_name"],
                                 "company_key": company["company_key"], "ats": board["ats"],
                                 "lca_count": company.get("lca_count", ""),
                                 "h1b_titles": company.get("top_job_titles", "")})
        # Keep recently-closed ids for a while so a briefly-hidden posting isn't "new" again.
        for jid, first in known.items():
            if jid not in current and first >= cutoff:
                current[jid] = first
        seen[bid] = current
    new_jobs.sort(key=lambda j: (-int(j["lca_count"] or 0), j["company"], j["title"]))
    return new_jobs, seen


CSV_FIELDS = ["date", "company", "title", "location", "url", "posted", "department", "ats",
              "lca_count", "h1b_titles", "company_key", "id"]


def write_outputs(new_jobs, errors, stats, reports_dir: Path, data_dir: Path, today: str):
    reports_dir.mkdir(parents=True, exist_ok=True)
    rows = [{**j, "date": today} for j in new_jobs]

    for path, mode in ((data_dir / "new_jobs_latest.csv", "w"), (data_dir / "new_jobs_history.csv", "a")):
        write_header = mode == "w" or not path.exists()
        with path.open(mode, newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=CSV_FIELDS, extrasaction="ignore")
            if write_header:
                w.writeheader()
            w.writerows(rows)

    lines = [f"# New jobs at H-1B sponsors — {today}", "",
             f"- Boards checked: **{stats['boards']}** ({stats['errors']} failed)",
             f"- Open jobs seen: **{stats['jobs']}**",
             f"- New since last run: **{stats['new_total']}**, matching your filters: **{len(new_jobs)}**", ""]
    if stats.get("baseline"):
        lines += [f"_{stats['baseline']} boards were checked for the first time; their current jobs were "
                  "recorded as a baseline and are not listed as new._", ""]
    current = None
    for j in new_jobs:
        if j["company"] != current:
            current = j["company"]
            lca = f" — {j['lca_count']} H-1B LCAs" if j["lca_count"] else ""
            lines += ["", f"## {current}{lca}", ""]
        loc = f" · {j['location']}" if j["location"] else ""
        lines.append(f"- [{j['title']}]({j['url']}){loc}")
    if not new_jobs:
        lines.append("No new matching jobs today.")
    if errors:
        lines += ["", "<details><summary>Boards that failed</summary>", ""]
        lines += [f"- {c['employer_name']} (`{bid}`): {msg}" for bid, (c, msg) in sorted(errors.items())]
        lines += ["", "</details>"]
    text = "\n".join(lines) + "\n"
    (reports_dir / f"{today}.md").write_text(text, encoding="utf-8")
    (reports_dir / "latest.md").write_text(text, encoding="utf-8")
    return text
