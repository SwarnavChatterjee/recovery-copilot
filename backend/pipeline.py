"""
Recovery Copilot — Diagnose → Score → Route Pipeline
Razorpay AI Buildathon — Track 03: AI Revenue Recovery

The single function that chains every stage built so far.
Extracted from main.py into its own module to avoid a circular import:
  main.py imports webhooks/razorpay.py (as a FastAPI router)
  webhooks/razorpay.py must call process_revenue_event()
  → if that function lived in main.py, webhooks would import main,
    which imports webhooks → cycle.

By living here instead, both main.py and razorpay.py can import
process_revenue_event without either knowing about the other.

KNOWN GAPS (flagged, not hidden):
  - customer_opted_out is hardcoded to False — no opt-out table exists yet.
  - last_reply_sentiment_negative is hardcoded to False — no reply-sentiment
    tracking exists yet. Until these are built, guardrails can never actually
    block on either condition.
  - now_ist uses UTC as a placeholder — no IST conversion is done yet.
    The no-contact-hours guardrail (22:00-08:00 IST) will therefore fire on
    UTC times, which is a ~5.5 hour offset from correct behaviour.
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from backend.diagnosis.llm_fallback import diagnose_with_llm
from backend.diagnosis.rules import diagnose as rules_diagnose
from backend.models import (
    ActionStatus,
    AuditLogEntry,
    DiagnosisMethod,
    RecoveryAction,
    RevenueEvent,
)
from backend.router.router import route_event
from backend.severity.evaluator import compute_severity

logger = logging.getLogger(__name__)


def process_revenue_event(
    event: RevenueEvent,
    db: Session,
) -> tuple[RecoveryAction, AuditLogEntry]:
    """
    Runs the full Diagnose -> Score -> Route pipeline on an already-created
    (and db.add()'d) RevenueEvent, then commits.

    Idempotent-ish: safe to call again on an already-diagnosed event — it
    will re-diagnose and re-route. Avoiding re-processing is the caller's
    responsibility (e.g. check event.diagnosed_cause is None first if
    idempotency is needed — the webhook handler already de-dupes on
    razorpay_ref_id so in practice this runs once per real event).

    Args:
        event: RevenueEvent already added to the session (db.add called,
               db.flush or db.commit not required before this).
        db:    Live session. This function commits on success.

    Returns:
        (RecoveryAction, AuditLogEntry) — both written and committed.

    Raises:
        Nothing — all channel errors are caught inside route_event().
        DB errors propagate to the caller (webhook handler / poller).
    """
    # ------------------------------------------------------------------
    # Stage 1: Diagnose — rules first, LLM only when rules return None
    # ------------------------------------------------------------------
    cause, confidence = rules_diagnose(event.source_type, event.raw_error)
    method: Optional[DiagnosisMethod] = DiagnosisMethod.RULE if cause else None

    if cause is None:
        cause, confidence, _reasoning = diagnose_with_llm(
            source_type=event.source_type,
            raw_error=event.raw_error,
            amount=event.amount,
            attempt_number=_current_attempt_number(event, db),
        )
        if cause is not None:
            method = DiagnosisMethod.LLM

    event.diagnosed_cause = cause
    event.diagnosis_method = method
    event.diagnosis_confidence = confidence

    # ------------------------------------------------------------------
    # Stage 2: Severity score
    # ------------------------------------------------------------------
    event.severity_score = compute_severity(
        amount=event.amount,
        source_type=event.source_type,
        diagnosed_cause=cause,
        diagnosis_confidence=confidence,
    )
    db.flush()  # persist diagnosis + score before routing

    # ------------------------------------------------------------------
    # Stage 3: Guardrail context (queried from DB, not passed in)
    # ------------------------------------------------------------------
    customer_id = (event.customer or {}).get("id")
    contacts_this_week = _count_contacts_this_week(db, customer_id) if customer_id else 0
    failed_attempts = _count_failed_attempts(db, event.id)
    hours_since_last = _hours_since_last_action(db, event.id)

    # ------------------------------------------------------------------
    # Stage 4: Route (Decide + Act + Log)
    # ------------------------------------------------------------------
    action, audit = route_event(
        event,
        db,
        contacts_this_week=contacts_this_week,
        customer_opted_out=False,              # TODO: no opt-out table yet
        last_reply_sentiment_negative=False,   # TODO: no reply tracking yet
        hours_since_last_cooloff=hours_since_last,
        failed_attempts_so_far=failed_attempts,
        now_ist=datetime.now(timezone.utc),    # TODO: convert to IST properly
    )
    db.commit()
    return action, audit


# ---------------------------------------------------------------------------
# Private helpers — query helpers for guardrail context
# ---------------------------------------------------------------------------

def _current_attempt_number(event: RevenueEvent, db: Session) -> int:
    """Count of existing RecoveryActions on this event (gives the LLM context)."""
    count = (
        db.query(func.count(RecoveryAction.id))
        .filter(RecoveryAction.event_id == event.id)
        .scalar()
    )
    return (count or 0) + 1


def _count_contacts_this_week(db: Session, customer_id: str) -> int:
    """
    Counts SENT actions in the last 7 days across all events for this customer.
    Uses JSON column traversal — works on SQLite and Postgres (SQLAlchemy 2.x).
    """
    one_week_ago = datetime.utcnow() - timedelta(days=7)
    return (
        db.query(func.count(RecoveryAction.id))
        .join(RevenueEvent, RecoveryAction.event_id == RevenueEvent.id)
        .filter(
            RevenueEvent.customer["id"].as_string() == customer_id,
            RecoveryAction.executed_at >= one_week_ago,
            RecoveryAction.status == ActionStatus.SENT,
        )
        .scalar()
    ) or 0


def _count_failed_attempts(db: Session, event_id: str) -> int:
    """Count of FAILED RecoveryActions on this specific event."""
    return (
        db.query(func.count(RecoveryAction.id))
        .filter(
            RecoveryAction.event_id == event_id,
            RecoveryAction.status == ActionStatus.FAILED,
        )
        .scalar()
    ) or 0


def _hours_since_last_action(db: Session, event_id: str) -> Optional[float]:
    """
    Hours since the most recent executed RecoveryAction on this event.
    Returns None if no action has been executed yet (first attempt).
    """
    last = (
        db.query(RecoveryAction)
        .filter(
            RecoveryAction.event_id == event_id,
            RecoveryAction.executed_at.isnot(None),
        )
        .order_by(RecoveryAction.executed_at.desc())
        .first()
    )
    if last is None or last.executed_at is None:
        return None
    delta = datetime.utcnow() - last.executed_at
    return delta.total_seconds() / 3600.0
