"""Find which public job board (Greenhouse, Lever, Ashby, ...) each employer uses."""
from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path

from .ats import CLIENTS, DISCOVERABLE, make_session
from .names import _SOFT_WORDS, normalize, slug_candidates, tokens

log = logging.getLogger(__name__)


def load_json(path: Path, default):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return default


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")


def _core(name: str) -> set[str]:
    words = [w for w in tokens(name) if w != "and"]
    return set(w for w in words if w not in _SOFT_WORDS) or set(words)


def _confidence(company: dict, slug: str, cands: list[str], board_name: str) -> str:
    """high/medium/low: how sure we are the board belongs to this employer."""
    conf = "high" if slug in cands[:2] else "medium"
    if board_name:
        board = _core(board_name)
        best = "low"
        for n in (company["employer_name"], company.get("trade_name", "")):
            mine = _core(n) if n else set()
            if not mine:
                continue
            if mine == board:
                best = conf
            elif (mine <= board or board <= mine) and abs(len(mine) - len(board)) <= 1 and best == "low":
                best = "medium"
        conf = best
    return conf


def discover_company(session, company: dict, max_candidates: int = 4) -> dict:
    extra = tuple(n for n in (company.get("trade_name", ""),) if n)
    cands = slug_candidates(company["employer_name"], extra)[:max_candidates]
    for slug in cands:
        for ats in DISCOVERABLE:
            try:
                hit = CLIENTS[ats].probe(session, slug)
            except Exception as exc:  # network hiccup: don't mark as not-found
                log.debug("probe %s %s failed: %s", ats, slug, exc)
                return {"status": "error", "boards": [], "tried": cands}
            if hit:
                hit["confidence"] = _confidence(company, slug, cands, hit.get("board_name", ""))
                return {"status": "found", "boards": [hit], "tried": cands}
    return {"status": "not_found", "boards": [], "tried": cands}


def run_discovery(companies: list[dict], boards_path: Path, *, limit: int | None = None,
                  recheck_days: int = 30, workers: int = 16, today: date | None = None) -> dict:
    """Probe job boards for companies not yet in boards.json (or stale not-found entries)."""
    today = today or date.today()
    boards = load_json(boards_path, {})
    cutoff = (today - timedelta(days=recheck_days)).isoformat()

    todo = []
    for c in companies:
        entry = boards.get(c["company_key"])
        if entry is None or entry["status"] == "error" or (
                entry["status"] == "not_found" and entry.get("checked", "") < cutoff):
            todo.append(c)
    if limit:
        todo = todo[:limit]
    log.info("Discovering boards for %d of %d companies", len(todo), len(companies))

    session = make_session()
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(discover_company, session, c): c for c in todo}
        for fut in as_completed(futures):
            c = futures[fut]
            result = fut.result()
            result.update(employer_name=c["employer_name"], checked=today.isoformat())
            boards[c["company_key"]] = result
            done += 1
            if done % 100 == 0:
                log.info("  %d/%d done", done, len(todo))
                save_json(boards_path, boards)  # checkpoint for long runs
    save_json(boards_path, boards)
    found = sum(1 for k in (c["company_key"] for c in todo) if boards[k]["status"] == "found")
    log.info("Found boards for %d of %d companies probed", found, len(todo))
    return boards


def resolve_boards(companies: list[dict], boards: dict, overrides: dict,
                   min_confidence: str = "medium") -> list[tuple[dict, dict]]:
    """(company, board) pairs to check. Overrides win; `null` in overrides disables a company."""
    rank = {"low": 0, "medium": 1, "high": 2, "manual": 3}
    by_key = {c["company_key"]: c for c in companies}
    norm_overrides = {normalize(k): v for k, v in overrides.items() if not k.startswith("_")}
    pairs = []
    seen = set()
    for key, company in by_key.items():
        if key in norm_overrides:
            for b in norm_overrides[key] or []:
                pairs.append((company, {**b, "confidence": "manual"}))
            continue
        entry = boards.get(key) or {}
        for b in entry.get("boards", []):
            if rank.get(b.get("confidence", "medium"), 1) >= rank[min_confidence]:
                pairs.append((company, b))
    # Overrides for employers not in companies.csv are still honoured.
    for key, blist in norm_overrides.items():
        if key not in by_key:
            fake = {"company_key": key, "employer_name": key.title(), "lca_count": "", "top_job_titles": ""}
            for b in blist or []:
                pairs.append((fake, {**b, "confidence": "manual"}))
    unique = []
    for company, b in pairs:
        ident = (b["ats"], b.get("slug") or b.get("url"))
        if ident not in seen:
            seen.add(ident)
            unique.append((company, b))
    return unique
