"""
Recovery Copilot — Synthetic Dataset Generator
Razorpay AI Buildathon — Track 03: AI Revenue Recovery

Generates a realistic batch of at-risk revenue events across four sources:
  - payment_failed        (card/UPI/netbanking payment failures)
  - checkout_abandoned    (order created, never paid)
  - subscription_failed   (recurring mandate failures)
  - receivable_overdue    (B2B payment link unpaid past due date)

Built on Razorpay's REAL error response schema:
  { code, description, source, step, reason, metadata }
Reference: https://razorpay.com/docs/errors/

Deliberately injects noise so downstream diagnosis/metrics are honest,
not cherry-picked:
  - ~8% ambiguous/generic error reasons (forces LLM fallback, not pure rules)
  - ~4% duplicate events (same payment retried, webhook fired twice)
  - ~5% "redemption" cases: customer pays AFTER the agent would have given up
  - ~3% missing/partial customer contact info (tests graceful degradation)
"""

import json
import random
import uuid
from datetime import datetime, timedelta

random.seed(42)  # reproducible batch — judges can re-run and get the same data

# ---------------------------------------------------------------------------
# 1. Real Razorpay error taxonomy (code, reason, source, step) — sampled from
#    documented values. Weighted to reflect realistic failure distribution.
# ---------------------------------------------------------------------------
PAYMENT_ERRORS = [
    # (code, reason, source, step, weight, diagnosed_cause)
    ("BAD_REQUEST_ERROR", "insufficient_funds", "customer", "payment_authorization", 22, "insufficient_funds"),
    ("GATEWAY_ERROR", "payment_declined", "bank", "payment_authorization", 20, "issuer_decline"),
    ("BAD_REQUEST_ERROR", "invalid_otp", "customer", "payment_authentication", 12, "auth_failure"),
    ("GATEWAY_ERROR", "expired_card", "customer", "payment_initiation", 10, "card_expired"),
    ("GATEWAY_ERROR", "gateway_timeout", "gateway", "payment_authorization", 9, "network_timeout"),
    ("SERVER_ERROR", "bank_server_down", "bank", "payment_authorization", 7, "network_timeout"),
    ("BAD_REQUEST_ERROR", "payment_cancelled", "customer", "payment_authentication", 6, "customer_cancelled"),
    # ambiguous / generic — these should NOT resolve confidently via rules alone
    ("GATEWAY_ERROR", "payment_failed", "gateway", "payment_authorization", 8, None),
    ("SERVER_ERROR", "internal_error", "razorpay", "payment_authorization", 6, None),
]

SUBSCRIPTION_STATES = ["charged.failed", "halted", "pending"]
SEGMENTS = ["high_value", "mid_value", "long_tail"]
GEOS = ["Delhi-NCR", "Mumbai", "Bengaluru", "Hyderabad", "Chennai", "Pune", "Tier-2/3"]
CHANNELS_AVAILABLE = ["whatsapp+email", "email_only", "whatsapp_only", "phone_only"]

FIRST_NAMES = ["Aarav", "Priya", "Rohan", "Ananya", "Vikram", "Sneha", "Karan", "Meera",
               "Arjun", "Divya", "Sanjay", "Pooja", "Rajesh", "Kavya", "Amit", "Ritu"]
LAST_NAMES = ["Sharma", "Patel", "Reddy", "Nair", "Gupta", "Iyer", "Singh", "Rao",
              "Mehta", "Joshi", "Kumar", "Verma"]


def weighted_choice(items):
    weights = [i[4] for i in items]
    return random.choices(items, weights=weights, k=1)[0]


