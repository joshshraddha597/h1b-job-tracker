"""Personal relevance: which jobs fit the candidate, and which companies sponsor such roles.

config/profile.json defines:
  * title_include / title_exclude: which job titles count (whole-word, case-insensitive)
  * sponsor_soc_titles + sponsor_title_keywords: an LCA counts as a "similar role" when
    its SOC title starts with one of the SOC titles AND its job title has one of the keywords
  * require_relevant_sponsor / min_relevant_lcas: only report jobs at companies that
    sponsored at least that many similar roles
"""
from __future__ import annotations

import csv
import re
import statistics
from collections import Counter, defaultdict
from pathlib import Path

from .discover import load_json


def _pattern(words: list[str]) -> re.Pattern | None:
    if not words:
        return None
    return re.compile(r"(?<!\w)(" + "|".join(re.escape(w) for w in words) + r")(?!\w)", re.I)


class Profile:
    def __init__(self, data: dict):
        self.data = data
        self.enabled = bool(data.get("enabled"))
        self.include = _pattern(data.get("title_include", []))
        self.exclude = _pattern(data.get("title_exclude", []))
        self.if_tech = _pattern(data.get("title_include_if_tech", []))
        self.tech = _pattern(data.get("title_tech_words", []))
        self.soc = tuple(data.get("sponsor_soc_titles", []))
        self.sponsor_kw = _pattern(data.get("sponsor_title_keywords", []))
        self.require_sponsor = bool(data.get("require_relevant_sponsor"))
        self.min_lcas = int(data.get("min_relevant_lcas", 1))

    @classmethod
    def load(cls, path: Path) -> "Profile":
        return cls(load_json(path, {}))

    def title_fits(self, title: str) -> bool:
        title = title or ""
        if self.include and not self.include.search(title):
            # "Java Consultant", "Associate - Data Engineering": vague words count with a tech word
            if not (self.if_tech and self.tech and self.if_tech.search(title) and self.tech.search(title)):
                return False
        return not (self.exclude and self.exclude.search(title))

    def similar_role(self, soc_title: str, job_title: str) -> bool:
        return (not self.soc or (soc_title or "").startswith(self.soc)) and \
            (not self.sponsor_kw or bool(self.sponsor_kw.search(job_title or "")))


def relevant_sponsors(roles_path: Path, profile: Profile) -> dict[str, dict]:
    """company_key -> stats about the similar roles that company sponsored."""
    if not roles_path.exists():
        return {}
    lcas: Counter = Counter()
    salaries: dict[str, list[tuple[float, int]]] = defaultdict(list)
    levels: dict[str, Counter] = defaultdict(Counter)
    titles: dict[str, Counter] = defaultdict(Counter)
    with roles_path.open(newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            if not profile.similar_role(r["soc_title"], r["job_title"]):
                continue
            key, n = r["company_key"], int(r["lca_count"] or 0)
            lcas[key] += n
            titles[key][r["job_title"]] += n
            if r["median_salary"]:
                salaries[key].append((float(r["median_salary"]), n))
            for part in (r["wage_levels"] or "").split():
                lvl, _, cnt = part.partition(":")
                levels[key][lvl] += int(cnt or 0)
    out = {}
    for key, n in lcas.items():
        if n < profile.min_lcas:
            continue
        sal = [s for s, w in salaries[key] for _ in range(min(w, 50))]  # weighted, capped
        out[key] = {
            "relevant_lcas": n,
            "relevant_median_salary": int(round(statistics.median(sal), -2)) if sal else "",
            "relevant_levels": " ".join(f"{l}:{levels[key][l]}" for l in ("I", "II", "III", "IV") if levels[key][l]),
            "relevant_titles": " | ".join(t for t, _ in titles[key].most_common(3)),
        }
    return out
