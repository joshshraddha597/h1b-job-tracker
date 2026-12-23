"""Direct employer or staffing & consulting firm?

Staffing and consulting firms place their H-1B workers at client sites. Every LCA says
whether the worker "will be placed with a secondary entity", so a company that does this
for 5% or more of its filings (or is registered as a staffing agency, NAICS 5613) is
labelled staffing & consulting; everyone else is a direct employer.
Correct any company in config/company_types.json.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from .names import normalize

DIRECT, STAFFING = "direct", "staffing"
LABELS = {DIRECT: "Direct employers", STAFFING: "Staffing & consulting"}
PLACEMENT_PCT = 5
OVERRIDES = Path("config/company_types.json")


@lru_cache(maxsize=4)
def _overrides(path: str) -> dict[str, str]:
    p = Path(path)
    if not p.exists():
        return {}
    data = json.loads(p.read_text(encoding="utf-8"))
    return {normalize(n): kind for kind in (DIRECT, STAFFING) for n in data.get(kind, [])}


def company_kind(company: dict, overrides: Path = OVERRIDES) -> str:
    fixed = _overrides(str(overrides))
    for key in [company.get("company_key", ""), normalize(company.get("employer_name", "")),
                *company.get("member_keys", [])]:
        if key and key in fixed:
            return fixed[key]
    try:
        pct = float(company.get("client_placement_pct") or 0)
    except ValueError:
        pct = 0
    if pct >= PLACEMENT_PCT or str(company.get("naics_code", "")).startswith("5613") \
            or "staffing" in company.get("employer_name", "").lower():
        return STAFFING
    return DIRECT
