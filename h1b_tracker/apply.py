"""Daily apply queue and the record of applications, kept on your own computer.

`apply-queue` picks today's jobs to apply to from data/new_jobs_history.csv: fit score at least
`MIN_FIT`, from the last `DAYS` days, not applied to or tried before, best first, at most `MAX_JOBS`.
It writes data/local/apply/<date>/queue.json (and queue.md to read) with the name each tailored
resume gets in the private Google Drive folder `H1B applications/<date>/`.

`apply-record` updates data/local/apply/applications.csv as the PC task works through the queue.
Everything under data/local/apply/ is git-ignored: where you applied stays on your computer.
"""
from __future__ import annotations

import csv
import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path

HISTORY = Path("data/new_jobs_history.csv")
APPLY_DIR = Path("data/local/apply")
TRACKER = APPLY_DIR / "applications.csv"
DRIVE_FOLDER = "H1B applications"

MIN_FIT = 50
MAX_JOBS = 30
DAYS = 7
PER_COMPANY = 3     # at most this many applications to one company per day
AGE_PENALTY = 3     # fit points a job loses per day since it was found: fresh postings first

# applied: submitted. review: filled, stopped before Submit (review mode). pending: needs you
# (reason says why). skipped: not worth applying (duplicate, dead link, red flag on the page).
# not_reached: the day ran out; it goes back in the queue tomorrow.
STATUSES = ("applied", "review", "pending", "skipped", "not_reached")
RETRY = {"not_reached"}
SETTINGS = APPLY_DIR / "settings.json"
REVIEW_DAYS = 7     # the first week fills applications and stops before Submit

TRACKER_FIELDS = ["job_id", "company_key", "company", "title", "location", "url", "fit_score", "found",
                  "queued", "status", "reason", "resume_pdf", "resume_doc", "updated"]


def _key(company_key: str, title: str) -> str:
    return f"{company_key}|{re.sub(r'[^a-z0-9]+', ' ', title.lower()).strip()}"


def job_key(row: dict) -> str:
    return f"{row.get('company_key', '')}|{row.get('id') or row.get('job_id', '')}"


def load_tracker(path: Path = TRACKER) -> dict[str, dict]:
    if not path.exists():
        return {}
    with path.open(newline="", encoding="utf-8") as fh:
        return {job_key(r): r for r in csv.DictReader(fh)}


def save_tracker(rows: dict[str, dict], path: Path = TRACKER) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=TRACKER_FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in sorted(rows.values(), key=lambda r: (r.get("queued", ""), r.get("company", ""))):
            w.writerow(r)


def _safe(text: str, n: int) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-")[:n].strip("-")


def resume_name(job: dict) -> str:
    """File name (no extension) of the tailored resume, e.g. Resume_Capital-One_Senior-Data-Engineer."""
    company = re.sub(r"\b(inc|llc|ltd|corp|corporation|co|l\.?p|services|america)\b\.?", "",
                     job["company"], flags=re.I)
    return f"Resume_{_safe(company, 30) or _safe(job['company'], 30)}_{_safe(job['title'], 50)}"


def build_queue(today: str, history: Path = HISTORY, tracker: dict | None = None, min_fit: int = MIN_FIT,
                max_jobs: int = MAX_JOBS, days: int = DAYS, per_company: int = PER_COMPANY) -> list[dict]:
    tracker = load_tracker() if tracker is None else tracker
    day = date.fromisoformat(today)
    done_roles = {_key(r["company_key"], r["title"]) for r in tracker.values() if r.get("status") not in RETRY}
    with history.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    picked, seen_roles = [], set()
    for r in rows:
        try:
            fit, found = int(r.get("fit_score") or 0), date.fromisoformat(r["date"])
        except ValueError:
            continue
        age = (day - found).days
        if fit < min_fit or not 0 <= age < days or not r.get("url"):
            continue
        prior = tracker.get(job_key(r))
        if prior and prior.get("status") not in RETRY:
            continue
        r["_rank"] = fit - AGE_PENALTY * age
        picked.append(r)
    picked.sort(key=lambda r: (-r["_rank"], -int(r["fit_score"]), r["company"], r["title"]))
    out, per = [], {}
    for r in picked:
        role = _key(r["company_key"], r["title"])
        if role in done_roles or role in seen_roles:  # same role, another req id or location
            continue
        if per.get(r["company_key"], 0) >= per_company:
            continue
        seen_roles.add(role)
        per[r["company_key"]] = per.get(r["company_key"], 0) + 1
        out.append({"n": len(out) + 1, "job_id": r["id"], "company_key": r["company_key"],
                    "company": r["company"], "title": r["title"], "location": r.get("location", ""),
                    "url": r["url"], "ats": r.get("ats", ""), "fit_score": int(r["fit_score"]),
                    "matched_skills": r.get("matched_skills", ""), "found": r["date"],
                    "salary_hint": r.get("relevant_median_salary") or r.get("median_salary", ""),
                    "resume": resume_name(r)})
        if len(out) >= max_jobs:
            break
    return out


