"""
Email alerts through Gmail.

GitHub Secrets used:
  GMAIL_ADDRESS       the Gmail account that SENDS alerts (a separate free account is best)
  GMAIL_APP_PASSWORD  a 16-character Google "app password" for that account (not its normal password)
  ALERT_TO            where alerts go, comma-separated. Your own email, and optionally a
                      Verizon text address like 8505551234@vtext.com (Verizon only, until it shuts
                      that gateway down by March 2027; AT&T and T-Mobile no longer support this).

If these aren't set, emails are printed to the log instead (handy for testing).
"""
import html
import logging
import os
import smtplib
import ssl
from email.message import EmailMessage

log = logging.getLogger("notify")

COLORS = {"BUY": "#14a44d", "SELL": "#2f6fed", "STOP": "#dc3545", "RISK": "#e08a00",
          "SUMMARY": "#5b6573", "FEED": "#7a4fd6", "PICK": "#7a4fd6"}


def _cfg():
    return (os.environ.get("GMAIL_ADDRESS"), os.environ.get("GMAIL_APP_PASSWORD"),
            [a.strip() for a in os.environ.get("ALERT_TO", "").split(",") if a.strip()])


def enabled() -> bool:
    user, pw, to = _cfg()
    return bool(user and pw and to)


def send(subject: str, text: str, kind: str = "SUMMARY", html_body: str | None = None,
         sms_text: str | None = None, dry_run: bool = False) -> bool:
    """Send one alert. Text-gateway addresses get a short plain version (SMS has ~160 chars)."""
    user, pw, to = _cfg()
    if dry_run or not enabled():
        log.info("EMAIL (not sent%s)\n  Subject: %s\n%s", ", dry run" if dry_run else ", no email secrets",
                 subject, text)
        return False

    sms = [a for a in to if a.lower().endswith(("@vtext.com", "@vzwpix.com", "@tmomail.net", "@txt.att.net"))]
    mail = [a for a in to if a not in sms]
    msgs = []
    if mail:
        m = EmailMessage()
        m["Subject"], m["From"], m["To"] = subject, f"Trade Alerts <{user}>", ", ".join(mail)
        m.set_content(text)
        m.add_alternative(html_body or _wrap_html(subject, text, kind), subtype="html")
        msgs.append(m)
    if sms:
        m = EmailMessage()
        m["From"], m["To"] = user, ", ".join(sms)
        m.set_content((sms_text or subject)[:300])
        msgs.append(m)

    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=20) as s:
            s.starttls(context=ssl.create_default_context())
            s.login(user, pw)
            for m in msgs:
                s.send_message(m)
        log.info("sent: %s", subject)
        return True
    except Exception as e:
        log.error("email failed (%s): %s", subject, e)
        return False


def _wrap_html(title: str, text: str, kind: str) -> str:
    color = COLORS.get(kind, "#5b6573")
    body = html.escape(text).replace("\n", "<br>")
    return f"""<div style="font-family:-apple-system,Segoe UI,Roboto,sans-serif;max-width:560px;margin:auto">
<div style="border-left:6px solid {color};padding:14px 16px;background:#f6f7f9;border-radius:8px">
<div style="font-size:17px;font-weight:700;color:#111;margin-bottom:8px">{html.escape(title)}</div>
<div style="font-size:15px;line-height:1.5;color:#222">{body}</div></div>
<p style="font-size:12px;color:#777;margin-top:12px">Advice only. This app never places trades. Not financial advice.</p></div>"""