def gen_customer(idx, partial_info=False):
    name = f"{random.choice(FIRST_NAMES)} {random.choice(LAST_NAMES)}"
    phone = f"+91{random.randint(7000000000, 9999999999)}"
    email = f"{name.split()[0].lower()}.{name.split()[1].lower()}{idx}@example.com"
    customer = {
        "id": f"cust_{idx:04d}",
        "name": name,
        "phone": phone if not partial_info else None,
        "email": email,
        "segment": random.choices(SEGMENTS, weights=[15, 35, 50])[0],
        "geography": random.choice(GEOS),
        "contact_channels": random.choice(CHANNELS_AVAILABLE) if not partial_info else "email_only",
    }
    return customer


def random_recent_datetime(max_days_back=21):
    days = random.uniform(0, max_days_back)
    return datetime.utcnow() - timedelta(days=days)


def gen_payment_failed_event(idx, customer):
    code, reason, source, step, _, diagnosed = weighted_choice(PAYMENT_ERRORS)
    amount = round(random.choice([
        random.uniform(299, 2999),       # small/consumer
        random.uniform(3000, 15000),     # mid
        random.uniform(15000, 150000),   # high-value / B2B-ish
    ]), 2)
    created_at = random_recent_datetime()
    return {
        "id": f"evt_{uuid.uuid4().hex[:10]}",
        "source_type": "payment_failed",
        "razorpay_ref_id": f"pay_{uuid.uuid4().hex[:14]}",
        "amount": amount,
        "currency": "INR",
        "customer": customer,
        "raw_error": {
            "code": code,
            "reason": reason,
            "source": source,
            "step": step,
            "description": f"Payment failed: {reason.replace('_', ' ')}",
        },
        "diagnosed_cause_expected": diagnosed,  # None = ambiguous, forces LLM fallback
        "created_at": created_at.isoformat() + "Z",
        "attempt_number": random.choices([1, 2, 3], weights=[70, 22, 8])[0],
    }


def gen_checkout_abandoned_event(idx, customer):
    amount = round(random.uniform(499, 25000), 2)
    order_created = random_recent_datetime(max_days_back=10)
    return {
        "id": f"evt_{uuid.uuid4().hex[:10]}",
        "source_type": "checkout_abandoned",
        "razorpay_ref_id": f"order_{uuid.uuid4().hex[:14]}",
        "amount": amount,
        "currency": "INR",
        "customer": customer,
        "raw_error": None,
        "order_status": "created",  # never reached 'paid'
        "minutes_since_creation": random.randint(30, 4000),
        "diagnosed_cause_expected": "checkout_abandonment",
        "created_at": order_created.isoformat() + "Z",
        "attempt_number": 1,
    }


def gen_subscription_failed_event(idx, customer):
    amount = round(random.choice([random.uniform(199, 999), random.uniform(999, 4999)]), 2)
    state = random.choices(SUBSCRIPTION_STATES, weights=[60, 30, 10])[0]
    created_at = random_recent_datetime()
    cause = "mandate_failure" if state in ("charged.failed", "halted") else None
    return {
        "id": f"evt_{uuid.uuid4().hex[:10]}",
        "source_type": "subscription_failed",
        "razorpay_ref_id": f"sub_{uuid.uuid4().hex[:14]}",
        "amount": amount,
        "currency": "INR",
        "customer": customer,
        "raw_error": {
            "code": "GATEWAY_ERROR" if state == "charged.failed" else "BAD_REQUEST_ERROR",
            "reason": "mandate_declined" if state == "charged.failed" else "mandate_paused",
            "source": "bank",
            "step": "recurring_payment",
            "description": f"Subscription {state}",
        },
        "subscription_state": state,
        "diagnosed_cause_expected": cause,
        "created_at": created_at.isoformat() + "Z",
        "attempt_number": random.choices([1, 2, 3, 4], weights=[50, 25, 15, 10])[0],
    }


