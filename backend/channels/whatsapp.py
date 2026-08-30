"""
Recovery Copilot — WhatsApp Channel (Twilio)
Razorpay AI Buildathon — Track 03: AI Revenue Recovery

Live outbound WhatsApp message via Twilio. Mirrors channels/voice.py's
contract exactly: this file only knows how to send a message. It does
NOT decide whether to send (policy/table.py), does NOT check guardrails
(router.py calls check_guardrails() before this), and does NOT write to
the DB (the router logs the RecoveryAction + AuditLogEntry after this
returns).

IMPORTANT — WhatsApp template requirement:
WhatsApp Business Platform requires a pre-approved Content Template for
any business-initiated message (i.e. any message sent when the customer
hasn't messaged you in the last 24 hours — which is the normal case for
a payment reminder). Free-form text only works either (a) within an
active 24h customer-initiated session, or (b) on the Twilio Sandbox
during development. Pass TWILIO_WHATSAPP_CONTENT_SID once you have an
approved template; until then this runs in sandbox-safe free-form mode.
"""

import json
import logging
import os
from dataclasses import dataclass
from typing import Optional

from twilio.rest import Client

logger = logging.getLogger(__name__)

TWILIO_ACCOUNT_SID = os.environ.get("TWILIO_ACCOUNT_SID")
TWILIO_AUTH_TOKEN = os.environ.get("TWILIO_AUTH_TOKEN")
# Separate from TWILIO_FROM_NUMBER (voice) — WhatsApp uses its own sandbox
# number (default +14155238886) until you have an approved business number.
TWILIO_WHATSAPP_FROM = os.environ.get("TWILIO_WHATSAPP_FROM", "+14155238886")
# Optional: set once you have an approved Content Template in the Twilio
# Console. None = free-form body (sandbox/session-only).
TWILIO_WHATSAPP_CONTENT_SID = os.environ.get("TWILIO_WHATSAPP_CONTENT_SID")


@dataclass
class WhatsAppSendResult:
    success: bool
    message_sid: Optional[str]
    status: Optional[str]  # Twilio message status: queued, sent, failed, etc.
    error: Optional[str] = None


def _to_whatsapp_number(phone: str) -> str:
    """Ensures phone has the whatsapp: prefix Twilio requires."""
    return phone if phone.startswith("whatsapp:") else f"whatsapp:{phone}"


def send_recovery_whatsapp(
    to_phone: str,
    message: str,
    content_variables: Optional[dict] = None,
) -> WhatsAppSendResult:
    """
    Sends a live WhatsApp message. Fails closed: any missing config or
    Twilio error returns success=False with a reason, never raises into
    the caller — matches channels/voice.py's contract exactly so the
    router can treat every channel executor identically.

    Args:
        to_phone: Customer's phone number, e.g. "+919876543210"
                  (with or without the "whatsapp:" prefix — normalized here).
        message: Free-form message body. Used as the fallback body when
                 no content_sid is configured, and ignored (but still
                 useful for audit logging) when a template is used.
        content_variables: Optional dict of template variable substitutions,
                 e.g. {"1": "Rohan", "2": "2,499"}. Only used when
                 TWILIO_WHATSAPP_CONTENT_SID is set.
    """
    if not all([TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_WHATSAPP_FROM]):
        return WhatsAppSendResult(
            success=False,
            message_sid=None,
            status=None,
            error=(
                "Twilio credentials not configured (TWILIO_ACCOUNT_SID / "
                "TWILIO_AUTH_TOKEN / TWILIO_WHATSAPP_FROM)."
            ),
        )

    if not to_phone:
        return WhatsAppSendResult(
            success=False,
            message_sid=None,
            status=None,
            error="No phone number on customer record.",
        )

    try:
        client = Client(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)

        create_kwargs = {
            "from_": _to_whatsapp_number(TWILIO_WHATSAPP_FROM),
            "to": _to_whatsapp_number(to_phone),
        }

        if TWILIO_WHATSAPP_CONTENT_SID:
            # Template path: approved Content Template SID, with optional
            # variable substitutions. Free-form `body` is not sent — the
            # template renders on WhatsApp's side using the variables.
            create_kwargs["content_sid"] = TWILIO_WHATSAPP_CONTENT_SID
            if content_variables:
                create_kwargs["content_variables"] = json.dumps(content_variables)
        else:
            # Sandbox/session path: free-form body only works when the
            # customer has already messaged the sandbox number (join code
            # sent), or within an active 24h customer-initiated session.
            create_kwargs["body"] = message

        msg = client.messages.create(**create_kwargs)

    except Exception as exc:  # noqa: BLE001 — must not raise into the router
        logger.warning("Twilio WhatsApp send failed for %s: %s", to_phone, exc)
        return WhatsAppSendResult(
            success=False, message_sid=None, status=None, error=str(exc)
        )

    return WhatsAppSendResult(success=True, message_sid=msg.sid, status=msg.status)


def build_recovery_whatsapp_message(
    customer_name: str,
    amount: float,
    cause: str,
    action_type: str = "send_reminder",
) -> str:
    """
    Generates the free-form fallback message text. Deliberately templated,
    not LLM-generated — same reasoning as channels/voice.py's
    build_recovery_message: the LLM stays confined to diagnosis, never to
    what a real customer receives without review.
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

    if action_type == "offer_alt_payment":
        cta = "Tap here to complete your payment with a different method."
    else:
        cta = "Tap here to complete your payment."

    return (
        f"Hi {customer_name}, this is Razorpay. We noticed {reason_phrase} — "
        f"a payment of \u20b9{amount:.0f} is still pending. {cta} "
        f"Reply STOP to opt out of reminders."
    )
