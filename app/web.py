import csv
import io
import json
import os
from xml.sax.saxutils import escape as xml_escape
import psycopg
from fastapi import BackgroundTasks, FastAPI, Form, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from app.alerts import dispatch_alerts, ensure_alert_rule_columns, send_test_alert
from app.county_portals import get_portal_links
from app.auth import (
    ADMIN_EMAIL,
    SESSION_COOKIE_NAME,
    SESSION_MAX_AGE,
    assign_orphan_records_to_user,
    create_session_token,
    ensure_saas_schema,
    get_current_user,
    hash_password,
    user_is_pro,
    verify_password,
)
from app.billing import STRIPE_PRO_ANNUAL_PRICE_ID, create_checkout_session, create_portal_session, handle_stripe_webhook
from app.spatial import tag_parcels_spatial
from app.tasks import geocode_wi_parcels, scrape_source

DATABASE_URL = os.getenv("DATABASE_URL")
VAPID_PUBLIC_KEY = os.getenv("VAPID_PUBLIC_KEY", "").strip()
BASE_URL = (os.getenv("BASE_URL") or "").strip().rstrip("/")
COOKIE_SECURE = (os.getenv("COOKIE_SECURE") or "").strip().lower() in ("1", "true", "yes", "on")


def _resolve_base_url(request: Request) -> str:
    if BASE_URL:
        return BASE_URL
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
    if proto and host:
        return f"{proto}://{host}".rstrip("/")
    return str(request.base_url).rstrip("/")

app = FastAPI(title="Land Watcher")
templates = Jinja2Templates(directory="app/templates")

SOLD_EXPR = (
    "(COALESCE(metadata->>'status', '') = 'sold' "
    "OR NULLIF(metadata->>'winning_bid', '') IS NOT NULL "
    "OR (closing_at IS NOT NULL AND closing_at < NOW()) "
    "OR STRPOS(LOWER(title), '[sold') > 0)"
)

REDEMPTION_EXPR = (
    "(COALESCE(metadata->>'status', '') = 'redemption' "
    "OR STRPOS(LOWER(title), '[redemption') > 0)"
)

PUBLIC_OR_MFL_EXPR = (
    "(COALESCE((metadata->>'borders_public_land')::boolean, FALSE) "
    "OR COALESCE((metadata->>'borders_mfl')::boolean, FALSE))"
)

ROAD_FRONTAGE_EXPR = "COALESCE((metadata->>'has_road_frontage')::boolean, FALSE)"
WETLAND_PCT_EXPR = "NULLIF(metadata->>'wetland_pct', '')::numeric"
NO_FLOODPLAIN_EXPR = "(metadata ? 'in_floodplain' AND COALESCE((metadata->>'in_floodplain')::boolean, FALSE) = FALSE)"
RAW_LAND_EXPR = "COALESCE((metadata->>'has_improvements')::boolean, FALSE) = FALSE"
BID_TO_FMV_EXPR = "NULLIF(metadata->>'bid_to_fmv_pct', '')::numeric"
DEAL_SCORE_EXPR = f"""
    GREATEST(
        0,
        LEAST(
            100,
            ROUND(
                (
                    CASE
                        WHEN COALESCE((metadata->>'in_floodplain')::boolean, FALSE) = TRUE THEN 0
                        ELSE GREATEST(0, LEAST(30, (100 - COALESCE(NULLIF(metadata->>'wetland_pct', '')::numeric, 50)) * 0.30))
                    END
                    + CASE WHEN {PUBLIC_OR_MFL_EXPR} THEN 25 ELSE 0 END
                    + CASE WHEN {ROAD_FRONTAGE_EXPR} THEN 15 ELSE 0 END
                    + CASE
                        WHEN NULLIF(metadata->>'bid_to_fmv_pct', '')::numeric IS NULL THEN 0
                        WHEN NULLIF(metadata->>'bid_to_fmv_pct', '')::numeric <= 50 THEN 15
                        WHEN NULLIF(metadata->>'bid_to_fmv_pct', '')::numeric <= 80 THEN 9
                        WHEN NULLIF(metadata->>'bid_to_fmv_pct', '')::numeric <= 100 THEN 4
                        ELSE 0
                    END
                    + CASE
                        WHEN COALESCE(acreage, NULLIF(metadata->>'acres', '')::numeric, 0) >= 10 THEN 10
                        WHEN COALESCE(acreage, NULLIF(metadata->>'acres', '')::numeric, 0) >= 2 THEN 5
                        ELSE 0
                    END
                    + CASE
                        WHEN COALESCE((metadata->>'has_improvements')::boolean, FALSE) = TRUE THEN -10
                        ELSE 5
                    END
                )::numeric,
                0
            )::int
        )
    )
"""

SW_JS = """
self.addEventListener('push', event => {
  const data = event.data ? event.data.json() : {};
  event.waitUntil(
    self.registration.showNotification(data.title || 'Land Watcher', {
      body: data.body || '',
      data: { url: data.url || '/' }
    })
  );
});

self.addEventListener('notificationclick', event => {
  event.notification.close();
  event.waitUntil(clients.openWindow(event.notification.data.url || '/'));
});
""".strip()


class WatchlistUpdate(BaseModel):
    is_saved: bool | None = None
    notes: str | None = None


def _saved_subquery(user: dict | None) -> tuple[str, list]:
    if not user:
        return "FALSE::boolean AS is_saved, ''::text AS notes", []
    return (
        "COALESCE(usp.listing_id IS NOT NULL, FALSE) AS is_saved, COALESCE(usp.notes, '') AS notes",
        [],
    )

def _saved_join(user: dict | None) -> tuple[str, list]:
    if not user:
        return "", []
    return " LEFT JOIN user_saved_parcels usp ON usp.listing_id = listings.id AND usp.user_id = %s ", [user["id"]]



def _source_filter_sql(source_slug: str, exclude_source: str, hide_dot: bool, alias: str = "listings") -> tuple[str, list]:
    clauses: list[str] = []
    args: list = []
    slug = (source_slug or "").strip().lower()
    excluded = [s.strip().lower() for s in (exclude_source or "").split(",") if s.strip()]
    if hide_dot and "wi_dot_surplus" not in excluded:
        excluded.append("wi_dot_surplus")
    if slug:
        clauses.append(f"EXISTS (SELECT 1 FROM sources src WHERE src.id = {alias}.source_id AND LOWER(src.slug) = %s)")
        args.append(slug)
    if excluded:
        placeholders = ", ".join(["%s"] * len(excluded))
        clauses.append(f"NOT EXISTS (SELECT 1 FROM sources src WHERE src.id = {alias}.source_id AND LOWER(src.slug) IN ({placeholders}))")
        args.extend(excluded)
    return ("".join(f" AND {c}" for c in clauses), args)

