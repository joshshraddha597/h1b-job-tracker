"""Red flags (jobs an H-1B candidate can't get) and a 0-100 fit score for the rest."""
from __future__ import annotations

import math
import re

_US = r"(?:U\.?\s?S\.?|United States|American)"
_NEG = (r"(?:not|unable to|cannot|can\s?not|can'?t|won'?t|will not|does not|doesn'?t|do not|don'?t|"
        r"is not able to|are not able to|no longer|isn'?t able to)")

RED_FLAGS = {
    "no sponsorship": [
        _NEG + r"\s+(?:be\s+)?(?:able\s+to\s+)?(?:currently\s+)?(?:offer|provide|support|sponsor)\w*"
               r"(?:\s+\S+){0,5}?\s+(?:visas?|sponsorship|H-?1-?B|immigration)",
        _NEG + r"\s+(?:\S+\s+){0,3}?sponsor\w*\b",
        r"\bno\s+(?:visa\s+|immigration\s+|H-?1-?B\s+|employment\s+|work\s+)?sponsorship",
        r"\bsponsorship\s+(?:is\s+|will\s+)?(?:not|un)\s?(?:be\s+)?(?:available|offered|provided|possible)",
        r"\bwithout\s+(?:the\s+)?(?:need\s+(?:for|of)\s+|requiring\s+|requirement\s+(?:for|of)\s+)?"
        r"(?:current\s+or\s+future\s+|future\s+|any\s+|present\s+or\s+future\s+)?"
        r"(?:visa\s+|employer\s+|employment\s+|immigration\s+|company\s+)?sponsorship",
        r"\bsponsorship[^.\n]{0,80}\b(?:will\s+not\s+be\s+considered|not\s+(?:be\s+)?eligible|ineligible|"
        r"disqualif)",
        r"\bnot\s+(?:open|eligible)\s+(?:to|for)\s+(?:visa\s+|H-?1-?B\s+)?sponsorship",
        r"\b(?:no|not\s+accepting)\s+(?:H-?1-?B|OPT|CPT|visa)\s+(?:candidates|holders|transfers)",
    ],
    "US citizens only": [
        r"\b(?:must|required\s+to|need\s+to|should)\s+(?:be|hold)\s+(?:an?\s+)?" + _US + r"\s+citizen",
        _US + r"\s+citizens?\s*(?:only|required|is\s+required)",
        r"\b(?:requires?|required)\s+" + _US + r"\s+citizenship",
        _US + r"\s+citizenship\s+(?:is\s+)?(?:required|is\s+a\s+requirement|mandatory|needed)",
        r"\bonly\s+(?:open\s+to\s+|consider\s+|accept\w*\s+)?" + _US + r"\s+citizens",
        _US + r"\s+citizens?\s+(?:or|and|/)\s+(?:lawful\s+)?(?:permanent\s+residents?|green\s+card\s+holders?)\b",
        r"\bgreen\s+card\s+holders?\s+(?:only|or\s+" + _US + r"\s+citizens)",
        _US + r"\s+persons?\b[^.\n]{0,40}\b(?:only|required|as\s+defined|under\s+ITAR|per\s+ITAR)",
        r"\bmust\s+(?:be|qualify\s+as)\s+an?\s+" + _US + r"\s+person",
    ],
    "security clearance": [
        r"\b(?:TS\s*/\s*SCI|top\s+secret|polygraph)\b",
        r"\b(?:active|current|existing|interim|DoD|government|federal|secret|TS)\s+(?:security\s+)?clearance",
        r"(?<!no\s)(?<!not\s)\b(?:obtain|maintain|hold|possess|eligib\w+\s+for|eligib\w+\s+to\s+obtain|"
        r"have|has|requires?)\s+(?:an?\s+|and\s+maintain\s+an?\s+|the\s+)?(?:U\.?S\.?\s+)?(?:government\s+)?"
        r"(?:security\s+)?clearance",
        r"\bsecurity\s+clearance\s+(?:is\s+)?(?:required|needed|a\s+must)",
    ],
}
_FLAG_RE = {k: [re.compile(p, re.I) for p in v] for k, v in RED_FLAGS.items()}
# Text that says the opposite: the company does sponsor.
_SPONSORS = re.compile(
    r"\b(?:(?:we|will|can|able\s+to|happy\s+to|glad\s+to|open\s+to|do)\s+(?:provide\s+|offer\s+|consider\s+)?"
    r"(?:visa\s+|H-?1-?B\s+)?sponsor(?:ship)?|(?:visa|H-?1-?B|immigration)\s+sponsorship\s+(?:is\s+)?"
    r"(?:available|offered|provided|supported)|sponsorship\s+(?:is\s+)?available|"
    r"H-?1-?B\s+(?:transfers?\s+)?(?:welcome|supported))", re.I)
