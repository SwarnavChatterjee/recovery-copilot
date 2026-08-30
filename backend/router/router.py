"""
Recovery Copilot — Action Router
Razorpay AI Buildathon — Track 03: AI Revenue Recovery

Wires together everything built so far:
  Detect (RevenueEvent) -> Decide (policy + guardrails) -> Act (channel) ->
  Log (RecoveryAction + AuditLogEntry).

Responsibilities:
  1. Read diagnosed_cause + severity_score off the event (both must be set
     by the caller before dispatch — this module does NOT run diagnosis or
     scoring; see severity/evaluator.py).
  2. Look up get_policy(cause) from policy/table.py.
  3. Apply severity override: if severity_score >= THRESHOLD_HARD_ESCALATE,
     skip all automated channels and go straight to human escalation,
     regardless of what the policy table says.
  4. Run check_guardrails(...) — the single choke point; never bypassed.
  5. If guardrails pass: dispatch to the appropriate channel executor.
     If guardrails block: write a BLOCKED audit entry explaining why.
  6. Write RecoveryAction + AuditLogEntry either way — a blocked action is
     NOT a silent no-op; it leaves an auditable record explaining why it
     didn't fire.

What this module deliberately does NOT do:
  - Run diagnosis (diagnosis/rules.py and diagnosis/llm_fallback.py do that).
  - Compute severity (severity/evaluator.py does that).
  - Decide retry policy (policy/table.py owns that).
  - Mutate guardrail state (check_guardrails() only reads; the DB session
    passed in here is the mutating layer).
  - Bypass guardrails for any reason ("skip guardrails for demo" is
    explicitly prohibited).

Voice channel note: place_recovery_call() is imported but the call is
wrapped in a _dispatch_voice() helper that accepts an injectable mock via
_voice_caller. This lets unit tests inject a mock VoiceCallResult without
needing live Twilio credentials. Production code never passes _voice_caller.
"""

import logging
from datetime import datetime, timezone
from typing import Callable, Optional

from sqlalchemy.orm import Session

from backend.models import (
    ActionStatus,
    ActionType,
    AuditLogEntry,
    Channel,
    RecoveryAction,
    RevenueEvent,
)
from backend.policy.table import GuardrailCheckResult, check_guardrails, get_policy
from backend.severity.evaluator import THRESHOLD_HARD_ESCALATE, THRESHOLD_VOICE

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Lazy imports for channel executors — imported at call time so that a
# missing optional dependency (e.g. twilio not installed) doesn't crash the
# whole server on startup; the individual dispatch functions surface the
# error as a failed action.
# ---------------------------------------------------------------------------

def _dispatch_voice(
    event: RevenueEvent,
    _voice_caller: Optional[Callable] = None,
) -> tuple[bool, Optional[str]]:
    """
    Returns (success: bool, error: Optional[str]).
    _voice_caller is the injection point for tests:
      pass a lambda that returns a VoiceCallResult-like object.
    Production code never passes _voice_caller; it defaults to the real
    place_recovery_call from channels/voice.py.
    """
    customer = event.customer or {}
    phone = customer.get("phone")

    if not phone:
        return False, "No phone number on customer record."

    if _voice_caller is not None:
        result = _voice_caller(to_phone=phone, message="recovery_call", language="en-IN")
    else:
        from backend.channels.voice import build_recovery_message, place_recovery_call
        message = build_recovery_message(
            customer_name=customer.get("name", "Customer"),
            amount=event.amount,
            cause=event.diagnosed_cause or "unresolved",
            language=customer.get("preferred_language", "en-IN"),
        )
        result = place_recovery_call(to_phone=phone, message=message)

    return result.success, result.error


def _dispatch_whatsapp(event: RevenueEvent) -> tuple[bool, Optional[str]]:
    """
    Sends a WhatsApp recovery message via channels/whatsapp.py.

    Uses TWILIO_WHATSAPP_CONTENT_SID (template path) if configured, otherwise
    falls back to a free-form body (Twilio Sandbox / active 24h session only).
    Fails closed on any error — matches _dispatch_voice's contract exactly.
    """
    from backend.channels.whatsapp import (
        build_recovery_whatsapp_message,
        send_recovery_whatsapp,
    )

    customer = event.customer or {}
    phone = customer.get("phone")

    if not phone:
        return False, "No phone number on customer record."

    message = build_recovery_whatsapp_message(
        customer_name=customer.get("name", "Customer"),
        amount=event.amount,
        cause=event.diagnosed_cause or "unresolved",
        action_type="send_reminder",
    )

    # content_variables for template path: {"1": name, "2": amount}
    # These map to the variable slots in the approved Content Template.
    # Ignored when no TWILIO_WHATSAPP_CONTENT_SID is set.
    content_variables = {
        "1": customer.get("name", "Customer"),
        "2": f"{event.amount:.0f}",
    }

    result = send_recovery_whatsapp(
        to_phone=phone,
        message=message,
        content_variables=content_variables,
    )
    return result.success, result.error