def _parse_float(value: str) -> float | None:
    cleaned = value.strip().replace("$", "").replace(",", "")
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _fmt_winning_bid(raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        val = float(raw)
        return f"${val:,.0f}" if val.is_integer() else f"${val:,.2f}"
    except ValueError:
        return f"${raw}"


def _run_spatial_and_alerts() -> None:
    tag_parcels_spatial(limit=500)
    try:
        from app.tasks import recompute_deal_scores
        recompute_deal_scores()
    except Exception:
        pass
    dispatch_alerts()


@app.get("/login")
def login_page(request: Request):
    user = get_current_user(request)
    if user:
        return RedirectResponse(url="/", status_code=303)
    return templates.TemplateResponse(request, "login.html", {"error": None, "email": ""})


@app.post("/login")
def login_submit(request: Request, email: str = Form(...), password: str = Form(...)):
    norm_email = email.strip().lower()
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            ensure_saas_schema(cur)
            cur.execute("SELECT id, password_hash, is_admin FROM users WHERE LOWER(email) = %s;", (norm_email,))
            row = cur.fetchone()
            if not row or not verify_password(password, row[1]):
                conn.commit()
                return templates.TemplateResponse(
                    request, "login.html", {"error": "Invalid email or password.", "email": email}, status_code=401
                )
            uid, _, is_admin = row
            if ADMIN_EMAIL and norm_email == ADMIN_EMAIL and not is_admin:
                cur.execute("UPDATE users SET is_admin = TRUE, plan = 'pro' WHERE id = %s;", (uid,))
            assign_orphan_records_to_user(cur, uid)
        conn.commit()
    resp = RedirectResponse(url="/", status_code=303)
    resp.set_cookie(
        SESSION_COOKIE_NAME,
        create_session_token(uid),
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=COOKIE_SECURE,
    )
    return resp


@app.get("/signup")
def signup_page(request: Request):
    user = get_current_user(request)
    if user:
        return RedirectResponse(url="/", status_code=303)
    return templates.TemplateResponse(request, "signup.html", {"error": None, "email": ""})


@app.post("/signup")
def signup_submit(request: Request, email: str = Form(...), password: str = Form(...)):
    norm_email = email.strip().lower()
    if len(password) < 8:
        return templates.TemplateResponse(
            request, "signup.html", {"error": "Password must be at least 8 characters.", "email": email}, status_code=400
        )
    pw_hash = hash_password(password)
    is_admin = bool(ADMIN_EMAIL and norm_email == ADMIN_EMAIL)
    plan = "pro" if is_admin else "free"
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            ensure_saas_schema(cur)
            cur.execute("SELECT id FROM users WHERE LOWER(email) = %s;", (norm_email,))
            if cur.fetchone():
                conn.commit()
                return templates.TemplateResponse(
                    request, "signup.html", {"error": "An account with that email already exists.", "email": email}, status_code=400
                )
            cur.execute("SELECT COUNT(*) FROM users;")
            total_users = cur.fetchone()[0]
            cur.execute(
                """
                INSERT INTO users (email, password_hash, plan, is_admin)
                VALUES (%s, %s, %s, %s)
                RETURNING id;
                """,
                (norm_email, pw_hash, plan, is_admin),
            )
            uid = cur.fetchone()[0]
            if is_admin or total_users == 0:
                assign_orphan_records_to_user(cur, uid)
        conn.commit()
    resp = RedirectResponse(url="/", status_code=303)
    resp.set_cookie(
        SESSION_COOKIE_NAME,
        create_session_token(uid),
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=COOKIE_SECURE,
    )
    return resp


@app.post("/logout")
def logout_submit():
    resp = RedirectResponse(url="/login", status_code=303)
    resp.delete_cookie(SESSION_COOKIE_NAME, samesite="lax", secure=COOKIE_SECURE)
    return resp


@app.get("/account")
def account_page(request: Request, checkout: str = "", billing_error: str = ""):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=303)
    return templates.TemplateResponse(
        request,
        "account.html",
        {
            "user": user,
            "is_pro": user_is_pro(user),
            "checkout_status": checkout,
            "billing_error": billing_error,
            "has_annual_price": bool(STRIPE_PRO_ANNUAL_PRICE_ID),
        },
    )


@app.post("/billing/checkout")
def billing_checkout(request: Request, interval: str = Form("monthly")):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=303)
    try:
        base_url = _resolve_base_url(request)
        url = create_checkout_session(DATABASE_URL, user, base_url, interval=interval)
        return RedirectResponse(url=url, status_code=303)
    except Exception as exc:
        return RedirectResponse(url=f"/account?billing_error={exc}", status_code=303)


@app.post("/billing/portal")
def billing_portal(request: Request):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=303)
    try:
        base_url = _resolve_base_url(request)
        url = create_portal_session(user, base_url)
        return RedirectResponse(url=url, status_code=303)
    except Exception as exc:
        return RedirectResponse(url=f"/account?billing_error={exc}", status_code=303)


@app.post("/webhooks/stripe")
async def stripe_webhook(request: Request):
    raw_body = await request.body()
    sig_header = request.headers.get("stripe-signature")
    try:
        result = handle_stripe_webhook(DATABASE_URL, raw_body, sig_header)
        return JSONResponse(result)
    except Exception as exc:
        import traceback; traceback.print_exc()
        return JSONResponse({"error": str(exc)}, status_code=400)


@app.get("/sw.js")
def service_worker():
    return PlainTextResponse(SW_JS, media_type="application/javascript")


