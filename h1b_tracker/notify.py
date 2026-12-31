"""Daily email (and optional Slack message). Each channel is on only when its secrets are set.

Email: SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, EMAIL_TO (and optionally EMAIL_FROM).
For Gmail: SMTP_HOST=smtp.gmail.com, SMTP_PORT=587, SMTP_USER=your Gmail address,
SMTP_PASSWORD=a Gmail app password (not your normal password). See README.

The first run of a day always sends the email (so a quiet day still tells you the tracker
ran); a second run the same day sends one only if it found more jobs.
"""
from __future__ import annotations

import html
import json
import logging
import os
import smtplib
from email.message import EmailMessage
from pathlib import Path

import requests

from .kind import DIRECT, LABELS as KIND_LABELS, STAFFING

log = logging.getLogger(__name__)
PER_SECTION = 25


def _summary(new_jobs, limit=40) -> str:
    lines = [f"{len(new_jobs)} new jobs at H-1B sponsoring companies"]
    for j in new_jobs[:limit]:
        loc = f" ({j['location']})" if j["location"] else ""
        score = f"[{j['fit_score']}] " if j.get("fit_score") != "" and "fit_score" in j else ""
        lines.append(f"• {score}{j['company']}: {j['title']}{loc} — {j['url']}")
    if len(new_jobs) > limit:
        lines.append(f"…and {len(new_jobs) - limit} more (see reports/latest.md)")
    return "\n".join(lines)


def report_url() -> str:
    repo = os.environ.get("GITHUB_REPOSITORY")
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    return f"{server}/{repo}/blob/main/reports/latest.md" if repo else ""


def subject(new_jobs, today: str, update: bool = False) -> str:
    if not new_jobs:
        return f"No new matching H-1B jobs today — {today}"
    best = max(new_jobs, key=lambda j: int(j.get("fit_score") or 0))
    n = len(new_jobs)
    head = f"+{n} more H-1B job{'s' * (n != 1)}" if update else f"{n} new H-1B job{'s' * (n != 1)}"
    return f"{head} — top: {best['title'][:60]} at {best['company'][:40]} ({best.get('fit_score', '')})"


def _notes(j: dict) -> str:
    from .check import _company_facts
    notes = []
    if j.get("matched_skills"):
        notes.append(f"skills: {j['matched_skills']}")
    facts = _company_facts(j)
    if facts:
        notes.append(facts)
    if j.get("description_checked") == "no":
        notes.append("description not readable, red flags not checked")
    return " · ".join(notes)


def health_line(stats: dict) -> str:
    parts = [f"{stats.get('boards', 0):,} boards checked", f"{stats.get('errors', 0)} failed",
             f"{stats.get('jobs', 0):,} open jobs seen"]
    if stats.get("local_sites"):
        parts.append(f"Workday: {stats['local_sites']} sites read on your PC")
    elif stats.get("local_expected"):
        parts.append("⚠ your PC's Workday run is missing or old: blocked Workday sites skipped")
    return " · ".join(parts)


