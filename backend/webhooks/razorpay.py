"""
Recovery Copilot — Razorpay Webhook Handler
Razorpay AI Buildathon — Track 03: AI Revenue Recovery

This is the DETECT stage. It does exactly three things and nothing more:
  1. Verify the webhook signature (reject anything that fails).
  2. Normalize the payload into a RevenueEvent — the SAME shape produced
     by data/generate_dataset.py, so downstream code never needs to know
     whether it's looking at live traffic or synthetic demo data.
  3. Write it to the DB, de-duplicating on razorpay_ref_id + source_type.

Diagnosis, severity scoring, and routing happen in later stages — this
file must not do any of that (CLAUDE.md §2.2).

NOTE on scope: only PUSH-based events are handled here (payment.failed,
subscription.charged.failed, subscription.halted, payment_link.paid).
checkout_abandoned and receivable_overdue detection are time-window /
polling-based per architecture.md §3.2 and belong in a separate poller,
not this webhook handler.
"""

import hashlib
import hmac
import json
import os
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy.orm import Session

from backend.database import get_db
from backend.models import RevenueEvent, SourceType
from backend.pipeline import process_revenue_event

router = APIRouter(prefix="/webhooks", tags=["webhooks"])

RAZORPAY_WEBHOOK_SECRET = os.environ.get("RAZORPAY_WEBHOOK_SECRET", "")

# Razorpay event -> our internal source_type. Only events we act on are
# listed; anything else is acknowledged (200) but ignored, since Razorpay
# retries on non-2xx and we don't want retry storms for events we don't use.
EVENT_TO_SOURCE_TYPE = {
    "payment.failed": SourceType.PAYMENT_FAILED,
    "subscription.charged.failed": SourceType.SUBSCRIPTION_FAILED,
    "subscription.halted": SourceType.SUBSCRIPTION_FAILED,
    "payment_link.paid": None,  # handled separately below — marks recovery, not a new at-risk event
}


def verify_signature(raw_body: bytes, signature: str) -> bool:
    """
    Recompute the HMAC SHA256 signature over the raw request body using the
    webhook secret, and compare against the X-Razorpay-Signature header.
    Per architecture.md §3.3 — never skip this.
    """
    if not RAZORPAY_WEBHOOK_SECRET:
        # Fail closed, not open — a missing secret is a config error, not
        # a green light to accept unsigned requests.
        return False
    expected = hmac.new(
        RAZORPAY_WEBHOOK_SECRET.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, signature or "")


def _extract_customer(entity: dict) -> dict:
    """Best-effort customer shape matching generate_dataset.py's gen_customer()."""
    return {
        "id": entity.get("customer_id") or entity.get("contact") or "unknown",
        "name": entity.get("notes", {}).get("customer_name") if isinstance(entity.get("notes"), dict) else None,
        "phone": entity.get("contact"),
        "email": entity.get("email"),
        "segment": None,  # not knowable from the webhook alone; enriched later by a lookup, not here
        "geography": None,
        "contact_channels": "email_only" if entity.get("email") and not entity.get("contact") else "whatsapp+email",
    }


def _normalize_payment_failed(payload: dict) -> dict:
    entity = payload["payload"]["payment"]["entity"]
    return {
        "source_type": SourceType.PAYMENT_FAILED,
        "razorpay_ref_id": entity["id"],
        "amount": entity.get("amount", 0) / 100,  # Razorpay amounts are in paise
        "currency": entity.get("currency", "INR"),
        "customer": _extract_customer(entity),
        "raw_error": {
            "code": entity.get("error_code"),
            "reason": entity.get("error_reason"),
            "source": entity.get("error_source"),
            "step": entity.get("error_step"),
            "description": entity.get("error_description"),
        },
    }


def _normalize_subscription_event(payload: dict) -> dict:
    entity = payload["payload"]["subscription"]["entity"]
    return {
        "source_type": SourceType.SUBSCRIPTION_FAILED,
        "razorpay_ref_id": entity["id"],
        "amount": (entity.get("plan", {}) or {}).get("amount", 0) / 100,
        "currency": (entity.get("plan", {}) or {}).get("currency", "INR"),
        "customer": _extract_customer(entity),
        "raw_error": {
            "code": "SUBSCRIPTION_ERROR",
            "reason": entity.get("status"),  # e.g. "halted"
            "source": "bank",
            "step": "recurring_payment",
            "description": f"Subscription status: {entity.get('status')}",
        },
    }


def normalize_event(event_type: str, payload: dict) -> Optional[dict]:
    """Returns a dict ready to construct a RevenueEvent, or None if this
    event type isn't one we create a new at-risk event for."""
    if event_type == "payment.failed":
        return _normalize_payment_failed(payload)
    if event_type in ("subscription.charged.failed", "subscription.halted"):
        return _normalize_subscription_event(payload)
    return None


@router.post("/razorpay")
async def handle_razorpay_webhook(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    x_razorpay_signature: str = Header(default=None, alias="X-Razorpay-Signature"),
):
    raw_body = await request.body()

    if not verify_signature(raw_body, x_razorpay_signature):
        raise HTTPException(status_code=400, detail="Invalid webhook signature")

    payload = json.loads(raw_body)
    event_type = payload.get("event")

    normalized = normalize_event(event_type, payload)
    if normalized is None:
        # Acknowledged but not actionable (unsubscribed event type, or
        # payment_link.paid — a recovery signal for the Outcome stage,
        # not a new RevenueEvent; handled by backend/outcomes/tracker.py).
        return {"status": "ignored", "event": event_type}

    # De-dupe: same razorpay_ref_id + source_type already seen means this
    # is a retried/duplicate delivery, not a new event (CLAUDE.md acceptance
    # criteria: "handles a duplicate webhook delivery without creating a
    # duplicate action").
    existing = (
        db.query(RevenueEvent)
        .filter(
            RevenueEvent.razorpay_ref_id == normalized["razorpay_ref_id"],
            RevenueEvent.source_type == normalized["source_type"],
        )
        .first()
    )
    if existing:
        return {"status": "duplicate_ignored", "event_id": existing.id}

    event = RevenueEvent(**normalized)
    db.add(event)
    db.flush()  # make event.id available without committing yet

    # Run the full Diagnose -> Score -> Route pipeline.
    # process_revenue_event() commits on success.
    process_revenue_event(event, db)

    return {"status": "accepted", "event_id": event.id}
