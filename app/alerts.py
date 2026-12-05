import json
import os
import apprise
import psycopg
from pywebpush import webpush

DATABASE_URL = os.getenv("DATABASE_URL")
SMTP_URL = os.getenv("SMTP_URL", "").strip()
TWILIO_URL = os.getenv("TWILIO_URL", "").strip()
VAPID_PRIVATE_KEY = os.getenv("VAPID_PRIVATE_KEY", "").strip()
VAPID_SUBJECT = os.getenv("VAPID_SUBJECT", "mailto:admin@example.com").strip()


def _build_apprise_url(channel: str, target: str) -> str:
    target = target.strip()
    if channel == "email":
        if not SMTP_URL:
            raise ValueError("SMTP_URL is not configured in .env")
        sep = "&" if "?" in SMTP_URL else "?"
        return f"{SMTP_URL}{sep}to={target}"

    if channel == "sms":
        if not TWILIO_URL:
            raise ValueError("TWILIO_URL is not configured in .env")
        return f"{TWILIO_URL.rstrip('/')}/{target}"

    if channel == "ntfy":
        if target.startswith("https://"):
            return target.replace("https://", "ntfys://", 1)
        if target.startswith("http://"):
            return target.replace("http://", "ntfy://", 1)
        return target

    # Discord webhooks and raw Apprise URLs work natively
    return target


def send_notification(channel: str, target: str, title: str, body: str, url: str) -> None:
    if channel == "push":
        if not VAPID_PRIVATE_KEY:
            raise ValueError("VAPID_PRIVATE_KEY is not configured in .env")
        subscription = json.loads(target)
        payload = json.dumps({"title": title, "body": body, "url": url})
        webpush(
            subscription_info=subscription,
            data=payload,
            vapid_private_key=VAPID_PRIVATE_KEY,
            vapid_claims={"sub": VAPID_SUBJECT},
            ttl=3600,
        )
        return

    apobj = apprise.Apprise()
    apprise_url = _build_apprise_url(channel, target)
    if not apobj.add(apprise_url):
        raise ValueError(f"Invalid target for channel '{channel}'")

    full_body = f"{body}\n{url}" if url else body
    if not apobj.notify(title=title, body=full_body):
        raise RuntimeError(f"Apprise failed to deliver via '{channel}'")


def send_test_alert(rule_id: int) -> None:
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT name, channel, target FROM alert_rules WHERE id = %s;",
                (rule_id,),
            )
            row = cur.fetchone()
    if not row:
        raise ValueError("Alert rule not found")

    rule_name, channel, target = row
    send_notification(
        channel=channel,
        target=target,
        title=f"Land Watcher Test: {rule_name}",
        body="Test alert from Land Watcher.",
        url="http://192.168.100.107:8000",
    )


def dispatch_alerts() -> int:
    sent_count = 0
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    r.id, r.name, r.channel, r.target,
                    l.id, l.county, l.title,
                    COALESCE(l.metadata->>'catalog_url', l.url),
                    l.metadata->>'bid_display',
                    l.metadata->>'acres_display'
                FROM alert_rules r
                JOIN listings l
                  ON (r.county IS NULL OR LOWER(r.county) = LOWER(l.county))
                 AND (r.max_bid IS NULL OR (l.metadata->>'min_bid')::numeric <= r.max_bid)
                LEFT JOIN alert_deliveries d
                  ON d.rule_id = r.id AND d.listing_id = l.id
                WHERE r.is_active = TRUE
                  AND d.id IS NULL;
                """
            )
            matches = cur.fetchall()

            for rule_id, rule_name, channel, target, listing_id, county, title, url, bid, acres in matches:
                details = " | ".join(part for part in (f"{county} County", acres, bid) if part)
                body = f"{title}\n{details}"
                try:
                    send_notification(channel, target, f"Land Watcher: {rule_name}", body, url)
                    cur.execute(
                        "INSERT INTO alert_deliveries (rule_id, listing_id) VALUES (%s, %s) ON CONFLICT DO NOTHING;",
                        (rule_id, listing_id),
                    )
                    sent_count += 1
                except Exception as exc:
                    print(f"[alerts] Failed rule {rule_id} / listing {listing_id}: {exc}")

        conn.commit()
    return sent_count