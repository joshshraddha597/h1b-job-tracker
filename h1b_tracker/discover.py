"""Find which public job board (Greenhouse, Lever, Ashby, ...) each employer uses."""
from __future__ import annotations

import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path

from .ats import CLIENTS, DISCOVERABLE, make_session
from .names import _SOFT_WORDS, normalize, slug_candidates, tokens

log = logging.getLogger(__name__)
_warned: set[str] = set()
MAX_ATTEMPTS = 3  # runs in a row an ATS may fail for a company before we stop waiting for it


def load_json(path: Path, default):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return default


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")


_BOARD_NOISE = {"job", "jobs", "board", "careers", "career", "hiring", "openings", "and"}


def _core(name: str) -> set[str]:
    words = [w for w in tokens(name) if w not in _BOARD_NOISE]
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
            if mine == board or "".join(sorted(mine)) == "".join(sorted(board)) \
                    or "".join(w for w in tokens(n) if w not in _BOARD_NOISE) == "".join(
                        w for w in tokens(board_name) if w not in _BOARD_NOISE):
                best = conf
            elif (mine <= board or board <= mine) and abs(len(mine) - len(board)) <= 1 and best == "low":
                best = "medium"
        conf = best
    elif conf == "high":
        conf = "medium"  # Lever/Ashby expose no company name to verify the slug against
    return conf


def discover_company(session, company: dict, max_candidates: int = 4,
                     only: list[str] | None = None) -> dict:
    extra = tuple(n for n in (company.get("trade_name", ""),) if n)
    cands = slug_candidates(company["employer_name"], extra)[:max_candidates]
    failed: set[str] = set()
    for slug in cands:
        hits = []
        for ats in (only or DISCOVERABLE):
            if ats in failed:
                continue
            try:
                hit = CLIENTS[ats].probe(session, slug)
            except Exception as exc:  # this ATS is down/unreachable: skip it, keep searching others
                if ats not in _warned:
                    _warned.add(ats)
                    log.warning("%s probe failed (%s: %s); will retry next run",
                                ats, type(exc).__name__, str(exc)[:200])
                failed.add(ats)
                continue
            if hit:
                hit["confidence"] = _confidence(company, slug, cands, hit.get("board_name", ""))
                hits.append(hit)
        if hits:
            # Same slug can exist on several ATSes (e.g. a stale 1-job Greenhouse board vs the
            # real Ashby one): prefer the better name match, then the busier board.
            rank = {"low": 0, "medium": 1, "search": 1, "high": 2, "website": 2, "browser": 2, "platform": 2}
            best = max(hits, key=lambda h: (rank[h["confidence"]], h.get("job_count") or 0))
            return {"status": "found", "boards": [best], "tried": cands}
    # If some ATS couldn't be reached we can't be sure it isn't there: retry next run.
    return {"status": "error" if failed else "not_found", "boards": [], "tried": cands,
            **({"failed_ats": sorted(failed)} if failed else {})}


def run_discovery(companies: list[dict], boards_path: Path, *, limit: int | None = None,
                  recheck_days: int = 30, workers: int = 16, today: date | None = None,
                  search_limit: int = 0, search_provider=None, research_days: int = 90,
                  deadline: float | None = None) -> dict:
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

    def job(c):
        prev = boards.get(c["company_key"]) or {}
        # After a partial failure, only re-probe the job boards that were unreachable.
        only = prev.get("failed_ats") if prev.get("status") == "error" else None
        return discover_company(session, c, only=only)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for start in range(0, len(todo), workers * 4):
            if deadline and time.monotonic() > deadline:
                log.info("  time budget used up after %d companies; continuing next run", done)
                todo = todo[:done]
                break
            chunk = todo[start:start + workers * 4]
            futures = {pool.submit(job, c): c for c in chunk}
            for fut in as_completed(futures):
                c = futures[fut]
                result = fut.result()
                result.update(employer_name=c["employer_name"], checked=today.isoformat())
                prev = boards.get(c["company_key"]) or {}
                if result["status"] == "error":
                    result["attempts"] = prev.get("attempts", 0) + 1 if prev.get("status") == "error" else 1
                    if result["attempts"] >= MAX_ATTEMPTS:
                        result["status"] = "not_found"
                        result["unreachable_ats"] = result.pop("failed_ats", [])
                for keep in ("searched", "careers_url", "site_checked", "website", "ats_seen", "site_timeouts",
                             "browser_checked", "platform_urls", "browser_note", "platform_checked",
                             "platform_basis"):
                    if keep in prev and keep not in result:
                        result[keep] = prev[keep]
                boards[c["company_key"]] = result
                done += 1
            save_json(boards_path, boards)  # checkpoint after every chunk
    save_json(boards_path, boards)
    found = sum(1 for k in (c["company_key"] for c in todo) if boards[k]["status"] == "found")
    log.info("Found boards for %d of %d companies probed", found, len(todo))
    if search_limit and search_provider:
        run_search(companies, boards, boards_path, search_provider, search_limit,
                   today, research_days, workers=min(workers, 8))
    return boards


def run_search(companies, boards, boards_path, provider, search_limit, today, research_days, workers=8):
    """Google-search companies that name-guessing couldn't place, biggest sponsors first."""
    from .search import search_company
    cutoff = (today - timedelta(days=research_days)).isoformat()
    todo = [c for c in companies
            if (boards.get(c["company_key"]) or {}).get("status") == "not_found"
            and (boards[c["company_key"]].get("searched") or "") < cutoff][:search_limit]
    if not todo:
        return
    log.info("Searching %s for %d companies with no board yet", provider.name, len(todo))
    session = make_session()
    found = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(search_company, session, provider, c): c for c in todo}
        for fut in as_completed(futures):
            c = futures[fut]
            entry = boards[c["company_key"]]
            try:
                result = fut.result()
            except Exception as exc:  # quota exhausted, bad key, network: try again another day
                log.warning("Search failed for %s: %s", c["employer_name"], exc)
                continue
            entry["searched"] = today.isoformat()
            if result.get("careers_url"):
                entry["careers_url"] = result["careers_url"]
            if result["status"] == "found":
                entry.update(status="found", boards=result["boards"])
                found += 1
    save_json(boards_path, boards)
    log.info("Search found boards for %d of %d companies", found, len(todo))


def resolve_boards(companies: list[dict], boards: dict, overrides: dict,
                   min_confidence: str = "medium") -> list[tuple[dict, dict]]:
    """(company, board) pairs to check. Overrides win; `null` in overrides disables a company."""
    rank = {"low": 0, "medium": 1, "search": 1, "high": 2, "website": 2, "browser": 2, "platform": 2, "manual": 3}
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
