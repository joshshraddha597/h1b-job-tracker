"""Tailored resumes for the day's best jobs, made on your own computer.

1. `apply-queue` picks up to MAX_JOBS of the week's new jobs with fit >= MIN_FIT, best first, that
   aren't in your tracker yet. For each it writes the job's text to
   data/local/apply/<date>/jobs/<n>-<resume>.md (from data/job_text/, saved by the daily run, or
   read from the job page).
2. A Claude helper per job (.claude/agents/resume-tailor.md) reads that file and the experience
   bank and writes the resume content as JSON to data/local/apply/<date>/content/<resume>.json.
3. `apply-build` turns each content file into a PDF and a Word file in your Google Drive folder
   `H1B applications/<date>/` (through Google Drive for desktop), writes that day's index.md,
   and updates `H1B applications/Applications tracker.xlsx`. You apply yourself and change a job's
   Status there to "applied" (or "skip"); tomorrow's queue leaves those out.

Nothing here goes to the public repo: data/local/apply/ is git-ignored and the files go to Drive.
"""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import date, datetime
from pathlib import Path

log = logging.getLogger(__name__)

HISTORY = Path("data/new_jobs_history.csv")
JOB_TEXT = Path("data/job_text")
APPLY_DIR = Path("data/local/apply")
DRIVE_FOLDER = "H1B applications"
TRACKER_NAME = "Applications tracker.xlsx"

MIN_FIT = 50
MAX_JOBS = 30
DAYS = 7
PER_COMPANY = 3     # at most this many resumes for one company per day
AGE_PENALTY = 3     # fit points a job loses per day since it was found: fresh postings first
TEXT_LIMIT = 12000  # characters of job text given to the helper

# Statuses the code sets. You set any other (applied, skip, interview, ...) in the tracker.
QUEUED, READY, FAILED, NO_TEXT = "queued", "resume ready", "tailoring failed", "no job text"
RETRY = {QUEUED, FAILED}  # these go back in the queue the next day
COLUMNS = ["Found", "Queued", "Status", "Fit", "Company", "Role", "Location", "Job link", "Resume PDF",
           "Resume Word", "Gap note", "Your notes", "Job ID", "Company key"]


# --------------------------------------------------------------------------- where files go
def settings(apply_dir: Path = APPLY_DIR) -> dict:
    p = apply_dir / "settings.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def drive_root(apply_dir: Path = APPLY_DIR) -> Path:
    """`H1B applications` inside Google Drive for desktop's My Drive, or data/local/apply/out.
    Set {"drive_dir": "D:\\\\My Drive"} in data/local/apply/settings.json if it isn't found."""
    s = settings(apply_dir)
    home = Path(os.path.expanduser("~"))
    cands = [Path(s["drive_dir"])] if s.get("drive_dir") else []
    cands += [Path(f"{d}:/My Drive") for d in "GHIJKLMNOPDEF"] + [home / "My Drive", home / "Google Drive" / "My Drive"]
    for c in cands:
        if c.is_dir():
            return c / DRIVE_FOLDER
    return apply_dir / "out" / DRIVE_FOLDER


# --------------------------------------------------------------------------- tracker (xlsx)
def tracker_key(company_key: str, job_id: str) -> str:
    return f"{company_key}|{job_id}"


def load_tracker(path: Path) -> dict[str, dict]:
    if not path.exists():
        return {}
    from openpyxl import load_workbook
    ws = load_workbook(path, read_only=True).active
    rows = ws.iter_rows(values_only=True)
    head = [str(h or "") for h in next(rows, [])]
    out = {}
    for vals in rows:
        r = {h: ("" if v is None else str(v)) for h, v in zip(head, vals)}
        if r.get("Job ID"):
            out[tracker_key(r.get("Company key", ""), r["Job ID"])] = r
    return out