def mode_for(today: str, settings_path: Path = SETTINGS) -> str:
    """'review' for the first REVIEW_DAYS days (or while settings say so), then 'submit'.
    settings.json: {"review_until": "YYYY-MM-DD"}; set "mode" to force "review" or "submit"."""
    settings = json.loads(settings_path.read_text(encoding="utf-8")) if settings_path.exists() else {}
    if settings.get("mode") in ("review", "submit"):
        return settings["mode"]
    if "review_until" not in settings:
        settings["review_until"] = (date.fromisoformat(today) + timedelta(days=REVIEW_DAYS)).isoformat()
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    return "review" if today < settings["review_until"] else "submit"


def start_date(today: str) -> str:
    """Earliest start: the coming Monday (next week's if today is Monday)."""
    d = date.fromisoformat(today)
    return (d + timedelta(days=(7 - d.weekday()) or 7)).isoformat()


def write_queue(queue: list[dict], today: str, apply_dir: Path = APPLY_DIR, tracker_path: Path = TRACKER,
                settings_path: Path | None = None) -> Path:
    folder = apply_dir / today
    folder.mkdir(parents=True, exist_ok=True)
    mode = mode_for(today, settings_path or apply_dir / "settings.json")
    meta = {"date": today, "mode": mode, "earliest_start": start_date(today),
            "drive_folder": f"{DRIVE_FOLDER}/{today}", "jobs": queue}
    (folder / "queue.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    lines = [f"# Apply queue {today}", "",
             f"Mode: **{mode}**" + (" (fill each form, stop before Submit)" if mode == "review" else
                                    " (submit when every answer is known)") + ".",
             f"{len(queue)} jobs. Tailored resumes go in Google Drive: `{DRIVE_FOLDER}/{today}/`.", "",
             "| # | Fit | Company | Role | Location | Found | Resume file |",
             "|---|---|---|---|---|---|---|"]
    for j in queue:
        lines.append(f"| {j['n']} | {j['fit_score']} | {j['company']} | [{j['title']}]({j['url']}) | "
                     f"{j['location']} | {j['found']} | {j['resume']}.pdf |")
    (folder / "queue.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    # Queued jobs start as not_reached: if the day runs out, they come back tomorrow.
    rows = load_tracker(tracker_path)
    now = datetime.now().isoformat(timespec="seconds")
    for j in queue:
        k = f"{j['company_key']}|{j['job_id']}"
        rows[k] = {**rows.get(k, {}), **{f: j.get(f, "") for f in TRACKER_FIELDS if f in j},
                   "queued": today, "status": "not_reached", "reason": "", "updated": now}
    save_tracker(rows, tracker_path)
    return folder


def record(job_id: str, status: str, reason: str = "", company_key: str = "", resume_pdf: str = "",
           resume_doc: str = "", tracker_path: Path = TRACKER) -> dict:
    """Set a queued job's status. Matches by job id (and company key if given)."""
    if status not in STATUSES:
        raise SystemExit(f"status must be one of {', '.join(STATUSES)}")
    rows = load_tracker(tracker_path)
    hits = [k for k, r in rows.items() if r["job_id"] == job_id and (not company_key or r["company_key"] == company_key)]
    if len(hits) != 1:
        raise SystemExit(f"{len(hits)} queued jobs match id {job_id!r}; pass --company-key to pick one")
    r = rows[hits[0]]
    r.update(status=status, reason=reason, updated=datetime.now().isoformat(timespec="seconds"))
    if resume_pdf:
        r["resume_pdf"] = resume_pdf
    if resume_doc:
        r["resume_doc"] = resume_doc
    save_tracker(rows, tracker_path)
    return r


def summary(today: str, tracker_path: Path = TRACKER, apply_dir: Path = APPLY_DIR) -> tuple[str, dict]:
    """Markdown of the day's applied / filled / pending roles; also saved as <date>/summary.md."""
    rows = [r for r in load_tracker(tracker_path).values() if r.get("queued") == today]
    groups = {s: [r for r in rows if r.get("status") == s] for s in STATUSES}
    titles = {"applied": "Applied", "review": "Filled, waiting for you to press Submit",
              "pending": "Pending: needs you", "skipped": "Skipped", "not_reached": "Not reached (back tomorrow)"}
    lines = [f"# Applications {today}", "",
             " · ".join(f"{titles[s].split(':')[0].split(',')[0]}: {len(groups[s])}" for s in STATUSES), ""]
    for s in STATUSES:
        if not groups[s]:
            continue
        lines += [f"## {titles[s]} ({len(groups[s])})", "", "| Company | Role | Reason | Resume |", "|---|---|---|---|"]
        for r in sorted(groups[s], key=lambda r: (r["company"], r["title"])):
            res = f"[PDF]({r['resume_pdf']})" if r.get("resume_pdf") else ""
            if r.get("resume_doc"):
                res += f" [Doc]({r['resume_doc']})"
            lines.append(f"| {r['company']} | [{r['title']}]({r['url']}) | {r.get('reason', '')} | {res.strip()} |")
        lines.append("")
    text = "\n".join(lines)
    folder = apply_dir / today
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "summary.md").write_text(text, encoding="utf-8")
    return text, {s: len(v) for s, v in groups.items()}