@app.get("/")
def dashboard(
    request: Request,
    state: str = "",
    county: str = "",
    q: str = "",
    max_bid: str = "",
    min_acres: str = "",
    saved: str = "",
    show_sold: str = "",
    hide_redemption: str = "",
    public_land: str = "",
    road_only: str = "",
    max_wetland: str = "",
    no_floodplain: str = "",
    raw_only: str = "",
    max_fmv_pct: str = "",
    source_slug: str = "",
    exclude_source: str = "",
    hide_dot: str = "",
    sort: str = "score",
    test: str = "",
    spatial: str = "",
):
    state = state.strip().upper()
    county = county.strip()
    q = q.strip()
    saved_only = saved.strip() == "1"
    show_sold_only = show_sold.strip() == "1"
    hide_redemption_only = hide_redemption.strip() == "1"
    public_land_only = public_land.strip() == "1"
    road_frontage_only = road_only.strip() == "1"
    max_bid_val = _parse_float(max_bid)
    min_acres_val = _parse_float(min_acres)
    max_wetland_val = _parse_float(max_wetland)
    no_floodplain_only = no_floodplain.strip() == "1"
    raw_land_only = raw_only.strip() == "1"
    max_fmv_pct_val = _parse_float(max_fmv_pct)
    source_slug_val = source_slug.strip().lower()
    exclude_source_val = exclude_source.strip()
    hide_dot_only = hide_dot.strip() == "1"
    sort_mode = (sort or "score").strip().lower()

    bid_expr = "COALESCE(min_bid, NULLIF(metadata->>'min_bid', '')::numeric)"
    acre_expr = "COALESCE(acreage, NULLIF(metadata->>'acres', '')::numeric)"

    if saved_only or public_land_only or road_frontage_only or max_wetland_val is not None or no_floodplain_only or raw_land_only or max_fmv_pct_val is not None or source_slug_val or exclude_source_val or hide_dot_only or q or (state and county):
        view_mode = "parcels"
    elif state:
        view_mode = "counties"
    else:
        view_mode = "states"

    states_summary = []
    counties_summary = []
    listings = []

    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            ensure_saas_schema(cur)
            ensure_alert_rule_columns(cur)
            current_user = get_current_user(request, cur=cur)
            is_pro = user_is_pro(current_user)
            saved_sel, saved_sel_params = _saved_subquery(current_user)
            saved_join_sql, saved_join_params = _saved_join(current_user)

            pro_gate_triggered = False
            if not is_pro:
                if (
                    public_land_only
                    or road_frontage_only
                    or max_wetland_val is not None
                    or no_floodplain_only
                    or raw_land_only
                    or max_fmv_pct_val is not None
                    or sort_mode in ("score", "discount")
                ):
                    pro_gate_triggered = True
                public_land_only = False
                road_frontage_only = False
                max_wetland_val = None
                no_floodplain_only = False
                raw_land_only = False
                max_fmv_pct_val = None
                if sort_mode not in ("bid_asc", "closing"):
                    sort_mode = "closing"
                if saved_only and not current_user:
                    saved_only = False
                    view_mode = "counties" if state else "states" 

            if view_mode == "states":
                sql = (
                    f"SELECT state, COUNT(DISTINCT county), COUNT(*), MIN({bid_expr}) "
                    "FROM listings WHERE 1=1"
                )
                params: list = []
                if max_bid_val is not None:
                    sql += f" AND {bid_expr} <= %s"
                    params.append(max_bid_val)
                if min_acres_val is not None:
                    sql += f" AND {acre_expr} >= %s"
                    params.append(min_acres_val)
                if not show_sold_only:
                    sql += f" AND NOT {SOLD_EXPR}"
                if hide_redemption_only:
                    sql += f" AND NOT {REDEMPTION_EXPR}"
                sf_sql, sf_args = _source_filter_sql(source_slug_val, exclude_source_val, hide_dot_only, "listings")
                sql += sf_sql
                params.extend(sf_args)
                sql += " GROUP BY state ORDER BY state ASC;"
                cur.execute(sql, params)
                states_summary = cur.fetchall()

            elif view_mode == "counties":
                sql = (
                    f"SELECT county, COUNT(*), MIN({bid_expr}), MIN(closing_at) "
                    "FROM listings WHERE state = %s"
                )
                params = [state]
                if max_bid_val is not None:
                    sql += f" AND {bid_expr} <= %s"
                    params.append(max_bid_val)
                if min_acres_val is not None:
                    sql += f" AND {acre_expr} >= %s"
                    params.append(min_acres_val)
                if not show_sold_only:
                    sql += f" AND NOT {SOLD_EXPR}"
                if hide_redemption_only:
                    sql += f" AND NOT {REDEMPTION_EXPR}"
                sf_sql, sf_args = _source_filter_sql(source_slug_val, exclude_source_val, hide_dot_only, "listings")
                sql += sf_sql
                params.extend(sf_args)
                sql += " GROUP BY county ORDER BY county ASC;"
                cur.execute(sql, params)
                counties_summary = cur.fetchall()

            else:
                sql = (
                    "SELECT id, state, county, title, url, "
                    "metadata->>'starts_at', closing_at, "
                    "COALESCE(metadata->>'acres_display', CASE WHEN acreage IS NOT NULL THEN ROUND(acreage, 2)::text || ' ac' END), "
                    "metadata->>'bid_display', "
                    "metadata->>'catalog_url', "
                    "metadata->>'lat', metadata->>'lon', "
                    f"{saved_sel}, {SOLD_EXPR} AS is_sold, metadata->>'winning_bid', "
                    "COALESCE((metadata->>'borders_public_land')::boolean, FALSE), "
                    "COALESCE(metadata->>'public_land_name', ''), "
                    "COALESCE((metadata->>'borders_mfl')::boolean, FALSE), "
                    "COALESCE((metadata->>'has_road_frontage')::boolean, FALSE), "
                    "COALESCE(metadata->>'road_name', ''), "
                    "COALESCE(metadata->>'spatial_checked_at', '') != '', "
                    f"{REDEMPTION_EXPR} AS is_redemption, "
                    "COALESCE(metadata->>'redemption_deadline', ''), "
                    f"{WETLAND_PCT_EXPR}, "
                    "COALESCE(metadata->'wetland_types', '[]'::jsonb), "
                    "COALESCE((metadata->>'in_floodplain')::boolean, FALSE), "
                    "NULLIF(metadata->>'floodplain_pct', '')::numeric, "
                    "COALESCE(metadata->'flood_zones', '[]'::jsonb), "
                    "NULLIF(metadata->>'est_fmv', '')::numeric, NULLIF(metadata->>'bid_to_fmv_pct', '')::numeric, COALESCE((metadata->>'has_improvements')::boolean, FALSE), NULLIF(metadata->>'improvement_value', '')::numeric, NULLIF(metadata->>'annual_tax', '')::numeric, COALESCE(metadata->>'prop_class_label', ''), "
                    f"{DEAL_SCORE_EXPR} AS deal_score "
                    f"FROM listings{saved_join_sql} WHERE 1=1"
                )
                params = [*saved_sel_params, *saved_join_params]
                if state:
                    sql += " AND state = %s"
                    params.append(state)
                if county:
                    sql += " AND county = %s"
                    params.append(county)
                if q:
                    sql += " AND title ILIKE %s"
                    params.append(f"%{q}%")
                if max_bid_val is not None:
                    sql += f" AND {bid_expr} <= %s"
                    params.append(max_bid_val)
                if min_acres_val is not None:
                    sql += f" AND {acre_expr} >= %s"
                    params.append(min_acres_val)
                if saved_only:
                    sql += " AND usp.listing_id IS NOT NULL" if current_user else " AND FALSE"
                if public_land_only:
                    sql += f" AND {PUBLIC_OR_MFL_EXPR}"
                if road_frontage_only:
                    sql += f" AND {ROAD_FRONTAGE_EXPR}"
                if max_wetland_val is not None:
                    sql += f" AND {WETLAND_PCT_EXPR} IS NOT NULL AND {WETLAND_PCT_EXPR} <= %s"
                    params.append(max_wetland_val)
                if no_floodplain_only:
                    sql += f" AND {NO_FLOODPLAIN_EXPR}"
                if raw_land_only:
                    sql += f" AND {RAW_LAND_EXPR}"
                if max_fmv_pct_val is not None:
                    sql += f" AND {BID_TO_FMV_EXPR} IS NOT NULL AND {BID_TO_FMV_EXPR} <= %s"
                    params.append(max_fmv_pct_val)
                if not show_sold_only:
                    sql += f" AND NOT {SOLD_EXPR}"
                if hide_redemption_only:
                    sql += f" AND NOT {REDEMPTION_EXPR}"
                sf_sql, sf_args = _source_filter_sql(source_slug_val, exclude_source_val, hide_dot_only, "listings")
                sql += sf_sql
                params.extend(sf_args)
                saved_ord = "COALESCE(usp.listing_id IS NOT NULL, FALSE) DESC, " if current_user else ""
                if sort_mode == "bid_asc":
                    order_clause = f"{saved_ord}is_sold ASC, is_redemption ASC, {bid_expr} ASC NULLS LAST, deal_score DESC, id DESC"
                elif sort_mode == "closing":
                    order_clause = f"{saved_ord}is_sold ASC, is_redemption ASC, closing_at ASC NULLS LAST, deal_score DESC, id DESC"
                elif sort_mode == "discount":
                    order_clause = f"{saved_ord}is_sold ASC, is_redemption ASC, {BID_TO_FMV_EXPR} ASC NULLS LAST, deal_score DESC, id DESC"
                else:
                    order_clause = f"{saved_ord}is_sold ASC, is_redemption ASC, deal_score DESC, closing_at ASC NULLS LAST, id DESC"
                sql += f" ORDER BY {order_clause} LIMIT 200;"
                cur.execute(sql, params)
                for row in cur.fetchall():
                    base_row = (*row[:15], _fmt_winning_bid(row[15]), *row[16:])
                    if is_pro:
                        listings.append(base_row)
                    else:
                        # Mask Pro GIS, V12 valuation, and Deal Score fields (indices 17..35)
                        masked = (
                            *base_row[:17],
                            False, "", False, False, "", False,
                            base_row[22], base_row[23],
                            None, [], False, None, [],
                            None, None, False, None, None, "",
                        )
                        listings.append(masked)

            if current_user:
                cur.execute(
                    """
                    SELECT
                        id, name, state, county, max_bid, channel, target, trigger_type, min_acreage,
                        require_public_land, require_mfl, require_road_frontage, include_redemption, max_wetland_pct, exclude_floodplain, require_any_public_access, raw_land_only, max_bid_to_fmv_pct, min_deal_score, source_slug, exclude_source, hide_dot
                    FROM alert_rules
                    WHERE is_active = TRUE AND user_id = %s
                    ORDER BY id DESC;
                    """,
                    (current_user["id"],),
                )
                rules = cur.fetchall()
            else:
                rules = []
            cur.execute("SELECT slug, platform_name FROM sources WHERE is_active = TRUE ORDER BY slug ASC;")
            source_options = cur.fetchall()
            cur.execute("SELECT DISTINCT state FROM listings WHERE state IS NOT NULL AND state <> '' ORDER BY state ASC;")
            state_options = [r[0] for r in cur.fetchall()]
        conn.commit()

    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "view_mode": view_mode,
            "selected_state": state,
            "selected_county": county,
            "query": q,
            "max_bid": max_bid,
            "min_acres": min_acres,
            "saved_only": saved_only,
            "show_sold": show_sold_only,
            "hide_redemption": hide_redemption_only,
            "public_land": public_land_only,
            "road_only": road_frontage_only,
            "max_wetland": max_wetland,
            "no_floodplain": no_floodplain_only,
            "raw_only": raw_land_only,
            "max_fmv_pct": max_fmv_pct,
            "source_slug": source_slug_val,
            "exclude_source": exclude_source_val,
            "hide_dot": hide_dot_only,
            "source_options": source_options,
            "state_options": state_options,
            "sort": sort_mode,
            "current_user": current_user,
            "is_pro": is_pro,
            "pro_gate_triggered": pro_gate_triggered,
            "states_summary": states_summary,
            "counties_summary": counties_summary,
            "listings": listings,
            "rules": rules,
            "vapid_public_key": VAPID_PUBLIC_KEY,
            "test_status": test,
            "spatial_status": spatial,
        },
    )


@app.get("/map")
def map_view(
    request: Request,
    state: str = "",
    county: str = "",
    q: str = "",
    max_bid: str = "",
    min_acres: str = "",
    saved: str = "",
    show_sold: str = "",
    hide_redemption: str = "",
    public_land: str = "",
    road_only: str = "",
    max_wetland: str = "",
    no_floodplain: str = "",
    source_slug: str = "",
    exclude_source: str = "",
    hide_dot: str = "",
):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=303)
    if not user_is_pro(user):
        return RedirectResponse(url="/account?billing_error=Pro+plan+required+for+interactive+map", status_code=303)
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT county FROM listings WHERE location IS NOT NULL ORDER BY county ASC;"
            )
            counties = [row[0] for row in cur.fetchall()]
            cur.execute(
                "SELECT DISTINCT state FROM listings WHERE location IS NOT NULL AND state IS NOT NULL AND state <> '' ORDER BY state ASC;"
            )
            state_options = [row[0] for row in cur.fetchall()]

    return templates.TemplateResponse(
        request,
        "map.html",
        {
            "selected_state": state.strip().upper(),
            "selected_county": county.strip(),
            "query": q.strip(),
            "max_bid": max_bid,
            "min_acres": min_acres,
            "saved_only": saved.strip() == "1",
            "show_sold": show_sold.strip() == "1",
            "hide_redemption": hide_redemption.strip() == "1",
            "public_land": public_land.strip() == "1",
            "road_only": road_only.strip() == "1",
            "max_wetland": max_wetland,
            "no_floodplain": no_floodplain.strip() == "1",
            "source_slug": source_slug.strip().lower(),
            "exclude_source": exclude_source.strip(),
            "hide_dot": hide_dot.strip() == "1",
            "counties": counties,
            "state_options": state_options,
        },
    )