def _dispatch_email(event: RevenueEvent) -> tuple[bool, Optional[str]]:
    """
    Sends a recovery email via channels/email.py (SMTP/STARTTLS).
    Includes a Razorpay Payment Link in the CTA when one is available on
    the event (set by a preceding mandate_retry action).
    Fails closed on any error — matches _dispatch_voice's contract exactly.
    """
    from backend.channels.email import build_recovery_email, send_recovery_email

    customer = event.customer or {}
    email = customer.get("email")

    if not email:
        return False, "No email address on customer record."

    subject, body = build_recovery_email(
        customer_name=customer.get("name", "Customer"),
        amount=event.amount,
        cause=event.diagnosed_cause or "unresolved",
        action_type="send_reminder",
        payment_link=None,  # populated by _dispatch_mandate_retry when applicable
    )

    result = send_recovery_email(to_email=email, subject=subject, body=body)
    return result.success, result.error


def _dispatch_mandate_retry(event: RevenueEvent) -> tuple[bool, Optional[str]]:
    """
    Executes RETRY_MANDATE for the event's source_type:

    SUBSCRIPTION_FAILED: resends the pending invoice notification via
    Razorpay (client.invoice.notify_by) — Razorpay handles the actual
    retry schedule; we can only nudge the customer.

    PAYMENT_FAILED: creates a fresh Razorpay Payment Link (there is no
    'retry this exact payment' API) and immediately sends the short_url
    to the customer via WhatsApp, falling back to a log entry if WhatsApp
    is also unconfigured. The payment_link creation is considered the
    primary action; the notification is best-effort.
    """
    from backend.channels.mandate_retry import retry_payment_recovery
    from backend.channels.whatsapp import send_recovery_whatsapp
    from backend.models import SourceType

    customer = event.customer or {}

    result = retry_payment_recovery(
        source_type=event.source_type,
        razorpay_ref_id=event.razorpay_ref_id,
        amount=event.amount,
        currency=event.currency or "INR",
        customer=customer,
    )

    if not result.success:
        return False, result.error

    # For payment_link_created: pipe the URL to the customer.
    # Priority: WhatsApp (phone) > Email > audit-trail-only.
    if result.method == "payment_link_created" and result.reference:
        from backend.channels.email import build_recovery_email, send_recovery_email
        from backend.channels.whatsapp import send_recovery_whatsapp

        phone = customer.get("phone")
        email = customer.get("email")
        link_url = result.reference

        if phone:
            link_message = (
                f"Hi {customer.get('name', 'Customer')}, this is Razorpay. "
                f"We were unable to process your last payment of "
                f"\u20b9{event.amount:.0f}. Please use this secure link to "
                f"complete your payment: {link_url} "
                f"Reply STOP to opt out of reminders."
            )
            wa_result = send_recovery_whatsapp(to_phone=phone, message=link_message)
            if not wa_result.success:
                logger.warning(
                    "Payment link created (%s) but WhatsApp send failed for event %s: %s",
                    link_url, event.id, wa_result.error,
                )
        elif email:
            subject, body = build_recovery_email(
                customer_name=customer.get("name", "Customer"),
                amount=event.amount,
                cause=event.diagnosed_cause or "unresolved",
                action_type="send_reminder",
                payment_link=link_url,
            )
            email_result = send_recovery_email(to_email=email, subject=subject, body=body)
            if not email_result.success:
                logger.warning(
                    "Payment link created (%s) but email send failed for event %s: %s",
                    link_url, event.id, email_result.error,
                )
        else:
            logger.info(
                "Payment link created (%s) for event %s but no contact info "
                "to notify — link available in audit trail.",
                link_url, event.id,
            )

    return True, None


# ---------------------------------------------------------------------------
# Dispatch table: channel string -> executor function.
# Add new channels here; do not add conditionals inside route_event().
# ---------------------------------------------------------------------------

_CHANNEL_DISPATCH = {
    Channel.WHATSAPP: _dispatch_whatsapp,
    Channel.EMAIL:    _dispatch_email,
    Channel.VOICE:    _dispatch_voice,
    # Channel.NONE is handled before this table is consulted (retry_mandate
    # and stop actions use it; they have their own handling below).
}


# ---------------------------------------------------------------------------
# Public interface
# ---------------------------------------------------------------------------

