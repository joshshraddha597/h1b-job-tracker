"""Command line: python -m h1b_tracker {extract,discover,check,daily}"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import date
from pathlib import Path

from . import check as chk
from .details import fill_descriptions
from .discover import load_json, resolve_boards, run_discovery, save_json
from .fit import screen_and_score
from .extract import (ROLE_FIELDS, build_companies, find_input_files, read_companies, read_file,
                      write_companies)
from .big import big_pairs, needs_verify, not_covered, verify_big
from .notify import send_all
from .profile import Profile, relevant_sponsors
from .website import run_site_discovery
from .search import provider_from_env

ROOT = Path.cwd()
DATA, CONFIG, REPORTS = ROOT / "data", ROOT / "config", ROOT / "reports"
COMPANIES = DATA / "companies.csv"
BOARDS = DATA / "boards.json"
SEEN = DATA / "seen_jobs.json"
BIG_CONFIG = CONFIG / "big_employers.json"
BIG_STATE = DATA / "big_boards.json"
log = logging.getLogger("h1b_tracker")


def _csv(value: str) -> tuple[str, ...]:
    return tuple(v.strip() for v in value.split(",") if v.strip()) if value else ()


def cmd_extract(a):
    files = [Path(p) for p in a.files] or find_input_files(Path(a.raw_dir))
    if not files:
        sys.exit(f"No .xlsx/.csv files found in {a.raw_dir}. Put the DOL LCA disclosure files there.")
    frames = []
    for f in files:
        log.info("Reading %s ...", f.name)
        df = read_file(f)
        if df is None:
            log.info("  skipped (no EMPLOYER_NAME column: worksites/appendix file)")
            continue
        log.info("  %d rows", len(df))
        frames.append(df)
    if not frames:
        sys.exit("None of the files had an EMPLOYER_NAME column.")
    companies, roles = build_companies(
        frames, statuses=_csv(a.status), visa_classes=_csv(a.visa), soc_prefixes=_csv(a.soc),
        states=_csv(a.states), min_lcas=a.min_lcas, with_roles=True)
    write_companies(companies, Path(a.out))
    roles_path = Path(a.out).with_name("company_roles.csv")
    write_companies(roles, roles_path, ROLE_FIELDS)
    log.info("Wrote %d companies to %s and %d roles to %s", len(companies), a.out, len(roles), roles_path)
    for c in companies[:15]:
        log.info("  %5s LCAs  median $%-7s  %-16s %s", c["lca_count"], c["median_salary"],
                 c["wage_levels"], c["employer_name"])


def excluded_keys() -> set[str]:
    """Company keys from config/settings.json exclude_companies."""
    from .names import normalize
    return {normalize(n) for n in load_json(CONFIG / "settings.json", {}).get("exclude_companies", [])}


def is_excluded(c: dict, ex: set[str]) -> bool:
    from .names import normalize
    keys = {c.get("company_key", ""), normalize(c.get("employer_name", "")), normalize(c.get("big") or ""),
            *(c.get("member_keys") or [])}
    return bool(ex & keys)


def _companies() -> list[dict]:
    ex = excluded_keys()
    return [c for c in read_companies(COMPANIES) if not is_excluded(c, ex)] if COMPANIES.exists() else []


def _companies_by_relevance() -> list[dict]:
    """Companies that sponsored roles like the profile's first (most similar LCAs first)."""
    companies = _companies()
    profile = Profile.load(CONFIG / "profile.json")
    if not profile.enabled:
        return companies
    rel = relevant_sponsors(DATA / "company_roles.csv", profile)
    return sorted(companies, key=lambda c: -(rel.get(c["company_key"]) or {}).get("relevant_lcas", 0))


def cmd_discover(a):
    companies = _companies_by_relevance()
    if a.top:
        companies = companies[:a.top]
    run_discovery(companies, BOARDS, limit=a.limit, recheck_days=a.recheck_days, workers=a.workers,
                  **_search_args(a))


