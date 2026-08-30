"""
SQLite in-memory smoke test for all 4 ORM tables.
Run with:  python -m backend.smoke_test_models
Expected:  4 tables created, 1 row round-trips cleanly through all of them.
"""

import sys
from datetime import datetime

from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import Session

from backend.models import (
    ActionStatus,
    ActionType,
    AuditLogEntry,
    Base,
    Channel,
    DiagnosisMethod,
    Outcome,
    OutcomeResult,
    RecoveryAction,
    RevenueEvent,
    SourceType,
)

EXPECTED_TABLES = {
    "revenue_events",
    "recovery_actions",
    "outcomes",
    "audit_log_entries",
}


def main() -> None:
    engine = create_engine("sqlite:///:memory:", echo=False, future=True)
    Base.metadata.create_all(engine)

    # 1. confirm all 4 tables exist
    inspector = inspect(engine)
    actual_tables = set(inspector.get_table_names())
    missing = EXPECTED_TABLES - actual_tables
    if missing:
        print(f"FAIL — missing tables: {missing}")
        sys.exit(1)
    print(f"OK  All 4 tables created: {sorted(actual_tables)}")

    # 2. round-trip a minimal row through every table
    with Session(engine) as session:
        evt = RevenueEvent(
            source_type=SourceType.PAYMENT_FAILED,
            razorpay_ref_id="pay_test_001",
            amount=1999.0,
            currency="INR",
            customer={"id": "cust_01", "name": "Test User", "email": "t@test.com",
                      "phone": "+910000000000", "segment": "retail",
                      "geography": "IN", "contact_channels": ["email"]},
            raw_error={"code": "BAD_REQUEST_ERROR", "reason": "payment_failed",
                       "source": "customer", "step": "payment_authentication",
                       "description": "Card declined"},
            diagnosed_cause="insufficient_funds",
            diagnosis_method=DiagnosisMethod.RULE,
            diagnosis_confidence=0.92,
            severity_score=0.75,
        )
        session.add(evt)
        session.flush()

        act = RecoveryAction(
            event_id=evt.id,
            action_type=ActionType.SEND_REMINDER,
            channel=Channel.EMAIL,
            attempt_number=1,
            policy_rule_applied="rule_insufficient_funds_email_1",
            reasoning_text="First reminder via email for low-severity insufficient-funds case.",
            gated_by_human=False,
            guardrail_checks={"caps_ok": True, "cooloff_ok": True, "optout_checked": True},
            executed_at=datetime.utcnow(),
            status=ActionStatus.SENT,
        )
        session.add(act)
        session.flush()

        out = Outcome(
            action_id=act.id,
            event_id=evt.id,
            result=OutcomeResult.PROMISED,
            amount_recovered=None,
            promise_date=datetime(2026, 9, 1),
            promise_kept=None,
        )
        session.add(out)
        session.flush()

        log = AuditLogEntry(
            event_id=evt.id,
            action_id=act.id,
            decision_summary="Rule engine matched 'insufficient_funds' -> SEND_REMINDER via EMAIL.",
            guardrail_checks={"caps_ok": True, "cooloff_ok": True, "optout_checked": True},
        )
        session.add(log)
        session.commit()

        # 3. verify ID prefixes
        assert evt.id.startswith("evt_"), f"bad evt id: {evt.id}"
        assert act.id.startswith("act_"), f"bad act id: {act.id}"
        assert out.id.startswith("out_"), f"bad out id: {out.id}"
        assert log.id.startswith("log_"), f"bad log id: {log.id}"

        # 4. reload and verify FK chain
        reloaded = session.get(RevenueEvent, evt.id)
        assert len(reloaded.actions) == 1
        assert len(reloaded.audit_entries) == 1
        assert len(reloaded.actions[0].outcomes) == 1

    print("OK  Row round-trip OK — FK chain: RevenueEvent -> RecoveryAction -> Outcome")
    print("OK  AuditLogEntry linked to both event and action")
    print("\nAll assertions passed. models.py is clean against SQLite in-memory.")


if __name__ == "__main__":
    main()