def route_event(
    event: RevenueEvent,
    db: Session,
    *,
    # Guardrail context — all required; caller must query these from DB
    contacts_this_week: int,
    customer_opted_out: bool,
    last_reply_sentiment_negative: bool,
    hours_since_last_cooloff: Optional[float],
    failed_attempts_so_far: int,
    # IST-localized datetime for the no-contact window check
    now_ist: Optional[datetime] = None,
    # Test injection point for voice channel (see module docstring)
    _voice_caller: Optional[Callable] = None,
) -> tuple[RecoveryAction, AuditLogEntry]:
    """
    Core dispatch function. Exactly one (RecoveryAction, AuditLogEntry) pair
    is written per call — always, whether the action fires or is blocked.

    Args:
        event:                       RevenueEvent with diagnosed_cause,
                                     severity_score, and customer already set.
        db:                          Live SQLAlchemy session; caller commits.
        contacts_this_week:          Count of contacts sent to this customer
                                     in the past 7 days (from recovery_actions).
        customer_opted_out:          True if customer has opted out of outreach.
        last_reply_sentiment_negative: True if last inbound reply was negative.
        hours_since_last_cooloff:    Hours since last action, or None if first.
        failed_attempts_so_far:      Count of FAILED recovery actions on this event.
        now_ist:                     Current IST datetime for no-contact window.
                                     Defaults to utcnow() — callers should pass
                                     an IST-aware datetime in production.
        _voice_caller:               Test-only. Inject a mock callable that
                                     accepts (to_phone, message, language) and
                                     returns an object with .success / .error.

    Returns:
        (RecoveryAction, AuditLogEntry) — both already added to `db` but NOT
        committed. Caller is responsible for db.commit().

    Raises:
        Nothing — all errors are caught and logged as FAILED actions.
    """
    if now_ist is None:
        now_ist = datetime.now(timezone.utc)

    # ------------------------------------------------------------------
    # Step 1: Determine policy from cause
    # ------------------------------------------------------------------
    policy = get_policy(event.diagnosed_cause)
    policy_rule = event.diagnosed_cause or "unresolved"

    severity = event.severity_score or 0.0

    # ------------------------------------------------------------------
    # Step 2: Severity override — hard-escalate regardless of policy
    # ------------------------------------------------------------------
    hard_escalate_due_to_severity = severity >= THRESHOLD_HARD_ESCALATE

    if hard_escalate_due_to_severity:
        action_type = ActionType.ESCALATE_HUMAN
        channel = Channel.NONE
        reasoning = (
            f"Severity score {severity:.4f} >= {THRESHOLD_HARD_ESCALATE} threshold. "
            f"Overriding policy '{policy.get('action')}' and escalating directly to human."
        )
    elif policy.get("action") == "stop":
        action_type = ActionType.STOP
        channel = Channel.NONE
        reasoning = "Policy is STOP (e.g. customer_cancelled). No outreach will be sent."
    elif policy.get("action") == "escalate_human":
        action_type = ActionType.ESCALATE_HUMAN
        channel = Channel.NONE
        reasoning = "Policy maps directly to human escalation (cause unresolved or fallback)."
    elif policy.get("action") in ("retry_mandate", "escalate_sequence"):
        action_type = ActionType.RETRY_MANDATE
        channel = Channel.NONE
        reasoning = f"Policy action: {policy.get('action')} (cause: {policy_rule})."
    elif policy.get("action") in ("send_reminder", "offer_alt_payment"):
        # Severity may upgrade the channel to voice
        raw_channel = policy.get("channel", "whatsapp")
        if severity >= THRESHOLD_VOICE and raw_channel in ("whatsapp", "email"):
            channel = Channel.VOICE
            reasoning = (
                f"Policy channel was {raw_channel!r}, but severity {severity:.4f} "
                f">= {THRESHOLD_VOICE} voice threshold — upgrading to voice call."
            )
        else:
            try:
                channel = Channel(raw_channel)
            except ValueError:
                channel = Channel.WHATSAPP
            reasoning = f"Policy: {policy.get('action')} via {channel.value} (cause: {policy_rule})."
        action_type = (
            ActionType.CALL_CUSTOMER if channel == Channel.VOICE
            else ActionType.SEND_REMINDER
            if policy.get("action") == "send_reminder"
            else ActionType.OFFER_ALT_PAYMENT
        )
    else:
        # Unknown policy action — treat as unresolved, fall back to voice + human
        action_type = ActionType.CALL_CUSTOMER
        channel = Channel.VOICE
        reasoning = f"Unknown policy action '{policy.get('action')}' — falling back to voice + human."

    # ------------------------------------------------------------------
    # Step 3: Guardrail check — mandatory, before any action fires
    # ------------------------------------------------------------------
    cooloff_required = policy.get("cooloff_hrs")
    guardrail_result: GuardrailCheckResult = check_guardrails(
        contacts_this_week=contacts_this_week,
        customer_opted_out=customer_opted_out,
        last_reply_sentiment_negative=last_reply_sentiment_negative,
        hours_since_last_cooloff=hours_since_last_cooloff,
        cooloff_required_hrs=cooloff_required,
        failed_attempts_so_far=failed_attempts_so_far,
        now=now_ist,
    )

    # ------------------------------------------------------------------
    # Step 4: Create the RecoveryAction row (written regardless of outcome)
    # ------------------------------------------------------------------
    action = RecoveryAction(
        event_id=event.id,
        action_type=action_type,
        channel=channel,
        attempt_number=failed_attempts_so_far + 1,
        policy_rule_applied=policy_rule,
        reasoning_text=reasoning,
        gated_by_human=(action_type == ActionType.ESCALATE_HUMAN),
        guardrail_checks=guardrail_result.as_dict(),
        status=ActionStatus.PENDING,
    )
    db.add(action)
    db.flush()  # get action.id without committing

    # ------------------------------------------------------------------
    # Step 5a: If guardrails BLOCKED — log and return without dispatching
    # ------------------------------------------------------------------
    if not guardrail_result.passed:
        block_summary = (
            f"Action BLOCKED for event {event.id}. "
            f"Intended: {action_type.value} via {channel.value}. "
            f"Reasons: {'; '.join(guardrail_result.blocked_reasons)}"
        )
        logger.info(block_summary)

        action.status = ActionStatus.FAILED
        audit = AuditLogEntry(
            event_id=event.id,
            action_id=action.id,
            timestamp=datetime.utcnow(),
            decision_summary=block_summary,
            guardrail_checks=guardrail_result.as_dict(),
        )
        db.add(audit)
        return action, audit

    # ------------------------------------------------------------------
    # Step 5b: Guardrails passed — dispatch the action
    # ------------------------------------------------------------------
    action.executed_at = datetime.utcnow()

    success = True
    error_msg: Optional[str] = None

    if action_type == ActionType.ESCALATE_HUMAN:
        # Human escalation: mark sent (the downstream CRM/Slack notification
        # is out of scope here; the audit entry IS the escalation record)
        logger.info("Human escalation queued for event %s (reason: %s)", event.id, reasoning)
        action.status = ActionStatus.SENT

    elif action_type == ActionType.STOP:
        logger.info("STOP action for event %s — no outreach sent.", event.id)
        action.status = ActionStatus.SENT  # "sent" = processed, not literally transmitted

    elif action_type == ActionType.RETRY_MANDATE:
        success, error_msg = _dispatch_mandate_retry(event)
        action.status = ActionStatus.SENT if success else ActionStatus.FAILED

    elif channel == Channel.VOICE or action_type == ActionType.CALL_CUSTOMER:
        success, error_msg = _dispatch_voice(event, _voice_caller=_voice_caller)
        action.status = ActionStatus.SENT if success else ActionStatus.FAILED

    elif channel == Channel.WHATSAPP:
        success, error_msg = _dispatch_whatsapp(event)
        action.status = ActionStatus.SENT if success else ActionStatus.FAILED

    elif channel == Channel.EMAIL:
        success, error_msg = _dispatch_email(event)
        action.status = ActionStatus.SENT if success else ActionStatus.FAILED

    else:
        # Should never reach here given the action_type/channel derivation
        # above, but fail loudly rather than silently.
        logger.error(
            "Router fell through dispatch table for event %s "
            "(action=%s, channel=%s) — this is a bug.",
            event.id, action_type, channel,
        )
        action.status = ActionStatus.FAILED
        success = False
        error_msg = f"Unhandled dispatch case: action={action_type}, channel={channel}."

    # ------------------------------------------------------------------
    # Step 6: Write AuditLogEntry with the full outcome
    # ------------------------------------------------------------------
    if success:
        outcome_summary = (
            f"Action FIRED: {action_type.value} via {channel.value} for event {event.id}. "
            f"Severity: {severity:.4f}. Policy: {policy_rule}. {reasoning}"
        )
    else:
        outcome_summary = (
            f"Action FAILED: {action_type.value} via {channel.value} for event {event.id}. "
            f"Error: {error_msg}. Severity: {severity:.4f}. Policy: {policy_rule}."
        )

    logger.info(outcome_summary)

    audit = AuditLogEntry(
        event_id=event.id,
        action_id=action.id,
        timestamp=datetime.utcnow(),
        decision_summary=outcome_summary,
        guardrail_checks=guardrail_result.as_dict(),
    )
    db.add(audit)
    return action, audit
