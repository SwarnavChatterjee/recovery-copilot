"""
Recovery Copilot — Severity Evaluator
Razorpay AI Buildathon — Track 03: AI Revenue Recovery

Computes a severity_score (0.0-1.0) for a RevenueEvent BEFORE the router
dispatches it. The score drives two decisions in the router:

  score >= THRESHOLD_HARD_ESCALATE  -> skip all automated channels, go
                                       straight to human escalation regardless
                                       of what the policy table says.
  score >= THRESHOLD_VOICE          -> if the policy allows a reminder,
                                       upgrade the channel to voice before
                                       email/WhatsApp.

Design constraints:
  - Pure function: takes primitive inputs, returns a float. No DB access,
    no LLM calls, no side effects.
  - Deterministic: same inputs always produce the same score — the router
    can log it and re-derive it from the stored event fields at any time.
  - Not LLM-adjustable: weights live in plain constants here. To change
    them, edit this file; a comment in the router points here explicitly.
  - Caller is responsible for writing the result to
    RevenueEvent.severity_score before invoking the router.
"""

from backend.models import SourceType

# ---------------------------------------------------------------------------
# Thresholds — used by the router to gate channel upgrades / hard escalation.
# Defined here (not in the router) so they live next to the weights that
# produce them and can be tuned together without touching router logic.
# ---------------------------------------------------------------------------

THRESHOLD_HARD_ESCALATE: float = 0.80   # score >= this -> human queue, no automation
THRESHOLD_VOICE: float = 0.60           # score >= this -> upgrade channel to voice

# ---------------------------------------------------------------------------
# Component weights — must sum to 1.0.  Checked by the module-level assert
# below so a future edit that breaks the invariant fails loudly at import
# rather than silently producing out-of-range scores.
# ---------------------------------------------------------------------------

_W_AMOUNT     = 0.40   # raw financial exposure is the strongest signal
_W_SOURCE     = 0.20   # source type proxy: subscriptions > one-off payments
_W_CAUSE      = 0.25   # cause urgency: overdue/funds > network/cancelled
_W_CONFIDENCE = 0.15   # low-confidence diagnosis -> more caution -> higher severity

assert abs(_W_AMOUNT + _W_SOURCE + _W_CAUSE + _W_CONFIDENCE - 1.0) < 1e-9, (
    "Severity weight components must sum to 1.0"
)

# ---------------------------------------------------------------------------
# Sub-scores for categorical inputs — each produces a value in [0.0, 1.0].
# ---------------------------------------------------------------------------

# Amount brackets (INR). Above the last threshold is clamped to 1.0.
_AMOUNT_BRACKETS = [
    (0,        0.10),  # < Rs.500
    (500,      0.25),
    (2_000,    0.45),
    (10_000,   0.65),
    (50_000,   0.85),
    (200_000,  1.00),  # >= Rs.2 lakh
]

_SOURCE_SCORES = {
    SourceType.RECEIVABLE_OVERDUE:   1.00,   # explicit contractual obligation
    SourceType.SUBSCRIPTION_FAILED:  0.75,   # recurring revenue at risk
    SourceType.PAYMENT_FAILED:       0.55,   # one-off transaction
    SourceType.CHECKOUT_ABANDONED:   0.30,   # intent only, no commitment yet
}

_CAUSE_SCORES = {
    "receivable_overdue":   1.00,  # already past due
    "insufficient_funds":   0.80,  # real barrier to payment
    "issuer_decline":       0.70,  # bank-side block, needs intervention
    "mandate_failure":      0.70,  # subscription at risk
    "card_expired":         0.60,  # fixable but needs customer action
    "auth_failure":         0.55,  # may be transient
    "network_timeout":      0.40,  # transient infra; auto-retry likely fine
    "checkout_abandonment": 0.30,  # may just be browsing
    "customer_cancelled":   0.10,  # deliberate, low urgency to re-engage
    # unresolved / None -> 0.50 — unknown is mid-severity, not zero
}
_CAUSE_DEFAULT = 0.50


def _amount_score(amount: float) -> float:
    """Maps INR amount to [0.0, 1.0] via step brackets."""
    score = _AMOUNT_BRACKETS[0][1]
    for threshold, bracket_score in _AMOUNT_BRACKETS:
        if amount >= threshold:
            score = bracket_score
        else:
            break
    return score


def _source_score(source_type: SourceType) -> float:
    return _SOURCE_SCORES.get(source_type, 0.50)


def _cause_score(diagnosed_cause) -> float:
    """diagnosed_cause may be None (unresolved)."""
    if diagnosed_cause is None:
        return _CAUSE_DEFAULT
    return _CAUSE_SCORES.get(diagnosed_cause, _CAUSE_DEFAULT)


def _confidence_score(diagnosis_confidence) -> float:
    """
    Low confidence -> we're less certain about the cause -> treat as higher
    severity (err on the side of caution).
    Maps confidence in [0.0, 1.0] -> severity contribution in [0.0, 1.0].
    confidence=None (unresolved) -> 0.70 (elevated but not maximum).
    """
    if diagnosis_confidence is None:
        return 0.70
    return 1.0 - diagnosis_confidence  # invert: low confidence -> high severity


def compute_severity(
    *,
    amount: float,
    source_type: SourceType,
    diagnosed_cause,        # Optional[str]
    diagnosis_confidence,   # Optional[float]
) -> float:
    """
    Returns a severity_score in [0.0, 1.0].  Higher = more severe = higher
    urgency to recover.

    All inputs come directly from RevenueEvent columns — the caller should
    pass them in without transformation so the score is fully reproducible
    from the stored row.

    Args:
        amount:               RevenueEvent.amount (INR float)
        source_type:          RevenueEvent.source_type (SourceType enum)
        diagnosed_cause:      RevenueEvent.diagnosed_cause (str | None)
        diagnosis_confidence: RevenueEvent.diagnosis_confidence (float | None)

    Returns:
        float in [0.0, 1.0], rounded to 4 decimal places.
    """
    s_amount     = _amount_score(amount)
    s_source     = _source_score(source_type)
    s_cause      = _cause_score(diagnosed_cause)
    s_confidence = _confidence_score(diagnosis_confidence)

    raw = (
        _W_AMOUNT       * s_amount
        + _W_SOURCE     * s_source
        + _W_CAUSE      * s_cause
        + _W_CONFIDENCE * s_confidence
    )

    # Clamp to [0.0, 1.0] as a safety net (floating-point paranoia)
    return round(min(1.0, max(0.0, raw)), 4)
