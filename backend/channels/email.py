"""
Recovery Copilot — Email Channel (SMTP)
Razorpay AI Buildathon — Track 03: AI Revenue Recovery

Live outbound email via plain SMTP (smtplib, stdlib — no new dependency).
Mirrors channels/voice.py and channels/whatsapp.py's contract exactly:
this file only knows how to send an email. It does NOT decide whether to
send (policy/table.py), does NOT check guardrails (router.py calls
check_guardrails() before this), and does NOT write to the DB (the router
logs the RecoveryAction + AuditLogEntry after this returns).

Works with any standard SMTP provider (Gmail, Outlook, a transactional
SMTP relay, etc) — just needs host/port/username/password. For Gmail
specifically: regular account passwords won't work with SMTP; you need
an App Password (Google Account -> Security -> 2-Step Verification ->
App Passwords), since Gmail blocks plain password SMTP auth by default.
"""

import logging
import os
import smtplib
from dataclasses import dataclass
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Optional

logger = logging.getLogger(__name__)

SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USERNAME = os.environ.get("SMTP_USERNAME")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD")
SMTP_FROM_EMAIL = os.environ.get("SMTP_FROM_EMAIL", SMTP_USERNAME)
SMTP_FROM_NAME = os.environ.get("SMTP_FROM_NAME", "Razorpay Recovery")


@dataclass
class EmailSendResult:
    success: bool
    error: Optional[str] = None


def send_recovery_email(
    to_email: str,
    subject: str,
    body: str,
) -> EmailSendResult:
    """
    Sends a live email over SMTP with STARTTLS. Fails closed: any missing
    config or SMTP error returns success=False with a reason, never
    raises into the caller — matches channels/voice.py and
    channels/whatsapp.py's contract so the router can treat every channel
    executor identically.
    """
    if not all([SMTP_USERNAME, SMTP_PASSWORD, SMTP_FROM_EMAIL]):
        return EmailSendResult(
            success=False,
            error=(
                "SMTP credentials not configured "
                "(SMTP_USERNAME / SMTP_PASSWORD / SMTP_FROM_EMAIL)."
            ),
        )

    if not to_email:
        return EmailSendResult(success=False, error="No email address on customer record.")

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = f"{SMTP_FROM_NAME} <{SMTP_FROM_EMAIL}>"
    msg["To"] = to_email
    msg.attach(MIMEText(body, "plain"))

    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as server:
            server.starttls()
            server.login(SMTP_USERNAME, SMTP_PASSWORD)
            server.sendmail(SMTP_FROM_EMAIL, [to_email], msg.as_string())
    except Exception as exc:  # noqa: BLE001 — must not raise into the router
        logger.warning("SMTP send failed for %s: %s", to_email, exc)
        return EmailSendResult(success=False, error=str(exc))

    return EmailSendResult(success=True)


def build_recovery_email(
    customer_name: str,
    amount: float,
    cause: str,
    action_type: str = "send_reminder",
    payment_link: Optional[str] = None,
) -> tuple[str, str]:
    """
    Generates (subject, body). Deliberately templated, not LLM-generated —
    same reasoning as voice.py/whatsapp.py: the LLM stays confined to
    diagnosis, never to what a real customer receives without review.

    payment_link: when set (e.g. from mandate_retry.py's fresh Payment
    Link for a one-off failed payment), it's included as the CTA instead
    of a generic "complete your payment" line.
    """
    cause_phrases = {
        "insufficient_funds": "your last payment attempt didn't go through due to insufficient balance",
        "card_expired": "the card on file appears to have expired",
        "issuer_decline": "your bank declined the last payment attempt",
        "network_timeout": "there was a temporary network issue during your last payment",
        "mandate_failure": "your recurring payment mandate could not be processed",
        "checkout_abandonment": "you left an order unfinished",
        "receivable_overdue": "there is a pending payment on your account",
    }
    reason_phrase = cause_phrases.get(cause, "there was an issue with your recent payment")

    subject = f"Action needed: payment of \u20b9{amount:.0f} pending"

    if payment_link:
        cta = f"Complete your payment here: {payment_link}"
    elif action_type == "offer_alt_payment":
        cta = "Please log in to update your payment method and complete the payment."
    else:
        cta = "Please complete your payment at your earliest convenience."

    body = (
        f"Hi {customer_name},\n\n"
        f"We noticed {reason_phrase}. A payment of \u20b9{amount:.0f} is still pending.\n\n"
        f"{cta}\n\n"
        f"If you've already paid, please disregard this message.\n\n"
        f"Thanks,\nRazorpay Recovery Team\n\n"
        f"---\nTo stop receiving these reminders, reply STOP."
    )

    return subject, body