@app.get("/api/listings")
def api_listings(
    request: Request,
    state: str = "",
    county: str = "",
    q: str = "",
    max_bid: str = "",
    min_acres: str = "",
    max_acres: str = "",
    saved: str = "",
    show_sold: str = "",
    hide_redemption: str = "",
    public_land: str = "",
    road_only: str = "",
    max_wetland: str = "",
    no_floodplain: str = "",
    raw_only: str = "",
    max_fmv_pct: str = "",
    source_slug: str = "",
    exclude_source: str = "",
    hide_dot: str = "",
    status: str = "",
    limit: int = 100,
):
    state = state.strip().upper()
    county = county.strip()
    q = q.strip()
    saved_only = saved.strip() == "1"
    show_sold_only = show_sold.strip() == "1"
    hide_redemption_only = hide_redemption.strip() == "1"
    public_land_only = public_land.strip() == "1"
    road_frontage_only = road_only.strip() == "1"
    status_filter = status.strip().lower()
    max_bid_val = _parse_float(max_bid)
    min_acres_val = _parse_float(min_acres)
    max_acres_val = _parse_float(max_acres)
    max_wetland_val = _parse_float(max_wetland)
    no_floodplain_only = no_floodplain.strip() == "1"
    safe_limit = max(1, min(int(limit), 500))

    bid_expr = "COALESCE(min_bid, NULLIF(metadata->>'min_bid', '')::numeric)"
    acre_expr = "COALESCE(acreage, NULLIF(metadata->>'acres', '')::numeric)"

    sql = (
        "SELECT id, state, county, title, parcel_id, "
        "COALESCE(metadata->>'catalog_url', url), "
        f"{acre_expr} AS acres_num, "
        f"{bid_expr} AS bid_num, "
        "metadata->>'bid_display', metadata->>'assessed_value', "
        "metadata->>'lat', metadata->>'lon', "
        "is_saved, notes, "
        f"{SOLD_EXPR} AS is_sold, metadata->>'winning_bid', "
        "COALESCE((metadata->>'borders_public_land')::boolean, FALSE), "
        "COALESCE(metadata->>'public_land_name', ''), "
        "COALESCE((metadata->>'borders_mfl')::boolean, FALSE), "
        "COALESCE((metadata->>'has_road_frontage')::boolean, FALSE), "
        "COALESCE(metadata->>'road_name', ''), "
        "COALESCE(metadata->>'spatial_checked_at', '') != '', "
        f"{REDEMPTION_EXPR} AS is_redemption, "
        "COALESCE(metadata->>'redemption_deadline', ''), "
        "closing_at, "
        f"{WETLAND_PCT_EXPR}, "
        "COALESCE(metadata->'wetland_types', '[]'::jsonb), "
        "COALESCE((metadata->>'in_floodplain')::boolean, FALSE), "
        "NULLIF(metadata->>'floodplain_pct', '')::numeric, "
        "COALESCE(metadata->'flood_zones', '[]'::jsonb), "
        "NULLIF(metadata->>'est_fmv', '')::numeric, NULLIF(metadata->>'bid_to_fmv_pct', '')::numeric, COALESCE((metadata->>'has_improvements')::boolean, FALSE), NULLIF(metadata->>'improvement_value', '')::numeric, NULLIF(metadata->>'annual_tax', '')::numeric, COALESCE(metadata->>'prop_class_label', '') "
        "FROM listings WHERE 1=1"
    )
    params: list = []
    if state:
        sql += " AND state = %s"
        params.append(state)
    if county:
        sql += " AND county = %s"
        params.append(county)
    if q:
        sql += " AND title ILIKE %s"
        params.append(f"%{q}%")
    if max_bid_val is not None:
        sql += f" AND {bid_expr} <= %s"
        params.append(max_bid_val)
    if min_acres_val is not None:
        sql += f" AND {acre_expr} >= %s"
        params.append(min_acres_val)
    if max_acres_val is not None:
        sql += f" AND {acre_expr} <= %s"
        params.append(max_acres_val)
    if saved_only:
        sql += " AND is_saved = TRUE"
    if public_land_only:
        sql += f" AND {PUBLIC_OR_MFL_EXPR}"
    if road_frontage_only:
        sql += f" AND {ROAD_FRONTAGE_EXPR}"
    if max_wetland_val is not None:
        sql += f" AND {WETLAND_PCT_EXPR} IS NOT NULL AND {WETLAND_PCT_EXPR} <= %s"
        params.append(max_wetland_val)
    if no_floodplain_only:
        sql += f" AND {NO_FLOODPLAIN_EXPR}"
    if raw_land_only:
        sql += f" AND {RAW_LAND_EXPR}"
    if max_fmv_pct_val is not None:
        sql += f" AND {BID_TO_FMV_EXPR} IS NOT NULL AND {BID_TO_FMV_EXPR} <= %s"
        params.append(max_fmv_pct_val)
    if status_filter == "sold":
        sql += f" AND {SOLD_EXPR}"
    elif status_filter == "redemption":
        sql += f" AND {REDEMPTION_EXPR}"
        if not show_sold_only:
            sql += f" AND NOT {SOLD_EXPR}"
    elif status_filter == "active":
        sql += f" AND NOT {SOLD_EXPR} AND NOT {REDEMPTION_EXPR}"
    else:
        if not show_sold_only:
            sql += f" AND NOT {SOLD_EXPR}"
        if hide_redemption_only:
            sql += f" AND NOT {REDEMPTION_EXPR}"
    sf_sql, sf_args = _source_filter_sql(source_slug, exclude_source, hide_dot.strip() == "1", "listings")
    sql += sf_sql
    params.extend(sf_args)
    sql += " ORDER BY is_saved DESC, is_sold ASC, is_redemption ASC, closing_at ASC NULLS LAST, id DESC LIMIT %s;"
    params.append(safe_limit)

    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

    items = []
    for (
        lid, st, cty, title, pin, url, acres_num, bid_num, bid_disp, assessed,
        lat, lon, is_saved, notes, is_sold, winning_bid,
        borders_public, public_name, borders_mfl, has_road, road_name,
        spatial_checked, is_redemption, redemption_deadline, closing_at, wetland_pct, wetland_types, in_floodplain, floodplain_pct, flood_zones, est_fmv, bid_to_fmv_pct, has_improvements, improvement_value, annual_tax, prop_class_label) in rows:
        items.append(
            {
                "id": lid,
                "state": (st or "").strip(),
                "county": cty,
                "title": title,
                "parcel_id": pin,
                "url": url,
                "acres": float(acres_num) if acres_num is not None else None,
                "min_bid": float(bid_num) if bid_num is not None else None,
                "bid_display": bid_disp,
                "assessed_value": assessed,
                "lat": float(lat) if lat not in (None, "") else None,
                "lon": float(lon) if lon not in (None, "") else None,
                "is_saved": bool(is_saved),
                "notes": notes or "",
                "is_sold": bool(is_sold),
                "winning_bid": _fmt_winning_bid(winning_bid),
                "borders_public_land": bool(borders_public),
                "public_land_name": public_name,
                "borders_mfl": bool(borders_mfl),
                "has_road_frontage": bool(has_road),
                "road_name": road_name,
                "spatial_checked": bool(spatial_checked),
                "is_redemption": bool(is_redemption),
                "redemption_deadline": redemption_deadline,
                "closing_at": closing_at.isoformat() if closing_at else None,
                "wetland_pct": float(wetland_pct) if wetland_pct is not None else None,
                "wetland_types": wetland_types or [],
                "in_floodplain": bool(in_floodplain),
                "floodplain_pct": float(floodplain_pct) if floodplain_pct is not None else None,
                "flood_zones": flood_zones or [],
                "est_fmv": float(est_fmv) if est_fmv is not None else None,
                "bid_to_fmv_pct": float(bid_to_fmv_pct) if bid_to_fmv_pct is not None else None,
                "has_improvements": bool(has_improvements),
                "improvement_value": float(improvement_value) if improvement_value is not None else None,
                "annual_tax": float(annual_tax) if annual_tax is not None else None,
                "prop_class_label": prop_class_label or "",
            }
        )
    return JSONResponse({"count": len(items), "listings": items})




@app.get("/api/tiles/{z}/{x}/{y}")
async def proxy_martin_tile(request: Request, z: int, x: int, y: int):
    user = get_current_user(request)
    if not user or not user_is_pro(user):
        return JSONResponse({"error": "Pro plan required"}, status_code=403)
    import httpx
    qs = request.url.query
    url = f"http://martin:3000/listings_mvt/{z}/{x}/{y}" + (f"?{qs}" if qs else "")
    async with httpx.AsyncClient(timeout=15.0) as client:
        r = await client.get(url)
    if r.status_code == 204 or not r.content:
        return Response(status_code=204)
    return Response(
        content=r.content,
        status_code=r.status_code,
        media_type="application/vnd.mapbox-vector-tile",
        headers={"Cache-Control": "private, max-age=30"},
    )

