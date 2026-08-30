"""
Recovery Copilot — Rule-Based Diagnosis Engine
Razorpay AI Buildathon — Track 03: AI Revenue Recovery

This is the FIRST stop for every event's diagnosis (CLAUDE.md §2.3 —
"rules before LLM, always"). Only when diagnose() returns cause=None does
the caller fall through to diagnosis/llm_fallback.py.

Mirrors the exact (code, reason) -> cause mapping used to LABEL the
synthetic dataset (data/generate_dataset.py's PAYMENT_ERRORS list), so
rule-based diagnosis on synthetic data should hit ~90% resolution with
the remaining ~10% correctly falling through to the LLM — matching
CLAUDE.md §10's acceptance criteria exactly.

This file NEVER calls an LLM and NEVER decides what action to take —
it only maps (error signal) -> (cause, confidence) or (None, None).
"""

from typing import Optional

from backend.models import SourceType

# ---------------------------------------------------------------------------
# payment_failed — keyed on (code, reason) from Razorpay's real error
# taxonomy. Matches architecture.md §3.4 and generate_dataset.py exactly.
# The two entries deliberately absent here (GATEWAY_ERROR/payment_failed,
# SERVER_ERROR/internal_error) are the ones the dataset generator marks
# ambiguous on purpose — falling through is correct, not a bug.
# ---------------------------------------------------------------------------
PAYMENT_ERROR_RULES = {
    ("BAD_REQUEST_ERROR", "insufficient_funds"): ("insufficient_funds", 0.95),
    ("GATEWAY_ERROR", "payment_declined"): ("issuer_decline", 0.90),
    ("BAD_REQUEST_ERROR", "invalid_otp"): ("auth_failure", 0.90),
    ("GATEWAY_ERROR", "expired_card"): ("card_expired", 0.95),
    ("GATEWAY_ERROR", "gateway_timeout"): ("network_timeout", 0.85),
    ("SERVER_ERROR", "bank_server_down"): ("network_timeout", 0.85),
    ("BAD_REQUEST_ERROR", "payment_cancelled"): ("customer_cancelled", 0.90),
}

# ---------------------------------------------------------------------------
# subscription_failed — keyed on subscription_state, NOT on reason string
# alone, because generate_dataset.py uses the same reason ("mandate_paused")
# for both "halted" (a real failure) and "pending" (not yet a failure at
# all) — state is the only reliable signal here.
# ---------------------------------------------------------------------------
SUBSCRIPTION_STATE_RULES = {
    "charged.failed": ("mandate_failure", 0.90),
    "halted": ("mandate_failure", 0.85),
    # "pending" intentionally omitted — not a diagnosable failure yet,
    # falls through as ambiguous/none rather than being force-labeled.
}

# checkout_abandoned — deterministic time-window rule, not error-code based
CHECKOUT_ABANDONMENT_THRESHOLD_MINUTES = 30

# receivable_overdue — always deterministic; the event only exists because
# a payment link is unpaid past due date, so there's no ambiguity to resolve
RECEIVABLE_OVERDUE_CONFIDENCE = 1.0


def diagnose(source_type: SourceType, raw_error: Optional[dict]) -> tuple[Optional[str], Optional[float]]:
    """
    Attempt rule-based diagnosis. Returns (cause, confidence) on success,
    or (None, None) when the rules engine can't confidently resolve it —
    the caller must then route to diagnosis/llm_fallback.py.

    `raw_error` carries the standard {code, reason, source, step,
    description} shape for payment/subscription events, PLUS any extra
    context fields the detect stage stuffed in (subscription_state,
    minutes_since_creation, days_overdue) since those aren't first-class
    columns on RevenueEvent.
    """
    if source_type == SourceType.PAYMENT_FAILED:
        return _diagnose_payment_failed(raw_error)

    if source_type == SourceType.SUBSCRIPTION_FAILED:
        return _diagnose_subscription_failed(raw_error)

    if source_type == SourceType.CHECKOUT_ABANDONED:
        return _diagnose_checkout_abandoned(raw_error)

    if source_type == SourceType.RECEIVABLE_OVERDUE:
        return "receivable_overdue", RECEIVABLE_OVERDUE_CONFIDENCE

    return None, None


def _diagnose_payment_failed(raw_error: Optional[dict]) -> tuple[Optional[str], Optional[float]]:
    if not raw_error:
        return None, None
    key = (raw_error.get("code"), raw_error.get("reason"))
    result = PAYMENT_ERROR_RULES.get(key)
    if result is None:
        return None, None
    return result


def _diagnose_subscription_failed(raw_error: Optional[dict]) -> tuple[Optional[str], Optional[float]]:
    if not raw_error:
        return None, None
    state = raw_error.get("subscription_state")
    result = SUBSCRIPTION_STATE_RULES.get(state)
    if result is None:
        return None, None
    return result


def _diagnose_checkout_abandoned(raw_error: Optional[dict]) -> tuple[Optional[str], Optional[float]]:
    # checkout_abandoned events have raw_error=None on the payment side,
    # but carry minutes_since_creation as context (see module docstring).
    minutes = (raw_error or {}).get("minutes_since_creation")
    if minutes is None:
        return None, None
    if minutes >= CHECKOUT_ABANDONMENT_THRESHOLD_MINUTES:
        return "checkout_abandonment", 1.0
    # Below the threshold, it's not abandonment yet — genuinely not
    # diagnosable as a failure at all, so we return None rather than
    # guessing. The caller should typically not even invoke diagnosis
    # this early, but this keeps the function honest if it's called anyway.
    return None, None
