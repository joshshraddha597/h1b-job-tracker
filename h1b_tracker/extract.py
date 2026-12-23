"""Read the DOL OFLC LCA disclosure files and build the H-1B employer list.

Uses the main LCA_Disclosure_Data_FY2026_Qn.xlsx files (one row per application, with the
primary worksite's wage and prevailing-wage level). Worksites / Appendix A files have no
EMPLOYER_NAME column and are skipped.

Outputs:
  companies.csv       one row per employer (LCA counts, top roles, salary, wage-level mix)
  company_roles.csv   one row per employer x job title (salary range, wage level, locations)
"""
from __future__ import annotations

import csv
from pathlib import Path

import pandas as pd

from .names import display_name, normalize

COLUMNS = [
    "CASE_NUMBER", "CASE_STATUS", "VISA_CLASS", "DECISION_DATE", "JOB_TITLE",
    "SOC_CODE", "SOC_TITLE", "TOTAL_WORKER_POSITIONS", "EMPLOYER_NAME",
    "TRADE_NAME_DBA", "EMPLOYER_CITY", "EMPLOYER_STATE", "EMPLOYER_FEIN", "NAICS_CODE",
    "WORKSITE_CITY", "WORKSITE_STATE", "WAGE_RATE_OF_PAY_FROM", "WAGE_RATE_OF_PAY_TO",
    "WAGE_UNIT_OF_PAY", "PW_WAGE_LEVEL", "SECONDARY_ENTITY",
]
OUTPUT_FIELDS = [
    "company_key", "employer_name", "other_names", "trade_name", "lca_count",
    "workers_requested", "median_salary", "min_salary", "max_salary", "wage_levels",
    "top_job_titles", "top_soc_titles", "top_worksites", "hq_city", "hq_state",
    "naics_code", "feins", "last_decision_date", "client_placement_pct",
]
ROLE_FIELDS = [
    "company_key", "employer_name", "job_title", "soc_title", "lca_count", "median_salary",
    "min_salary", "max_salary", "common_wage_level", "wage_levels", "top_worksites",
    "last_decision_date",
]
_ANNUAL = {"year": 1, "month": 12, "bi-weekly": 26, "biweekly": 26, "week": 52, "hour": 2080}
_LEVELS = ("I", "II", "III", "IV")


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


def annual_salary(amount: str, unit: str) -> float | None:
    """Offered wage (WAGE_RATE_OF_PAY_FROM) converted to a yearly figure."""
    try:
        value = float(str(amount).replace(",", "").replace("$", ""))
    except ValueError:
        return None
    factor = _ANNUAL.get(str(unit).strip().lower())
    if not factor:
        return None
    yearly = value * factor
    return yearly if 15_000 <= yearly <= 2_000_000 else None  # drop obvious data-entry errors


def _level_mix(levels: pd.Series) -> str:
    counts = levels[levels.isin(_LEVELS)].value_counts()
    return " ".join(f"{lvl}:{int(counts[lvl])}" for lvl in _LEVELS if lvl in counts)


def _top(series: pd.Series, n: int, with_counts: bool = False) -> str:
    vc = series[series != ""].value_counts().head(n)
    return " | ".join(f"{k} ({v})" if with_counts else str(k) for k, v in vc.items())


def _prepare(frames, statuses, visa_classes, soc_prefixes, states) -> pd.DataFrame:
    df = pd.concat(frames, ignore_index=True).drop_duplicates(subset=["CASE_NUMBER"])
    low = lambda col: col.str.lower()
    if statuses:
        df = df[low(df.CASE_STATUS).isin([s.lower() for s in statuses])]
    if visa_classes:
        df = df[low(df.VISA_CLASS).isin([v.lower() for v in visa_classes])]
    if soc_prefixes:
        df = df[df.SOC_CODE.str.startswith(tuple(soc_prefixes))]
    if states:
        df = df[df.EMPLOYER_STATE.str.upper().isin([s.upper() for s in states])]
    df = df.copy()
    keys = {n: normalize(n) for n in df.EMPLOYER_NAME.unique()}
    df["company_key"] = df.EMPLOYER_NAME.map(keys)
    df = df[df.company_key != ""]
    df["employer"] = df.EMPLOYER_NAME.map(display_name)
    df["title"] = df.JOB_TITLE.map(lambda t: display_name(t).title())
    df["salary"] = [annual_salary(a, u) for a, u in zip(df.WAGE_RATE_OF_PAY_FROM, df.WAGE_UNIT_OF_PAY)]
    df["level"] = df.PW_WAGE_LEVEL.str.upper().str.strip()
    df["worksite"] = [f"{c.title()}, {s.upper()}" if c else "" for c, s in zip(df.WORKSITE_CITY, df.WORKSITE_STATE)]
    df["workers"] = pd.to_numeric(df.TOTAL_WORKER_POSITIONS, errors="coerce").fillna(1).astype(int)
    df["decision"] = df.DECISION_DATE.str[:10]
    # "Will the worker be placed with a secondary entity?" — i.e. at a client's site.
    df["placed"] = df.SECONDARY_ENTITY.str.upper().str.startswith("Y")
    return df


def _money(x) -> str:
    return "" if x == "" or pd.isna(x) else str(int(round(x, -2)))


