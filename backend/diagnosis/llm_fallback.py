"""
Recovery Copilot — LLM Diagnosis Fallback
Razorpay AI Buildathon — Track 03: AI Revenue Recovery

Called ONLY when diagnosis/rules.py returns (None, None) — i.e. the error
reason is missing, generic, or genuinely ambiguous (CLAUDE.md §2.3).

Scope discipline (CLAUDE.md §2.2, §11): this file returns a diagnosis and
a confidence score. It NEVER decides an action, NEVER writes to the DB
directly, and NEVER bypasses a guardrail. The caller (router/agent layer)
takes this return value and continues through the normal policy table.

Uses Google Gemini (free tier, no cost to run) with schema-enforced JSON
output — the model is constrained to the exact response shape via a Pydantic
schema, not just prompted to produce JSON, so there's no brittle
text-parsing step.
"""

import logging
import os
from typing import Literal, Optional

from google import genai
from pydantic import BaseModel

from backend.models import SourceType

logger = logging.getLogger(__name__)

MODEL = "gemini-3.6-flash"

# The closed set of causes the rest of the pipeline knows how to act on
# (must match policy/table.py's keys exactly — see backend/policy/table.py
# once that file exists).
KNOWN_CAUSES = [
    "insufficient_funds",
    "issuer_decline",
    "auth_failure",
    "card_expired",
    "network_timeout",
    "customer_cancelled",
    "mandate_failure",
    "checkout_abandonment",
    "receivable_overdue",
    "unresolved",  # explicit escape hatch — feeds the exception list
]


class DiagnosisResult(BaseModel):
    """Schema Gemini is constrained to. Enforced by the API, not the prompt."""

    cause: Literal[
        "insufficient_funds",
        "issuer_decline",
        "auth_failure",
        "card_expired",
        "network_timeout",
        "customer_cancelled",
        "mandate_failure",
        "checkout_abandonment",
        "receivable_overdue",
        "unresolved",
    ]
    confidence: float
    reasoning: str


SYSTEM_PROMPT = """You are a payment-failure diagnosis classifier for an Indian payments platform (Razorpay).
You are given a raw error payload for an at-risk revenue event and must classify its root cause.
If the payload genuinely does not give enough signal to pick a specific cause, respond with "unresolved"
rather than guessing — a wrong guess is worse than an honest "unresolved" here, because this system
routes "unresolved" cases to a human review queue instead of an automated action."""


def diagnose_with_llm(
    source_type: SourceType,
    raw_error: Optional[dict],
    amount: float,
    attempt_number: int,
) -> tuple[Optional[str], Optional[float], Optional[str]]:
    """
    Returns (cause, confidence, reasoning).
    On any failure (API error, missing key, malformed response) returns
    (None, None, error_note) — the caller must treat this the same as
    "unresolved" and route to the exception list, never silently retry
    with a guess.
    """
    if not raw_error:
        return None, None, "No raw_error payload available for LLM diagnosis."

    if not os.environ.get("GEMINI_API_KEY"):
        return None, None, "GEMINI_API_KEY not configured."

    client = genai.Client(api_key=os.environ.get("GEMINI_API_KEY"))

    user_content = (
        f"source_type: {source_type.value}\n"
        f"raw_error: {raw_error}\n"
        f"amount: {amount}\n"
        f"attempt_number: {attempt_number}"
    )

    try:
        response = client.models.generate_content(
            model=MODEL,
            contents=user_content,
            config={
                "system_instruction": SYSTEM_PROMPT,
                "response_mime_type": "application/json",
                "response_schema": DiagnosisResult,
                "temperature": 0.1,  # low — this is classification, not creative writing
            },
        )
    except Exception as exc:  # noqa: BLE001 — genuinely must not raise into the router
        logger.warning("LLM diagnosis call failed: %s", exc)
        return None, None, f"LLM call failed: {exc}"

    try:
        result: DiagnosisResult = response.parsed
        if result is None:
            raise ValueError("response.parsed was None")
    except Exception as exc:  # noqa: BLE001
        logger.warning("LLM diagnosis returned unparseable output: %s", response.text)
        return None, None, f"Unparseable LLM output: {exc}"

    if result.cause == "unresolved":
        return None, result.confidence, result.reasoning or "LLM could not confidently diagnose this case."

    return result.cause, result.confidence, result.reasoning