def _search_args(a) -> dict:
    provider = provider_from_env()
    if a.search_limit and not provider:
        log.info("Google search step skipped: set SERPER_API_KEY (or GOOGLE_CSE_KEY + GOOGLE_CSE_ID)")
    return {"search_limit": a.search_limit, "search_provider": provider}


def _all_pairs(companies, fresh_local=None):
    """Every (company, board) to check: found boards, overrides, big employers, and Workday
    sites read on your computer (data/local/workday.json) that GitHub can't read itself."""
    from .ats import board_id
    from .local import load_fresh, local_pairs
    settings = load_json(CONFIG / "settings.json", {})
    pairs = resolve_boards(companies, load_json(BOARDS, {}), load_json(CONFIG / "overrides.json", {}),
                           min_confidence=settings.get("min_confidence", "medium"))
    have = {board_id(b) for _, b in pairs}
    pairs += [(c, b) for c, b in big_pairs(companies, BIG_CONFIG, BIG_STATE) if board_id(b) not in have]
    fresh = load_fresh(DATA / "local" / "workday.json") if fresh_local is None else fresh_local
    pairs += local_pairs(fresh, companies, {board_id(b) for _, b in pairs})
    ex = excluded_keys()
    pairs = [(c, b) for c, b in pairs if not is_excluded(c, ex)]
    return pairs, fresh


def cmd_check(a):
    today = a.date or date.today().isoformat()
    companies = _companies()
    settings = load_json(CONFIG / "settings.json", {})
    pairs, fresh = _all_pairs(companies)
    if not pairs:
        sys.exit("No job boards to check. Run `discover` first or add entries to config/overrides.json.")
    log.info("Checking %d job boards (%d Workday sites read on your computer) ...", len(pairs), len(fresh))
    seen = load_json(SEEN, {})
    results, errors = chk.fetch_all(pairs, workers=a.workers, local=fresh, seen=seen, today=today)
    # One-time fixes that make a reader return many more jobs per site: record those jobs once
    # as a baseline so they aren't all reported as new.
    migrations = load_json(DATA / "migrations.json", {})
    rebaseline = set()
    if "workday_full_paging" not in migrations:
        rebaseline = {bid for bid in results if bid.startswith("workday:")}
    baseline = sum(1 for bid in results if bid not in seen or bid in rebaseline)
    new_all, seen = chk.diff_jobs(results, seen, today, prune_days=settings.get("prune_days", 60),
                                  rebaseline=rebaseline)
    if rebaseline:
        migrations["workday_full_paging"] = today
        save_json(DATA / "migrations.json", migrations)
    filters = settings.get("filters", {})
    profile = Profile.load(CONFIG / "profile.json")
    # Sitemap sites whose addresses carry no job title: read the new jobs' pages first.
    untitled = [j for j in new_all if not j["title"] and j.get("_board", {}).get("ats") == "sitemap"]
    if untitled:
        log.info("Reading %d new job pages that have no title in their address ...", len(untitled))
        fill_descriptions(untitled, workers=min(8, a.workers))
    if profile.enabled:
        new_jobs = _profile_filter(new_all, pairs, profile, filters)
    else:
        new_jobs = [j for j in new_all if chk.job_passes(j, filters)]
    # Read each remaining job's full text: drop red flags (no sponsorship, citizens only,
    # clearance) and rank the rest by fit score.
    fill_descriptions(new_jobs, workers=min(8, a.workers))
    # Sitemap jobs only had a title guessed from the page address until their page was read.
    loc_only = {k: v for k, v in filters.items() if not k.startswith("title_")}
    new_jobs = [j for j in new_jobs if not j.pop("_refilter", False)
                or ((profile.title_fits(j["title"]) if profile.enabled else True)
                    and chk.job_passes(j, loc_only if profile.enabled else filters))]
    new_jobs, dropped = screen_and_score(new_jobs, profile.data)
    from .apply import save_job_text
    save_job_text(new_jobs, DATA / "job_text", today)
    stats = {"boards": len(pairs), "errors": len(errors), "baseline": baseline, "local_sites": len(fresh),
             "local_expected": (DATA / "local" / "workday.json").exists(),
             "jobs": sum(len(r[2]) for r in results.values()), "new_total": len(new_all),
             "not_covered": not_covered(BIG_CONFIG, BIG_STATE, {
                 k for c, b in pairs if not b.get("_big") for k in c.get("member_keys") or [c["company_key"]]}),
             "dropped": dropped}
    report = chk.write_outputs(new_jobs, errors, stats, REPORTS, DATA, today)
    save_json(SEEN, seen)
    wl = _write_watchlist(companies, pairs) if profile.enabled else None
    chk.apply_retention(REPORTS, DATA, today, keep_days=int(settings.get("keep_days", 7)))
    log.info("%d new jobs (%d match filters, %d dropped for red flags). Report: reports/%s.md", len(new_all), len(new_jobs), len(dropped), today)
    if wl:
        stats["by_hand_total"] = wl["manual"]
    if not a.no_notify:
        send_all(new_jobs, report, today, stats=stats, by_hand=(wl or {}).get("by_hand"),
                 state_path=DATA / "notify_state.json")


