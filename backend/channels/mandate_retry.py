"""
Recovery Copilot — Mandate/Payment Retry Channel (Razorpay)
Razorpay AI Buildathon — Track 03: AI Revenue Recovery

Executes the RETRY_MANDATE action type. Two genuinely different Razorpay
API operations live here, chosen by source_type — not one unified "retry"
call, because Razorpay doesn't expose one:

1. SUBSCRIPTION_FAILED (razorpay_ref_id = sub_...):
   Razorpay auto-retries a failed subscription charge itself on a fixed
   T+1/T+2/T+3 schedule — merchants cannot force an immediate retry via
   API, and manual charging of a domestic card is explicitly NOT supported.
   What IS available: resend the pending invoice's payment notification
   (client.invoice.notify_by), nudging the customer to pay or update their
   card. This is what actually fires here.

2. PAYMENT_FAILED (razorpay_ref_id = pay_..., causes: issuer_decline,
   network_timeout): there is no subscription or invoice attached to a
   one-off failed payment, so notify_by doesn't apply. There's also no
   "retry this exact payment" endpoint. The real lever is issuing a fresh
   Payment Link for the same amount so the customer can pay again. This
   uses client.payment_link.create (NOT client.invoice.create, despite
   Payment Links being served under the /invoice namespace in the older SDK
   docs — using the modern payment_link resource here).

   NOTE: This function creates the payment link and returns the short_url
   via MandateRetryResult.reference. It does NOT send the link to the
   customer — the router's _dispatch_mandate_retry is responsible for
   piping that URL into the appropriate notification channel (WhatsApp/email)
   after this returns. This separation keeps each function's responsibility
   narrow.

This file does not decide WHICH of these to call for a given cause — that
mapping lives in policy/table.py. It only executes.
"""

import logging
import os
from dataclasses import dataclass
from typing import Optional

import razorpay

from backend.models import SourceType

logger = logging.getLogger(__name__)

RAZORPAY_KEY_ID = os.environ.get("RAZORPAY_KEY_ID")
RAZORPAY_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET")


@dataclass
class MandateRetryResult:
    success: bool
    method: Optional[str]      # "invoice_notify" | "payment_link_created" | None
    reference: Optional[str]   # invoice id, or new payment link short_url
    error: Optional[str] = None


def _get_client():
    if not (RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET):
        return None
    return razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))


def _retry_subscription(client, subscription_ref_id: str, customer: dict) -> MandateRetryResult:
    """
    Finds the most recent 'issued' invoice on the subscription and resends
    the payment notification. Notifications only work for invoices in the
    'issued' or 'partially_paid' state per Razorpay's API constraints —
    anything else means there's nothing outstanding to nudge.
    """
    try:
        invoices = client.invoice.all({
            "subscription_id": subscription_ref_id,
            "status": "issued",
        })
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Failed to fetch invoices for subscription %s: %s",
            subscription_ref_id, exc,
        )
        return MandateRetryResult(success=False, method=None, reference=None, error=str(exc))

    items = invoices.get("items", [])
    if not items:
        return MandateRetryResult(
            success=False,
            method=None,
            reference=None,
            error=(
                f"No issued invoice found for subscription {subscription_ref_id} "
                f"— nothing to notify."
            ),
        )

    invoice_id = items[0]["id"]  # most recent first, per Razorpay's default ordering

    # Prefer email if we have one on file, else fall back to sms.
    medium = "email" if customer.get("email") else "sms"
    try:
        client.invoice.notify_by(invoice_id, medium)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Invoice notify failed for %s via %s: %s", invoice_id, medium, exc
        )
        return MandateRetryResult(
            success=False, method="invoice_notify", reference=invoice_id, error=str(exc)
        )

    return MandateRetryResult(success=True, method="invoice_notify", reference=invoice_id)


def _retry_payment(
    client,
    amount: float,
    currency: str,
    customer: dict,
) -> MandateRetryResult:
    """
    Issues a fresh Payment Link for the same amount, since there is no
    "retry this exact failed payment" endpoint on Razorpay.

    Returns the short_url in MandateRetryResult.reference. The caller
    (router._dispatch_mandate_retry) is responsible for sending that URL
    to the customer via WhatsApp or email.
    """
    payload = {
        "amount": int(round(amount * 100)),  # paise
        "currency": currency,
        "description": "Payment retry — Recovery Copilot",
        "customer": {
            "name": customer.get("name") or "Customer",
            "contact": customer.get("phone"),
            "email": customer.get("email"),
        },
        "notify": {
            "sms": bool(customer.get("phone")),
            "email": bool(customer.get("email")),
        },
        "reminder_enable": True,
    }
    try:
        link = client.payment_link.create(payload)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Payment link creation failed: %s", exc)
        return MandateRetryResult(
            success=False, method=None, reference=None, error=str(exc)
        )

    return MandateRetryResult(
        success=True,
        method="payment_link_created",
        reference=link.get("short_url"),
    )


def retry_payment_recovery(
    source_type: SourceType,
    razorpay_ref_id: str,
    amount: float,
    currency: str,
    customer: dict,
) -> MandateRetryResult:
    """
    Entry point called by the router for RETRY_MANDATE actions.
    Fails closed on any missing config or API error — never raises,
    matching channels/voice.py and channels/whatsapp.py's contract.
    """
    client = _get_client()
    if client is None:
        return MandateRetryResult(
            success=False,
            method=None,
            reference=None,
            error=(
                "Razorpay credentials not configured "
                "(RAZORPAY_KEY_ID / RAZORPAY_KEY_SECRET)."
            ),
        )

    if source_type == SourceType.SUBSCRIPTION_FAILED:
        return _retry_subscription(client, razorpay_ref_id, customer)

    if source_type == SourceType.PAYMENT_FAILED:
        return _retry_payment(client, amount, currency, customer)

    return MandateRetryResult(
        success=False,
        method=None,
        reference=None,
        error=f"retry_payment_recovery has no handling for source_type={source_type.value}.",
    )
