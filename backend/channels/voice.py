"""
Recovery Copilot — Voice Channel (Twilio)
Razorpay AI Buildathon — Track 03: AI Revenue Recovery

Live outbound call + TTS via Twilio Voice. This is the CALL_CUSTOMER
action's execution layer — it only knows how to place a call and speak a
message. It does NOT decide whether to call (policy/table.py does that),
does NOT check guardrails (the executor must call check_guardrails()
before this), and does NOT write to the DB (the executor logs the
RecoveryAction + AuditLogEntry after this returns).

Uses Amazon Polly neural voices via Twilio's <Say> verb — Polly.Kajal-Neural
for Hindi (hi-IN), Polly.Aditi for a bilingual Hinglish-friendly fallback,
matching architecture.md's "Voice (Hinglish)" channel description.
"""

import logging
import os
from dataclasses import dataclass
from typing import Optional

from twilio.rest import Client
from twilio.twiml.voice_response import VoiceResponse

logger = logging.getLogger(__name__)

TWILIO_ACCOUNT_SID = os.environ.get("TWILIO_ACCOUNT_SID")
TWILIO_AUTH_TOKEN = os.environ.get("TWILIO_AUTH_TOKEN")
TWILIO_FROM_NUMBER = os.environ.get("TWILIO_FROM_NUMBER")
# Optional: pre-hosted TwiML Bin URL. Required for Twilio trial accounts
# (which block inline twiml= parameter). Create a TwiML Bin at:
# https://console.twilio.com/us1/develop/twiml-bins/create
# Paste your TwiML there, copy the URL, set it here.
# On paid accounts this is ignored and inline TwiML is used instead.
TWILIO_TWIML_BIN_URL = os.environ.get("TWILIO_TWIML_BIN_URL")

# language -> (voice, language locale) for TwiML <Say>
VOICE_PROFILES = {
    "en-IN": ("Polly.Raveena-Neural", "en-IN"),  # Indian English neural voice
    "hi-IN": ("Polly.Kajal-Neural", "hi-IN"),    # Hindi neural voice
}
DEFAULT_LANGUAGE = "en-IN"


@dataclass
class VoiceCallResult:
    success: bool
    call_sid: Optional[str]
    status: Optional[str]  # Twilio call status: queued, ringing, in-progress, failed, etc.
    error: Optional[str] = None


def _build_twiml(message: str, language: str) -> str:
    voice, locale = VOICE_PROFILES.get(language, VOICE_PROFILES[DEFAULT_LANGUAGE])
    response = VoiceResponse()
    response.say(message, voice=voice, language=locale)
    return str(response)


def place_recovery_call(
    to_phone: str,
    message: str,
    language: str = DEFAULT_LANGUAGE,
) -> VoiceCallResult:
    """
    Places a live outbound call and speaks `message` via TTS. Fails closed:
    any missing config or Twilio error returns success=False with a
    reason, never raises into the caller — the executor must treat a
    failed call the same as any other failed action (log it, don't retry
    silently, respect guardrail caps on next attempt).
    """
    if not all([TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_FROM_NUMBER]):
        return VoiceCallResult(
            success=False,
            call_sid=None,
            status=None,
            error="Twilio credentials not configured (TWILIO_ACCOUNT_SID / "
                  "TWILIO_AUTH_TOKEN / TWILIO_FROM_NUMBER).",
        )

    if not to_phone:
        return VoiceCallResult(success=False, call_sid=None, status=None, error="No phone number on customer record.")

    twiml = _build_twiml(message, language)

    try:
        client = Client(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)
        # Trial accounts block inline twiml= — use a hosted TwiML Bin URL
        # if one is configured, otherwise fall back to inline (paid accounts).
        call_kwargs = dict(to=to_phone, from_=TWILIO_FROM_NUMBER)
        if TWILIO_TWIML_BIN_URL:
            call_kwargs["url"] = TWILIO_TWIML_BIN_URL
        else:
            call_kwargs["twiml"] = twiml
        call = client.calls.create(**call_kwargs)
    except Exception as exc:  # noqa: BLE001 — must not raise into the router
        logger.warning("Twilio call failed for %s: %s", to_phone, exc)
        return VoiceCallResult(success=False, call_sid=None, status=None, error=str(exc))

    return VoiceCallResult(success=True, call_sid=call.sid, status=call.status)


def build_recovery_message(
    customer_name: str,
    amount: float,
    cause: str,
    language: str = DEFAULT_LANGUAGE,
) -> str:
    """
    Generates the spoken script for a recovery call. Deliberately templated,
    not LLM-generated — CLAUDE.md keeps the LLM confined to diagnosis and
    optional outreach copy variation, never to what a live call says to a
    real customer without review.
    """
    cause_phrases = {
        "insufficient_funds": "your last payment attempt didn't go through due to insufficient balance",
        "card_expired": "the card on file appears to have expired",
        "issuer_decline": "your bank declined the last payment attempt",
        "network_timeout": "there was a temporary network issue during your last payment",
        "mandate_failure": "your recurring payment mandate could not be processed",
        "receivable_overdue": "there is a pending payment on your account",
    }
    reason_phrase = cause_phrases.get(cause, "there was an issue with your recent payment")

    if language == "hi-IN":
        return (
            f"Namaste {customer_name}, yeh Razorpay ki taraf se ek reminder call hai. "
            f"Humein pata chala ki {reason_phrase}. Rupaye {amount:.0f} ka payment abhi bhi pending hai. "
            f"Kripya apni payment jald poori karein. Dhanyavaad."
        )

    return (
        f"Hello {customer_name}, this is a payment reminder call from Razorpay. "
        f"We noticed that {reason_phrase}. A payment of rupees {amount:.0f} is still pending. "
        f"Please complete your payment at your earliest convenience. Thank you."
    )
