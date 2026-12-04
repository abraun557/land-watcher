import os
import psycopg
from fastapi import FastAPI, Form, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from app.tasks import scrape_source

DATABASE_URL = os.getenv("DATABASE_URL")

app = FastAPI(title="Land Watcher")
templates = Jinja2Templates(directory="app/templates")


@app.get("/")
def dashboard(request: Request, county: str = "", q: str = ""):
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
            sql += " ORDER BY closing_at ASC NULLS LAST, id DESC LIMIT 100;"
            cur.execute(sql, params)
            listings = cur.fetchall()

            cur.execute(
                "SELECT id, name, state, county, channel, target FROM alert_rules WHERE is_active = TRUE ORDER BY id DESC;"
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
    channel: str = Form("ntfy"),
    target: str = Form(...),
):
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO alert_rules (name, state, county, channel, target) VALUES (%s, 'WI', %s, %s, %s);",
                (name.strip(), county.strip() or None, channel, target.strip()),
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