@app.get("/api/parcels.geojson")
def parcels_geojson(
    request: Request,
    state: str = "",
    county: str = "",
    q: str = "",
    max_bid: str = "",
    min_acres: str = "",
    saved: str = "",
    show_sold: str = "",
    hide_redemption: str = "",
    public_land: str = "",
    road_only: str = "",
    max_wetland: str = "",
    no_floodplain: str = "",
    source_slug: str = "",
    exclude_source: str = "",
    hide_dot: str = "",
):
    user = get_current_user(request)
    if not user or not user_is_pro(user):
        return JSONResponse({"error": "Pro plan required"}, status_code=403)
    state = state.strip().upper()
    county = county.strip()
    q = q.strip()
    saved_only = saved.strip() == "1"
    show_sold_only = show_sold.strip() == "1"
    hide_redemption_only = hide_redemption.strip() == "1"
    public_land_only = public_land.strip() == "1"
    road_frontage_only = road_only.strip() == "1"
    max_bid_val = _parse_float(max_bid)
    min_acres_val = _parse_float(min_acres)
    max_wetland_val = _parse_float(max_wetland)
    no_floodplain_only = no_floodplain.strip() == "1"

    bid_expr = "COALESCE(min_bid, NULLIF(metadata->>'min_bid', '')::numeric)"
    acre_expr = "COALESCE(acreage, NULLIF(metadata->>'acres', '')::numeric)"

    sql = (
        "SELECT id, county, title, COALESCE(metadata->>'catalog_url', url), "
        "COALESCE(metadata->>'acres_display', CASE WHEN acreage IS NOT NULL THEN ROUND(acreage, 2)::text || ' ac' END), "
        "metadata->>'bid_display', metadata->>'assessed_value', "
        "ST_X(location::geometry), ST_Y(location::geometry), "
        f"ST_AsGeoJSON(boundary), is_saved, notes, {SOLD_EXPR} AS is_sold, metadata->>'winning_bid', "
        "COALESCE((metadata->>'borders_public_land')::boolean, FALSE), "
        "COALESCE(metadata->>'public_land_name', ''), "
        "COALESCE((metadata->>'borders_mfl')::boolean, FALSE), "
        "COALESCE((metadata->>'has_road_frontage')::boolean, FALSE), "
        "COALESCE(metadata->>'road_name', ''), "
        "COALESCE(metadata->>'spatial_checked_at', '') != '', "
        f"{REDEMPTION_EXPR} AS is_redemption, "
        "COALESCE(metadata->>'redemption_deadline', ''), "
        f"{WETLAND_PCT_EXPR}, "
        "COALESCE(metadata->'wetland_types', '[]'::jsonb), "
        "COALESCE((metadata->>'in_floodplain')::boolean, FALSE), "
        "NULLIF(metadata->>'floodplain_pct', '')::numeric, "
        "COALESCE(metadata->'flood_zones', '[]'::jsonb), "
        "NULLIF(metadata->>'est_fmv', '')::numeric, NULLIF(metadata->>'bid_to_fmv_pct', '')::numeric, COALESCE((metadata->>'has_improvements')::boolean, FALSE), NULLIF(metadata->>'improvement_value', '')::numeric, NULLIF(metadata->>'annual_tax', '')::numeric, COALESCE(metadata->>'prop_class_label', '') "
        "FROM listings WHERE location IS NOT NULL"
    )
    params: list = []
    if state:
        sql += " AND state = %s"
        params.append(state)
    if county:
        sql += " AND county = %s"
        params.append(county)
    if q:
        sql += " AND title ILIKE %s"
        params.append(f"%{q}%")
    if max_bid_val is not None:
        sql += f" AND {bid_expr} <= %s"
        params.append(max_bid_val)
    if min_acres_val is not None:
        sql += f" AND {acre_expr} >= %s"
        params.append(min_acres_val)
    if saved_only:
        sql += " AND is_saved = TRUE"
    if public_land_only:
        sql += f" AND {PUBLIC_OR_MFL_EXPR}"
    if road_frontage_only:
        sql += f" AND {ROAD_FRONTAGE_EXPR}"
    if max_wetland_val is not None:
        sql += f" AND {WETLAND_PCT_EXPR} IS NOT NULL AND {WETLAND_PCT_EXPR} <= %s"
        params.append(max_wetland_val)
    if no_floodplain_only:
        sql += f" AND {NO_FLOODPLAIN_EXPR}"
    if not show_sold_only:
        sql += f" AND NOT {SOLD_EXPR}"
    if hide_redemption_only:
        sql += f" AND NOT {REDEMPTION_EXPR}"
    sf_sql, sf_args = _source_filter_sql(source_slug, exclude_source, hide_dot.strip() == "1", "listings")
    sql += sf_sql
    params.extend(sf_args)
    sql += " ORDER BY id DESC LIMIT 3000;"

    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

    features = []
    for (
        lid, cty, title, url, acres, bid, assessed, lon, lat, boundary_json,
        is_saved, notes, is_sold, winning_bid,
        borders_public, public_name, borders_mfl, has_road, road_name, spatial_checked,
        is_redemption, redemption_deadline, wetland_pct, wetland_types, in_floodplain, floodplain_pct, flood_zones, est_fmv, bid_to_fmv_pct, has_improvements, improvement_value, annual_tax, prop_class_label) in rows:
        if lon is None or lat is None:
            continue
        geom = json.loads(boundary_json) if boundary_json else {
            "type": "Point",
            "coordinates": [float(lon), float(lat)],
        }
        features.append(
            {
                "type": "Feature",
                "geometry": geom,
                "properties": {
                    "id": lid,
                    "county": cty,
                    "title": title,
                    "url": url,
                    "acres": acres,
                    "bid": bid,
                    "assessed": assessed,
                    "lat": float(lat),
                    "lon": float(lon),
                    "is_saved": bool(is_saved),
                    "notes": notes or "",
                    "is_sold": bool(is_sold),
                    "winning_bid": _fmt_winning_bid(winning_bid),
                    "borders_public_land": bool(borders_public),
                    "public_land_name": public_name,
                    "borders_mfl": bool(borders_mfl),
                    "has_road_frontage": bool(has_road),
                    "road_name": road_name,
                    "spatial_checked": bool(spatial_checked),
                    "is_redemption": bool(is_redemption),
                    "redemption_deadline": redemption_deadline,
                    "wetland_pct": float(wetland_pct) if wetland_pct is not None else None,
                    "wetland_types": wetland_types or [],
                    "in_floodplain": bool(in_floodplain),
                    "floodplain_pct": float(floodplain_pct) if floodplain_pct is not None else None,
                    "flood_zones": flood_zones or [],
                    "est_fmv": float(est_fmv) if est_fmv is not None else None,
                    "bid_to_fmv_pct": float(bid_to_fmv_pct) if bid_to_fmv_pct is not None else None,
                    "has_improvements": bool(has_improvements),
                    "improvement_value": float(improvement_value) if improvement_value is not None else None,
                    "annual_tax": float(annual_tax) if annual_tax is not None else None,
                    "prop_class_label": prop_class_label or "",
                },
            }
        )
    return JSONResponse({"type": "FeatureCollection", "features": features})


@app.post("/api/listings/{listing_id}/watchlist")
def update_watchlist(request: Request, listing_id: int, payload: WatchlistUpdate):
    user = get_current_user(request)
    if not user:
        return JSONResponse({"ok": False, "error": "Sign in required to save parcels."}, status_code=401)
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            ensure_saas_schema(cur)
            cur.execute("SELECT id FROM listings WHERE id = %s;", (listing_id,))
            if not cur.fetchone():
                return JSONResponse({"ok": False}, status_code=404)
            cur.execute("SELECT notes FROM user_saved_parcels WHERE user_id = %s AND listing_id = %s;", (user["id"], listing_id))
            existing = cur.fetchone()
            cur_notes = existing[0] if existing else ""
            next_notes = payload.notes if payload.notes is not None else cur_notes
            if payload.is_saved is False:
                cur.execute("DELETE FROM user_saved_parcels WHERE user_id = %s AND listing_id = %s;", (user["id"], listing_id))
                saved_val, notes_val = False, next_notes
            else:
                cur.execute(
                    """
                    INSERT INTO user_saved_parcels (user_id, listing_id, notes)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (user_id, listing_id) DO UPDATE SET notes = EXCLUDED.notes
                    RETURNING notes;
                    """,
                    (user["id"], listing_id, next_notes),
                )
                notes_val = cur.fetchone()[0]
                saved_val = True
        conn.commit()
    if saved_val:
        try:
            from app.tasks import fetch_listing_boundary
            fetch_listing_boundary.delay(listing_id)
        except Exception:
            pass
    return JSONResponse({"ok": True, "is_saved": saved_val, "notes": notes_val or ""})


