# CLAUDE.md — Recovery Copilot

Context file for Claude Code. Read this in full before writing any code in this repo.

---

## 1. What this project is

**Recovery Copilot** — an AI agent for the Razorpay AI Buildathon, Track 03: **AI Revenue Recovery**.

One-sentence spec (do not violate this):
> For every at-risk payment event (failed payment, abandoned checkout, failed subscription charge, overdue invoice), the agent detects it, diagnoses the root cause, picks one bounded recovery action, executes it through a real channel, and logs the full decision chain — then measures whether it worked.

This is being built for a **student hiring buildathon**, not a generic hackathon. Submission = public repo + 5-minute pitch video + architecture. Judges are Razorpay engineers hiring for AI Builder Intern roles. They are evaluating engineering judgment, not just output. Optimize every decision for **auditability and honesty over flash**.

### The bar (graded explicitly — never break these)
- Every money-related action must be explainable, bounded, and gated.
- Show measured money recovered across a batch — real numbers, including honest misses.
- Compliant escalation with hard stopping rules (contact frequency caps, opt-out handling, no-contact hours).
- A real audit trail — click any event, see the full decision chain, no verbal explanation needed.
- One handled failure shown gracefully, not hidden.

---

## 2. Non-negotiable design principles

1. **No dynamic agent spawning.** We use a fixed, finite roster of specialist agents invoked by a deterministic router. Never implement free-form "agent decides to spawn another agent" logic — it's unauditable and directly violates "bounded and gated." If you're tempted to add a new agent type, add it to the fixed roster in `agents/`, don't make the system create one at runtime.
2. **Routing and guardrails are deterministic code, not LLM output.** The LLM is used ONLY for: (a) diagnosing genuinely ambiguous failure causes, and (b) generating outreach message copy. It never decides control flow, never decides whether an action fires, never bypasses a guardrail.
3. **Rules before LLM, always.** Every diagnosis attempt first goes through the rules engine (`diagnosis/rules.py`). Only route to the LLM when the rule lookup returns `None` (ambiguous/unmapped error reason). Log which method was used (`rule` vs `llm`) on every event — this is a graded signal.
4. **Every action passes a guardrail check before executing, no exceptions.** Even in test/demo code, do not add a bypass flag that skips guardrail checks "just for testing" — build a demo mode that still logs the check as passed/failed, don't remove the check itself.
5. **Log the "why," not just the "what."** Every `AuditLogEntry` needs a human-readable `decision_summary` string good enough to answer "why did the agent do this" with zero additional context. Treat this field as a first-class deliverable, not a debug afterthought.
6. **Honesty over cherry-picking.** The synthetic dataset has deliberate noise (ambiguous cases, duplicates, redemption/near-miss cases). Never filter these out of demos or metrics. The exception list (cases the system couldn't confidently resolve) is a required dashboard view, not optional polish.

---

## 3. Architecture (already decided — do not redesign)

DETECT → SEVERITY EVALUATOR → ROUTER (fixed roster) → SIMILARITY RETRIEVAL → EXECUTOR + AUDIT LOG → OUTCOME TRACKING

**Detect**: Razorpay webhooks (`payment.failed`, `subscription.charged.failed`, `subscription.halted`) push-normalized into `RevenueEvent` via `backend/webhooks/razorpay.py`. `checkout_abandoned` and `receivable_overdue` are NOT webhook-driven — they're detected by a time-window poller (`backend/poller.py`) that periodically scans Razorpay Orders and Payment Links for unpaid items past a threshold. In dev/demo, the synthetic dataset (`data/synthetic_events.json`) substitutes for live traffic — all three paths (webhook, poller, synthetic batch) produce the identical `RevenueEvent` shape.

**Severity Evaluator**: `backend/severity/evaluator.py`. `severity_score = weighted_sum(amount, source_type, diagnosed_cause, diagnosis_confidence)`, weights sum-checked at import time, thresholds (`THRESHOLD_HARD_ESCALATE = 0.80`, `THRESHOLD_VOICE = 0.60`) live in the same file as the weights that produce them. Score is stored on `RevenueEvent.severity_score` and surfaced via `GET /events`.

**Router**: `backend/router/router.py`. Deterministic dispatch on `diagnosed_cause` → `policy/table.py` lookup, with a severity override (score ≥ 0.80 bypasses policy entirely and hard-escalates to human) and a channel upgrade (score ≥ 0.60 upgrades a reminder from whatsapp/email to a live voice call). **Deviation from the original 4-agent design below**: routing logic currently lives directly in `router.py` rather than being split across four separate agent files — the `agents/` files are still empty stubs. Functionally equivalent (same deterministic dispatch, same guardrail choke point), but if the pitch narrative leans on "four distinct specialist agents," either build the agent files as thin wrappers around the existing router logic, or adjust the narrative to describe what's actually there.

**Similarity Retrieval**: vector store (Chroma, in-process) — **not yet built** (`backend/retrieval/vector_store.py` is an empty stub). Still the plan: k-NN lookup over past events + outcomes to inform (not decide) the policy table's action choice, powering the Promise-to-Pay feedback loop.

**Executor + Audit Logger**: fires the actual action. All four channels are real, live integrations, not mocks:
- WhatsApp — Twilio (`backend/channels/whatsapp.py`), sandbox by default, template-aware once you have an approved Content SID.
- Voice — Twilio Voice + Amazon Polly TTS (`backend/channels/voice.py`), **live from day one** (not mocked — a deliberate deviation from §11's original "mocked is fine" guidance, made because live voice was prioritized early and other components were already solid at that point).
- Email — plain SMTP (`backend/channels/email.py`), not Resend/SendGrid as originally planned (see §6 for why).
- Mandate retry — `backend/channels/mandate_retry.py`. **Important correction to the original plan**: Razorpay has no API to force-retry a failed subscription charge (auto-retry is Razorpay's own T+1/T+2/T+3 schedule; manual charging of a domestic card is unsupported). This file instead branches on `source_type`: for failed subscriptions, it resends the pending invoice notification (`client.invoice.notify_by`); for one-off failed payments, it issues a fresh Payment Link. Both are logged under the same `ActionType.RETRY_MANDATE` for simplicity — the actual API path taken is documented in the file and inferable from `RecoveryAction.channel`.

`backend/pipeline.py` (not in the original repo structure — added to avoid a circular import between `main.py` and `webhooks/razorpay.py`) is the single place Diagnose → Score → Route gets chained; both the webhook handler and the poller call into it.

Every execution writes a `RecoveryAction` + `AuditLogEntry` with guardrail check results, **before** the action fires — including blocked actions, which get an equally complete audit entry explaining why they didn't fire.

**Outcome Tracking**: `backend/outcomes/tracker.py` — **not yet built**. Still the plan: track promise-to-pay replies, check Payments API on promise due date, feed segment-level recovery rates back into routing.

Full detailed spec: see `docs/architecture.md` (read it before implementing any stage — note it may now be slightly stale relative to this file in a few places listed above; this file is the more current source of truth where they conflict).

---

## 4. Data model (implemented — see `backend/models.py` for the authoritative version)

```python
RevenueEvent {
  id, source_type: [payment_failed | checkout_abandoned | subscription_failed | receivable_overdue],
  razorpay_ref_id, amount, currency,
  customer: { id, name, phone, email, segment, geography, contact_channels },
  raw_error: { code, reason, source, step, description, ...extra context } | None,
  diagnosed_cause: str | None,
  diagnosis_method: [rule | llm] | None,
  diagnosis_confidence: float | None,
  severity_score: float | None,
  created_at,
  is_duplicate_of: str | None   # added beyond the original spec, tracks injected synthetic duplicates honestly
}

RecoveryAction {
  id, event_id, action_type: [retry_mandate | send_reminder | offer_alt_payment | call_customer | escalate_human | stop],
  channel: [whatsapp | email | voice | none],
  attempt_number, policy_rule_applied, reasoning_text,
  gated_by_human: bool, guardrail_checks: {...}, executed_at, status: [pending|sent|failed|responded]
}

Outcome {
  id, action_id, event_id,
  result: [recovered | promised | ignored | opted_out | failed],
  amount_recovered, promise_date, promise_kept: bool | None,
  recorded_at
}

AuditLogEntry {
  id, event_id, action_id,
  timestamp,
  decision_summary,  # human-readable "why" — required, not optional
  guardrail_checks: { caps_ok, cooloff_ok, optout_checked }
}
```

Note: `raw_error` carries extra context fields beyond the original {code, reason, source, step, description} shape — `subscription_state`, `minutes_since_creation`, `days_overdue` — since those aren't first-class columns on `RevenueEvent`. `diagnosis/rules.py` reads them from there. This was a deliberate choice over adding new columns; revisit if it gets unwieldy.

`call_customer` was added to `ActionType` beyond the original five values, to represent a live voice call as its own action type distinct from `escalate_human`.

---

## 5. Guardrails (hard-coded constants — implemented in `backend/policy/table.py`, do not make these LLM-adjustable)

```python
GUARDRAILS = {
    "max_contacts_per_customer_per_week": 3,
    "stop_on_optout": True,
    "stop_on_negative_sentiment_reply": True,
    "escalate_to_human_after_n_failed_attempts": 3,
    "no_contact_hours": "22:00-08:00 IST",
}
```

**Known gap, flagged not hidden**: `stop_on_optout` and `stop_on_negative_sentiment_reply` are real guardrail checks in `check_guardrails()`, but there is no opt-out table or reply-sentiment tracking built anywhere yet. `backend/pipeline.py` currently hardcodes `customer_opted_out=False` and `last_reply_sentiment_negative=False` for every event — meaning these two guardrails can never actually fire in the current system. This needs an opt-out table + a reply-ingestion path before it's real. Also: `no_contact_hours` is checked against UTC, not true IST, pending a proper timezone conversion (~5.5h drift).

`POLICY` (per diagnosed cause → default action, channel, retry caps) is implemented in `backend/policy/table.py`, extended slightly beyond `docs/architecture.md` §5's original table to add explicit rows for `auth_failure` and `customer_cancelled` (causes that `diagnosis/rules.py` actually produces but the original policy table didn't have rows for), and to insert a `call_customer` (voice) step before `escalate_human` in both the fallback chain and the `receivable_overdue` sequence. Extend by editing the table, never by adding conditional bypasses in the executor.

---

## 6. Tech stack

- **Backend**: Python 3.9-compatible (not 3.11+ as originally planned — `Optional[X]` used throughout instead of `X | None` syntax), FastAPI
- **DB**: SQLite for dev (Postgres-compatible schema via SQLAlchemy — upgrading later is a non-event)
- **Vector store**: Chroma, in-process — planned, not yet built
- **LLM for ambiguous diagnosis**: **Google Gemini** (`gemini-2.5-flash`), not Claude/Anthropic as originally planned — switched to a free tier with schema-enforced JSON output. Diagnosis-only scope is unchanged: still never decides control flow, never writes to the DB directly.
- **WhatsApp**: Twilio (sandbox for dev; swap to a business number + approved Content Template for production use)
- **Voice**: Twilio Voice + Amazon Polly neural TTS (`en-IN` / `hi-IN`) — live, not a stub
- **Email**: plain SMTP via `smtplib` (stdlib, zero new dependency) — not Resend/SendGrid as originally planned, to avoid adding another paid/account-gated dependency during the build
- **Mandate retry**: Razorpay Invoice API (`notify_by`) for subscriptions, Razorpay Payment Links API for one-off payments — see §3 for why this isn't a single unified "retry" call
- **Dashboard**: React (in progress — see §9)
- **Webhook tunnel (dev)**: ngrok against Razorpay test-mode webhooks

---

## 7. Repo structure (current — includes files added beyond the original plan)

```
recovery-copilot/
├── CLAUDE.md                          # this file
├── docs/
│   └── architecture.md               # original design doc — see §3/§4/§6 above for where reality has since diverged
├── data/
│   ├── generate_dataset.py           # done
│   └── synthetic_events.json         # generated sample batch
├── backend/
│   ├── main.py                       # FastAPI app entrypoint — done
│   ├── pipeline.py                   # NEW, not in original plan — Diagnose→Score→Route chain, avoids a circular import
│   ├── database.py                   # NEW, not in original plan — SQLAlchemy engine/session/get_db
│   ├── poller.py                     # NEW, not in original plan — checkout_abandoned + receivable_overdue detection
│   ├── models.py                     # done
│   ├── webhooks/
│   │   └── razorpay.py              # done
│   ├── diagnosis/
│   │   ├── rules.py                 # done
│   │   └── llm_fallback.py         # done (Gemini, not Claude — see §6)
│   ├── severity/
│   │   └── evaluator.py            # done
│   ├── router/
│   │   └── router.py               # done
│   ├── agents/
│   │   ├── payment_failure_agent.py           # EMPTY STUB
│   │   ├── checkout_abandonment_agent.py      # EMPTY STUB
│   │   ├── receivables_agent.py               # EMPTY STUB
│   │   └── high_severity_escalation_agent.py  # EMPTY STUB
│   ├── policy/
│   │   └── table.py                # done
│   ├── retrieval/
│   │   └── vector_store.py         # EMPTY STUB
│   ├── channels/
│   │   ├── whatsapp.py             # done (Twilio)
│   │   ├── email.py                # done (SMTP, not Resend/SendGrid)
│   │   ├── voice.py                # done (Twilio Voice + Polly, live)
│   │   └── mandate_retry.py        # done (Razorpay, split logic per source_type)
│   ├── audit/
│   │   └── logger.py               # EMPTY STUB — router.py currently writes AuditLogEntry directly;
│   │                               #   extracting to a standalone helper is optional polish, not a functional gap
│   └── outcomes/
│       └── tracker.py              # EMPTY STUB
├── dashboard/
│   └── (React app — build starting now, against MOCK data; a teammate will wire it to the real
│      FastAPI backend afterward. See §9.)
├── requirements.txt
├── .env / .env.example
└── README.md
```

---

## 8. Environment setup — exact steps (updated for the actual providers in use)

1. **Razorpay test-mode account**
   - Sign up / log in at https://dashboard.razorpay.com, switch to **Test Mode**
   - Generate a Test API Key + Secret (Settings → API Keys)
   - Note the webhook secret you'll set in step 3

2. **Python environment**
   ```bash
   cd recovery-copilot
   python3 -m venv venv
   source venv/bin/activate
   pip install -r requirements.txt
   ```

3. **Webhook tunnel for local dev**
   ```bash
   ngrok http 8000
   ```
   Register `<ngrok_url>/webhooks/razorpay` in Razorpay Dashboard → Webhooks, subscribe to: `payment.failed`, `subscription.charged.failed`, `subscription.halted`. Copy the webhook secret into `.env`.

4. **.env file** (actual keys in use — see `.env.example` for the current authoritative list):
   ```
   RAZORPAY_KEY_ID=
   RAZORPAY_KEY_SECRET=
   RAZORPAY_WEBHOOK_SECRET=
   GEMINI_API_KEY=          # not ANTHROPIC_API_KEY — see §6
   TWILIO_ACCOUNT_SID=
   TWILIO_AUTH_TOKEN=
   TWILIO_FROM_NUMBER=      # voice
   TWILIO_WHATSAPP_FROM=    # defaults to sandbox number if unset
   TWILIO_WHATSAPP_CONTENT_SID=  # optional, only needed for approved templates
   SMTP_HOST=               # defaults to smtp.gmail.com
   SMTP_PORT=               # defaults to 587
   SMTP_USERNAME=
   SMTP_PASSWORD=           # Gmail: must be an App Password, not your account password
   SMTP_FROM_EMAIL=
   SMTP_FROM_NAME=
   POLL_INTERVAL_SECONDS=   # defaults to 300
   ```

5. **Generate the synthetic dataset**
   ```bash
   cd data
   python3 generate_dataset.py 120
   ```

6. **Run the backend**
   ```bash
   uvicorn backend.main:app --reload --port 8001
   ```
   (Note: running from the repo root with the `backend.` module prefix, not from inside `backend/` — this matters because of the `backend.` import paths used throughout, e.g. `from backend.models import ...`.)

7. **Run the dashboard** (once scaffolded)
   ```bash
   cd dashboard
   npm install
   npm run dev
   ```

---

## 9. Build order & current status

1. ~~Webhook endpoint + signature verification~~ — **done**
2. ~~Data model~~ — **done**
3. ~~Synthetic dataset~~ — **done**
4. ~~Rules-based diagnosis + LLM fallback~~ — **done** (Gemini)
5. ~~Severity evaluator~~ — **done**
6. ~~Policy table + guardrail checker~~ — **done**
7. ~~Router~~ — **done** (agent roster files still stubs — see §3, §7)
8. Audit logger — **partially done**; `router.py` writes `AuditLogEntry` directly, standalone `audit/logger.py` not extracted, functionally complete either way
9. ~~WhatsApp + email + voice + mandate retry channels~~ — **done**, all four are live integrations
10. Vector store + similarity retrieval — **not started**
11. Promise-to-pay tracker + strategy feedback — **not started**
12. **Dashboard — IN PROGRESS, starting now.** Being built against mock/static data first (summary view → drill-down → exception list, per the original order). A teammate will wire it to the real FastAPI backend (`GET /events`, `GET /events/{id}`, both already built and returning real data) afterward — that handoff is an explicit, deliberate checkpoint, not an oversight. Don't jump ahead and wire live data into the dashboard build without that handoff conversation happening first.
13. Inject 2–3 deliberate failure scenarios, verify graceful degradation end-to-end — **not started**
14. Record the pitch video last — **not started**

**Extra work done beyond the original numbered list**: `backend/main.py` (FastAPI entrypoint, read endpoints for the dashboard), `backend/pipeline.py` (orchestration layer), `backend/poller.py` (time-window detection for `checkout_abandoned`/`receivable_overdue`, which the original plan mentioned only vaguely under "Detect" and never gave its own build step).

---

## 10. What "done" looks like for each component (acceptance criteria)

- **Webhook handler**: rejects unsigned/invalid-signature requests ✅, normalizes subscribed event types into `RevenueEvent` ✅, handles duplicate delivery without creating a duplicate action ✅.
- **Diagnosis**: rule-based lookup resolves ~90.3% of the synthetic batch (verified by direct test), remaining ~9.7% correctly falls through to the LLM ✅, `diagnosis_method`/`diagnosis_confidence` populated on every event ✅.
- **Severity + Router**: every event gets a `severity_score` ✅, routing is deterministic and reproducible ✅ (verified: 10/10 guardrail smoke test cases correct).
- **Guardrails**: weekly cap / cooloff / no-contact-hours / failed-attempt-threshold all verified blocking correctly ✅. Opt-out and negative-sentiment guardrails exist in code but **cannot currently fire** — no data source feeds them (see §5 gap). Not done.
- **Audit log**: full chain is written for every event, fired or blocked ✅. Not yet exposed end-to-end through a dashboard (dashboard doesn't exist yet as of this update).
- **Dashboard**: not yet built. Acceptance criteria unchanged from original plan once built: summary numbers must match what's actually in the DB, no hardcoded/demo numbers in the final wired version; exception list must show real unresolved cases.

---

## 11. Things to explicitly avoid

- Don't let the LLM write to the database directly — it returns a diagnosis/copy, code decides what happens next.
- Don't add a "skip guardrails for demo" flag anywhere in executable code paths.
- Don't hide or filter out the deliberately-noisy synthetic records to make metrics look cleaner.
- ~~Don't build live voice calling unless every other component is done early~~ — superseded: live voice was built early by explicit choice; all other core backend components were solid at that point, so this was a deliberate acceleration, not a corner cut. If the guardrail/opt-out gap in §5 isn't closed before the demo, be honest about that gap in the pitch rather than implying full guardrail coverage.
- Don't attempt to literally process hundreds of thousands of records for the demo — the 500k-scale story belongs in `docs/architecture.md` §"On scale," not in runtime code for this submission.
- **New**: don't wire the dashboard to live backend data until the explicit handoff conversation with the teammate taking that over happens — build against mock data until then (see §9, step 12).

---

## 12. Reference

Full architecture doc: `docs/architecture.md` — treat this file (`CLAUDE.md`) as more current where the two disagree; every place they've diverged is called out explicitly in §3, §4, §5, §6 above rather than left as a silent inconsistency.