_NEGATED = re.compile(r"\b(?:no|not|without|never)\b[^.\n]{0,25}$", re.I)


def red_flags(text: str) -> list[str]:
    """['no sponsorship: "...snippet..."', ...] for each kind of red flag found in the text."""
    found = []
    for kind, patterns in _FLAG_RE.items():
        for pat in patterns:
            hit = None
            for m in pat.finditer(text or ""):
                before = text[max(0, m.start() - 40):m.start()]
                if kind == "security clearance" and _NEGATED.search(before):
                    continue  # "no security clearance required"
                if kind == "no sponsorship" and _SPONSORS.search(m.group(0)):
                    continue
                hit = m
                break
            if hit:
                s, e = max(0, hit.start() - 50), min(len(text), hit.end() + 30)
                snippet = re.sub(r"\s+", " ", text[s:e]).strip()
                found.append(f'{kind}: "…{snippet}…"')
                break
    return found


def offers_sponsorship(text: str) -> bool:
    return bool(_SPONSORS.search(text or ""))


# --------------------------------------------------------------------------- fit score
def _skill_patterns(skills: list[str]):
    out = []
    for s in skills:
        alts = [a.strip() for a in s.split("|") if a.strip()]
        out.append((alts[0], re.compile(r"(?<![\w+#])(" + "|".join(re.escape(a) for a in alts) + r")(?![\w+#])", re.I)))
    return out


_SENIOR = re.compile(r"\b(senior|sr\.?|lead|II|III|2|3|L5|E4|E5)\b", re.I)
_STAFF = re.compile(r"\b(staff|IV|L6|E6)\b", re.I)
_JUNIOR = re.compile(r"\b(junior|jr\.?|associate|entry|I|1)\b(?!\s*/)", re.I)


class Scorer:
    """fit_score = skills (45) + title focus (20) + seniority (10) + sponsor history (15)
    + preferred location (5) + description says it sponsors (5)."""

    def __init__(self, profile_data: dict):
        self.skills = _skill_patterns(profile_data.get("skills", []))
        self.focus = [re.compile(r"(?<!\w)" + re.escape(t) + r"(?!\w)", re.I)
                      for t in profile_data.get("focus_titles", [])]
        locs = profile_data.get("preferred_locations", [])
        self.locs = re.compile(r"(?<!\w)(" + "|".join(map(re.escape, locs)) + r")(?!\w)", re.I) if locs else None
        self.points_per_skill = int(profile_data.get("points_per_skill", 5))

    def score(self, job: dict) -> tuple[int, list[str]]:
        title, desc = job.get("title", ""), job.get("description", "")
        text = f"{title}\n{desc}"
        matched = [name for name, pat in self.skills if pat.search(text)]
        pts = min(45, self.points_per_skill * len(matched))
        pts += 20 if any(p.search(title) for p in self.focus) else 10
        if _STAFF.search(title):
            pts += 4
        elif _SENIOR.search(title):
            pts += 10
        elif _JUNIOR.search(title):
            pts += 3
        else:
            pts += 7
        n = int(job.get("relevant_lcas") or job.get("lca_count") or 0)
        pts += min(15, round(5 * math.log10(1 + n)))
        if self.locs and self.locs.search(job.get("location", "")):
            pts += 5
        if offers_sponsorship(desc):
            pts += 5
        return min(100, pts), matched


def screen_and_score(jobs: list[dict], profile_data: dict) -> tuple[list[dict], list[dict]]:
    """Split jobs into (kept, dropped) and rank the kept ones by fit score, best first."""
    scorer = Scorer(profile_data)
    drop = profile_data.get("drop_red_flags", True)
    kept, dropped = [], []
    for j in jobs:
        flags = red_flags(f"{j.get('title', '')}\n{j.get('description', '')}")
        j["red_flags"] = " | ".join(flags)
        j["description_checked"] = "yes" if j.get("description") else "no"
        j["fit_score"], skills = scorer.score(j)
        j["matched_skills"] = ", ".join(skills)
        (dropped if flags and drop else kept).append(j)
    kept.sort(key=lambda j: (-j["fit_score"], -int(j.get("relevant_lcas") or 0), j["company"], j["title"]))
    return kept, dropped
