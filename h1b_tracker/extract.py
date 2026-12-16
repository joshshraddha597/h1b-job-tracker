"""Read the DOL OFLC LCA disclosure files and build the H-1B employer list.

The FY2026 files are split in three (see the record layouts):
  * LCA_Disclosure_Data_FY2026_Qn.xlsx        - one row per application (has EMPLOYER_NAME)
  * LCA_Worksites_...xlsx                       - worksites/wages, keyed by CASE_NUMBER
  * LCA_Appendix_A_...xlsx                      - degree exemptions, not needed here
Only files that contain an EMPLOYER_NAME column are used; others are skipped.
"""
from __future__ import annotations

import csv
from collections import Counter, defaultdict
from pathlib import Path

import pandas as pd

from .names import display_name, normalize

COLUMNS = [
    "CASE_NUMBER", "CASE_STATUS", "VISA_CLASS", "DECISION_DATE", "JOB_TITLE",
    "SOC_CODE", "SOC_TITLE", "TOTAL_WORKER_POSITIONS", "EMPLOYER_NAME",
    "TRADE_NAME_DBA", "EMPLOYER_CITY", "EMPLOYER_STATE", "EMPLOYER_FEIN", "NAICS_CODE",
]
OUTPUT_FIELDS = [
    "company_key", "employer_name", "other_names", "trade_name", "lca_count",
    "workers_requested", "top_job_titles", "top_soc_titles", "hq_city", "hq_state",
    "naics_code", "feins", "last_decision_date",
]


def _read_header(path: Path) -> list[str]:
    if path.suffix.lower() == ".csv":
        return list(pd.read_csv(path, nrows=0).columns)
    return list(pd.read_excel(path, nrows=0, engine=_engine()).columns)


def _engine() -> str:
    try:
        import python_calamine  # noqa: F401  (10-50x faster than openpyxl)
        return "calamine"
    except ImportError:
        return "openpyxl"


def read_file(path: Path) -> pd.DataFrame | None:
    header = [str(c).strip().upper() for c in _read_header(path)]
    if "EMPLOYER_NAME" not in header:
        return None
    wanted = [c for c in COLUMNS if c in header]
    if path.suffix.lower() == ".csv":
        df = pd.read_csv(path, dtype=str, usecols=lambda c: str(c).strip().upper() in wanted)
    else:
        df = pd.read_excel(path, dtype=str, engine=_engine(),
                           usecols=lambda c: str(c).strip().upper() in wanted)
    df.columns = [str(c).strip().upper() for c in df.columns]
    for col in COLUMNS:
        if col not in df.columns:
            df[col] = None
    return df[COLUMNS].fillna("").astype(str).apply(lambda col: col.str.strip())


def find_input_files(raw_dir: Path) -> list[Path]:
    files = [p for p in sorted(raw_dir.iterdir())
             if p.suffix.lower() in {".xlsx", ".xls", ".csv"} and not p.name.startswith("~$")]
    return files


def build_companies(
    frames: list[pd.DataFrame],
    statuses: tuple[str, ...] = ("certified",),
    visa_classes: tuple[str, ...] = ("h-1b",),
    soc_prefixes: tuple[str, ...] = (),
    states: tuple[str, ...] = (),
    min_lcas: int = 1,
) -> list[dict]:
    df = pd.concat(frames, ignore_index=True).drop_duplicates(subset=["CASE_NUMBER"])
    norm = lambda s: s.fillna("").str.strip().str.lower()
    if statuses:
        df = df[norm(df.CASE_STATUS).isin([s.lower() for s in statuses])]
    if visa_classes:
        df = df[norm(df.VISA_CLASS).isin([v.lower() for v in visa_classes])]
    if soc_prefixes:
        df = df[df.SOC_CODE.fillna("").str.startswith(tuple(soc_prefixes))]
    if states:
        df = df[df.EMPLOYER_STATE.fillna("").str.upper().isin([s.upper() for s in states])]

    groups: dict[str, dict] = defaultdict(lambda: {
        "names": Counter(), "trade": Counter(), "titles": Counter(), "socs": Counter(),
        "cities": Counter(), "naics": Counter(), "feins": set(), "workers": 0,
        "lcas": 0, "last": "",
    })
    for row in df.itertuples(index=False):
        key = normalize(row.EMPLOYER_NAME or "")
        if not key:
            continue
        g = groups[key]
        g["lcas"] += 1
        g["names"][display_name(row.EMPLOYER_NAME)] += 1
        if row.TRADE_NAME_DBA and str(row.TRADE_NAME_DBA).strip():
            g["trade"][display_name(row.TRADE_NAME_DBA)] += 1
        if row.JOB_TITLE:
            g["titles"][display_name(row.JOB_TITLE).title()] += 1
        if row.SOC_TITLE:
            g["socs"][display_name(row.SOC_TITLE)] += 1
        if row.EMPLOYER_CITY:
            g["cities"][(display_name(row.EMPLOYER_CITY).title(), (row.EMPLOYER_STATE or "").upper())] += 1
        if row.NAICS_CODE:
            g["naics"][str(row.NAICS_CODE).split(".")[0]] += 1
        if row.EMPLOYER_FEIN:
            g["feins"].add(str(row.EMPLOYER_FEIN).strip())
        try:
            g["workers"] += int(float(row.TOTAL_WORKER_POSITIONS or 1))
        except ValueError:
            g["workers"] += 1
        g["last"] = max(g["last"], str(row.DECISION_DATE or "")[:10])

    companies = []
    for key, g in groups.items():
        if g["lcas"] < min_lcas:
            continue
        names = [n for n, _ in g["names"].most_common()]
        city, state = g["cities"].most_common(1)[0][0] if g["cities"] else ("", "")
        companies.append({
            "company_key": key,
            "employer_name": names[0],
            "other_names": " | ".join(names[1:5]),
            "trade_name": g["trade"].most_common(1)[0][0] if g["trade"] else "",
            "lca_count": g["lcas"],
            "workers_requested": g["workers"],
            "top_job_titles": " | ".join(t for t, _ in g["titles"].most_common(5)),
            "top_soc_titles": " | ".join(t for t, _ in g["socs"].most_common(3)),
            "hq_city": city,
            "hq_state": state,
            "naics_code": g["naics"].most_common(1)[0][0] if g["naics"] else "",
            "feins": " | ".join(sorted(g["feins"])[:5]),
            "last_decision_date": g["last"],
        })
    companies.sort(key=lambda c: (-c["lca_count"], c["company_key"]))
    return companies


def write_companies(companies: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=OUTPUT_FIELDS)
        writer.writeheader()
        writer.writerows(companies)


def read_companies(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))
