"""Optional notifications. Each channel is enabled only when its env vars are set."""
from __future__ import annotations

import logging
import os
import smtplib
from email.message import EmailMessage

import requests

log = logging.getLogger(__name__)


def _summary(new_jobs, limit=40) -> str:
    lines = [f"{len(new_jobs)} new jobs at H-1B sponsoring companies"]
    for j in new_jobs[:limit]:
        loc = f" ({j['location']})" if j["location"] else ""
        score = f"[{j['fit_score']}] " if j.get("fit_score") != "" and "fit_score" in j else ""
        lines.append(f"• {score}{j['company']}: {j['title']}{loc} — {j['url']}")
    if len(new_jobs) > limit:
        lines.append(f"…and {len(new_jobs) - limit} more (see reports/latest.md)")
    return "\n".join(lines)


def send_all(new_jobs, report_markdown: str, today: str) -> None:
    if not new_jobs:
        return
    hook = os.environ.get("SLACK_WEBHOOK_URL")
    if hook:
        try:
            requests.post(hook, json={"text": _summary(new_jobs)}, timeout=20).raise_for_status()
            log.info("Slack notification sent")
        except Exception as exc:
            log.warning("Slack notification failed: %s", exc)

    host, to = os.environ.get("SMTP_HOST"), os.environ.get("EMAIL_TO")
    if host and to:
        msg = EmailMessage()
        msg["Subject"] = f"{len(new_jobs)} new jobs at H-1B sponsors — {today}"
        msg["From"] = os.environ.get("EMAIL_FROM") or os.environ.get("SMTP_USER", to)
        msg["To"] = to
        msg.set_content(report_markdown)
        try:
            with smtplib.SMTP(host, int(os.environ.get("SMTP_PORT", "587")), timeout=30) as s:
                s.starttls()
                if os.environ.get("SMTP_USER"):
                    s.login(os.environ["SMTP_USER"], os.environ.get("SMTP_PASSWORD", ""))
                s.send_message(msg)
            log.info("Email sent to %s", to)
        except Exception as exc:
            log.warning("Email failed: %s", exc)
