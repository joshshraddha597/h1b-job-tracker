"""reports/watchlist.md: the top relevant H-1B sponsors, and how each one is searched.

Companies whose job board we can read are searched automatically every day. For the rest,
the watchlist links each company's own careers site (or a web search for it).
"""
from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import quote_plus

from .kind import STAFFING, company_kind
from .names import tokens

DEFAULT_KEYWORDS = ["software engineer", "software developer", "backend", "full stack",
                    "data engineer", "machine learning", "AI engineer"]
_LEGAL = re.compile(r"\b(inc|llc|l\.l\.c|corp|corporation|co|company|ltd|limited|lp|llp|na|n\.a|"
                    r"services|us|usa|u\.s|holdings|group|d/b/a.*)\b\.?", re.I)


_FILLER = {"platforms", "systems", "technology", "technologies", "solutions", "software", "associates",
           "consulting", "consultancy", "digital", "labs", "international", "america", "americas", "global"}


def search_name(company: dict) -> str:
    """'Fidelity Technology Group, LLC d/b/a Fidelity Investments' -> 'Fidelity Investments'."""
    name = company.get("trade_name") or ""
    raw = company.get("employer_name") or ""
    m = re.search(r"d/?b/?a:?\s*(.+)$", raw, re.I)
    if m:
        name = m.group(1)
    name = name or raw
    name = _LEGAL.sub(" ", name.replace(",", " "))
    name = re.sub(r"\s+", " ", name).strip(" .&-")
    if name.isupper():
        name = name.title()
    words = name.split()
    while len(words) > 1 and words[-1].lower() in _FILLER:
        words.pop()
    return " ".join(words) or " ".join(tokens(raw)).title()


def links(company: dict, keywords: list[str]) -> dict:
    name = search_name(company)
    titles = " OR ".join(f'"{k}"' for k in keywords)
    li = ("https://www.linkedin.com/jobs/search/?f_TPR=r86400&location=United%20States&keywords="
          + quote_plus(f'"{name}" AND ({titles})'))
    indeed = ("https://www.indeed.com/jobs?fromage=1&l=United+States&as_cmp=" + quote_plus(name)
              + "&q=" + quote_plus(" OR ".join(f'"{k}"' for k in keywords[:4])))
    # Staffing firms post mostly on Dice; its keyword search also matches the company name.
    dice = ("https://www.dice.com/jobs?filters.postedDate=ONE&countryCode=US&q="
            + quote_plus(f'"{name}" ({" OR ".join(keywords[:4])})'))
    return {"name": name, "linkedin": li, "indeed": indeed, "dice": dice}


def careers_link(company: dict, entry: dict | None, big: dict | None) -> str:
    """The company's own careers site: known careers page, else a job board the tracker found
    (e.g. a Workday site it can't read daily), else the company website, else a web search."""
    e, big = entry or {}, big or {}
    url = big.get("careers_url") or e.get("careers_url")
    if not url:
        boards = list(big.get("boards") or []) + list(e.get("boards") or [])
        url = next((b["url"] for b in boards if str(b.get("url", "")).startswith("http")), "")
    url = url or e.get("website") or ""
    if url and not url.startswith("http"):
        url = "https://" + url
    return url or "https://www.google.com/search?q=" + quote_plus(f"{search_name(company)} careers jobs")


def why_manual(entry: dict | None, big_state: dict | None) -> str:
    if big_state:
        return {"not_covered": "own career site, no feed", "failing": "career site blocks the daily check",
                "unverified": "career site blocks the daily check"}.get(big_state.get("status"), "career site not readable")
    e = entry or {}
    if e.get("ats_seen"):
        return f"uses {', '.join(e['ats_seen'])} (no reader yet)"
    if e.get("careers_url"):
        return "careers page found, job platform not recognized"
    if e.get("status") == "not_found":
        return "no job board found"
    return "not searched yet"


def write_watchlist(path: Path, ranked: list[tuple[dict, dict]], covered: dict[str, str],
                    boards: dict, big_by_key: dict[str, dict], keywords: list[str] | None = None,
                    top: int = 500) -> dict:
    """ranked: [(company, relevant_stats)] best first. covered: company_key -> how it is read."""
    keywords = keywords or DEFAULT_KEYWORDS
    rows = ranked[:top]
    auto = [(c, r) for c, r in rows if c["company_key"] in covered]
    manual = [(c, r) for c, r in rows if c["company_key"] not in covered]

    def split(group):
        n = sum(company_kind(c) == STAFFING for c, _ in group)
        return f"{len(group) - n} direct, {n} staffing & consulting"

    lines = [f"# Watchlist: top {len(rows)} sponsors of roles like yours", "",
             f"- Searched **automatically** every day: **{len(auto)}** "
             f"({sum(r['relevant_lcas'] for _, r in auto):,} of "
             f"{sum(r['relevant_lcas'] for _, r in rows):,} similar H-1B LCAs; {split(auto)})",
             f"- Check **by hand**: **{len(manual)}** ({split(manual)}). Each row links the company's own careers "
             "site (or a web search for it when none is known yet).", "",
             "This list updates every run; companies move to the automatic list as their job boards are found.",
             "To automate one yourself, paste its job-board URL (Greenhouse, Lever, Ashby, SmartRecruiters, "
             "Workable or Workday) into `config/overrides.json`.", "",
             "## Check by hand", "",
             "| # | Company | Type | Similar roles sponsored | Why not automatic | Careers site |",
             "|---|---|---|---|---|---|"]
    for i, (c, r) in enumerate(manual, 1):
        e = boards.get(c["company_key"]) or {}
        big = big_by_key.get(c["company_key"])
        careers = careers_link(c, e, big)
        kind = company_kind(c)
        search = f"[{'search' if 'google.com/search' in careers else 'careers'}]({careers})"
        label = "staffing" if kind == STAFFING else "direct"
        lines.append(f"| {i} | {c['employer_name']} | {label} | {r['relevant_lcas']} | {why_manual(e, big)} | {search} |")
    lines += ["", "<details><summary>Searched automatically "
              f"({len(auto)})</summary>", "", "| Company | Type | Similar roles sponsored | Read from |", "|---|---|---|---|"]
    lines += [f"| {c['employer_name']} | {'staffing' if company_kind(c) == STAFFING else 'direct'} | "
              f"{r['relevant_lcas']} | {covered[c['company_key']]} |" for c, r in auto]
    lines += ["", "</details>"]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    by_hand = []
    for c, r in manual:  # all of them go in the email
        e, big = boards.get(c["company_key"]), big_by_key.get(c["company_key"])
        by_hand.append({"company": c["employer_name"], "kind": company_kind(c), "relevant_lcas": r["relevant_lcas"],
                        "why": why_manual(e, big), "careers": careers_link(c, e, big)})
    return {"top": len(rows), "automatic": len(auto), "manual": len(manual), "by_hand": by_hand}