@app.post("/api/listings/{listing_id}/fetch-boundary")
def api_fetch_listing_boundary(request: Request, listing_id: int):
    user = get_current_user(request)
    if not user or not user_is_pro(user):
        return JSONResponse({"ok": False, "error": "Pro plan required"}, status_code=403)
    from app.spatial import fetch_non_wi_parcel_boundary
    result = fetch_non_wi_parcel_boundary(listing_id)
    try:
        from app.tasks import recompute_deal_scores
        recompute_deal_scores()
    except Exception:
        pass
    return JSONResponse(result)


@app.post("/api/deals/enrich-batch")
def api_trigger_enrich_batch(request: Request, batch_size: int = 25):
    user = get_current_user(request)
    if not user or not user_is_pro(user):
        return JSONResponse({"ok": False, "error": "Pro plan required"}, status_code=403)
    from app.tasks import enrich_non_wi_batch
    task = enrich_non_wi_batch.delay(batch_size)
    return JSONResponse({"ok": True, "task_id": task.id, "batch_size": batch_size})


@app.get("/api/deals")
def api_top_deals(
    state: str | None = None,
    min_score: int = 0,
    max_ppa: float | None = None,
    min_acres: float | None = None,
    max_bid: float | None = None,
    limit: int = 50,
):
    safe_limit = max(1, min(limit, 250))
    st_clean = state.strip().upper() if state and state.strip() else None
    with psycopg.connect(os.getenv("DATABASE_URL")) as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                l.id,
                TRIM(l.state) AS state,
                l.county,
                l.parcel_id,
                l.title,
                COALESCE(l.metadata->>'catalog_url', l.url) AS url,
                l.acreage,
                l.min_bid,
                l.price_per_acre,
                l.bid_to_assessed_ratio,
                l.deal_score,
                l.closing_at,
                (l.boundary IS NOT NULL) AS has_boundary,
                COALESCE((l.metadata->>'borders_public_land')::boolean, FALSE) AS borders_public_land,
                COALESCE((l.metadata->>'has_road_frontage')::boolean, FALSE) AS has_road_frontage,
                COALESCE((l.metadata->>'in_floodplain')::boolean, FALSE) AS in_floodplain,
                l.metadata->>'wetland_pct' AS wetland_pct
            FROM listings l
            WHERE l.status = 'active'
              AND (%s::text IS NULL OR TRIM(l.state) = %s)
              AND COALESCE(l.deal_score, 0) >= %s
              AND (%s::numeric IS NULL OR l.price_per_acre <= %s)
              AND (%s::numeric IS NULL OR l.acreage >= %s)
              AND (%s::numeric IS NULL OR l.min_bid <= %s)
            ORDER BY l.deal_score DESC NULLS LAST, l.price_per_acre ASC NULLS LAST, l.id DESC
            LIMIT %s;
            """,
            (st_clean, st_clean, min_score, max_ppa, max_ppa, min_acres, min_acres, max_bid, max_bid, safe_limit),
        )
        cols = [d[0] for d in cur.description]
        items = []
        for r in cur.fetchall():
            row_dict = dict(zip(cols, r))
            for k in ("acreage", "min_bid", "price_per_acre", "bid_to_assessed_ratio", "lat", "lon"):
                if row_dict[k] is not None:
                    row_dict[k] = float(row_dict[k])
            if row_dict["closing_at"] is not None:
                row_dict["closing_at"] = row_dict["closing_at"].isoformat()
            items.append(row_dict)
    return JSONResponse({"ok": True, "count": len(items), "deals": items})


@app.get("/api/watchlist.csv")
def export_watchlist_csv(request: Request):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=303)
    if not user_is_pro(user):
        return RedirectResponse(url="/account?billing_error=Pro+plan+required+for+CSV+export", status_code=303)
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    county,
                    COALESCE(parcel_id, metadata->>'tax_id', ''),
                    title,
                    COALESCE(acreage::text, metadata->>'acres', ''),
                    COALESCE(min_bid::text, metadata->>'min_bid', ''),
                    COALESCE(metadata->>'assessed_value', ''),
                    closing_at,
                    COALESCE(metadata->>'lat', ''),
                    COALESCE(metadata->>'lon', ''),
                    COALESCE(metadata->>'borders_public_land', ''),
                    COALESCE(metadata->>'public_land_name', ''),
                    COALESCE(metadata->>'borders_mfl', ''),
                    COALESCE(metadata->>'has_road_frontage', ''),
                    COALESCE(metadata->>'road_name', ''),
                    COALESCE(metadata->>'wetland_pct', ''),
                    COALESCE(metadata->>'in_floodplain', ''),
                    COALESCE(metadata->>'floodplain_pct', ''),
                    COALESCE(metadata->>'est_fmv', ''),
                    COALESCE(metadata->>'bid_to_fmv_pct', ''),
                    COALESCE(metadata->>'improvement_value', ''),
                    COALESCE(metadata->>'annual_tax', ''),
                    COALESCE(metadata->>'prop_class_label', ''),
                    COALESCE(metadata->>'catalog_url', url, ''),
                    COALESCE(notes, '')
                FROM listings
                WHERE is_saved = TRUE
                ORDER BY county ASC, id DESC;
                """
            )
            rows = cur.fetchall()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "County",
        "PIN",
        "Title",
        "Acres",
        "Min Bid",
        "Assessed Value",
        "Closing At",
        "Latitude",
        "Longitude",
        "Public Land",
        "Public Land Name",
        "MFL Open",
        "Road Frontage",
        "Road Name",
        "Wetland %",
        "In Floodplain",
        "Floodplain %",
        "Google Maps",
        "Listing URL",
        "Notes",
    ])
    for (
        county, pin, title, acres, min_bid, assessed, closing_at, lat, lon,
        pub_land, pub_name, mfl, road, road_name, url, notes
    ) in rows:
        maps_url = f"https://www.google.com/maps?q={lat},{lon}" if lat and lon else ""
        close_str = closing_at.strftime("%Y-%m-%d %H:%M") if closing_at else ""
        writer.writerow([
            county,
            pin,
            title,
            acres,
            min_bid,
            assessed,
            close_str,
            lat,
            lon,
            pub_land,
            pub_name,
            mfl,
            road,
            road_name,
            maps_url,
            url,
            notes,
        ])

    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="land-watcher-saved.csv"'},
    )


