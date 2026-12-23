"""Big H-1B filers with their own career sites (config/big_employers.json).

`verify_big` tries each employer's candidate boards and records the first one that
returns jobs in data/big_boards.json. The daily job re-verifies weekly, so a company that
moves its careers site shows up as a failure instead of silently going quiet.
"""
from __future__ import annotations

import logging
import time
from datetime import date, timedelta
from pathlib import Path

from .ats import CLIENTS, make_session
from .discover import load_json, save_json
from .names import normalize

log = logging.getLogger(__name__)


def verify_big(config_path: Path, state_path: Path, today: date | None = None,
               max_age_days: int = 7, force: bool = False, pause: float = 5.0) -> dict:
    today = today or date.today()
    config = load_json(config_path, {}).get("employers", [])
    state = load_json(state_path, {})
    cutoff = (today - timedelta(days=max_age_days)).isoformat()
    session = make_session()
    for emp in config:
        name = emp["name"]
        prev = state.get(name) or {}
        if not emp.get("boards"):
            state[name] = {"board": None, "checked": today.isoformat(), "status": "not_covered",
                           "careers_url": emp.get("careers_url", "")}
            continue
        if not force and prev.get("checked", "") >= cutoff and prev.get("status") == "ok":
            continue
        if not force and prev.get("status") in ("failing", "unverified") and prev.get("checked") == today.isoformat():
            continue  # already retried today
        errors = {}
        for cand in emp["boards"]:
            if cand["ats"] == "workday":
                time.sleep(pause)  # Workday rate-limits shared CI IPs: space tenants out
            probe = {**cand, "max_jobs": 20}  # one or two pages is enough to verify
            try:
                jobs = CLIENTS[cand["ats"]].fetch(session, probe)
            except Exception as exc:
                errors[_label(cand)] = f"{type(exc).__name__}: {str(exc)[:150]}"
                continue
            if jobs:
                state[name] = {"board": cand, "checked": today.isoformat(), "status": "ok",
                               "sample_job": jobs[0].title}
                log.info("  %-28s ok    %s", name, _label(cand))
                break
            errors[_label(cand)] = "no jobs returned"
        else:
            # Keep a board that worked before: one bad day shouldn't drop a company.
            state[name] = {"board": prev.get("board"), "checked": today.isoformat(),
                           "status": "failing" if prev.get("board") else "unverified", "errors": errors}
            log.info("  %-28s FAIL  %s", name, "; ".join(f"{k}: {v}" for k, v in errors.items())[:200])
    save_json(state_path, state)
    return state


def needs_verify(config_path: Path, state_path: Path, today: date, max_age_days: int = 7) -> bool:
    config = load_json(config_path, {}).get("employers", [])
    state = load_json(state_path, {})
    cutoff = (today - timedelta(days=max_age_days)).isoformat()
    for e in config:
        st = state.get(e["name"]) or {}
        if st.get("checked", "") < cutoff:
            return True
        if st.get("status") in ("failing", "unverified") and st.get("checked") != today.isoformat():
            return True  # sites that haven't worked yet are retried daily, not weekly
        if e.get("boards") and st.get("status") == "not_covered":
            return True  # a reader was just added for it
    return False


def big_pairs(companies: list[dict], config_path: Path, state_path: Path) -> list[tuple[dict, dict]]:
    """(company, board) pairs for big employers whose board is verified (or was before)."""
    by_key = {c["company_key"]: c for c in companies}
    state = load_json(state_path, {})
    pairs = []
    for emp in load_json(config_path, {}).get("employers", []):
        board = (state.get(emp["name"]) or {}).get("board")
        if not board:
            continue
        matched = [by_key[k] for k in (normalize(n) for n in emp["employers"]) if k in by_key]
        company = dict(matched[0]) if matched else {"company_key": normalize(emp["name"]), "lca_count": "",
                                                    "top_job_titles": ""}
        company["employer_name"] = emp["name"]
        company["member_keys"] = [c["company_key"] for c in matched]
        if len(matched) > 1:  # e.g. all Amazon entities: report their combined LCA count
            company["lca_count"] = str(sum(int(c["lca_count"] or 0) for c in matched))
        pairs.append((company, {**board, "confidence": "manual", "_big": True}))
    return pairs


NOT_COVERED_REASONS = {
    "custom": "own career site, no usable feed (Phase D)",
    "blocked": "career site blocks the daily check (Workday and others; Phase C)",
    "platform": "hiring platform without a reader yet",
}


def not_covered(config_path: Path, state_path: Path, covered_keys: set[str] | None = None) -> dict[str, list[str]]:
    """Big employers we can't read, grouped by reason. Employers read some other way
    (e.g. a board found by the browser or sitemap step) are left out."""
    from .website import _OTHER_RE
    state = load_json(state_path, {})
    covered_keys = covered_keys or set()
    out: dict[str, list[str]] = {}
    for e in load_json(config_path, {}).get("employers", []):
        if (state.get(e["name"]) or {}).get("board"):
            continue
        if any(normalize(n) in covered_keys for n in e["employers"]):
            continue
        if e.get("boards"):
            reason = "blocked"
        elif any(rx.search(e.get("careers_url", "")) for rx in _OTHER_RE.values()):
            reason = "platform"
        else:
            reason = "custom"
        out.setdefault(reason, []).append(e["name"])
    return out


def _label(board: dict) -> str:
    return f"{board['ats']}:{board.get('url') or board.get('host', '') + '/' + board.get('slug', '')}"
