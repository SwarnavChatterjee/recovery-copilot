"""
Recovery Copilot — Data Models
Razorpay AI Buildathon — Track 03: AI Revenue Recovery

Implements the schema defined in CLAUDE.md §4 exactly. If a field needs to
change, update CLAUDE.md and docs/architecture.md together — they must
never drift apart.

SQLite for dev, Postgres-compatible types only, so upgrading later is a
non-event (per CLAUDE.md §6).
"""

import enum
import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Integer,
    JSON,
    String,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def gen_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class Base(DeclarativeBase):
    pass


# ---------------------------------------------------------------------------
# Enums — match CLAUDE.md §4 / architecture.md §4 exactly
# ---------------------------------------------------------------------------

class SourceType(str, enum.Enum):
    PAYMENT_FAILED = "payment_failed"
    CHECKOUT_ABANDONED = "checkout_abandoned"
    SUBSCRIPTION_FAILED = "subscription_failed"
    RECEIVABLE_OVERDUE = "receivable_overdue"


class DiagnosisMethod(str, enum.Enum):
    RULE = "rule"
    LLM = "llm"


class ActionType(str, enum.Enum):
    RETRY_MANDATE = "retry_mandate"
    SEND_REMINDER = "send_reminder"
    OFFER_ALT_PAYMENT = "offer_alt_payment"
    CALL_CUSTOMER = "call_customer"      # voice call — last automated step before human escalation
    ESCALATE_HUMAN = "escalate_human"
    STOP = "stop"


class Channel(str, enum.Enum):
    WHATSAPP = "whatsapp"
    EMAIL = "email"
    VOICE = "voice"
    NONE = "none"


class ActionStatus(str, enum.Enum):
    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"
    RESPONDED = "responded"


class OutcomeResult(str, enum.Enum):
    RECOVERED = "recovered"
    PROMISED = "promised"
    IGNORED = "ignored"
    OPTED_OUT = "opted_out"
    FAILED = "failed"


# ---------------------------------------------------------------------------
# RevenueEvent — the Detect stage's output, and the anchor for everything
# downstream. `customer` and `raw_error` are stored as JSON: their shape is
# fixed by generate_dataset.py / the webhook normalizer, not by the DB.
# ---------------------------------------------------------------------------

class RevenueEvent(Base):
    __tablename__ = "revenue_events"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: gen_id("evt"))
    source_type: Mapped[SourceType] = mapped_column(Enum(SourceType), nullable=False)
    razorpay_ref_id: Mapped[str] = mapped_column(String, nullable=False)
    amount: Mapped[float] = mapped_column(Float, nullable=False)
    currency: Mapped[str] = mapped_column(String, default="INR", nullable=False)

    # {id, name, phone, email, segment, geography, contact_channels}
    customer: Mapped[dict] = mapped_column(JSON, nullable=False)

    # {code, reason, source, step, description} | None
    raw_error: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)

    diagnosed_cause: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    diagnosis_method: Mapped[Optional[DiagnosisMethod]] = mapped_column(Enum(DiagnosisMethod), nullable=True)
    diagnosis_confidence: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    severity_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)

    # bookkeeping for the deliberate noise in the synthetic dataset —
    # not part of the graded schema, but needed so we never silently drop
    # duplicate/redemption cases (CLAUDE.md §2.6 — honesty over cherry-picking)
    is_duplicate_of: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    actions: Mapped[list["RecoveryAction"]] = relationship(back_populates="event")
    audit_entries: Mapped[list["AuditLogEntry"]] = relationship(back_populates="event")


# ---------------------------------------------------------------------------
# RecoveryAction — the Decide/Act stage's output. One row per attempted
# action. guardrail_checks lives here (not just on the audit log) so the
# dashboard can render "why this action fired or didn't" without a join.
# ---------------------------------------------------------------------------

class RecoveryAction(Base):
    __tablename__ = "recovery_actions"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: gen_id("act"))
    event_id: Mapped[str] = mapped_column(ForeignKey("revenue_events.id"), nullable=False)

    action_type: Mapped[ActionType] = mapped_column(Enum(ActionType), nullable=False)
    channel: Mapped[Channel] = mapped_column(Enum(Channel), default=Channel.NONE, nullable=False)

    attempt_number: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    policy_rule_applied: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    reasoning_text: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    gated_by_human: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # {caps_ok, cooloff_ok, optout_checked} — written BEFORE the action
    # fires, per CLAUDE.md §3 ("Executor + Audit Logger" ordering)
    guardrail_checks: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    executed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    status: Mapped[ActionStatus] = mapped_column(Enum(ActionStatus), default=ActionStatus.PENDING, nullable=False)

    event: Mapped["RevenueEvent"] = relationship(back_populates="actions")
    outcomes: Mapped[list["Outcome"]] = relationship(back_populates="action")
    audit_entries: Mapped[list["AuditLogEntry"]] = relationship(back_populates="action")


# ---------------------------------------------------------------------------
# Outcome — the Outcome Tracking stage. Powers both the summary dashboard
# (recovery rate %) and the Promise-to-Pay differentiator.
# ---------------------------------------------------------------------------

class Outcome(Base):
    __tablename__ = "outcomes"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: gen_id("out"))
    action_id: Mapped[str] = mapped_column(ForeignKey("recovery_actions.id"), nullable=False)
    event_id: Mapped[str] = mapped_column(ForeignKey("revenue_events.id"), nullable=False)

    result: Mapped[OutcomeResult] = mapped_column(Enum(OutcomeResult), nullable=False)
    amount_recovered: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    promise_date: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    promise_kept: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)

    recorded_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)

    action: Mapped["RecoveryAction"] = relationship(back_populates="outcomes")


# ---------------------------------------------------------------------------
# AuditLogEntry — the "why," required on every action per CLAUDE.md §2.5.
# action_id is nullable to allow logging pure detection/diagnosis events
# (e.g. "diagnosis fell through to LLM") that don't yet have an action.
# ---------------------------------------------------------------------------

class AuditLogEntry(Base):
    __tablename__ = "audit_log_entries"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: gen_id("log"))
    event_id: Mapped[str] = mapped_column(ForeignKey("revenue_events.id"), nullable=False)
    action_id: Mapped[Optional[str]] = mapped_column(ForeignKey("recovery_actions.id"), nullable=True)

    timestamp: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    decision_summary: Mapped[str] = mapped_column(String, nullable=False)

    # {caps_ok, cooloff_ok, optout_checked}
    guardrail_checks: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    event: Mapped["RevenueEvent"] = relationship(back_populates="audit_entries")
    action: Mapped[Optional["RecoveryAction"]] = relationship(back_populates="audit_entries")