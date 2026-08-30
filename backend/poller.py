"""
Recovery Copilot — Time-Window Poller
Razorpay AI Buildathon — Track 03: AI Revenue Recovery

Detects the two source_types that DON'T arrive via webhook, per
architecture.md §3.2:
  - checkout_abandoned: order created, never paid, past a time threshold.
  - receivable_overdue: payment link created, still unpaid, past due.

Razorpay's list APIs (order.all, payment_link.all) don't support
server-side status filtering — only count/skip/from/to — so this fetches
a recent batch and filters client-side. For a hackathon-scale demo this
is fine; a production version would paginate properly and/or track a
cursor instead of re-scanning a fixed window every cycle.

SIMPLIFICATION, flagged not hidden: Razorpay Payment Links have no
distinct "due date" field separate from expire_by. "Overdue" here means
"status == created (unpaid) AND now > expire_by". This is a reasonable
proxy for a B2B due date but isn't the same concept — if you later track
due dates yourself (e.g. in `notes`), swap the logic here to use that
field instead.

KNOWN LIMIT: client.order.all({"count": 100}) only grabs the most recent
100 orders. On a high-volume account, older abandoned orders can fall off
the window. Fine for a demo; a production version needs from/to pagination
or a cursor.

Runs as a background asyncio task started from main.py's lifespan, not a
separate cron process.
"""

import logging
import os
from datetime import datetime, timezone
from typing import Optional

import razorpay
from sqlalchemy.orm import Session

from backend.diagnosis.rules import CHECKOUT_ABANDONMENT_THRESHOLD_MINUTES
from backend.models import RevenueEvent, SourceType
from backend.pipeline import process_revenue_event

logger = logging.getLogger(__name__)

RAZORPAY_KEY_ID = os.environ.get("RAZORPAY_KEY_ID")
RAZORPAY_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET")
POLL_INTERVAL_SECONDS = int(os.environ.get("POLL_INTERVAL_SECONDS", "300"))  # 5 min default

# Heuristic: only treat payment links above this amount as B2B receivables.
# Razorpay has no native way to distinguish a B2B receivable from any other
# unpaid payment link — this threshold is a proxy, not a guarantee.
# Adjust or remove if it's wrong for your actual data distribution.
RECEIVABLE_MIN_AMOUNT_INR = 5_000.0


def _get_client() -> Optional[razorpay.Client]:
    if not (RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET):
        logger.warning("Poller: Razorpay credentials not configured — skipping this cycle.")
        return None
    return razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))


def _already_tracked(db: Session, ref_id: str, source_type: SourceType) -> bool:
    """True if we already have a RevenueEvent for this ref_id + source_type."""
    return (
        db.query(RevenueEvent.id)
        .filter(
            RevenueEvent.razorpay_ref_id == ref_id,
            RevenueEvent.source_type == source_type,
        )
        .first()
        is not None
    )


def _extract_customer_from_notes(notes) -> dict:
    """
    Orders/Payment Links carry limited customer info unless a Customer
    object was explicitly attached at creation. Best-effort extraction
    from `notes`, matching the shape used in webhooks/razorpay.py.

    Real deployments should attach a customer_id at order/link creation
    time rather than relying on notes.
    """
    notes = notes or {}
    return {
        "id": notes.get("customer_id", "unknown"),
        "name": notes.get("customer_name"),
        "phone": notes.get("customer_phone"),
        "email": notes.get("customer_email"),
        "segment": None,
        "geography": None,
        "contact_channels": (
            "email_only" if notes.get("customer_email") and not notes.get("customer_phone")
            else "whatsapp+email"
        ),
    }


def _customer_from_link(link: dict) -> dict:
    """Extracts customer from a Payment Link's `customer` object if present."""
    c = link.get("customer") or {}
    return {
        "id": c.get("id") or c.get("contact", "unknown"),
        "name": c.get("name"),
        "phone": c.get("contact"),
        "email": c.get("email"),
        "segment": None,
        "geography": None,
        "contact_channels": "whatsapp+email",
    }


# ---------------------------------------------------------------------------
# checkout_abandoned
# ---------------------------------------------------------------------------