def save_tracker(rows: dict[str, dict], path: Path) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wb = Workbook()
    ws = wb.active
    ws.title = "Applications"
    ws.append(COLUMNS)
    for c in ws[1]:
        c.font = Font(bold=True)
    for r in sorted(rows.values(), key=lambda r: (r.get("Queued", ""), -int(r.get("Fit") or 0)), reverse=True):
        ws.append([_cell(r, k) for k in COLUMNS])
        link = ws.cell(row=ws.max_row, column=COLUMNS.index("Job link") + 1)
        if link.value:
            link.hyperlink = link.value
    ws.freeze_panes = "A2"
    for col, width in zip("ABCDEFGHIJKLMN", (11, 11, 14, 5, 28, 45, 20, 40, 30, 30, 50, 30, 14, 14)):
        ws.column_dimensions[col].width = width
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        wb.save(path)
    except PermissionError:  # open in Excel: save next to it instead
        path = path.with_name(path.stem + " (new).xlsx")
        wb.save(path)
        log.warning("Tracker is open elsewhere; saved %s instead", path)
    return path


def _cell(r: dict, k: str):
    v = r.get(k, "")
    return int(v) if k == "Fit" and str(v).isdigit() else v


# --------------------------------------------------------------------------- queue
def _role(company_key: str, title: str) -> str:
    return f"{company_key}|{re.sub(r'[^a-z0-9]+', ' ', title.lower()).strip()}"


def _safe(text: str, n: int) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-")[:n].strip("-")


def resume_name(job: dict) -> str:
    """File name (no extension) of the tailored resume, e.g. Resume_Capital-One_Senior-Data-Engineer."""
    company = re.sub(r"\b(inc|llc|ltd|corp|corporation|co|l\.?p|services|america)\b\.?", "",
                     job["company"], flags=re.I)
    return f"Resume_{_safe(company, 30) or _safe(job['company'], 30)}_{_safe(job['title'], 50)}"


def build_queue(today: str, history: Path = HISTORY, tracker: dict | None = None, min_fit: int = MIN_FIT,
                max_jobs: int = MAX_JOBS, days: int = DAYS, per_company: int = PER_COMPANY,
                exclude: set[str] = frozenset()) -> list[dict]:
    import csv
    tracker = tracker or {}
    day = date.fromisoformat(today)
    done_roles = {_role(r.get("Company key", ""), r.get("Role", "")) for r in tracker.values()
                  if r.get("Status") not in RETRY}
    with history.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    picked = []
    for r in rows:
        try:
            fit, found = int(r.get("fit_score") or 0), date.fromisoformat(r["date"])
        except ValueError:
            continue
        age = (day - found).days
        if fit < min_fit or not 0 <= age < days or not r.get("url") or r.get("company_key") in exclude:
            continue
        prior = tracker.get(tracker_key(r["company_key"], r["id"]))
        if prior and prior.get("Status") not in RETRY:
            continue
        r["_rank"] = fit - AGE_PENALTY * age
        picked.append(r)
    picked.sort(key=lambda r: (-r["_rank"], -int(r["fit_score"]), r["company"], r["title"]))
    out, per, seen_roles = [], {}, set()
    for r in picked:
        role = _role(r["company_key"], r["title"])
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
                    "resume": resume_name(r)})
        if len(out) >= max_jobs:
            break
    return out


def stored_text(job: dict, text_dir: Path = JOB_TEXT) -> str:
    p = text_dir / f"{job['found']}.json"
    if not p.exists():
        return ""
    try:
        return json.loads(p.read_text(encoding="utf-8")).get(tracker_key(job["company_key"], job["job_id"]), "")
    except ValueError:
        return ""


def page_text(session, url: str) -> str:
    """The job page's own text: its JobPosting block, else its main text. Honours robots.txt."""
    from .sites import _get, _microdata, allowed, job_posting, page_fallback
    try:
        if not allowed(session, url):
            return ""
        html = _get(session, url).text
    except Exception as exc:
        log.debug("job page %s: %s", url, exc)
        return ""
    d = job_posting(html) or _microdata(html) or page_fallback(html) or {}
    return d.get("description", "")


