"""Fetch the full text of a job posting, for the red-flag check and the fit score.

Lever, Ashby, Amazon, Apple and Google include the description in their job lists, so
ats.py already filled it in. For the others we make one extra request per job, and only
for the few new jobs that already passed the title/location/sponsor filters.
"""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor

from .sites import READERS
from .ats import Workday, _get_json, _request, html_to_text, make_session

log = logging.getLogger(__name__)


def _greenhouse(session, board, job):
    d = _get_json(session, f"https://boards-api.greenhouse.io/v1/boards/{board['slug']}/jobs/{job['id']}")
    return html_to_text((d or {}).get("content", ""))


def _smartrecruiters(session, board, job):
    d = _get_json(session, f"https://api.smartrecruiters.com/v1/companies/{board['slug']}/postings/{job['id']}")
    sections = ((d or {}).get("jobAd") or {}).get("sections") or {}
    return "\n".join(html_to_text((sections.get(k) or {}).get("text", ""))
                     for k in ("jobDescription", "qualifications", "additionalInformation"))


def _workday(session, board, job):
    host, tenant, site = Workday.parse_url(board["url"])
    prefix = f"{host}/{site}"
    if not job["url"].startswith(prefix):
        return ""
    r = _request(session, "get", f"{host}/wday/cxs/{tenant}/{site}{job['url'][len(prefix):]}",
                 headers={"Accept": "application/json"})
    if r.status_code != 200:
        return ""
    return html_to_text((r.json().get("jobPostingInfo") or {}).get("jobDescription", ""))


def _oraclehcm(session, board, job):
    d = _get_json(session, f"https://{board['host']}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails",
                  params={"expand": "all", "onlyData": "true",
                          "finder": f'ById;Id="{job["id"]}",siteNumber={board["slug"]}'})
    item = ((d or {}).get("items") or [{}])[0]
    return "\n".join(html_to_text(item.get(k) or "") for k in (
        "ExternalDescriptionStr", "ExternalQualificationsStr", "ExternalResponsibilitiesStr"))


def _eightfold(session, board, job):
    pid = job["url"].rstrip("/").rsplit("/", 1)[-1]
    d = _get_json(session, f"https://{board['host']}/api/pcsx/position_details",
                  params={"position_id": pid, "domain": board["slug"], "hl": "en"})
    return html_to_text(((d or {}).get("data") or {}).get("jobDescription", ""))


def _workable(session, board, job):
    d = _get_json(session, f"https://apply.workable.com/api/v2/accounts/{board['slug']}/jobs/{job['id']}")
    d = d or {}
    return "\n".join(html_to_text(d.get(k) or "") for k in ("description", "requirements", "benefits"))


FETCHERS = {"greenhouse": _greenhouse, "smartrecruiters": _smartrecruiters, "workday": _workday,
            "oraclehcm": _oraclehcm, "eightfold": _eightfold, "workable": _workable}
FETCHERS.update({name: reader.description for name, reader in READERS.items()})


def fetch_description(session, board: dict, job: dict) -> str:
    fn = FETCHERS.get(board.get("ats"))
    if not fn:
        return ""
    try:
        return fn(session, board, job) or ""
    except Exception as exc:  # a missing description must never break the daily run
        log.debug("description %s %s: %s", board.get("ats"), job.get("id"), exc)
        return ""


def fill_descriptions(jobs: list[dict], workers: int = 8) -> int:
    """Fill job['description'] where empty (needs job['_board']). Returns how many were fetched."""
    todo = [j for j in jobs if not j.get("description") and j.get("_board")]
    if not todo:
        return 0
    session = make_session()

    def work(j):
        j["description"] = fetch_description(session, j["_board"], j)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(work, todo))
    got = sum(1 for j in todo if j["description"])
    log.info("Fetched %d/%d job descriptions", got, len(todo))
    return got
