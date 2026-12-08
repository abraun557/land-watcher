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

SOLD_EXPR = (
    "(COALESCE(l.metadata->>'status', '') = 'sold' "
    "OR NULLIF(l.metadata->>'winning_bid', '') IS NOT NULL "
    "OR (l.closing_at IS NOT NULL AND l.closing_at < NOW()) "
    "OR STRPOS(LOWER(l.title), '[sold') > 0)"
)

REDEMPTION_EXPR = (
    "(COALESCE(l.metadata->>'status', '') = 'redemption' "
    "OR STRPOS(LOWER(l.title), '[redemption') > 0)"
)


def ensure_alert_rule_columns(cur) -> None:
    cur.execute(
        """
        ALTER TABLE alert_rules
            ADD COLUMN IF NOT EXISTS require_public_land BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS require_mfl BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS require_road_frontage BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS include_redemption BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS max_wetland_pct NUMERIC,
            ADD COLUMN IF NOT EXISTS exclude_floodplain BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS require_any_public_access BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS raw_land_only BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS max_bid_to_fmv_pct NUMERIC;
        """
    )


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


def _run_alert_pass(cur, alert_type: str, extra_where: str, subject_prefix: str) -> int:
    sent = 0
    cur.execute(
        f"""
        SELECT
            r.id, r.name, r.channel, r.target,
            l.id, l.county, l.title,
            COALESCE(l.metadata->>'catalog_url', l.url),
            l.metadata->>'bid_display',
            COALESCE(
                l.metadata->>'acres_display',
                CASE WHEN l.acreage IS NOT NULL THEN ROUND(l.acreage, 2)::text || ' ac' END
            ),
            l.closing_at,
            COALESCE((l.metadata->>'borders_public_land')::boolean, FALSE),
            COALESCE(l.metadata->>'public_land_name', ''),
            COALESCE((l.metadata->>'borders_mfl')::boolean, FALSE),
            COALESCE((l.metadata->>'has_road_frontage')::boolean, FALSE),
            COALESCE(l.metadata->>'road_name', ''),
            NULLIF(l.metadata->>'wetland_pct', '')::numeric,
            COALESCE((l.metadata->>'in_floodplain')::boolean, FALSE),
            NULLIF(l.metadata->>'floodplain_pct', '')::numeric,
            COALESCE(l.metadata->'flood_zones', '[]'::jsonb)
        FROM alert_rules r
        JOIN listings l
          ON (r.county IS NULL OR LOWER(r.county) = LOWER(l.county))
         AND (
               r.max_bid IS NULL
               OR COALESCE(l.min_bid, NULLIF(l.metadata->>'min_bid', '')::numeric) <= r.max_bid
             )
         AND (
               r.min_acreage IS NULL
               OR COALESCE(l.acreage, NULLIF(l.metadata->>'acres', '')::numeric) >= r.min_acreage
             )
         AND (
               NOT COALESCE(r.require_public_land, FALSE)
               OR COALESCE((l.metadata->>'borders_public_land')::boolean, FALSE) = TRUE
             )
         AND (
               NOT COALESCE(r.require_mfl, FALSE)
               OR COALESCE((l.metadata->>'borders_mfl')::boolean, FALSE) = TRUE
             )
         AND (
               NOT COALESCE(r.require_road_frontage, FALSE)
               OR COALESCE((l.metadata->>'has_road_frontage')::boolean, FALSE) = TRUE
             )
         AND (
               COALESCE(r.include_redemption, FALSE) = TRUE
               OR NOT {REDEMPTION_EXPR}
             )
         AND (
               r.max_wetland_pct IS NULL
               OR (
                   NULLIF(l.metadata->>'wetland_pct', '') IS NOT NULL
                   AND (l.metadata->>'wetland_pct')::numeric <= r.max_wetland_pct
               )
             )
         AND (
               NOT COALESCE(r.exclude_floodplain, FALSE)
               OR (
                   l.metadata ? 'in_floodplain'
                   AND COALESCE((l.metadata->>'in_floodplain')::boolean, FALSE) = FALSE
               )
             )
         AND (
               NOT COALESCE(r.require_any_public_access, FALSE)
               OR COALESCE((l.metadata->>'borders_public_land')::boolean, FALSE) = TRUE
               OR COALESCE((l.metadata->>'borders_mfl')::boolean, FALSE) = TRUE
             )
         AND (
               NOT COALESCE(r.raw_land_only, FALSE)
               OR COALESCE((l.metadata->>'has_improvements')::boolean, FALSE) = FALSE
             )
         AND (
               r.max_bid_to_fmv_pct IS NULL
               OR (
                   NULLIF(l.metadata->>'bid_to_fmv_pct', '') IS NOT NULL
                   AND (l.metadata->>'bid_to_fmv_pct')::numeric <= r.max_bid_to_fmv_pct
               )
             )
        LEFT JOIN alert_deliveries d
          ON d.rule_id = r.id
         AND d.listing_id = l.id
         AND d.alert_type = %s
        LEFT JOIN users u ON u.id = r.user_id
        WHERE r.is_active = TRUE
          AND (r.user_id IS NULL OR u.is_admin = TRUE OR u.plan = 'pro')
          AND r.trigger_type IN (%s, 'both')
          AND NOT {SOLD_EXPR}
          AND d.id IS NULL
          {extra_where};
        """,
        (alert_type, alert_type),
    )
    matches = cur.fetchall()

    for (
        rule_id, rule_name, channel, target, listing_id, county, title, url,
        bid, acres, closing_at, borders_public, public_name, borders_mfl, has_road, road_name, wetland_pct, in_floodplain, floodplain_pct, flood_zones
    ) in matches:
        close_str = closing_at.strftime("Ends %b %d, %I:%M %p") if closing_at else None
        spatial_tags = []
        if borders_public:
            spatial_tags.append(f"Public Land: {public_name}" if public_name else "Public Land")
        if borders_mfl:
            spatial_tags.append("MFL Open")
        if has_road:
            spatial_tags.append(f"Road: {road_name}" if road_name else "Road Frontage")
        if wetland_pct is not None:
            spatial_tags.append(f"{round(float(wetland_pct))}% Wetland")
        if in_floodplain:
            zones = f" ({", ".join(flood_zones)})" if flood_zones else ""
            fp_pct = f" {round(float(floodplain_pct))}%" if floodplain_pct is not None else ""
            spatial_tags.append(f"Floodplain{fp_pct}{zones}")

        details = " | ".join(
            part for part in (f"{county} County", acres, bid, close_str, *spatial_tags) if part
        )
        body = f"{title}\n{details}"
        try:
            send_notification(channel, target, f"{subject_prefix}: {rule_name}", body, url)
            cur.execute(
                """
                INSERT INTO alert_deliveries (rule_id, listing_id, alert_type)
                VALUES (%s, %s, %s)
                ON CONFLICT (rule_id, listing_id, alert_type) DO NOTHING;
                """,
                (rule_id, listing_id, alert_type),
            )
            sent += 1
        except Exception as exc:
            print(f"[alerts] Failed {alert_type} rule {rule_id} / listing {listing_id}: {exc}")

    return sent


def dispatch_alerts() -> int:
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            ensure_alert_rule_columns(cur)
            new_sent = _run_alert_pass(
                cur,
                alert_type="new",
                extra_where="",
                subject_prefix="Land Watcher",
            )
            ending_sent = _run_alert_pass(
                cur,
                alert_type="ending_24h",
                extra_where="AND l.closing_at IS NOT NULL AND l.closing_at > NOW() AND l.closing_at <= NOW() + INTERVAL '24 hours'",
                subject_prefix="Ending in 24h",
            )
        conn.commit()
    return new_sent + ending_sent