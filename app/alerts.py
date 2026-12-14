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
BASE_URL = os.getenv("BASE_URL", "http://192.168.100.107:8000").strip().rstrip("/")

DEAL_SCORE_EXPR = """
    GREATEST(
        0,
        LEAST(
            100,
            ROUND(
                (
                    CASE
                        WHEN COALESCE((l.metadata->>'in_floodplain')::boolean, FALSE) = TRUE THEN 0
                        ELSE GREATEST(0, LEAST(30, (100 - COALESCE(NULLIF(l.metadata->>'wetland_pct', '')::numeric, 50)) * 0.30))
                    END
                    + CASE WHEN (COALESCE((l.metadata->>'borders_public_land')::boolean, FALSE) = TRUE OR COALESCE((l.metadata->>'borders_mfl')::boolean, FALSE) = TRUE) THEN 25 ELSE 0 END
                    + CASE WHEN COALESCE((l.metadata->>'has_road_frontage')::boolean, FALSE) = TRUE THEN 15 ELSE 0 END
                    + CASE
                        WHEN NULLIF(l.metadata->>'bid_to_fmv_pct', '')::numeric IS NULL THEN 0
                        WHEN NULLIF(l.metadata->>'bid_to_fmv_pct', '')::numeric <= 50 THEN 15
                        WHEN NULLIF(l.metadata->>'bid_to_fmv_pct', '')::numeric <= 80 THEN 9
                        WHEN NULLIF(l.metadata->>'bid_to_fmv_pct', '')::numeric <= 100 THEN 4
                        ELSE 0
                    END
                    + CASE
                        WHEN COALESCE(l.acreage, NULLIF(l.metadata->>'acres', '')::numeric, 0) >= 10 THEN 10
                        WHEN COALESCE(l.acreage, NULLIF(l.metadata->>'acres', '')::numeric, 0) >= 2 THEN 5
                        ELSE 0
                    END
                    + CASE
                        WHEN COALESCE((l.metadata->>'has_improvements')::boolean, FALSE) = TRUE THEN -10
                        ELSE 5
                    END
                )::numeric,
                0
            )::int
        )
    )
"""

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
            ADD COLUMN IF NOT EXISTS max_bid_to_fmv_pct NUMERIC,
            ADD COLUMN IF NOT EXISTS min_deal_score INTEGER,
            ADD COLUMN IF NOT EXISTS source_slug TEXT,
            ADD COLUMN IF NOT EXISTS exclude_source TEXT,
            ADD COLUMN IF NOT EXISTS hide_dot BOOLEAN NOT NULL DEFAULT FALSE;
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
        url=BASE_URL,
    )


def _run_alert_pass(cur, alert_type: str, extra_where: str, subject_prefix: str) -> int:
    sent = 0
    cur.execute(
        f"""
        SELECT
            r.id, r.name, r.channel, r.target,
            l.id, TRIM(COALESCE(l.state, '')), l.county, l.title,
            COALESCE(l.metadata->>'catalog_url', l.url),
            COALESCE(l.metadata->>'bid_display', CASE WHEN l.min_bid IS NOT NULL THEN '$' || ROUND(l.min_bid, 0)::text END),
            COALESCE(
                l.metadata->>'acres_display',
                CASE WHEN l.acreage IS NOT NULL THEN ROUND(l.acreage, 2)::text || ' ac' END
            ),
            l.price_per_acre,
            l.closing_at,
            COALESCE((l.metadata->>'borders_public_land')::boolean, FALSE),
            COALESCE(l.metadata->>'public_land_name', ''),
            COALESCE((l.metadata->>'borders_mfl')::boolean, FALSE),
            COALESCE((l.metadata->>'has_road_frontage')::boolean, FALSE),
            COALESCE(l.metadata->>'road_name', ''),
            NULLIF(l.metadata->>'wetland_pct', '')::numeric,
            COALESCE((l.metadata->>'in_floodplain')::boolean, FALSE),
            NULLIF(l.metadata->>'floodplain_pct', '')::numeric,
            COALESCE(l.metadata->'flood_zones', '[]'::jsonb),
            COALESCE(
                l.deal_score,
                CASE WHEN (NULLIF(l.metadata->>'spatial_checked_at', '') IS NOT NULL OR COALESCE((l.metadata->>'spatial_checked')::boolean, FALSE) = TRUE) THEN ({DEAL_SCORE_EXPR}) END
            ) AS deal_score
        FROM alert_rules r
        JOIN listings l
          ON (NULLIF(TRIM(COALESCE(r.state, '')), '') IS NULL OR UPPER(TRIM(COALESCE(l.state, ''))) = UPPER(TRIM(r.state)))
         AND (r.county IS NULL OR LOWER(r.county) = LOWER(l.county))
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
         AND (
               r.min_deal_score IS NULL
               OR COALESCE(
                   l.deal_score,
                   CASE WHEN (NULLIF(l.metadata->>'spatial_checked_at', '') IS NOT NULL OR COALESCE((l.metadata->>'spatial_checked')::boolean, FALSE) = TRUE)
                        THEN ({DEAL_SCORE_EXPR})
                   END
               ) >= r.min_deal_score
             )
         AND (
               NULLIF(TRIM(COALESCE(r.source_slug, '')), '') IS NULL
               OR EXISTS (
                   SELECT 1 FROM sources src
                   WHERE src.id = l.source_id
                     AND LOWER(src.slug) = LOWER(TRIM(r.source_slug))
               )
             )
         AND (
               NOT COALESCE(r.hide_dot, FALSE)
               OR NOT EXISTS (
                   SELECT 1 FROM sources src
                   WHERE src.id = l.source_id
                     AND LOWER(src.slug) = 'wi_dot_surplus'
               )
             )
         AND (
               NULLIF(TRIM(COALESCE(r.exclude_source, '')), '') IS NULL
               OR NOT EXISTS (
                   SELECT 1 FROM sources src
                   WHERE src.id = l.source_id
                     AND LOWER(src.slug) = ANY(
                         SELECT LOWER(TRIM(x))
                         FROM unnest(string_to_array(r.exclude_source, ',')) AS x
                         WHERE TRIM(x) <> ''
                     )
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
        rule_id, rule_name, channel, target, listing_id, state, county, title, url,
        bid, acres, price_per_acre, closing_at, borders_public, public_name, borders_mfl, has_road, road_name, wetland_pct, in_floodplain, floodplain_pct, flood_zones, deal_score
    ) in matches:
        close_str = closing_at.strftime("Ends %b %d, %I:%M %p") if closing_at else None
        spatial_tags = []
        if deal_score is not None:
            spatial_tags.append(f"Score {deal_score}/100")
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

        loc_label = f"{county} County, {state}" if (county and state) else (f"{county} County" if county else state)
        ppa_str = f"${round(float(price_per_acre)):,}/ac" if price_per_acre is not None else None
        details = " | ".join(
            part for part in (loc_label, acres, bid, ppa_str, close_str, *spatial_tags) if part
        )
        body = f"{title}\n{details}"
        try:
            send_notification(channel, target, f"{subject_prefix}: {rule_name}", body, f"{BASE_URL}/listing/{listing_id}")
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