def _profile_filter(new_all, pairs, profile, filters):
    """Keep jobs whose title fits the profile, at companies that sponsored similar roles."""
    rel = relevant_sponsors(DATA / "company_roles.csv", profile)
    members = {c["company_key"]: c.get("member_keys") or [c["company_key"]] for c, _ in pairs}
    loc_only = {k: v for k, v in filters.items() if not k.startswith("title_")}
    kept = []
    for j in new_all:
        if not profile.title_fits(j["title"]) or not chk.job_passes(j, loc_only):
            continue
        stats = [rel[k] for k in members.get(j["company_key"], [j["company_key"]]) if k in rel]
        if profile.require_sponsor and not stats:
            continue
        if stats:
            best = max(stats, key=lambda s: s["relevant_lcas"])
            j.update(best, relevant_lcas=sum(s["relevant_lcas"] for s in stats))
        kept.append(j)
    return kept


def cmd_verify_big(a):
    verify_big(BIG_CONFIG, BIG_STATE, force=a.force)


def cmd_daily(a):
    """Check known boards first (the point of the run), then extend coverage for tomorrow."""
    if a.phase in ("all", "check"):
        if needs_verify(BIG_CONFIG, BIG_STATE, date.today()):
            log.info("Verifying big-employer career sites ...")
            verify_big(BIG_CONFIG, BIG_STATE)
        cmd_check(a)
    if a.phase in ("all", "discover") and COMPANIES.exists() and (a.discover_batch or a.site_batch):
        import time
        deadline = time.monotonic() + a.minutes * 60
        companies = _companies_by_relevance()
        if a.discover_batch:
            # Name-guessing gets at most half the budget; the website step gets the rest.
            run_discovery(companies, BOARDS, limit=a.discover_batch, workers=a.workers,
                          deadline=time.monotonic() + a.minutes * 30, **_search_args(a))
        if a.site_batch:
            run_site_discovery(companies, load_json(BOARDS, {}), BOARDS, limit=a.site_batch,
                               deadline=deadline)
        write_coverage(companies)


def run_browser_step(companies, minutes: float, top: int = 500) -> dict | None:
    """Connect known platforms, open uncovered careers pages in a headless browser, connect again."""
    import time
    from .browser import run_browser_detection, targets
    from .platforms import connect_platforms
    end = time.monotonic() + minutes * 60

    def todo(skip_browser_checked: bool):
        state = _coverage_state(companies)
        if not state:
            return None, None
        ranked, covered, big_by_key = state
        boards = load_json(BOARDS, {})
        days = 60 if skip_browser_checked else -1  # -1: include pages opened today
        return targets([c for c, _ in ranked], boards, set(covered), big_by_key, date.today(),
                       top=top, recheck_days=days), boards

    pending, boards = todo(False)
    if pending is None:
        return None
    # 1. Readers for platforms already seen (Phenom, Avature) or a job sitemap: no browser needed.
    connect_platforms(pending, boards, BOARDS, deadline=time.monotonic() + minutes * 60 * 0.25)
    # 2. The browser, for pages whose platform is still unknown.
    pending, boards = todo(True)
    stats = run_browser_detection(pending, boards, BOARDS, deadline=end - minutes * 60 * 0.15)
    # 3. Connect whatever the browser just found.
    pending, boards = todo(False)
    connect_platforms(pending, boards, BOARDS, deadline=end)
    return stats