def poll_checkout_abandoned(db: Session, client: razorpay.Client) -> int:
    """
    Fetches recent orders and flags any that are:
      - status == "created" (never paid)
      - created more than CHECKOUT_ABANDONMENT_THRESHOLD_MINUTES ago

    Returns count of new RevenueEvents created this cycle.
    """
    try:
        orders = client.order.all({"count": 100})
    except Exception as exc:  # noqa: BLE001
        logger.warning("Poller: failed to fetch orders: %s", exc)
        return 0

    now = datetime.now(timezone.utc)
    created_count = 0

    for order in orders.get("items", []):
        if order.get("status") != "created":
            continue

        created_ts = order.get("created_at")
        if not created_ts:
            continue

        created_at = datetime.fromtimestamp(created_ts, tz=timezone.utc)
        minutes_since_creation = (now - created_at).total_seconds() / 60.0

        if minutes_since_creation < CHECKOUT_ABANDONMENT_THRESHOLD_MINUTES:
            continue  # still in progress, not abandoned yet

        if _already_tracked(db, order["id"], SourceType.CHECKOUT_ABANDONED):
            continue

        event = RevenueEvent(
            source_type=SourceType.CHECKOUT_ABANDONED,
            razorpay_ref_id=order["id"],
            amount=order.get("amount", 0) / 100,
            currency=order.get("currency", "INR"),
            customer=_extract_customer_from_notes(order.get("notes")),
            raw_error={"minutes_since_creation": int(minutes_since_creation)},
        )
        db.add(event)
        db.flush()  # get event.id before pipeline runs
        # process_revenue_event commits internally; safe to call here
        process_revenue_event(event, db)
        created_count += 1
        logger.info(
            "Poller: checkout_abandoned event created for order %s "
            "(%.0f min since creation)",
            order["id"], minutes_since_creation,
        )

    return created_count


# ---------------------------------------------------------------------------
# receivable_overdue
# ---------------------------------------------------------------------------

def poll_receivable_overdue(db: Session, client: razorpay.Client) -> int:
    """
    Fetches recent payment links and flags any that are:
      - status == "created" (still unpaid)
      - expire_by is set and now > expire_by   (our proxy for "due date passed")
      - amount >= RECEIVABLE_MIN_AMOUNT_INR     (heuristic B2B filter)

    Returns count of new RevenueEvents created this cycle.
    """
    try:
        links = client.payment_link.all({"count": 100})
    except Exception as exc:  # noqa: BLE001
        logger.warning("Poller: failed to fetch payment links: %s", exc)
        return 0

    now = datetime.now(timezone.utc)
    created_count = 0

    for link in links.get("items", []):
        if link.get("status") != "created":  # "created" = still unpaid in Razorpay's schema
            continue

        expire_by = link.get("expire_by")
        if not expire_by:
            continue  # no expiry → can't define "overdue"; skip rather than guess

        expiry_dt = datetime.fromtimestamp(expire_by, tz=timezone.utc)
        if now <= expiry_dt:
            continue  # not yet overdue

        amount = link.get("amount", 0) / 100
        if amount < RECEIVABLE_MIN_AMOUNT_INR:
            continue  # too small to treat as a B2B receivable (heuristic)

        if _already_tracked(db, link["id"], SourceType.RECEIVABLE_OVERDUE):
            continue

        days_overdue = int((now - expiry_dt).total_seconds() / 86400)
        customer = (
            _customer_from_link(link) if link.get("customer")
            else _extract_customer_from_notes(link.get("notes"))
        )

        event = RevenueEvent(
            source_type=SourceType.RECEIVABLE_OVERDUE,
            razorpay_ref_id=link["id"],
            amount=amount,
            currency=link.get("currency", "INR"),
            customer=customer,
            raw_error={"days_overdue": days_overdue},
        )
        db.add(event)
        db.flush()
        process_revenue_event(event, db)
        created_count += 1
        logger.info(
            "Poller: receivable_overdue event created for link %s "
            "(%d days overdue, Rs.%.0f)",
            link["id"], days_overdue, amount,
        )

    return created_count


# ---------------------------------------------------------------------------
# Public entry point — called once per background loop tick
# ---------------------------------------------------------------------------

def run_poll_cycle(db: Session) -> dict:
    """
    Runs both pollers and returns a summary dict. The trailing db.commit()
    is a safe no-op: process_revenue_event() already commits for each event,
    so this only matters if both pollers created zero events (nothing pending).
    """
    client = _get_client()
    if client is None:
        return {
            "checkout_abandoned": 0,
            "receivable_overdue": 0,
            "error": "credentials_not_configured",
        }

    n_checkout = poll_checkout_abandoned(db, client)
    n_receivable = poll_receivable_overdue(db, client)
    db.commit()  # safe no-op if process_revenue_event already committed

    if n_checkout or n_receivable:
        logger.info(
            "Poll cycle complete: %d checkout_abandoned, %d receivable_overdue.",
            n_checkout, n_receivable,
        )

    return {"checkout_abandoned": n_checkout, "receivable_overdue": n_receivable}
