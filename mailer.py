"""Send feedback emails.

Primary path is Resend's HTTP API (https://api.resend.com) because it works over
port 443. Render's free web services block outbound SMTP ports (25/465/587), so a
plain Gmail SMTP connection times out there - the HTTP API avoids that entirely.
SMTP is kept as a fallback for hosts that do allow it.

Environment variables:
  RESEND_API_KEY   - a Resend API key (starts with re_). Primary. Sign up free at
                     resend.com with devidexplain@gmail.com, create a key, set it here.
  FEEDBACK_TO      - where feedback is delivered (default devidexplain@gmail.com)
  FEEDBACK_FROM    - the sender (default "Syndicate Feedback <onboarding@resend.dev>")
                     onboarding@resend.dev works without verifying a domain.
  SMTP_HOST/PORT/USER/PASS/FROM - optional SMTP fallback (host must allow SMTP).
"""
import os

FEEDBACK_TO = os.getenv("FEEDBACK_TO", "devidexplain@gmail.com").strip() or "devidexplain@gmail.com"
FEEDBACK_FROM = os.getenv("FEEDBACK_FROM", "").strip() or "Syndicate Feedback <onboarding@resend.dev>"


def provider() -> str:
    """Which email provider is configured right now, or "" if none."""
    if os.getenv("RESEND_API_KEY", "").strip():
        return "resend"
    if os.getenv("SMTP_USER", "").strip() and os.getenv("SMTP_PASS", "").strip():
        return "smtp"
    return ""


def configured() -> bool:
    return bool(provider())


async def send_feedback_email(subject: str, body: str) -> tuple:
    """(ok, error). Tries Resend (HTTP) first, then SMTP. (False, reason) if not configured."""
    to = FEEDBACK_TO
    api = os.getenv("RESEND_API_KEY", "").strip()
    if api:
        import aiohttp
        payload = {"from": FEEDBACK_FROM, "to": [to], "subject": subject[:200], "text": body}
        try:
            timeout = aiohttp.ClientTimeout(total=20)
            async with aiohttp.ClientSession(timeout=timeout) as s:
                async with s.post("https://api.resend.com/emails", json=payload,
                                  headers={"Authorization": f"Bearer {api}",
                                           "Content-Type": "application/json"}) as r:
                    if r.status in (200, 201):
                        return True, ""
                    return False, f"Resend HTTP {r.status}: {(await r.text())[:150]}"
        except Exception as e:
            return False, f"Resend {type(e).__name__}: {str(e)[:150]}"
    if provider() == "smtp":
        import asyncio
        return await asyncio.to_thread(_smtp_send, subject, body, to)
    return False, "No email provider set (RESEND_API_KEY or SMTP_*)."


def _smtp_send(subject: str, body: str, to: str) -> tuple:
    import smtplib
    import ssl
    from email.message import EmailMessage
    host = os.getenv("SMTP_HOST", "smtp.gmail.com").strip() or "smtp.gmail.com"
    try:
        port = int(os.getenv("SMTP_PORT", "587") or "587")
    except ValueError:
        port = 587
    user = os.getenv("SMTP_USER", "").strip()
    pw = os.getenv("SMTP_PASS", "").strip()
    frm = os.getenv("SMTP_FROM", "").strip() or user
    msg = EmailMessage()
    msg["Subject"] = subject[:200]
    msg["From"] = frm
    msg["To"] = to
    msg.set_content(body)
    try:
        ctx = ssl.create_default_context()
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=20, context=ctx) as srv:
                srv.login(user, pw)
                srv.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=20) as srv:
                srv.ehlo()
                srv.starttls(context=ctx)
                srv.ehlo()
                srv.login(user, pw)
                srv.send_message(msg)
        return True, ""
    except Exception as e:
        return False, f"SMTP {type(e).__name__}: {str(e)[:150]}"