def write_queue(queue: list[dict], today: str, apply_dir: Path = APPLY_DIR, text_dir: Path = JOB_TEXT,
                fetch=None) -> Path:
    """queue.json, plus one job file per job for the helpers. Jobs with no readable text are
    marked and left out of the helpers' list."""
    folder = apply_dir / today
    (folder / "jobs").mkdir(parents=True, exist_ok=True)
    (folder / "content").mkdir(parents=True, exist_ok=True)
    session = None
    for j in queue:
        text = stored_text(j, text_dir)
        if len(text) < 300:
            if fetch is None:
                from .ats import make_session
                session = session or make_session()
                fetch = lambda url: page_text(session, url)
            text = fetch(j["url"]) or text
        j["job_file"] = (folder / "jobs" / f"{j['n']:02d}-{j['resume']}.md").as_posix()
        j["content_file"] = (folder / "content" / f"{j['resume']}.json").as_posix()
        j["has_text"] = len(text) >= 300
        Path(j["job_file"]).write_text(
            f"# {j['title']}\n\nCompany: {j['company']}\nLocation: {j['location']}\nLink: {j['url']}\n"
            f"Skills the tracker matched: {j['matched_skills']}\n\n## Job description\n\n"
            f"{text[:TEXT_LIMIT] if j['has_text'] else '(not readable)'}\n", encoding="utf-8")
    meta = {"date": today, "drive_folder": f"{DRIVE_FOLDER}/{today}", "jobs": queue}
    (folder / "queue.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return folder


# --------------------------------------------------------------------------- resume files
SCHEMA_HINT = ("headline, summary, skills [{category, items}], experience [{title, company, location, dates, "
               "bullets}], education [{degree, school, dates, details}], optional certifications, projects "
               "[{name, bullets}], gap_note")


def check_content(c: dict) -> list[str]:
    problems = []
    for k in ("headline", "summary"):
        if not isinstance(c.get(k), str) or not c[k].strip():
            problems.append(f"missing {k}")
    if not c.get("experience") or not all(isinstance(e, dict) and e.get("bullets") for e in c["experience"]):
        problems.append("experience needs entries with bullets")
    if not c.get("skills"):
        problems.append("missing skills")
    return problems


_ASCII = str.maketrans({"\u2013": "-", "\u2014": "-", "\u2018": "'", "\u2019": "'", "\u201c": '"',
                        "\u201d": '"', "\u2022": "-", "\u2026": "...", "\u00a0": " ", "\u2192": "->"})


def _font(pdf) -> str:
    """Arial from Windows when present (all characters), else the built-in Helvetica."""
    for regular, bold in (("C:/Windows/Fonts/arial.ttf", "C:/Windows/Fonts/arialbd.ttf"),
                          ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                           "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")):
        if Path(regular).exists() and Path(bold).exists():
            pdf.add_font("body", "", regular)
            pdf.add_font("body", "B", bold)
            return "body"
    return "helvetica"


def _contact(profile: dict) -> str:
    return "  |  ".join(x for x in [profile.get("location"), profile.get("phone"), profile.get("email"),
                                    *profile.get("links", [])] if x)


