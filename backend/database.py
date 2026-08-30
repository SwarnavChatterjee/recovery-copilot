"""
Recovery Copilot — Database Session Setup
Razorpay AI Buildathon — Track 03: AI Revenue Recovery

SQLite for dev, but only using SQLAlchemy features that also work on
Postgres, so swapping DATABASE_URL later is a non-event (CLAUDE.md §6).

Exposes get_db() as a FastAPI dependency — every route that touches the
DB imports this, never constructs its own Session.
"""

import os

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.models import Base

DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:///./recovery_copilot.db")

# check_same_thread=False is only needed for SQLite (FastAPI can use a
# session across threads); harmless to leave off for Postgres, but we only
# pass it when actually on SQLite so the connect_args stay valid either way.
connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}

engine = create_engine(DATABASE_URL, connect_args=connect_args)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def init_db() -> None:
    """Create all tables if they don't exist. Call once at app startup."""
    Base.metadata.create_all(bind=engine)


def get_db():
    """FastAPI dependency — yields a session, always closes it after."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
