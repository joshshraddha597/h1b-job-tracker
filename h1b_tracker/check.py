"""Daily check: fetch open jobs for every known board and report the new ones."""
from __future__ import annotations

import csv
import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path

from .kind import DIRECT, STAFFING, LABELS as KIND_LABELS, company_kind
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
_US_CODES = re.compile(r"\b(" + "|".join(US_STATES) + r"|US|USA|SF|SEA|NYC|U\.S\.A?\.?)\b")
_US_CITIES = (  # regex fragments
    "San Francisco|Chicago|Seattle|Boston|Austin|NYC|Los Angeles|San Jose|Atlanta|Denver|Dallas|"
    "Houston|Miami|Pittsburgh|Philadelphia|Portland|San Diego|Palo Alto|Mountain View|Sunnyvale|"
    "Menlo Park|Redmond|Bellevue|Phoenix|Salt Lake City|Raleigh|Detroit|Minneapolis|Nashville|"
    r"Columbus|Charlotte|St\.? Louis|Kansas City|Irvine|Santa Clara|Cupertino|Oakland|Brooklyn|"
    r"Jersey City|Washington,? D\.?C\.?|Bay Area|Silicon Valley|South San Francisco|Boulder|"
    "Durham|Ann Arbor|Baltimore|Cleveland|Cincinnati|Indianapolis|Orlando|Tampa|Plano|Irving"
)
_US_WORDS = re.compile(r"\b(" + "|".join(map(re.escape, US_STATES.values()))
                       + r"|United States|America|" + _US_CITIES + r")\b", re.I)
_NON_US = re.compile(
    r"\b(Canada|India|UK|United Kingdom|England|Scotland|Mexico|Brazil|Germany|Ireland|Poland|"
    r"Netherlands|Spain|France|Singapore|Australia|Japan|Korea|Philippines|Argentina|Colombia|"
    r"Israel|China|Hong Kong|Taiwan|Portugal|Romania|Ukraine|Serbia|Sweden|Denmark|Norway|Finland|"
    r"Switzerland|Italy|Austria|Belgium|Czech|Estonia|New Zealand|Chile|Peru|Costa Rica|Vietnam|"
    r"Indonesia|Malaysia|Thailand|UAE|United Arab Emirates|Dubai|Abu Dhabi|Saudi|Qatar|Luxembourg|Lithuania|Latvia|Hungary|Greece|Bulgaria|Croatia|Slovakia|Pakistan|Bangladesh|Sri Lanka|Egypt|Nigeria|Kenya|South Africa|Turkey|"
    r"EMEA|APAC|LATAM|Europe|"
    r"London|Dublin|Bengaluru|Bangalore|Hyderabad|Pune|Chennai|Mumbai|Gurgaon|Gurugram|Noida|"
    r"Delhi|Tokyo|Toronto|Vancouver|Montreal|Ottawa|Waterloo|Paris|Amsterdam|Berlin|Munich|"
    r"Sydney|Melbourne|Seoul|Tel Aviv|Zurich|Zürich|Stockholm|Barcelona|Madrid|Milan|Lisbon|"
    r"Sao Paulo|São Paulo|Belgrade|Warsaw|Krakow|Kraków|Copenhagen|Aarhus|Auckland|Shanghai|"
    r"Beijing|Shenzhen|Manila|Brussels|Bucharest|Vilnius|Riga|Budapest|Prague|Vienna|Oslo|Helsinki|Athens|Cluj|CDMX|Guadalajara|Monterrey|Calgary|Edinburgh|Manchester|Mexico City|Bogota|Bogotá|Buenos Aires)\b", re.I)


_CANADA = re.compile(r"\b(ON|BC|QC|AB|MB|NS|NB|NL|PE|SK)\s*,\s*(CA|CAN|Canada)\b")


def is_us_location(loc: str) -> bool:
    """US/Remote/unknown -> True; clearly non-US -> False. Errs on the side of keeping a job."""
    if not loc or not loc.strip():
        return True
    if _CANADA.search(loc) and not _US_WORDS.search(loc):
        return False  # "Toronto, ON, CA": CA is Canada here, not California
    if _US_CODES.search(loc) or _US_WORDS.search(loc):
        return True   # also covers mixed "New York; London"
    return not _NON_US.search(loc)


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


