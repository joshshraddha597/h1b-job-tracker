"""Read Workday job sites from your own computer.

Workday turns away many requests from GitHub's shared servers (HTTP 429), so several large
sponsors (Wells Fargo, Bank of America, Walmart, Comcast, ...) can't be read there. A
scheduled task on your PC runs `python -m h1b_tracker workday-local` each morning: it reads
every Workday site the tracker knows, fetches descriptions for new jobs whose title fits
your profile, and saves the result in data/local/workday.json, which it pushes to the repo.
The GitHub run then uses that file for Workday sites instead of asking Workday itself, as
long as the file is less than `MAX_AGE_HOURS` old; otherwise it falls back to reading them.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .ats import CLIENTS, Job, board_id, make_session
from .discover import load_json, save_json
from .names import normalize

log = logging.getLogger(__name__)
LOCAL_FILE = Path("data/local/workday.json")
MAX_AGE_HOURS = 30
PAUSE = 2.0  # seconds between Workday sites: polite, and plenty fast from one home connection


def workday_targets(pairs: list[tuple[dict, dict]], big_config: Path) -> list[tuple[dict, list[dict]]]:
    """(company, candidate boards) for every Workday site: found boards and big employers."""
    out, have = [], set()
    for c, b in pairs:
        if b["ats"] == "workday" and not b.get("_big") and board_id(b) not in have:
            have.add(board_id(b))
            out.append(({k: c.get(k) for k in ("company_key", "employer_name", "member_keys")}, [b]))
    for emp in load_json(big_config, {}).get("employers", []):
        cands = [b for b in emp.get("boards", []) if b["ats"] == "workday" and board_id(b) not in have]
        if cands:
            keys = [normalize(n) for n in emp["employers"]]
            out.append(({"company_key": keys[0], "employer_name": emp["name"], "member_keys": keys,
                         "big": emp["name"]}, cands))
            have.update(board_id(b) for b in cands)
    return out


def run_local(targets, seen: dict, wants, out_path: Path = LOCAL_FILE, pause: float = PAUSE,
              describe=None) -> dict:
    """Fetch each site; `wants(job_dict)` says which new jobs deserve a description."""
    from .details import fetch_description
    describe = describe or fetch_description
    session = make_session()
    sites, ok = {}, 0
    for company, cands in targets:
        errors = []
        for board in cands:
            time.sleep(pause)
            try:
                jobs = CLIENTS["workday"].fetch(session, board)
            except Exception as exc:
                errors.append(f"{type(exc).__name__}: {str(exc)[:150]}")
                continue
            if not jobs:
                errors.append("no jobs returned")
                continue
            known = seen.get(board_id(board), {})
            rows, described = [], 0
            for j in jobs:
                d = j.to_dict()
                if j.id not in known and wants(d):
                    d["description"] = describe(session, board, d)
                    described += 1
                rows.append(d)
            sites[board_id(board)] = {**company, "board": board, "status": "ok", "jobs": rows}
            ok += 1
            log.info("  %-34s %4d jobs (%d new matches described)", company["employer_name"][:34], len(rows), described)
            break
        else:
            bid = board_id(cands[0])
            sites[bid] = {**company, "board": cands[0], "status": "error", "errors": errors, "jobs": []}
            log.info("  %-34s FAIL %s", company["employer_name"][:34], "; ".join(errors)[:150])
    data = {"generated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "sites": sites}
    save_json(out_path, data)
    log.info("Workday from this computer: %d of %d sites read. Saved %s", ok, len(targets), out_path)
    return data


def load_fresh(path: Path = LOCAL_FILE, now: datetime | None = None,
               max_age_hours: float = MAX_AGE_HOURS) -> dict:
    """{board_id: site entry} from a recent local run, or {} if missing or too old."""
    data = load_json(path, {})
    try:
        generated = datetime.fromisoformat(data["generated"])
    except (KeyError, ValueError):
        return {}
    now = now or datetime.now(timezone.utc)
    if now - generated > timedelta(hours=max_age_hours):
        log.info("Local Workday file is from %s: too old, reading Workday from here instead", data["generated"])
        return {}
    return {bid: s for bid, s in (data.get("sites") or {}).items() if s.get("status") == "ok"}


def local_jobs(site: dict) -> list[Job]:
    fields = Job.__dataclass_fields__
    return [Job(**{k: v for k, v in j.items() if k in fields}) for j in site.get("jobs", [])]


def local_pairs(fresh: dict, companies: list[dict], have: set[str]) -> list[tuple[dict, dict]]:
    """Pairs for sites read on the PC that GitHub has no working board for (e.g. Walmart)."""
    by_key = {c["company_key"]: c for c in companies}
    out = []
    for bid, s in fresh.items():
        if bid in have:
            continue
        keys = s.get("member_keys") or [s["company_key"]]
        matched = [by_key[k] for k in keys if k in by_key]
        company = dict(matched[0]) if matched else {"company_key": s["company_key"], "lca_count": "",
                                                    "top_job_titles": ""}
        company["employer_name"] = s.get("employer_name") or company.get("employer_name", "")
        company["member_keys"] = [c["company_key"] for c in matched] or keys
        if len(matched) > 1:
            company["lca_count"] = str(sum(int(c["lca_count"] or 0) for c in matched))
        out.append((company, {**s["board"], "confidence": "manual", "_local": True}))
    return out