def cmd_apply_queue(a):
    from . import apply
    today = a.date or date.today().isoformat()
    root = apply.drive_root()
    tracker = apply.load_tracker(root / apply.TRACKER_NAME)
    queue = apply.build_queue(today, tracker=tracker, min_fit=a.min_fit, max_jobs=a.max, days=a.days,
                              exclude=excluded_keys())
    folder = apply.write_queue(queue, today)
    print(f"{len(queue)} jobs queued for {today}: {folder / 'queue.json'}")
    print(f"Resumes will go to: {root / today}")
    for j in queue:
        flag = "" if j["has_text"] else "   (job page unreadable: no helper needed)"
        print(f"  {j['n']:>2}. [{j['fit_score']}] {j['company'][:30]} - {j['title'][:60]}{flag}")


def cmd_apply_build(a):
    from . import apply
    r = apply.build(a.date or date.today().isoformat())
    c = r["counts"]
    print(f"{c[apply.READY]} resumes ready, {c[apply.FAILED]} failed (retried tomorrow), "
          f"{c[apply.NO_TEXT]} job pages unreadable.")
    print(f"Files: {r['folder']}\nTracker: {r['tracker']}")


def cmd_workday_local(a):
    """Run on your own computer: read every Workday site and save data/local/workday.json."""
    from .local import run_local, workday_targets
    companies = _companies()
    pairs, _ = _all_pairs(companies, fresh_local={})
    targets = workday_targets(pairs, BIG_CONFIG)
    profile = Profile.load(CONFIG / "profile.json")
    filters = load_json(CONFIG / "settings.json", {}).get("filters", {})
    loc_only = {k: v for k, v in filters.items() if not k.startswith("title_")}

    def wants(job):
        fits = profile.title_fits(job["title"]) if profile.enabled else chk.job_passes(job, filters)
        return fits and chk.job_passes(job, loc_only)

    log.info("Reading %d Workday sites from this computer ...", len(targets))
    run_local(targets, load_json(SEEN, {}), wants, DATA / "local" / "workday.json", pause=a.pause,
              minutes=a.minutes)


def cmd_detect_platforms(a):
    companies = _companies()
    run_browser_step(companies, a.minutes, top=a.top)
    write_coverage(_companies_by_relevance())
    _write_watchlist(companies)


def cmd_discover_sites(a):
    companies = _companies_by_relevance()
    run_site_discovery(companies, load_json(BOARDS, {}), BOARDS, limit=a.limit, workers=a.workers)
    write_coverage(companies)


def write_coverage(companies) -> str:
    """reports/coverage.md: how much of the relevant-sponsor list is covered, and by what."""
    from collections import Counter
    profile = Profile.load(CONFIG / "profile.json")
    rel = relevant_sponsors(DATA / "company_roles.csv", profile) if profile.enabled else {}
    keys = [c["company_key"] for c in companies if not rel or c["company_key"] in rel]
    boards = load_json(BOARDS, {})
    status, ats, other, site = Counter(), Counter(), Counter(), 0
    for k in keys:
        e = boards.get(k)
        status[(e or {}).get("status", "not yet probed")] += 1
        for b in (e or {}).get("boards", []):
            ats[b["ats"]] += 1
        for o in (e or {}).get("ats_seen", []):
            if not (e or {}).get("boards"):
                other[o] += 1
        site += bool((e or {}).get("website"))
    big = load_json(BIG_STATE, {})
    lines = [f"# Coverage of {'relevant ' if rel else ''}H-1B sponsors", "",
             f"- Companies in scope: **{len(keys)}**",
             f"- Job board found: **{status['found']}** · no board found yet: {status['not_found']} · "
             f"errors: {status['error']} · not yet probed: {status['not yet probed']}",
             f"- Company website identified: {site}",
             f"- Big employers with a working career-site fetcher: "
             f"{sum(1 for v in big.values() if v.get('status') == 'ok')}", "",
             "## Job boards in use (readable)", ""]
    lines += [f"- {k}: {v}" for k, v in ats.most_common()] or ["- none yet"]
    lines += ["", "## Other hiring platforms seen on careers pages (no fetcher yet)", ""]
    lines += [f"- {k}: {v}" for k, v in other.most_common()] or ["- none yet"]
    text = "\n".join(lines) + "\n"
    REPORTS.mkdir(parents=True, exist_ok=True)
    (REPORTS / "coverage.md").write_text(text, encoding="utf-8")
    log.info("Coverage: %d in scope, %d with a job board. See reports/coverage.md", len(keys), status["found"])
    return text