@app.get("/api/watchlist.kml")
def export_watchlist_kml(request: Request):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=303)
    if not user_is_pro(user):
        return RedirectResponse(url="/account?billing_error=Pro+plan+required+for+KML+export", status_code=303)
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    county,
                    COALESCE(parcel_id, metadata->>'tax_id', ''),
                    title,
                    COALESCE(metadata->>'acres_display', CASE WHEN acreage IS NOT NULL THEN ROUND(acreage, 2)::text || ' ac' END, ''),
                    COALESCE(metadata->>'bid_display', CASE WHEN min_bid IS NOT NULL THEN '$' || ROUND(min_bid, 0)::text END, ''),
                    COALESCE(metadata->>'assessed_value', ''),
                    closing_at,
                    COALESCE(metadata->>'catalog_url', url, ''),
                    COALESCE(notes, ''),
                    NULLIF(metadata->>'wetland_pct', '')::numeric,
                    COALESCE((metadata->>'in_floodplain')::boolean, FALSE),
                    NULLIF(metadata->>'floodplain_pct', '')::numeric,
                    COALESCE(metadata->'flood_zones', '[]'::jsonb),
                    NULLIF(metadata->>'est_fmv', '')::numeric,
                    NULLIF(metadata->>'bid_to_fmv_pct', '')::numeric,
                    NULLIF(metadata->>'improvement_value', '')::numeric,
                    NULLIF(metadata->>'annual_tax', '')::numeric,
                    COALESCE(metadata->>'prop_class_label', ''),
                    ST_AsKML(COALESCE(boundary, location::geometry))
                FROM listings
                JOIN user_saved_parcels usp ON usp.listing_id = listings.id
                WHERE usp.user_id = %s
                  AND COALESCE(boundary, location::geometry) IS NOT NULL
                ORDER BY county ASC, id DESC;
                """,
                (user["id"],),
            )
            rows = cur.fetchall()

    placemarks: list[str] = []
    for county, pin, title, acres, bid, assessed, closing_at, url, notes, wetland_pct, in_floodplain, floodplain_pct, flood_zones, est_fmv, bid_to_fmv_pct, improvement_value, annual_tax, prop_class_label, kml_geom in rows:
        details = [f"<b>County:</b> {xml_escape(county)}"]
        if pin:
            details.append(f"<b>PIN:</b> {xml_escape(pin)}")
        if acres:
            details.append(f"<b>Size:</b> {xml_escape(acres)}")
        if bid:
            details.append(f"<b>Min Bid:</b> {xml_escape(bid)}")
        if assessed:
            details.append(f"<b>Assessed:</b> ${xml_escape(str(assessed))}")
        if closing_at:
            details.append(f"<b>Ends:</b> {closing_at.strftime('%b %d, %Y %I:%M %p')}")
        if wetland_pct is not None:
            details.append(f"<b>Wetland:</b> {round(float(wetland_pct))}%")
        if in_floodplain:
            fp_pct = f"{round(float(floodplain_pct))}%" if floodplain_pct is not None else "Yes"
            zones = f" (Zone {xml_escape(', '.join(flood_zones))})" if flood_zones else ""
            details.append(f"<b>Floodplain:</b> {fp_pct}{zones}")
        if est_fmv is not None:
            fmv_str = f"${round(float(est_fmv)):,}"
            if bid_to_fmv_pct is not None:
                fmv_str += f" ({bid_to_fmv_pct}% of FMV)"
            details.append(f"<b>Est. FMV:</b> {fmv_str}")
        if improvement_value is not None and float(improvement_value) > 0:
            details.append(f"<b>Improvements:</b> ${round(float(improvement_value)):,}")
        if annual_tax is not None:
            details.append(f"<b>Annual Tax:</b> ${float(annual_tax):,.2f}")
        if prop_class_label:
            details.append(f"<b>Class:</b> {xml_escape(prop_class_label)}")
        if notes:
            details.append(f"<b>Notes:</b> {xml_escape(notes)}")
        if url:
            details.append(f'<a href="{xml_escape(url)}">Open Listing / PDF</a>')

        desc_html = "<br/>".join(details)
        placemarks.append(
            f"""    <Placemark>
      <name>{xml_escape(title)}</name>
      <styleUrl>#savedParcel</styleUrl>
      <description><![CDATA[{desc_html}]]></description>
      {kml_geom}
    </Placemark>"""
        )

    kml_doc = f"""<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2">
  <Document>
    <name>Land Watcher Saved Parcels</name>
    <Style id="savedParcel">
      <LineStyle>
        <color>ff00aaff</color>
        <width>2.5</width>
      </LineStyle>
      <PolyStyle>
        <color>5500aaff</color>
      </PolyStyle>
      <IconStyle>
        <color>ff00aaff</color>
        <scale>1.1</scale>
      </IconStyle>
    </Style>
{chr(10).join(placemarks)}
  </Document>
</kml>"""

    return Response(
        content=kml_doc,
        media_type="application/vnd.google-earth.kml+xml",
        headers={"Content-Disposition": 'attachment; filename="land-watcher-saved.kml"'},
    )


@app.post("/scrape")
def trigger_scrape():
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT slug FROM sources WHERE is_active = TRUE;")
            slugs = [row[0] for row in cur.fetchall()]
    for slug in slugs:
        scrape_source.delay(slug)
    return RedirectResponse(url="/", status_code=303)


@app.post("/geocode")
def trigger_geocode():
    geocode_wi_parcels.delay(limit=1000)
    return RedirectResponse(url="/", status_code=303)


@app.post("/spatial-tag")
def trigger_spatial_tag(background_tasks: BackgroundTasks):
    background_tasks.add_task(_run_spatial_and_alerts)
    return RedirectResponse(url="/?spatial=started", status_code=303)


@app.post("/alerts")
def create_alert(
    request: Request,
    name: str = Form(...),
    state: str = Form(""),
    county: str = Form(""),
    max_bid: str = Form(""),
    min_acreage: str = Form(""),
    trigger_type: str = Form("both"),
    channel: str = Form("email"),
    target: str = Form(""),
    require_public_land: str = Form(""),
    require_mfl: str = Form(""),
    require_road_frontage: str = Form(""),
    include_redemption: str = Form(""),
    max_wetland_pct: str = Form(""),
    exclude_floodplain: str = Form(""),
    require_any_public_access: str = Form(""),
    raw_land_only: str = Form(""),
    max_bid_to_fmv_pct: str = Form(""),
    min_deal_score: str = Form(""),
    source_slug: str = Form(""),
    exclude_source: str = Form(""),
    hide_dot: str = Form(""),
):
    max_bid_val = _parse_float(max_bid)
    min_acreage_val = _parse_float(min_acreage)
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=303)
    if not user_is_pro(user):
        return RedirectResponse(url="/account?billing_error=Pro+plan+required+to+create+automated+alerts", status_code=303)
    max_wetland_val = _parse_float(max_wetland_pct)
    max_fmv_pct_rule_val = _parse_float(max_bid_to_fmv_pct)
    min_deal_score_val = int(float(min_deal_score)) if min_deal_score.strip() else None
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            ensure_saas_schema(cur)
            ensure_alert_rule_columns(cur)
            cur.execute(
                """
                INSERT INTO alert_rules (
                    user_id, name, state, county, max_bid, min_acreage, trigger_type, channel, target,
                    require_public_land, require_mfl, require_road_frontage, include_redemption, max_wetland_pct, exclude_floodplain, require_any_public_access, raw_land_only, max_bid_to_fmv_pct, min_deal_score, source_slug, exclude_source, hide_dot
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
                """,
                (
                    user["id"],
                    name.strip(),
                    state.strip().upper() or None,
                    county.strip() or None,
                    max_bid_val,
                    min_acreage_val,
                    trigger_type,
                    channel,
                    target.strip(),
                    require_public_land == "1",
                    require_mfl == "1",
                    require_road_frontage == "1",
                    include_redemption == "1",
                    max_wetland_val,
                    exclude_floodplain == "1",
                    require_any_public_access == "1",
                    raw_land_only == "1",
                    max_fmv_pct_rule_val,
                    min_deal_score_val,
                    source_slug.strip().lower() or None,
                    exclude_source.strip().lower() or None,
                    hide_dot == "1",
                ),
            )
        conn.commit()
    return RedirectResponse(url="/", status_code=303)


@app.post("/alerts/{rule_id}/test")
def test_alert(rule_id: int):
    try:
        send_test_alert(rule_id)
        return RedirectResponse(url="/?test=ok", status_code=303)
    except Exception as exc:
        print(f"[alerts] Test failed for rule {rule_id}: {exc}")
        return RedirectResponse(url="/?test=error", status_code=303)


@app.post("/alerts/{rule_id}/delete")
def delete_alert(request: Request, rule_id: int):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=303)
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            if user.get("is_admin"):
                cur.execute("DELETE FROM alert_rules WHERE id = %s;", (rule_id,))
            else:
                cur.execute("DELETE FROM alert_rules WHERE id = %s AND user_id = %s;", (rule_id, user["id"]))
        conn.commit()
    return RedirectResponse(url="/", status_code=303)

@app.get("/admin/sources")
def admin_sources_page(request: Request, msg: str = ""):
    user = get_current_user(request)
    if not user:
        return RedirectResponse(url="/login", status_code=303)
    if not user.get("is_admin"):
        return RedirectResponse(url="/", status_code=303)

    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    s.id,
                    s.slug,
                    s.platform_name,
                    s.state,
                    s.county,
                    s.base_url,
                    s.is_active,
                    s.last_run_at,
                    s.last_status,
                    s.last_found_count,
                    s.last_new_count,
                    s.last_updated_count,
                    s.last_duration_ms,
                    s.last_error,
                    COUNT(l.id) AS listing_count
                FROM sources s
                LEFT JOIN listings l ON l.source_id = s.id
                GROUP BY s.id
                ORDER BY s.is_active DESC, s.id ASC;
                """
            )
            rows = cur.fetchall()

    sources = []
    stats = {"total": 0, "active": 0, "ok": 0, "errors": 0, "listings": 0}
    for r in rows:
        last_run_at = r[7]
        last_run_str = last_run_at.strftime("%Y-%m-%d %H:%M UTC") if last_run_at else "Never"
        item = {
            "id": r[0],
            "slug": r[1],
            "platform_name": r[2],
            "state": r[3],
            "county": r[4],
            "base_url": r[5],
            "is_active": r[6],
            "last_run_str": last_run_str,
            "last_status": r[8],
            "last_found_count": r[9],
            "last_new_count": r[10],
            "last_updated_count": r[11],
            "last_duration_ms": r[12],
            "last_error": r[13],
            "listing_count": r[14],
        }
        sources.append(item)
        stats["total"] += 1
        stats["listings"] += r[14]
        if r[6]:
            stats["active"] += 1
            if r[8] == "ok":
                stats["ok"] += 1
            elif r[8] == "error":
                stats["errors"] += 1

    return templates.TemplateResponse(
        request,
        "admin_sources.html",
        {"sources": sources, "stats": stats, "msg": msg, "user": user},
    )


