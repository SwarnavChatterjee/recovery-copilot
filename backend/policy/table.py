"""
Recovery Copilot — Policy Table & Guardrail Checker
Razorpay AI Buildathon — Track 03: AI Revenue Recovery

This is the DECIDE stage's guardrail core (CLAUDE.md §5, architecture.md
§5). POLICY and GUARDRAILS are plain dicts, not LLM-adjustable, not
config-file-adjustable at runtime — extend this file by editing the
table, never by adding a conditional bypass in the executor (CLAUDE.md
§11: "don't add a 'skip guardrails for demo' flag anywhere in executable
code paths").

Every action must pass check_guardrails() before executing. The result
is written to both RecoveryAction.guardrail_checks and
AuditLogEntry.guardrail_checks BEFORE the action fires (CLAUDE.md §3).
"""

from dataclasses import dataclass, field
from datetime import datetime, time
from typing import List, Optional

# ---------------------------------------------------------------------------
# POLICY — diagnosed cause -> default action, channel, timing/retry caps.
# Keys MUST match diagnosis/rules.py's cause strings and
# diagnosis/llm_fallback.py's KNOWN_CAUSES exactly (minus "unresolved",
# which never reaches this table — it goes straight to the exception list).
# Matches architecture.md §5 exactly, with auth_failure and
# customer_cancelled added since rules.py diagnoses those but the original
# architecture.md policy table predates that addition — flagging here so
# it doesn't silently drift from the doc.
# ---------------------------------------------------------------------------

POLICY = {
    "insufficient_funds": {
        "action": "send_reminder",
        "channel": "whatsapp",
        "delay_hrs": 24,
        "max_retries": 1,
    },
    "card_expired": {
        "action": "offer_alt_payment",
        "channel": "email",
        "delay_hrs": 1,
        "max_retries": 1,
    },
    "issuer_decline": {
        "action": "retry_mandate",
        "channel": "none",
        "max_retries": 2,
        "cooloff_hrs": 48,
    },
    "auth_failure": {
        "action": "send_reminder",
        "channel": "whatsapp",
        "delay_hrs": 2,
        "max_retries": 1,
    },
    "network_timeout": {
        "action": "retry_mandate",
        "channel": "none",
        "max_retries": 2,
        "cooloff_hrs": 6,
    },
    "customer_cancelled": {
        "action": "stop",
        "channel": "none",
        "max_retries": 0,
    },
    "mandate_failure": {
        "action": "retry_mandate",
        "channel": "none",
        "max_retries": 3,
        "cooloff_hrs": 24,
    },
    "checkout_abandonment": {
        "action": "send_reminder",
        "channel": "whatsapp",
        "delay_hrs": 2,
        "max_retries": 1,
    },
    "receivable_overdue": {
        "action": "escalate_sequence",
        "channel": "email",
        "steps": ["email_gentle", "whatsapp_firm", "call_customer", "human_escalate"],
        "max_retries": 4,
    },
}

# Any diagnosed_cause not in POLICY (including None / "unresolved") routes
# here — tries one voice call first, then escalates to human if it doesn't
# land. Never a silent skip.
FALLBACK_POLICY = {
    "action": "call_customer",
    "channel": "voice",
    "then_escalate_to": "escalate_human",
    "max_retries": 1,
}


# ---------------------------------------------------------------------------
# GUARDRAILS — hard-coded constants, matches CLAUDE.md §5 exactly.
# ---------------------------------------------------------------------------

GUARDRAILS = {
    "max_contacts_per_customer_per_week": 3,
    "stop_on_optout": True,
    "stop_on_negative_sentiment_reply": True,
    "escalate_to_human_after_n_failed_attempts": 3,
    "no_contact_hours": "22:00-08:00 IST",
}


def _parse_no_contact_window(window: str) -> tuple:
    start_str, end_str = window.split(" ")[0].split("-")
    start_h, start_m = map(int, start_str.split(":"))
    end_h, end_m = map(int, end_str.split(":"))
    return time(start_h, start_m), time(end_h, end_m)