def cmd_coverage(a):
    print(write_coverage(_companies_by_relevance()))
    _write_watchlist(_companies())


def _coverage_state(companies, pairs=None, rel=None, profile=None):
    """(ranked [(company, relevant stats)], covered {key: ats}, big_by_key) or None without a profile."""
    from .names import normalize
    profile = profile or Profile.load(CONFIG / "profile.json")
    rel = rel if rel is not None else relevant_sponsors(DATA / "company_roles.csv", profile)
    if not rel:
        return None
    if pairs is None:
        pairs, _ = _all_pairs(companies)
    big_state = load_json(BIG_STATE, {})
    big_by_key = {}
    for emp in load_json(BIG_CONFIG, {}).get("employers", []):
        st = {**(big_state.get(emp["name"]) or {"status": "not_covered"}),
              "careers_url": emp.get("careers_url") or (big_state.get(emp["name"]) or {}).get("careers_url", ""),
              "boards": emp.get("boards") or []}
        for n in emp["employers"]:
            big_by_key[normalize(n)] = st
    covered = {}
    for c, b in pairs:
        for k in c.get("member_keys") or [c["company_key"]]:
            if b.get("_big") and big_by_key.get(k, {}).get("status") != "ok":
                continue  # a big employer's board that stopped working
            covered.setdefault(k, b["ats"])
    by_key = {c["company_key"]: c for c in companies}
    ranked = [(by_key[k], r) for k, r in sorted(rel.items(), key=lambda kv: -kv[1]["relevant_lcas"]) if k in by_key]
    return ranked, covered, big_by_key


def _write_watchlist(companies, pairs=None, rel=None):
    """reports/watchlist.md: top relevant sponsors, automatic vs. by-hand (with search links)."""
    from .watchlist import write_watchlist
    profile = Profile.load(CONFIG / "profile.json")
    state = _coverage_state(companies, pairs, rel, profile)
    if not state:
        return None
    ranked, covered, big_by_key = state
    out = write_watchlist(REPORTS / "watchlist.md", ranked, covered, load_json(BOARDS, {}), big_by_key,
                          keywords=profile.data.get("search_keywords"), top=int(profile.data.get("watchlist_size", 500)))
    log.info("Watchlist: %d of top %d searched automatically, %d by hand. See reports/watchlist.md",
             out["automatic"], out["top"], out["manual"])
    return out