def render_pdf(c: dict, profile: dict, path: Path) -> None:
    from fpdf import FPDF
    pdf = FPDF(format="Letter")
    pdf.set_margins(15, 12, 15)
    pdf.set_auto_page_break(True, 12)
    pdf.add_page()
    font = _font(pdf)
    t = (lambda s: str(s or "")) if font == "body" else \
        (lambda s: str(s or "").translate(_ASCII).encode("latin-1", "replace").decode("latin-1"))
    w = pdf.epw

    def heading(text):
        pdf.ln(2)
        pdf.set_font(font, "B", 10.5)
        pdf.cell(w, 5.5, t(text.upper()), new_x="LMARGIN", new_y="NEXT")
        pdf.set_draw_color(120, 120, 120)
        pdf.line(pdf.l_margin, pdf.get_y(), pdf.l_margin + w, pdf.get_y())
        pdf.ln(1)

    def bullets(items):
        pdf.set_font(font, "", 9.5)
        for b in items:
            pdf.set_x(pdf.l_margin + 3)
            pdf.multi_cell(w - 3, 4.4, t("- " + b), align="L", new_x="LMARGIN", new_y="NEXT")

    pdf.set_font(font, "B", 16)
    pdf.cell(w, 8, t(profile.get("name", "")), align="C", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font(font, "", 9)
    pdf.multi_cell(w, 4.4, t(_contact(profile)), align="C", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font(font, "B", 11)
    pdf.cell(w, 6, t(c["headline"]), align="C", new_x="LMARGIN", new_y="NEXT")
    heading("Summary")
    pdf.set_font(font, "", 9.5)
    pdf.multi_cell(w, 4.4, t(c["summary"]), align="L", new_x="LMARGIN", new_y="NEXT")
    heading("Skills")
    for s in c["skills"]:
        pdf.set_font(font, "B", 9.5)
        label = t(f"{s.get('category', '')}: ")
        pdf.cell(pdf.get_string_width(label) + 1, 4.4, label)
        pdf.set_font(font, "", 9.5)
        pdf.multi_cell(0, 4.4, t(", ".join(s.get("items", []))), new_x="LMARGIN", new_y="NEXT")
    heading("Experience")
    for e in c["experience"]:
        pdf.set_font(font, "B", 10)
        left = t(f"{e.get('title', '')}, {e.get('company', '')}")
        right = t(" | ".join(x for x in (e.get("location"), e.get("dates")) if x))
        pdf.cell(w - pdf.get_string_width(right) - 2, 5, left)
        pdf.set_font(font, "", 9.5)
        pdf.cell(0, 5, right, align="R", new_x="LMARGIN", new_y="NEXT")
        bullets(e["bullets"])
        pdf.ln(1)
    for p in c.get("projects") or []:
        if p is (c.get("projects") or [None])[0]:
            heading("Projects")
        pdf.set_font(font, "B", 10)
        pdf.cell(w, 5, t(p.get("name", "")), new_x="LMARGIN", new_y="NEXT")
        bullets(p.get("bullets", []))
    if c.get("education"):
        heading("Education")
        for ed in c["education"]:
            pdf.set_font(font, "B", 10)
            right = t(ed.get("dates", ""))
            pdf.cell(w - pdf.get_string_width(right) - 2, 5, t(f"{ed.get('degree', '')}, {ed.get('school', '')}"))
            pdf.set_font(font, "", 9.5)
            pdf.cell(0, 5, right, align="R", new_x="LMARGIN", new_y="NEXT")
            if ed.get("details"):
                pdf.multi_cell(w, 4.4, t(ed["details"]), new_x="LMARGIN", new_y="NEXT")
    if c.get("certifications"):
        heading("Certifications")
        bullets(c["certifications"])
    path.parent.mkdir(parents=True, exist_ok=True)
    pdf.output(str(path))


def render_docx(c: dict, profile: dict, path: Path) -> None:
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Pt, Inches
    doc = Document()
    for s in doc.sections:
        s.left_margin = s.right_margin = Inches(0.6)
        s.top_margin = s.bottom_margin = Inches(0.5)
    style = doc.styles["Normal"]
    style.font.name, style.font.size = "Arial", Pt(10)
    style.paragraph_format.space_after = Pt(1)

    def para(text="", bold=False, size=None, center=False):
        p = doc.add_paragraph()
        r = p.add_run(text)
        r.bold = bold
        if size:
            r.font.size = Pt(size)
        if center:
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        return p

    def heading(text):
        p = para(text.upper(), bold=True, size=11)
        p.paragraph_format.space_before = Pt(6)

    def bullets(items):
        for b in items:
            doc.add_paragraph(b, style="List Bullet")

    para(profile.get("name", ""), bold=True, size=16, center=True)
    para(_contact(profile), size=9, center=True)
    para(c["headline"], bold=True, size=11, center=True)
    heading("Summary")
    para(c["summary"])
    heading("Skills")
    for s in c["skills"]:
        p = doc.add_paragraph()
        p.add_run(f"{s.get('category', '')}: ").bold = True
        p.add_run(", ".join(s.get("items", [])))
    heading("Experience")
    for e in c["experience"]:
        p = doc.add_paragraph()
        p.add_run(f"{e.get('title', '')}, {e.get('company', '')}").bold = True
        where = " | ".join(x for x in (e.get("location"), e.get("dates")) if x)
        if where:
            p.add_run(f"    {where}")
        bullets(e["bullets"])
    if c.get("projects"):
        heading("Projects")
        for pr in c["projects"]:
            para(pr.get("name", ""), bold=True)
            bullets(pr.get("bullets", []))
    if c.get("education"):
        heading("Education")
        for ed in c["education"]:
            p = doc.add_paragraph()
            p.add_run(f"{ed.get('degree', '')}, {ed.get('school', '')}").bold = True
            if ed.get("dates"):
                p.add_run(f"    {ed['dates']}")
            if ed.get("details"):
                para(ed["details"])
    if c.get("certifications"):
        heading("Certifications")
        bullets(c["certifications"])
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))