def _summaries(df: pd.DataFrame, keys: list[str]) -> pd.DataFrame:
    """Vectorised per-group stats (fast even for ~250k company x title groups)."""
    g = df.groupby(keys, sort=False)
    out = pd.DataFrame({
        "lca_count": g.size(),
        "workers_requested": g.workers.sum(),
        "median_salary": g.salary.median(),
        "min_salary": g.salary.min(),
        "max_salary": g.salary.max(),
        "last_decision_date": g.decision.max(),
    })

    lv = df[df.level.isin(_LEVELS)]
    lvc = lv.groupby(keys + ["level"], sort=False).size().unstack(fill_value=0)
    lvc = lvc.reindex(columns=[l for l in _LEVELS if l in lvc.columns])
    out["wage_levels"] = lvc.apply(lambda r: " ".join(f"{l}:{int(r[l])}" for l in lvc.columns if r[l]), axis=1)
    out["common_wage_level"] = lvc.idxmax(axis=1) if len(lvc.columns) else ""
    out["top_worksites"] = _summaries_top(df, keys, "worksite", 3)
    out["top_soc_titles"] = _summaries_top(df, keys, "SOC_TITLE", 3)
    out["soc_title"] = _summaries_top(df, keys, "SOC_TITLE", 1)
    return out


def build_companies(frames, statuses=("certified",), visa_classes=("h-1b",), soc_prefixes=(),
                    states=(), min_lcas: int = 1, with_roles: bool = False):
    df = _prepare(frames, statuses, visa_classes, soc_prefixes, states)
    counts = df.company_key.value_counts()
    df = df[df.company_key.isin(counts[counts >= min_lcas].index)]

    keys = ["company_key"]
    comp = _summaries(df, keys)
    top_names = df.groupby(["company_key", "employer"], sort=False).size().rename("n").reset_index()
    top_names["caps"] = top_names.employer.str.isupper()  # on ties prefer "Stripe, Inc." to "STRIPE INC"
    top_names = top_names.sort_values(["company_key", "n", "caps", "employer"],
                                      ascending=[True, False, True, True])
    names_by_key = top_names.groupby("company_key", sort=False).employer.agg(list)
    df["naics"] = df.NAICS_CODE.str.split(".").str[0]
    df["trade"] = df.TRADE_NAME_DBA.map(display_name)
    df["hq"] = df.EMPLOYER_CITY.str.title() + "\t" + df.EMPLOYER_STATE.str.upper()
    extra = pd.DataFrame({
        "trade": _summaries_top(df, keys, "trade", 1), "titles": _summaries_top(df, keys, "title", 5, True),
        "naics": _summaries_top(df, keys, "naics", 1),
        "hq": _summaries_top(df[df.EMPLOYER_CITY != ""], keys, "hq", 1),
        "placed": df.groupby("company_key", sort=False).placed.mean(),
        "feins": df[df.EMPLOYER_FEIN != ""].groupby("company_key").EMPLOYER_FEIN.agg(
            lambda x: " | ".join(sorted(set(x))[:5])),
    })
    comp = comp.join(extra).fillna("")

    companies = []
    for key, r in comp.iterrows():
        names = names_by_key[key]
        city, _, state = r.hq.partition("\t")
        companies.append({
            "company_key": key, "employer_name": names[0], "other_names": " | ".join(names[1:5]),
            "trade_name": r.trade, "lca_count": int(r.lca_count),
            "workers_requested": int(r.workers_requested),
            "median_salary": _money(r.median_salary), "min_salary": _money(r.min_salary),
            "max_salary": _money(r.max_salary), "wage_levels": r.wage_levels,
            "top_job_titles": r.titles, "top_soc_titles": r.top_soc_titles,
            "top_worksites": r.top_worksites, "hq_city": city, "hq_state": state,
            "naics_code": r.naics, "feins": r.feins, "last_decision_date": r.last_decision_date,
            "client_placement_pct": "" if r.placed == "" else int(round(float(r.placed) * 100)),
        })
    companies.sort(key=lambda c: (-c["lca_count"], c["company_key"]))
    if not with_roles:
        return companies

    names = {c["company_key"]: c["employer_name"] for c in companies}
    rank = {c["company_key"]: i for i, c in enumerate(companies)}
    rs = _summaries(df, ["company_key", "title"]).fillna("")
    roles = [{
        "company_key": key, "employer_name": names[key], "job_title": title,
        "soc_title": r.soc_title, "lca_count": int(r.lca_count),
        "median_salary": _money(r.median_salary), "min_salary": _money(r.min_salary),
        "max_salary": _money(r.max_salary), "common_wage_level": r.common_wage_level,
        "wage_levels": r.wage_levels, "top_worksites": r.top_worksites,
        "last_decision_date": r.last_decision_date,
    } for (key, title), r in rs.iterrows()]
    roles.sort(key=lambda r: (rank[r["company_key"]], -r["lca_count"], r["job_title"]))
    return companies, roles


def _summaries_top(df, keys, col, n, with_counts=False):
    sub = df[df[col] != ""]
    counts = sub.groupby(keys + [col], sort=False).size().rename("n").reset_index()
    counts = counts.sort_values(keys + ["n", col], ascending=[True] * len(keys) + [False, True])
    counts = counts.groupby(keys, sort=False).head(n)
    text = counts[col] + (" (" + counts.n.astype(str) + ")" if with_counts else "")
    return text.groupby([counts[k] for k in keys], sort=False).agg(" | ".join)


def write_companies(companies: list[dict], path: Path, fields=OUTPUT_FIELDS) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(companies)


def read_companies(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))