def _is_within_no_contact_hours(now: datetime) -> bool:
    """
    IST no-contact window check. `now` is expected to already be in IST —
    this function does not do timezone conversion itself; the caller is
    responsible for passing an IST-localized datetime, since timezone
    handling belongs at the boundary (executor), not buried in the
    guardrail checker.
    """
    start, end = _parse_no_contact_window(GUARDRAILS["no_contact_hours"])
    current = now.time()
    if start <= end:
        return start <= current <= end
    # window wraps midnight (e.g. 22:00-08:00)
    return current >= start or current <= end


@dataclass
class GuardrailCheckResult:
    caps_ok: bool
    cooloff_ok: bool
    optout_checked: bool
    passed: bool
    blocked_reasons: List[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "caps_ok": self.caps_ok,
            "cooloff_ok": self.cooloff_ok,
            "optout_checked": self.optout_checked,
        }


def check_guardrails(
    *,
    contacts_this_week: int,
    customer_opted_out: bool,
    last_reply_sentiment_negative: bool,
    hours_since_last_cooloff: Optional[float],
    cooloff_required_hrs: Optional[float],
    failed_attempts_so_far: int,
    now: datetime,
) -> GuardrailCheckResult:
    """
    The single choke point every action must pass through before firing.
    Returns a GuardrailCheckResult — callers must check .passed and MUST
    NOT execute the action if False, no exceptions (CLAUDE.md §2.4).

    This function only evaluates and reports; it never mutates state and
    never decides *what* action to take — that's POLICY's job. It only
    decides whether the already-chosen action is allowed to fire now.
    """
    reasons: List[str] = []

    caps_ok = contacts_this_week < GUARDRAILS["max_contacts_per_customer_per_week"]
    if not caps_ok:
        reasons.append(
            f"Weekly contact cap reached ({contacts_this_week}/"
            f"{GUARDRAILS['max_contacts_per_customer_per_week']})."
        )

    optout_checked = True  # we always check; this flag records that we did
    if GUARDRAILS["stop_on_optout"] and customer_opted_out:
        reasons.append("Customer has opted out of contact.")

    if GUARDRAILS["stop_on_negative_sentiment_reply"] and last_reply_sentiment_negative:
        reasons.append("Last reply carried negative sentiment; stopping per guardrail.")

    cooloff_ok = True
    if cooloff_required_hrs is not None:
        if hours_since_last_cooloff is None or hours_since_last_cooloff < cooloff_required_hrs:
            cooloff_ok = False
            reasons.append(
                f"Cooloff not yet elapsed ({hours_since_last_cooloff or 0:.1f}h / "
                f"{cooloff_required_hrs}h required)."
            )

    if failed_attempts_so_far >= GUARDRAILS["escalate_to_human_after_n_failed_attempts"]:
        reasons.append(
            f"Failed-attempt threshold reached "
            f"({failed_attempts_so_far}/{GUARDRAILS['escalate_to_human_after_n_failed_attempts']}) "
            f"— must escalate to human, not retry automatically."
        )

    if _is_within_no_contact_hours(now):
        reasons.append(f"Current time falls within no-contact hours ({GUARDRAILS['no_contact_hours']}).")

    passed = len(reasons) == 0 and customer_opted_out is False and not last_reply_sentiment_negative

    return GuardrailCheckResult(
        caps_ok=caps_ok,
        cooloff_ok=cooloff_ok,
        optout_checked=optout_checked,
        passed=passed,
        blocked_reasons=reasons,
    )


def get_policy(diagnosed_cause: Optional[str]) -> dict:
    """Looks up the policy for a diagnosed cause, falling back to a
    human-gated no-op for anything unmapped or None (e.g. 'unresolved')."""
    if diagnosed_cause is None:
        return FALLBACK_POLICY
    return POLICY.get(diagnosed_cause, FALLBACK_POLICY)
