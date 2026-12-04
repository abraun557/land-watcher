import os
import psycopg
from fastapi import FastAPI, Form, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from app.tasks import scrape_source

DATABASE_URL = os.getenv("DATABASE_URL")

app = FastAPI(title="Land Watcher")
templates = Jinja2Templates(directory="app/templates")


def _parse_float(value: str) -> float | None:
    cleaned = value.strip().replace("$", "").replace(",", "")
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


@app.get("/")
def dashboard(request: Request, county: str = "", q: str = "", max_bid: str = ""):
    max_bid_val = _parse_float(max_bid)

    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT DISTINCT county FROM listings ORDER BY county;")
            counties = [r[0] for r in cur.fetchall()]

            sql = (
                "SELECT id, county, title, url, "
                "metadata->>'starts_at', closing_at, "
                "metadata->>'acres_display', metadata->>'bid_display', "
                "metadata->>'catalog_url' "
                "FROM listings WHERE 1=1"
            )
            params: list = []
            if county:
                sql += " AND county = %s"
                params.append(county)
            if q:
                sql += " AND title ILIKE %s"
                params.append(f"%{q}%")
            if max_bid_val is not None:
                sql += " AND (metadata->>'min_bid')::numeric <= %s"
                params.append(max_bid_val)
            sql += " ORDER BY closing_at ASC NULLS LAST, id DESC LIMIT 100;"
            cur.execute(sql, params)
            listings = cur.fetchall()

            cur.execute(
                "SELECT id, name, state, county, max_bid, channel, target "
                "FROM alert_rules WHERE is_active = TRUE ORDER BY id DESC;"
            )
            rules = cur.fetchall()

    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "listings": listings,
            "counties": counties,
            "selected_county": county,
            "query": q,
            "max_bid": max_bid,
            "rules": rules,
        },
    )


@app.post("/scrape")
def trigger_scrape():
    scrape_source.delay("wi_surplus")
    return RedirectResponse(url="/", status_code=303)


@app.post("/alerts")
def create_alert(
    name: str = Form(...),
    county: str = Form(""),
    max_bid: str = Form(""),
    channel: str = Form("ntfy"),
    target: str = Form(...),
):
    max_bid_val = _parse_float(max_bid)
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO alert_rules (name, state, county, max_bid, channel, target) "
                "VALUES (%s, 'WI', %s, %s, %s, %s);",
                (name.strip(), county.strip() or None, max_bid_val, channel, target.strip()),
            )
        conn.commit()
    return RedirectResponse(url="/", status_code=303)


@app.post("/alerts/{rule_id}/delete")
def delete_alert(rule_id: int):
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM alert_rules WHERE id = %s;", (rule_id,))
        conn.commit()
    return RedirectResponse(url="/", status_code=303)