def build(today: str, apply_dir: Path = APPLY_DIR, root: Path | None = None) -> dict:
    """Render every content file of the day, update the tracker and write the day's index."""
    meta = json.loads((apply_dir / today / "queue.json").read_text(encoding="utf-8"))
    profile_path = apply_dir / "profile.json"
    if not profile_path.exists():
        raise SystemExit(f"Missing {profile_path}: copy config/apply_profile.example.json there and fill it in.")
    profile = json.loads(profile_path.read_text(encoding="utf-8"))
    root = root or drive_root(apply_dir)
    out_dir = root / today
    tracker_path = root / TRACKER_NAME
    rows = load_tracker(tracker_path)
    now = datetime.now().isoformat(timespec="seconds")
    counts = {READY: 0, FAILED: 0, NO_TEXT: 0}
    index = []
    for j in meta["jobs"]:
        k = tracker_key(j["company_key"], j["job_id"])
        row = {**rows.get(k, {}), "Found": j["found"], "Queued": today, "Fit": j["fit_score"],
               "Company": j["company"], "Role": j["title"], "Location": j["location"], "Job link": j["url"],
               "Job ID": j["job_id"], "Company key": j["company_key"]}
        if row.get("Status") and row["Status"] not in RETRY | {READY, NO_TEXT}:
            rows[k] = row  # you already marked it (applied, skip, ...): leave it alone
            continue
        status, note = FAILED, ""
        cpath = Path(j["content_file"])
        if not j.get("has_text"):
            status, note = NO_TEXT, "Job page could not be read; open the link and tailor by hand."
        elif cpath.exists():
            try:
                c = json.loads(cpath.read_text(encoding="utf-8"))
                problems = check_content(c)
            except ValueError as exc:
                c, problems = {}, [f"not valid JSON ({exc})"]
            if problems:
                note = "Helper output unusable: " + "; ".join(problems)
            else:
                render_pdf(c, profile, out_dir / f"{j['resume']}.pdf")
                render_docx(c, profile, out_dir / f"{j['resume']}.docx")
                status, note = READY, c.get("gap_note", "")
                row["Resume PDF"] = f"{today}/{j['resume']}.pdf"
                row["Resume Word"] = f"{today}/{j['resume']}.docx"
        else:
            note = "No resume content was written; it goes back in tomorrow's queue."
        row.update({"Status": status, "Gap note": note})
        rows[k] = row
        counts[status] += 1
        index.append((j, status, note))
    saved = save_tracker(rows, tracker_path)
    out_dir.mkdir(parents=True, exist_ok=True)
    lines = [f"# Tailored resumes {today}", "",
             f"{counts[READY]} ready, {counts[FAILED]} failed (retried tomorrow), {counts[NO_TEXT]} job pages "
             f"unreadable. Mark what you apply to in `{TRACKER_NAME}` (Status: applied, or skip).", "",
             "| # | Fit | Company | Role | Resume | Note |", "|---|---|---|---|---|---|"]
    for j, status, note in index:
        res = f"{j['resume']}.pdf / .docx" if status == READY else status
        lines.append(f"| {j['n']} | {j['fit_score']} | {j['company']} | [{j['title']}]({j['url']}) | {res} | "
                     f"{note.replace('|', '/').replace(chr(10), ' ')[:300]} |")
    (out_dir / "index.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"counts": counts, "folder": str(out_dir), "tracker": str(saved)}


# --------------------------------------------------------------------------- daily run side
def save_job_text(jobs: list[dict], text_dir: Path, today: str, min_fit: int = MIN_FIT) -> int:
    """Called by the daily check: keep the description of every job that may be queued."""
    keep = {tracker_key(j["company_key"], j["id"]): (j.get("description") or "")[:TEXT_LIMIT]
            for j in jobs if int(j.get("fit_score") or 0) >= min_fit and j.get("description")}
    if not keep:
        return 0
    text_dir.mkdir(parents=True, exist_ok=True)
    p = text_dir / f"{today}.json"
    old = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    p.write_text(json.dumps({**old, **keep}, indent=0, ensure_ascii=False), encoding="utf-8")
    return len(keep)


def prune_job_text(text_dir: Path, cutoff: str) -> None:
    for f in text_dir.glob("*.json") if text_dir.exists() else []:
        if f.stem < cutoff:
            f.unlink()
