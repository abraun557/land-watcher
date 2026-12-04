import os
import httpx
import psycopg

DATABASE_URL = os.getenv("DATABASE_URL")


def _send_notification(channel: str, target: str, title: str, body: str, url: str) -> None:
    if channel == "discord":
        payload = {"content": f"**{title}**\n{body}\n{url}"}
        httpx.post(target, json=payload, timeout=10).raise_for_status()
    else:
        httpx.post(
            target,
            content=body.encode("utf-8"),
            headers={"Title": title, "Click": url},
            timeout=10,
        ).raise_for_status()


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
                    _send_notification(channel, target, f"Land Watcher: {rule_name}", body, url)
                    cur.execute(
                        "INSERT INTO alert_deliveries (rule_id, listing_id) VALUES (%s, %s) ON CONFLICT DO NOTHING;",
                        (rule_id, listing_id),
                    )
                    sent_count += 1
                except Exception as exc:
                    print(f"[alerts] Failed rule {rule_id} / listing {listing_id}: {exc}")

        conn.commit()
    return sent_count