@app.post("/admin/sources/run-all")
def admin_sources_run_all(request: Request):
    user = get_current_user(request)
    if not user or not user.get("is_admin"):
        return RedirectResponse(url="/", status_code=303)

    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT slug FROM sources WHERE is_active = TRUE ORDER BY id;")
            slugs = [row[0] for row in cur.fetchall()]

    for slug in slugs:
        scrape_source.delay(slug)

    return RedirectResponse(url=f"/admin/sources?msg=Queued+{len(slugs)}+active+sources", status_code=303)


@app.post("/admin/sources/{source_id}/run")
def admin_source_run(request: Request, source_id: int):
    user = get_current_user(request)
    if not user or not user.get("is_admin"):
        return RedirectResponse(url="/", status_code=303)

    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT slug, is_active FROM sources WHERE id = %s;", (source_id,))
            row = cur.fetchone()

    if not row:
        return RedirectResponse(url="/admin/sources?msg=Source+not+found", status_code=303)
    slug, is_active = row
    if not is_active:
        return RedirectResponse(url=f"/admin/sources?msg={slug}+is+disabled", status_code=303)

    scrape_source.delay(slug)
    return RedirectResponse(url=f"/admin/sources?msg=Queued+{slug}", status_code=303)


@app.post("/admin/sources/{source_id}/toggle")
def admin_source_toggle(request: Request, source_id: int):
    user = get_current_user(request)
    if not user or not user.get("is_admin"):
        return RedirectResponse(url="/", status_code=303)

    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE sources SET is_active = NOT is_active WHERE id = %s RETURNING slug, is_active;",
                (source_id,),
            )
            row = cur.fetchone()
        conn.commit()

    if not row:
        return RedirectResponse(url="/admin/sources?msg=Source+not+found", status_code=303)
    slug, new_state = row
    state_label = "enabled" if new_state else "disabled"
    return RedirectResponse(url=f"/admin/sources?msg={slug}+{state_label}", status_code=303)


@app.get("/listing/{listing_id}")
def listing_detail_page(request: Request, listing_id: int):
    user = get_current_user(request)
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            ensure_saas_schema(cur)
            saved_join = ""
            params = [listing_id]
            saved_cols = "FALSE AS is_saved, '' AS user_notes"
            if user:
                saved_join = "LEFT JOIN user_saved_parcels usp ON usp.listing_id = l.id AND usp.user_id = %s"
                saved_cols = "(usp.listing_id IS NOT NULL) AS is_saved, COALESCE(usp.notes, '') AS user_notes"
                params = [user["id"], listing_id]

            cur.execute(
                f"""
                SELECT
                    l.id,
                    l.state,
                    l.county,
                    l.title,
                    l.parcel_id,
                    l.acreage,
                    l.min_bid,
                    l.closing_at,
                    l.url,
                    l.metadata,
                    s.platform_name,
                    ST_Y(l.location::geometry) AS lat,
                    ST_X(l.location::geometry) AS lon,
                    ST_AsGeoJSON(l.boundary) AS boundary_geojson,
                    {saved_cols},
                    ({DEAL_SCORE_EXPR}) AS deal_score
                FROM listings l
                JOIN sources s ON s.id = l.source_id
                {saved_join}
                WHERE l.id = %s;
                """,
                params,
            )
            row = cur.fetchone()

    if not row:
        return RedirectResponse(url="/", status_code=303)

    meta = row[9] or {}
    acreage = float(row[5]) if row[5] is not None else (float(meta["acres"]) if str(meta.get("acres", "")).replace(".", "", 1).isdigit() else None)
    min_bid = float(row[6]) if row[6] is not None else None
    est_fmv = float(meta["est_fmv"]) if meta.get("est_fmv") not in (None, "") else None
    bid_to_fmv_pct = float(meta["bid_to_fmv_pct"]) if meta.get("bid_to_fmv_pct") not in (None, "") else None
    annual_tax = float(meta["annual_tax"]) if meta.get("annual_tax") not in (None, "") else None
    improvement_value = float(meta["improvement_value"]) if meta.get("improvement_value") not in (None, "") else None
    wetland_pct = float(meta["wetland_pct"]) if meta.get("wetland_pct") not in (None, "") else None
    floodplain_pct = float(meta["floodplain_pct"]) if meta.get("floodplain_pct") not in (None, "") else None

    in_floodplain = bool(meta.get("in_floodplain"))
    borders_public = bool(meta.get("borders_public"))
    borders_mfl = bool(meta.get("borders_mfl"))
    has_road = bool(meta.get("has_road"))
    has_improvements = bool(meta.get("has_improvements"))
    spatial_checked = bool(meta.get("spatial_checked_at") or meta.get("spatial_checked"))

    score_breakdown = []
    if spatial_checked:
        upland_pts = 0 if in_floodplain else round(max(0.0, min(30.0, (100.0 - (wetland_pct if wetland_pct is not None else 50.0)) * 0.30)))
        pub_pts = 25 if (borders_public or borders_mfl) else 0
        road_pts = 15 if has_road else 0
        if bid_to_fmv_pct is None:
            fmv_pts = 0
        elif bid_to_fmv_pct <= 50:
            fmv_pts = 15
        elif bid_to_fmv_pct <= 80:
            fmv_pts = 9
        elif bid_to_fmv_pct <= 100:
            fmv_pts = 4
        else:
            fmv_pts = 0
        ac = acreage or 0
        ac_pts = 10 if ac >= 10 else (5 if ac >= 2 else 0)
        imp_pts = -10 if has_improvements else 5
        score_breakdown = [
            ("Dry Upland / Floodplain", upland_pts, 30),
            ("Public Land / MFL Access", pub_pts, 25),
            ("Road Frontage", road_pts, 15),
            ("Bid-to-FMV Discount", fmv_pts, 15),
            ("Acreage", ac_pts, 10),
            ("Raw Land Bonus", imp_pts, 5),
        ]

    extra_keys = ("sale_type", "municipality", "raw_tax_key", "appraisal_year", "auction_id", "lot_number", "zoning")
    extra_meta = [(k.replace("_", " "), meta[k]) for k in extra_keys if meta.get(k) not in (None, "")]

    p = {
        "id": row[0],
        "state": (row[1] or "").strip(),
        "county": row[2],
        "title": row[3],
        "parcel_id": row[4],
        "acres_display": f"{acreage:.2f} ac" if acreage is not None else "—",
        "bid_display": f"${min_bid:,.0f}" if min_bid is not None else "—",
        "fmv_display": f"${est_fmv:,.0f}" if est_fmv is not None else "—",
        "bid_to_fmv_pct": bid_to_fmv_pct,
        "tax_display": "Exempt ($0)" if annual_tax == 0 else (f"${annual_tax:,.0f}/yr" if annual_tax is not None else "—"),
        "improvement_display": f"${improvement_value:,.0f}" if improvement_value is not None else "Yes",
        "closing_display": row[7].strftime("%b %d, %Y %I:%M %p") if row[7] else "Open / OTC",
        "url": row[8],
        "catalog_url": meta.get("catalog_url"),
        "platform_name": row[10],
        "lat": row[11],
        "lon": row[12],
        "boundary_geojson": row[13],
        "is_saved": row[14],
        "notes": row[15],
        "deal_score": row[16],
        "is_sold": bool(meta.get("is_sold")),
        "winning_bid": meta.get("winning_bid"),
        "is_redemption": bool(meta.get("is_redemption")),
        "redemption_deadline": meta.get("redemption_deadline"),
        "spatial_checked": spatial_checked,
        "electric_utility": str(meta.get("electric_utility") or "").strip(),
        "electric_utility_contact": str(meta.get("electric_utility_contact") or "").strip(),
        "electric_utility_url": str(meta.get("electric_utility_url") or "").strip(),
        "wetland_pct": wetland_pct,
        "wetland_types": meta.get("wetland_types"),
        "in_floodplain": in_floodplain,
        "floodplain_pct": floodplain_pct,
        "flood_zones": meta.get("flood_zones"),
        "borders_public": borders_public,
        "public_name": meta.get("public_name"),
        "borders_mfl": borders_mfl,
        "has_road": has_road,
        "road_name": meta.get("road_name"),
        "has_improvements": has_improvements,
        "prop_class_label": meta.get("prop_class_label"),
        "score_breakdown": score_breakdown,
        "extra_meta": extra_meta,
        "portal_links": get_portal_links(row[2], row[4], row[11], row[12]),
    }

    return templates.TemplateResponse(
        request,
        "listing_detail.html",
        {"p": p, "user": user},
    )