def build_email(new_jobs, today: str, stats: dict | None = None, by_hand=None,
                update: bool = False) -> tuple[str, str, str]:
    """(subject, plain text, html)."""
    stats = stats or {}
    dropped = stats.get("dropped") or []
    url = report_url()
    text, body = [], []
    esc = html.escape
    title = f"New jobs at H-1B sponsors — {today}"
    body.append(f"<h2 style='margin:0 0 8px'>{esc(title)}</h2>")
    intro = (f"{len(new_jobs)} new job{'s' * (len(new_jobs) != 1)} fit your profile, best match first."
             if new_jobs else "No new jobs matched your profile since the last run.")
    if dropped:
        intro += f" {len(dropped)} more were dropped for red flags (no sponsorship, citizens only, clearance)."
    body.append(f"<p>{esc(intro)}</p>")
    text += [title, "", intro, ""]
    for kind in (DIRECT, STAFFING):
        group = [j for j in new_jobs if (j.get("company_type") or DIRECT) == kind]
        if not group:
            continue
        body.append(f"<h3 style='margin:16px 0 4px'>{esc(KIND_LABELS[kind])} ({len(group)})</h3>")
        if kind == STAFFING:
            body.append("<p style='color:#555;margin:0 0 6px'><i>These firms place many H-1B workers at "
                        "client sites: often contract or client-placement roles.</i></p>")
        body.append("<ol style='padding-left:20px;margin:0'>")
        text += [f"== {KIND_LABELS[kind]} ({len(group)}) =="]
        for j in group[:PER_SECTION]:
            loc = f" · {j['location']}" if j.get("location") else ""
            notes = _notes(j)
            body.append(f"<li style='margin:0 0 8px'><b>{esc(str(j.get('fit_score', '')))}</b> · "
                        f"<a href='{esc(j['url'])}'>{esc(j['title'])}</a> — <b>{esc(j['company'])}</b>{esc(loc)}"
                        + (f"<br><span style='color:#555;font-size:90%'>{esc(notes)}</span>" if notes else "")
                        + "</li>")
            text += [f"[{j.get('fit_score', '')}] {j['title']} — {j['company']}{loc}", f"    {j['url']}"]
            if notes:
                text.append(f"    {notes}")
        body.append("</ol>")
        if len(group) > PER_SECTION:
            more = f"…and {len(group) - PER_SECTION} more in the full report."
            body.append(f"<p>{esc(more)}</p>")
            text.append(more)
        text.append("")
    if by_hand:
        body.append("<h3 style='margin:16px 0 4px'>Check by hand today</h3>"
                    "<p style='color:#555;margin:0 0 6px'>Sponsors of roles like yours that the tracker "
                    "can't read yet, with how many similar roles each sponsored: their own careers sites.</p><ul style='padding-left:20px'>")
        text += ["== Check by hand today =="]
        for c in by_hand:
            link = c.get("careers", "")
            label = "web search" if "google.com/search" in link else "careers site"
            # kept short: with every company listed, Gmail clips emails over about 100 KB
            body.append(f"<li>{esc(c['company'])} ({c['relevant_lcas']}): <a href='{esc(link)}'>{label}</a></li>")
            text += [f"{c['company']} ({c['relevant_lcas']} similar roles): {link}"]
        body.append("</ul>")
        total = stats.get("by_hand_total") or len(by_hand)
        if total > len(by_hand):
            wl = url.replace("latest.md", "watchlist.md") if url else ""
            more = f"These are the top {len(by_hand)} of {total}. The full list with careers links is in the watchlist"
            body.append(f"<p>{esc(more)}" + (f": <a href='{esc(wl)}'>watchlist</a>" if wl else " (reports/watchlist.md)")
                        + ".</p>")
            text.append(more + (f": {wl}" if wl else " (reports/watchlist.md)."))
        text.append("")
    health = health_line(stats)
    body.append(f"<p style='color:#555;font-size:90%;margin-top:16px'>{esc(health)}"
                + (f" · <a href='{esc(url)}'>full report</a>" if url else "") + "</p>")
    text += [health] + ([f"Full report: {url}"] if url else [])
    html_doc = ("<html><body style='font-family:Arial,Helvetica,sans-serif;font-size:14px;line-height:1.4;"
                "max-width:760px'>" + "".join(body) + "</body></html>")
    return subject(new_jobs, today, update), "\n".join(text), html_doc


def _state(path: Path | None) -> dict:
    if path and path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            pass
    return {}


def send_all(new_jobs, report_markdown: str, today: str, stats: dict | None = None, by_hand=None,
             state_path: Path | None = None) -> None:
    state = _state(state_path)
    first_today = state.get("last_email") != today
    hook = os.environ.get("SLACK_WEBHOOK_URL")
    if hook and new_jobs:
        try:
            requests.post(hook, json={"text": _summary(new_jobs)}, timeout=20).raise_for_status()
            log.info("Slack notification sent")
        except Exception as exc:
            log.warning("Slack notification failed: %s", exc)

    host, to = os.environ.get("SMTP_HOST"), os.environ.get("EMAIL_TO")
    if not (host and to):
        return
    if not new_jobs and not first_today:
        log.info("No new jobs and today's email already went out: not sending another")
        return
    subj, text, html_doc = build_email(new_jobs, today, stats, by_hand, update=not first_today)
    msg = EmailMessage()
    msg["Subject"] = subj
    msg["From"] = os.environ.get("EMAIL_FROM") or os.environ.get("SMTP_USER", to)
    msg["To"] = to
    msg.set_content(text)
    msg.add_alternative(html_doc, subtype="html")
    try:
        with smtplib.SMTP(host, int(os.environ.get("SMTP_PORT") or "587"), timeout=30) as s:
            s.starttls()
            if os.environ.get("SMTP_USER"):
                s.login(os.environ["SMTP_USER"], os.environ.get("SMTP_PASSWORD", ""))
            s.send_message(msg)
        log.info("Email sent")
        if state_path:
            state["last_email"] = today
            state_path.write_text(json.dumps(state) + "\n", encoding="utf-8")
    except Exception as exc:
        log.warning("Email failed: %s", exc)
