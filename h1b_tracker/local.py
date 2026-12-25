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

from .ats import CLIENTS, Job, PartialJobs, board_id, make_session, with_known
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


PAGE_PAUSE = 1.5     # seconds between pages of one site
MINUTES = 120        # stop starting new sites after this; save what was read
BACKOFF = (60, 180)  # waits after Workday answers 429 (too many requests), then retry the site
COOLDOWN = 300       # wait before the end-of-run retry of sites that still got 429
BLOCK_DAYS = 7       # sites that refuse programs outright (422/401/403) are skipped this long


def _status(exc: Exception) -> int | None:
    resp = getattr(exc, "response", None)
    return getattr(resp, "status_code", None)


def _blocked_before(path: Path, today: datetime) -> dict[str, str]:
    """{board_id: date} of sites that refused programs in the last BLOCK_DAYS days."""
    out = {}
    for bid, s in (load_json(path, {}).get("sites") or {}).items():
        since = s.get("blocked_since")
        if s.get("status") == "blocked" and since:
            try:
                if today - datetime.fromisoformat(since) < timedelta(days=BLOCK_DAYS):
                    out[bid] = since
            except ValueError:
                pass
    return out


def run_local(targets, seen: dict, wants, out_path: Path = LOCAL_FILE, pause: float = PAUSE,
              describe=None, page_pause: float = PAGE_PAUSE, backoff=BACKOFF, cooldown: float = COOLDOWN,
              now: datetime | None = None, minutes: float = MINUTES) -> dict:
    """Fetch each site; `wants(job_dict)` says which new jobs deserve a description.

    Workday limits how fast one address may ask (429), across all its customers' sites, so
    pages are paced, a site answering 429 is put off to the end of the run and retried then
    with waits, and several busy sites in a row pause the run. Sites that refuse programs outright are skipped for a week."""
    from .details import fetch_description
    describe = describe or fetch_description
    now = now or datetime.now(timezone.utc)
    session = make_session()
    blocked_earlier = _blocked_before(out_path, now)
    sites, ok = {}, 0
    stop_at = time.monotonic() + minutes * 60

    today = now.date().isoformat()

    def fetch(board, patient):
        # First pass: one try, so a busy site costs seconds, not minutes; it is retried at the end.
        b = {**with_known(board, seen.get(board_id(board)), today), "_page_pause": page_pause,
             "_retries": 3 if patient else 1}
        waits = backoff if patient else ()
        for attempt in range(len(waits) + 1):
            try:
                return CLIENTS["workday"].fetch(session, b)
            except Exception as exc:
                if _status(exc) != 429 or attempt == len(waits):
                    raise
                log.info("    Workday asked us to slow down; waiting %ds", waits[attempt])
                time.sleep(waits[attempt])

    def read(company, cands, patient=False):
        nonlocal ok
        errors, refused, limited = [], [], False
        for board in cands:
            bid = board_id(board)
            if bid in blocked_earlier:
                refused.append(board)
                errors.append(f"refuses programs (since {blocked_earlier[bid][:10]}); skipped")
                continue
            time.sleep(pause)
            try:
                jobs = fetch(board, patient)
            except Exception as exc:
                code = _status(exc)
                limited |= code == 429
                if code in (401, 403, 422):
                    refused.append(board)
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
            sites[board_id(board)] = {**company, "board": board, "status": "ok", "jobs": rows,
                                      "partial": getattr(jobs, "partial", False)}
            ok += 1
            log.info("  %-34s %4d jobs (%d new matches described)", company["employer_name"][:34], len(rows), described)
            return "ok"
        bid = board_id(cands[0])
        if refused and len(refused) == len(cands):
            since = blocked_earlier.get(bid) or now.isoformat(timespec="seconds")
            sites[bid] = {**company, "board": cands[0], "status": "blocked", "blocked_since": since,
                          "errors": errors, "jobs": []}
            log.info("  %-34s BLOCKED %s", company["employer_name"][:34], "; ".join(errors)[:120])
            return "blocked"
        sites[bid] = {**company, "board": cands[0], "status": "error", "errors": errors, "jobs": []}
        if limited and not patient:
            log.info("  %-34s busy (429); will retry at the end", company["employer_name"][:34])
            return "limited"
        log.info("  %-34s FAIL %s", company["employer_name"][:34], "; ".join(errors)[:150])
        return "limited" if limited else "error"

    retry, late, busy_run = [], 0, 0
    for c, cands in targets:
        if time.monotonic() > stop_at:
            late += 1  # not saved: the GitHub run reads these sites itself
            continue
        if read(c, cands) == "limited":
            retry.append((c, cands))
            busy_run += 1
            if busy_run % 3 == 0:  # several sites in a row: Workday is limiting this computer
                log.info("    Several sites busy in a row; pausing %ds", backoff[0])
                time.sleep(backoff[0])
        else:
            busy_run = 0
    if late:
        log.info("Time limit (%d minutes) reached: %d sites left for the GitHub run", minutes, late)
    if retry and time.monotonic() + cooldown < stop_at:
        log.info("Retrying %d sites that were busy, after a %d-second pause ...", len(retry), cooldown)
        time.sleep(cooldown)
        for c, cands in retry:
            if time.monotonic() > stop_at:
                break
            read(c, cands, patient=True)
    blocked = sum(1 for s in sites.values() if s["status"] == "blocked")
    data = {"generated": now.isoformat(timespec="seconds"), "sites": sites}
    save_json(out_path, data)
    log.info("Workday from this computer: %d of %d sites read (%d refuse programs, skipped for %d days). Saved %s",
             ok, len(targets), blocked, BLOCK_DAYS, out_path)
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
    jobs = [Job(**{k: v for k, v in j.items() if k in fields}) for j in site.get("jobs", [])]
    return PartialJobs(jobs) if site.get("partial") else jobs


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
