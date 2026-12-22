"""Email jobs hand-picked in the daily report (picks/<date>.json), whatever their score.

Each file is a list of {title, company, location, url, note}. The picks workflow runs this on every push
that adds or changes a picks file, so a recommendation in the report also reaches the inbox.
"""
import html
import json
import logging
import os
import smtplib
import sys
from email.message import EmailMessage

from .common import log


def send(picks: list[dict]) -> bool:
    user, password = os.environ.get("GMAIL_USER"), os.environ.get("GMAIL_APP_PASSWORD")
    if not picks:
        return False
    if not (user and password):
        log.info("%d picks, but GMAIL_USER / GMAIL_APP_PASSWORD are not set", len(picks))
        return False
    e = html.escape
    rows = "".join(
        f'<tr><td style="padding:10px 0;border-bottom:1px solid #e4e7ec">'
        f'<a href="{e(p.get("url") or "")}" style="font-weight:600;color:#1c2430">{e(p["title"])}</a><br>'
        f'<span style="color:#667085">{e(p.get("company") or "")} · {e(p.get("location") or "")}</span>'
        f'<div style="margin-top:4px">{e(p.get("note") or "")}</div></td></tr>'
        for p in picks
    )
    msg = EmailMessage()
    msg["Subject"] = (f"{len(picks)} משרות ששווה להציץ בהן" if len(picks) > 1
                      else f"שווה להציץ: {picks[0]['title']} ({picks[0].get('company', '')})")
    msg["From"] = f"Job Finder <{user}>"
    msg["To"] = os.environ.get("NOTIFY_EMAIL") or user
    msg.set_content("\n\n".join(f"{p['title']} · {p.get('company')}\n{p.get('note', '')}\n{p.get('url')}" for p in picks))
    msg.add_alternative(
        f'<div dir="rtl" style="font-family:Arial,sans-serif;font-size:15px;color:#1c2430;max-width:640px">'
        f'<p>משרות מהדוח היומי שנראות שוות הצצה, גם אם הציון שלהן נמוך:</p>'
        f'<table style="width:100%;border-collapse:collapse">{rows}</table></div>',
        subtype="html",
    )
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
            s.login(user, password)
            s.send_message(msg)
        log.info("Emailed %d picks", len(picks))
        return True
    except (smtplib.SMTPException, OSError) as ex:
        log.warning("Picks email failed: %s", ex)
        return False


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    picks = []
    for path in sys.argv[1:]:
        try:
            picks += json.loads(open(path).read())
        except (OSError, ValueError) as ex:
            log.warning("Skipping %s: %s", path, ex)
    if not send(picks) and picks:
        sys.exit(1)
