import os
import psycopg
from fastapi import FastAPI, Form, Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from app.alerts import send_test_alert
from app.tasks import scrape_source

DATABASE_URL = os.getenv("DATABASE_URL")
VAPID_PUBLIC_KEY = os.getenv("VAPID_PUBLIC_KEY", "").strip()

app = FastAPI(title="Land Watcher")
templates = Jinja2Templates(directory="app/templates")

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


def _parse_float(value: str) -> float | None:
    cleaned = value.strip().replace("$", "").replace(",", "")
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


@app.get("/sw.js")
def service_worker():
    return PlainTextResponse(SW_JS, media_type="application/javascript")


@app.get("/")
def dashboard(request: Request, county: str = "", q: str = "", max_bid: str = "", test: str = ""):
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
            "vapid_public_key": VAPID_PUBLIC_KEY,
            "test_status": test,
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
    channel: str = Form("email"),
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


@app.post("/alerts/{rule_id}/test")
def test_alert(rule_id: int):
    try:
        send_test_alert(rule_id)
        return RedirectResponse(url="/?test=ok", status_code=303)
    except Exception as exc:
        print(f"[alerts] Test failed for rule {rule_id}: {exc}")
        return RedirectResponse(url="/?test=error", status_code=303)


@app.post("/alerts/{rule_id}/delete")
def delete_alert(rule_id: int):
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM alert_rules WHERE id = %s;", (rule_id,))
        conn.commit()
    return RedirectResponse(url="/", status_code=303)