def main(argv=None):
    p = argparse.ArgumentParser(prog="h1b_tracker", description=__doc__)
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    e = sub.add_parser("extract", help="Build data/companies.csv from the DOL LCA Excel files")
    e.add_argument("files", nargs="*", help="Files to read (default: everything in --raw-dir)")
    e.add_argument("--raw-dir", default=str(DATA / "raw"))
    e.add_argument("--out", default=str(COMPANIES))
    e.add_argument("--status", default="Certified", help="CASE_STATUS values to keep, comma-separated ('' = all)")
    e.add_argument("--visa", default="H-1B", help="VISA_CLASS values to keep ('' = all, incl. E-3/H-1B1)")
    e.add_argument("--soc", default="", help="SOC code prefixes, e.g. '15-' for computer/math jobs")
    e.add_argument("--states", default="", help="Employer states, e.g. 'CA,WA,NY'")
    e.add_argument("--min-lcas", type=int, default=1, help="Drop employers with fewer LCAs than this")
    e.set_defaults(func=cmd_extract)

    d = sub.add_parser("discover", help="Find each company's public job board")
    d.add_argument("--top", type=int, help="Only consider the N companies with most LCAs")
    d.add_argument("--limit", type=int, help="Probe at most N companies this run")
    d.add_argument("--recheck-days", type=int, default=30)
    d.add_argument("--workers", type=int, default=16)
    d.add_argument("--search-limit", type=int, default=100,
                   help="Max Google searches this run for companies with no board found (needs an API key)")
    d.set_defaults(func=cmd_discover)

    ds = sub.add_parser("discover-sites", help="Find job boards via company websites (free)")
    ds.add_argument("--limit", type=int, default=800)
    ds.add_argument("--workers", type=int, default=16)
    ds.set_defaults(func=cmd_discover_sites)

    wl = sub.add_parser("workday-local",
                        help="Run on your own computer: read Workday sites into data/local/workday.json")
    wl.add_argument("--pause", type=float, default=2.0, help="Seconds between Workday sites")
    wl.add_argument("--minutes", type=float, default=120, help="Stop starting new sites after this many minutes")
    wl.set_defaults(func=cmd_workday_local)

    aq = sub.add_parser("apply-queue", help="Run on your own computer: pick today's jobs for tailored resumes")
    aq.add_argument("--date", help="Override today's date (YYYY-MM-DD)")
    aq.add_argument("--min-fit", type=int, default=50)
    aq.add_argument("--max", type=int, default=30, help="At most this many jobs")
    aq.add_argument("--days", type=int, default=7, help="Consider jobs found in the last N days")
    aq.set_defaults(func=cmd_apply_queue)

    ab = sub.add_parser("apply-build", help="Run on your own computer: make the resume files and update the tracker")
    ab.add_argument("--date", help="Override today's date (YYYY-MM-DD)")
    ab.set_defaults(func=cmd_apply_build)

    bp = sub.add_parser("detect-platforms",
                        help="Open careers pages of uncovered top companies in a headless browser (needs playwright)")
    bp.add_argument("--minutes", type=float, default=20, help="Time budget")
    bp.add_argument("--top", type=int, default=500, help="How many top relevant sponsors to consider")
    bp.set_defaults(func=cmd_detect_platforms)

    cv = sub.add_parser("coverage", help="Summarise coverage of relevant sponsors (reports/coverage.md)")
    cv.set_defaults(func=cmd_coverage)

    v = sub.add_parser("verify-big", help="Test the big employers' career sites (config/big_employers.json)")
    v.add_argument("--force", action="store_true", help="Re-test even if verified in the last 7 days")
    v.set_defaults(func=cmd_verify_big)

    for name, func, helptext in (("check", cmd_check, "Fetch jobs and report new postings"),
                                 ("daily", cmd_daily, "discover (small batch) + check; used by CI")):
        c = sub.add_parser(name, help=helptext)
        c.add_argument("--date", help="Override today's date (YYYY-MM-DD)")
        c.add_argument("--workers", type=int, default=16)
        c.add_argument("--no-notify", action="store_true")
        if name == "daily":
            c.add_argument("--discover-batch", type=int, default=500,
                           help="How many un-probed companies to discover per run")
            c.add_argument("--phase", choices=["all", "check", "discover"], default="all",
                           help="CI runs 'check' and 'discover' as separate steps")
            c.add_argument("--minutes", type=float, default=30,
                           help="Time budget for the discover phase")
            c.add_argument("--site-batch", type=int, default=800,
                           help="How many company websites to visit per run (free discovery)")
            c.add_argument("--search-limit", type=int, default=80,
                           help="Max Google searches per run (80/day stays inside free tiers)")
        c.set_defaults(func=func)

    a = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO, format="%(message)s")
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    a.func(a)


if __name__ == "__main__":
    main()
