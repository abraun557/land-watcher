import json
import os
from datetime import datetime, timezone
import psycopg
import stripe
from app.auth import ensure_saas_schema

STRIPE_SECRET_KEY = (os.getenv("STRIPE_SECRET_KEY") or "").strip()
STRIPE_WEBHOOK_SECRET = (os.getenv("STRIPE_WEBHOOK_SECRET") or "").strip()
STRIPE_PRO_MONTHLY_PRICE_ID = (os.getenv("STRIPE_PRO_MONTHLY_PRICE_ID") or "").strip()
STRIPE_PRO_ANNUAL_PRICE_ID = (os.getenv("STRIPE_PRO_ANNUAL_PRICE_ID") or "").strip()
STRIPE_PRO_PRICE_ID = (os.getenv("STRIPE_PRO_PRICE_ID") or "").strip()

if STRIPE_SECRET_KEY:
    stripe.api_key = STRIPE_SECRET_KEY


def resolve_price_id(interval: str = "monthly") -> str:
    if interval == "annual" and STRIPE_PRO_ANNUAL_PRICE_ID:
        return STRIPE_PRO_ANNUAL_PRICE_ID
    if STRIPE_PRO_MONTHLY_PRICE_ID:
        return STRIPE_PRO_MONTHLY_PRICE_ID
    return STRIPE_PRO_PRICE_ID


def create_checkout_session(database_url: str, user: dict, base_url: str, interval: str = "monthly") -> str:
    if not STRIPE_SECRET_KEY:
        raise RuntimeError("STRIPE_SECRET_KEY is not configured")
    price_id = resolve_price_id(interval)
    if not price_id:
        raise RuntimeError("Stripe Pro price ID is not configured")

    customer_id = user.get("stripe_customer_id")
    if not customer_id:
        customer = stripe.Customer.create(
            email=user["email"],
            metadata={"land_watcher_user_id": str(user["id"])},
        )
        customer_id = customer["id"]
        with psycopg.connect(database_url) as conn:
            with conn.cursor() as cur:
                ensure_saas_schema(cur)
                cur.execute(
                    "UPDATE users SET stripe_customer_id = %s WHERE id = %s;",
                    (customer_id, user["id"]),
                )
            conn.commit()

    session = stripe.checkout.Session.create(
        mode="subscription",
        customer=customer_id,
        client_reference_id=str(user["id"]),
        line_items=[{"price": price_id, "quantity": 1}],
        success_url=f"{base_url.rstrip('/')}/account?checkout=success",
        cancel_url=f"{base_url.rstrip('/')}/account?checkout=cancel",
        metadata={"user_id": str(user["id"]), "plan": "pro"},
    )
    return session.url


def create_portal_session(user: dict, base_url: str) -> str:
    if not STRIPE_SECRET_KEY:
        raise RuntimeError("STRIPE_SECRET_KEY is not configured")
    customer_id = user.get("stripe_customer_id")
    if not customer_id:
        raise RuntimeError("No Stripe customer found for this account")
    portal = stripe.billing_portal.Session.create(
        customer=customer_id,
        return_url=f"{base_url.rstrip('/')}/account",
    )
    return portal.url


def _ts_to_dt(ts: int | None):
    if not ts:
        return None
    return datetime.fromtimestamp(int(ts), tz=timezone.utc)


def handle_stripe_webhook(database_url: str, raw_body: bytes, sig_header: str | None) -> dict:
    if not STRIPE_SECRET_KEY or not STRIPE_WEBHOOK_SECRET:
        raise RuntimeError("Stripe webhook secret is not configured")

    stripe.Webhook.construct_event(raw_body, sig_header, STRIPE_WEBHOOK_SECRET)
    event = json.loads(raw_body)
    event_id = event["id"]
    event_type = event["type"]
    obj = event["data"]["object"]

    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cur:
            ensure_saas_schema(cur)
            cur.execute(
                "INSERT INTO stripe_events (event_id, event_type) VALUES (%s, %s) ON CONFLICT DO NOTHING RETURNING event_id;",
                (event_id, event_type),
            )
            if cur.fetchone() is None:
                conn.commit()
                return {"duplicate": True, "event_id": event_id}

            if event_type == "checkout.session.completed":
                uid_raw = obj.get("client_reference_id") or (obj.get("metadata") or {}).get("user_id")
                customer_id = obj.get("customer")
                sub_id = obj.get("subscription")
                if uid_raw:
                    cur.execute(
                        """
                        UPDATE users
                        SET plan = 'pro',
                            subscription_status = 'active',
                            stripe_customer_id = COALESCE(%s, stripe_customer_id),
                            stripe_subscription_id = COALESCE(%s, stripe_subscription_id)
                        WHERE id = %s;
                        """,
                        (customer_id, sub_id, int(uid_raw)),
                    )
                elif customer_id:
                    cur.execute(
                        """
                        UPDATE users
                        SET plan = 'pro',
                            subscription_status = 'active',
                            stripe_subscription_id = COALESCE(%s, stripe_subscription_id)
                        WHERE stripe_customer_id = %s;
                        """,
                        (sub_id, customer_id),
                    )

            elif event_type in ("customer.subscription.updated", "customer.subscription.deleted"):
                customer_id = obj.get("customer")
                sub_id = obj.get("id")
                status = (obj.get("status") or "").lower()
                period_end = _ts_to_dt(obj.get("current_period_end") or ((obj.get("items") or {}).get("data") or [{}])[0].get("current_period_end"))
                is_active = event_type == "customer.subscription.updated" and status in ("active", "trialing")
                new_plan = "pro" if is_active else "free"
                cur.execute(
                    """
                    UPDATE users
                    SET plan = %s,
                        subscription_status = %s,
                        current_period_end = %s,
                        stripe_subscription_id = COALESCE(%s, stripe_subscription_id)
                    WHERE stripe_customer_id = %s OR stripe_subscription_id = %s;
                    """,
                    (new_plan, status, period_end, sub_id, customer_id, sub_id),
                )

            elif event_type == "invoice.payment_failed":
                customer_id = obj.get("customer")
                sub_id = obj.get("subscription")
                if customer_id or sub_id:
                    cur.execute(
                        """
                        UPDATE users
                        SET subscription_status = 'past_due'
                        WHERE stripe_customer_id = %s OR stripe_subscription_id = %s;
                        """,
                        (customer_id, sub_id),
                    )

        conn.commit()

    return {"received": True, "event_id": event_id, "type": event_type}
