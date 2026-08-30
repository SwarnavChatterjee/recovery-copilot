"""
Recovery Copilot — FastAPI Application Entrypoint
Razorpay AI Buildathon — Track 03: AI Revenue Recovery

Wires together the FastAPI app, DB init, webhook router, and read endpoints
for the dashboard. The Diagnose -> Score -> Route pipeline lives in
backend/pipeline.py (not here) to avoid a circular import with
webhooks/razorpay.py, which also needs to call the pipeline.

Import graph (no cycles):
  main.py
    -> database.py         (init_db, get_db)
    -> webhooks/razorpay.py (FastAPI APIRouter — mounts /webhooks/razorpay)
    -> models.py           (for read endpoint queries)
  webhooks/razorpay.py
    -> pipeline.py         (process_revenue_event)
  pipeline.py
    -> diagnosis/*
    -> severity/evaluator.py
    -> router/router.py
    -> models.py
"""

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException
from sqlalchemy.orm import Session

from backend.database import SessionLocal, get_db, init_db
from backend.models import AuditLogEntry, RecoveryAction, RevenueEvent
from backend.poller import POLL_INTERVAL_SECONDS, run_poll_cycle
from backend.webhooks.razorpay import router as razorpay_webhook_router

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


async def _poller_loop() -> None:
    """Background task: runs one poll cycle every POLL_INTERVAL_SECONDS."""
    while True:
        db = SessionLocal()
        try:
            run_poll_cycle(db)
        except Exception:  # noqa: BLE001
            logger.exception("Poller cycle failed — will retry next interval")
        finally:
            db.close()
        await asyncio.sleep(POLL_INTERVAL_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    logger.info("Database initialized.")
    task = asyncio.create_task(_poller_loop())
    logger.info(
        "Poller started (interval=%ds, first run immediate).", POLL_INTERVAL_SECONDS
    )
    yield
    task.cancel()
    logger.info("Poller stopped.")


app = FastAPI(
    title="Recovery Copilot",
    description="AI-driven revenue recovery for Razorpay — Buildathon Track 03",
    version="0.1.0",
    lifespan=lifespan,
)

app.include_router(razorpay_webhook_router)


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------

@app.get("/health", tags=["meta"])
def health():
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Read endpoints — for the dashboard
# ---------------------------------------------------------------------------

@app.get("/events", tags=["events"])
def list_events(db: Session = Depends(get_db), limit: int = 100):
    """Returns the most recent revenue events (newest first)."""
    events = (
        db.query(RevenueEvent)
        .order_by(RevenueEvent.created_at.desc())
        .limit(limit)
        .all()
    )
    return [
        {
            "id": e.id,
            "source_type": e.source_type.value,
            "amount": e.amount,
            "currency": e.currency,
            "diagnosed_cause": e.diagnosed_cause,
            "diagnosis_method": e.diagnosis_method.value if e.diagnosis_method else None,
            "severity_score": e.severity_score,
            "created_at": e.created_at.isoformat(),
        }
        for e in events
    ]


@app.get("/events/{event_id}", tags=["events"])
def get_event_detail(event_id: str, db: Session = Depends(get_db)):
    """Returns a single event with its full action history and audit trail."""
    event = db.query(RevenueEvent).filter(RevenueEvent.id == event_id).first()
    if event is None:
        raise HTTPException(status_code=404, detail="Event not found")

    actions = (
        db.query(RecoveryAction)
        .filter(RecoveryAction.event_id == event_id)
        .order_by(RecoveryAction.executed_at)
        .all()
    )
    audit_entries = (
        db.query(AuditLogEntry)
        .filter(AuditLogEntry.event_id == event_id)
        .order_by(AuditLogEntry.timestamp)
        .all()
    )

    return {
        "event": {
            "id": event.id,
            "source_type": event.source_type.value,
            "amount": event.amount,
            "currency": event.currency,
            "customer": event.customer,
            "raw_error": event.raw_error,
            "diagnosed_cause": event.diagnosed_cause,
            "diagnosis_method": event.diagnosis_method.value if event.diagnosis_method else None,
            "diagnosis_confidence": event.diagnosis_confidence,
            "severity_score": event.severity_score,
            "created_at": event.created_at.isoformat(),
        },
        "actions": [
            {
                "id": a.id,
                "action_type": a.action_type.value,
                "channel": a.channel.value,
                "status": a.status.value,
                "attempt_number": a.attempt_number,
                "policy_rule_applied": a.policy_rule_applied,
                "reasoning_text": a.reasoning_text,
                "guardrail_checks": a.guardrail_checks,
                "gated_by_human": a.gated_by_human,
                "executed_at": a.executed_at.isoformat() if a.executed_at else None,
            }
            for a in actions
        ],
        "audit_log": [
            {
                "id": e.id,
                "timestamp": e.timestamp.isoformat(),
                "decision_summary": e.decision_summary,
                "guardrail_checks": e.guardrail_checks,
            }
            for e in audit_entries
        ],
    }