def fetch_all(pairs, workers: int = 16, local: dict | None = None, seen: dict | None = None,
              today: str | None = None):
    """Fetch every board; boards in `local` (read on your computer) use those jobs instead.
    With `seen` and `today`, Workday sites get a light read (see ats.with_known)."""
    from .ats import with_known
    from .local import local_jobs
    session = make_session()
    results, errors = {}, {}
    local = local or {}
    remote = []
    for c, b in pairs:
        if board_id(b) in local:
            results[board_id(b)] = (c, b, local_jobs(local[board_id(b)]))
        else:
            remote.append((c, b))
    pairs = remote

    def work(board):
        if seen is not None and today:
            board = with_known(board, seen.get(board_id(board)), today)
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


def diff_jobs(results: dict, seen: dict, today: str, prune_days: int = 60, rebaseline=()):
    """Return (new_jobs, updated_seen). seen = {board_id: {job_id: first_seen_date}}.
    Boards in `rebaseline` are treated like a first check (e.g. after a reader starts
    returning many more of a site's jobs): their jobs are recorded, not reported."""
    new_jobs = []
    cutoff = (date.fromisoformat(today) - timedelta(days=prune_days)).isoformat()
    # Partial reads never see older jobs, so their ids are kept longer, but not forever.
    partial_cutoff = (date.fromisoformat(today) - timedelta(days=prune_days * 3)).isoformat()
    for bid, (company, board, jobs) in results.items():
        first_run = bid not in seen or bid in rebaseline
        known = seen.get(bid, {})
        partial = getattr(jobs, "partial", False)  # light read: older jobs weren't fetched
        current = {}
        for job in jobs:
            current[job.id] = known.get(job.id, today)
            if job.id not in known and not first_run:
                new_jobs.append({**job.to_dict(), "company": company["employer_name"],
                                 "company_key": company["company_key"], "ats": board["ats"],
                                 "lca_count": company.get("lca_count", ""),
                                 "median_salary": company.get("median_salary", ""),
                                 "wage_levels": company.get("wage_levels", ""),
                                 "h1b_titles": company.get("top_job_titles", ""),
                                 "company_type": company_kind(company),
                                 "_board": board})
        # Keep recently-closed ids for a while so a briefly-hidden posting isn't "new" again.
        for jid, first in known.items():
            if jid not in current and first >= (partial_cutoff if partial else cutoff):
                current[jid] = first
        seen[bid] = current
    new_jobs.sort(key=lambda j: (-int(j["lca_count"] or 0), j["company"], j["title"]))
    return new_jobs, seen


CSV_FIELDS = ["date", "fit_score", "company", "title", "location", "url", "posted", "department", "ats",
              "matched_skills", "description_checked", "relevant_lcas", "relevant_median_salary",
              "relevant_levels", "relevant_titles", "lca_count", "median_salary", "wage_levels",
              "h1b_titles", "company_type", "company_key", "id"]
DROPPED_FIELDS = ["date", "company", "title", "location", "url", "red_flags", "company_key", "id"]