def gen_receivable_overdue_event(idx, customer):
    # B2B receivables skew higher amount, longer overdue windows
    amount = round(random.uniform(25000, 500000), 2)
    due_date = random_recent_datetime(max_days_back=45)
    days_overdue = random.randint(1, 40)
    return {
        "id": f"evt_{uuid.uuid4().hex[:10]}",
        "source_type": "receivable_overdue",
        "razorpay_ref_id": f"plink_{uuid.uuid4().hex[:14]}",
        "amount": amount,
        "currency": "INR",
        "customer": customer,
        "raw_error": None,
        "payment_link_status": "created",
        "days_overdue": days_overdue,
        "diagnosed_cause_expected": "receivable_overdue",
        "created_at": due_date.isoformat() + "Z",
        "attempt_number": min(days_overdue // 10 + 1, 4),
    }


GENERATORS = {
    "payment_failed": (gen_payment_failed_event, 45),
    "checkout_abandoned": (gen_checkout_abandoned_event, 25),
    "subscription_failed": (gen_subscription_failed_event, 20),
    "receivable_overdue": (gen_receivable_overdue_event, 10),
}


def generate_batch(n=120):
    events = []
    source_pool = []
    for source_type, (_, weight) in GENERATORS.items():
        source_pool += [source_type] * weight

    for i in range(n):
        source_type = random.choice(source_pool)
        gen_fn, _ = GENERATORS[source_type]
        partial_info = random.random() < 0.03  # ~3% missing contact info
        customer = gen_customer(i, partial_info=partial_info)
        event = gen_fn(i, customer)
        events.append(event)

    # --- inject deliberate noise ---

    # ~4% duplicate events (webhook fired twice / retried same failure)
    n_dupes = max(1, int(len(events) * 0.04))
    for _ in range(n_dupes):
        original = random.choice(events)
        dupe = dict(original)
        dupe["id"] = f"evt_{uuid.uuid4().hex[:10]}"
        dupe["_is_duplicate_of"] = original["id"]
        dupe["created_at"] = (
            datetime.fromisoformat(original["created_at"].rstrip("Z")) + timedelta(minutes=random.randint(1, 15))
        ).isoformat() + "Z"
        events.append(dupe)

    # ~5% "redemption" cases: mark customer as having paid AFTER what would be
    # the agent's give-up point — tests whether your stopping rules are too
    # aggressive, and gives you an honest "near-miss" story for the pitch
    n_redemptions = max(1, int(len(events) * 0.05))
    redemption_candidates = [e for e in events if e["source_type"] in ("payment_failed", "subscription_failed")]
    for e in random.sample(redemption_candidates, min(n_redemptions, len(redemption_candidates))):
        e["_ground_truth_outcome"] = "paid_after_agent_stopped"
        e["_ground_truth_note"] = "Customer completed payment independently, after agent's max-retry window closed."

    random.shuffle(events)
    return events


def summarize(events):
    by_source = {}
    ambiguous = 0
    dupes = 0
    redemptions = 0
    total_at_risk = 0.0
    for e in events:
        by_source[e["source_type"]] = by_source.get(e["source_type"], 0) + 1
        if e.get("diagnosed_cause_expected") is None:
            ambiguous += 1
        if "_is_duplicate_of" in e:
            dupes += 1
        if e.get("_ground_truth_outcome") == "paid_after_agent_stopped":
            redemptions += 1
        total_at_risk += e["amount"]

    print("=== Dataset Summary ===")
    print(f"Total events: {len(events)}")
    for k, v in by_source.items():
        print(f"  {k}: {v}")
    print(f"Ambiguous cases (forces LLM fallback): {ambiguous} ({ambiguous/len(events)*100:.1f}%)")
    print(f"Injected duplicates: {dupes}")
    print(f"Redemption / near-miss cases: {redemptions}")
    print(f"Total ₹ at risk in batch: ₹{total_at_risk:,.2f}")


if __name__ == "__main__":
    import sys
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 120
    batch = generate_batch(n)
    with open("synthetic_events.json", "w") as f:
        json.dump(batch, f, indent=2)
    summarize(batch)
    print(f"\nWritten to synthetic_events.json")