def _write_csv(path: Path, fields, rows, mode="w"):
    if mode == "a" and path.exists():
        with path.open(newline="", encoding="utf-8") as fh:
            reader = csv.DictReader(fh)
            if reader.fieldnames != list(fields):  # columns changed: rewrite old rows under the new header
                rows = list(reader) + list(rows)
                mode = "w"
    write_header = mode == "w" or not path.exists()
    with path.open(mode, newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        if write_header:
            w.writeheader()
        w.writerows(rows)


def _company_facts(j: dict) -> str:
    if j.get("relevant_lcas"):
        fact = f"sponsored {j['relevant_lcas']} roles like yours"
        extra = []
        if j.get("relevant_median_salary"):
            extra.append(f"median ${int(j['relevant_median_salary']):,}")
        if j.get("relevant_levels"):
            extra.append(f"levels {j['relevant_levels']}")
        return fact + (f" ({', '.join(extra)})" if extra else "")
    if j.get("lca_count"):
        sal = f", median ${int(j['median_salary']):,}" if j.get("median_salary") else ""
        return f"{j['lca_count']} H-1B LCAs{sal}"
    return ""


def _job_lines(i: int, j: dict) -> list[str]:
    loc = f" · {j['location']}" if j.get("location") else ""
    out = [f"{i}. **{j.get('fit_score', '')}** · [{j['title']}]({j['url']}) — **{j['company']}**{loc}"]
    notes = []
    if j.get("matched_skills"):
        notes.append(f"skills: {j['matched_skills']}")
    facts = _company_facts(j)
    if facts:
        notes.append(facts)
    if j.get("description_checked") == "no":
        notes.append("⚠ description not readable, red flags not checked")
    if notes:
        out.append(f"   <br>_{' · '.join(notes)}_")
    return out


def write_outputs(new_jobs, errors, stats, reports_dir: Path, data_dir: Path, today: str):
    """new_jobs must already be ranked (best first). stats['dropped'] = jobs removed for red flags."""
    reports_dir.mkdir(parents=True, exist_ok=True)
    dropped = stats.get("dropped") or []
    rows = [{**j, "date": today} for j in new_jobs]
    _write_csv(data_dir / "new_jobs_latest.csv", CSV_FIELDS, rows)
    _write_csv(data_dir / "new_jobs_history.csv", CSV_FIELDS, rows, mode="a")
    _write_csv(data_dir / "dropped_jobs_history.csv", DROPPED_FIELDS,
               [{**j, "date": today} for j in dropped], mode="a")

    lines = [f"# New jobs at H-1B sponsors — {today}", "",
             f"- Boards checked: **{stats['boards']}** ({stats['errors']} failed)",
             f"- Open jobs seen: **{stats['jobs']}**",
             *([f"- Workday sites read on your computer: **{stats['local_sites']}**"] if stats.get("local_sites") else
               ["- ⚠ Workday sites were not read on your computer today (file missing or over 30 hours old); "
                "the blocked ones were skipped"] if stats.get("local_expected") else []),
             f"- New since last run: **{stats['new_total']}**, matching your filters: "
             f"**{len(new_jobs) + len(dropped)}**, dropped for red flags: **{len(dropped)}**, "
             f"listed below: **{len(new_jobs)}**", ""]
    if stats.get("baseline"):
        lines += [f"_{stats['baseline']} boards were checked for the first time; their current jobs were "
                  "recorded as a baseline and are not listed as new._", ""]
    if new_jobs:
        lines += ["Ranked by fit score (0–100): skills found in the posting, title, seniority, "
                  "the company's record of sponsoring roles like yours, and location.", ""]
    for kind in (DIRECT, STAFFING):
        group = [j for j in new_jobs if (j.get("company_type") or DIRECT) == kind]
        if not group:
            continue
        lines += [f"## {KIND_LABELS[kind]} ({len(group)})", ""]
        if kind == STAFFING:
            lines += ["_Firms that place many of their H-1B workers at client sites: often contract or "
                      "client-placement roles._", ""]
        for i, j in enumerate(group, 1):
            lines += _job_lines(i, j)
        lines.append("")
    if not new_jobs:
        lines.append("No new matching jobs today.")
    if dropped:
        lines += ["", f"<details><summary>Dropped for red flags ({len(dropped)})</summary>", ""]
        for j in dropped:
            lines.append(f"- [{j['title']}]({j['url']}) — {j['company']}: {j.get('red_flags', '')}")
        lines += ["", "</details>"]
    nc = stats.get("not_covered") or {}
    if isinstance(nc, list):
        nc = {"custom": nc}
    if nc:
        from .big import NOT_COVERED_REASONS
        lines += ["", "**Big H-1B filers not read automatically yet** (see config/big_employers.json):"]
        for reason in ("blocked", "platform", "custom"):
            if nc.get(reason):
                lines.append(f"- {NOT_COVERED_REASONS[reason]}: {', '.join(nc[reason])}")
    if errors:
        lines += ["", "<details><summary>Boards that failed</summary>", ""]
        lines += [f"- {c['employer_name']} (`{bid}`): {msg}" for bid, (c, msg) in sorted(errors.items())]
        lines += ["", "</details>"]
    text = "\n".join(lines) + "\n"
    (reports_dir / f"{today}.md").write_text(text, encoding="utf-8")
    (reports_dir / "latest.md").write_text(text, encoding="utf-8")
    return text


# --------------------------------------------------------------------------- retention + statistics
STATS_FIELDS = ["company", "title", "found", "dropped", "first_seen", "last_seen"]
_DATED = re.compile(r"^\d{4}-\d{2}-\d{2}\.md$")


def _read_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def _add(counts: dict, row: dict, kind: str, n: int = 1):
    key = (row.get("company", ""), row.get("title", ""))
    c = counts.setdefault(key, {"company": key[0], "title": key[1], "found": 0, "dropped": 0,
                                "first_seen": row.get("first_seen") or row.get("date", ""),
                                "last_seen": row.get("last_seen") or row.get("date", "")})
    c[kind] += n
    first, last = row.get("first_seen") or row.get("date", ""), row.get("last_seen") or row.get("date", "")
    if first and (not c["first_seen"] or first < c["first_seen"]):
        c["first_seen"] = first
    if last > c["last_seen"]:
        c["last_seen"] = last


def apply_retention(reports_dir: Path, data_dir: Path, today: str, keep_days: int = 7) -> dict:
    """Keep the daily job lists for `keep_days` days only. Older rows are folded into
    company + job-title counts (data/job_stats_archive.csv); data/job_stats.csv and
    reports/stats.md hold the all-time counts (archive + the days still kept)."""
    cutoff = (date.fromisoformat(today) - timedelta(days=keep_days - 1)).isoformat()
    removed = 0
    for f in reports_dir.glob("*.md") if reports_dir.exists() else []:
        if _DATED.match(f.name) and f.stem < cutoff:
            f.unlink()
            removed += 1

    from .apply import prune_job_text
    prune_job_text(data_dir / "job_text", cutoff)

    archive_path = data_dir / "job_stats_archive.csv"
    archive = {}
    for r in _read_rows(archive_path):
        _add(archive, r, "found", int(r.get("found") or 0))
        _add(archive, r, "dropped", int(r.get("dropped") or 0))
    expired = 0
    recent = {}
    for name, kind, fields in (("new_jobs_history.csv", "found", CSV_FIELDS),
                               ("dropped_jobs_history.csv", "dropped", DROPPED_FIELDS)):
        path = data_dir / name
        rows = _read_rows(path)
        keep = [r for r in rows if (r.get("date") or "") >= cutoff]
        for r in rows:
            if (r.get("date") or "") < cutoff:
                _add(archive, r, kind)
                expired += 1
        for r in keep:
            _add(recent, r, kind)
        if len(keep) != len(rows):
            _write_csv(path, fields, keep)
    if expired or not archive_path.exists():
        _write_csv(archive_path, STATS_FIELDS, sorted(archive.values(), key=lambda c: (c["company"], c["title"])))

    total = {k: dict(v) for k, v in archive.items()}
    for v in recent.values():
        _add(total, v, "found", v["found"])
        _add(total, v, "dropped", v["dropped"])
    rows = sorted(total.values(), key=lambda c: (c["company"], -c["found"], c["title"]))
    _write_csv(data_dir / "job_stats.csv", STATS_FIELDS, rows)

    by_company: dict[str, list] = {}
    for c in rows:
        by_company.setdefault(c["company"], []).append(c)
    ranked = sorted(by_company.items(), key=lambda kv: -sum(c["found"] for c in kv[1]))
    lines = [f"# Job statistics — updated {today}", "",
             f"All matching jobs found since tracking began: **{sum(c['found'] for c in rows)}** at "
             f"**{len(by_company)}** companies; dropped for red flags: **{sum(c['dropped'] for c in rows)}**. "
             f"Daily lists are kept for {keep_days} days; full counts per company and title are in "
             "`data/job_stats.csv`.", "", "| Company | Jobs found | Dropped | Top titles |", "|---|---|---|---|"]
    for company, items in ranked[:50]:
        top = ", ".join(f"{c['title']} ({c['found']})" for c in sorted(items, key=lambda c: -c["found"])[:3] if c["found"])
        lines.append(f"| {company} | {sum(c['found'] for c in items)} | {sum(c['dropped'] for c in items)} | {top} |")
    reports_dir.mkdir(parents=True, exist_ok=True)
    (reports_dir / "stats.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"reports_removed": removed, "rows_archived": expired}
