import json
import os
import psycopg
from app.celery_app import celery_app
import app.scrapers  # noqa: F401 - triggers plugin registration
from app.scrapers.base import SCRAPER_REGISTRY
from app.alerts import dispatch_alerts

DATABASE_URL = os.getenv("DATABASE_URL")

UPSERT_LISTING_SQL = """
INSERT INTO listings (
    source_id, external_id, state, county, title,
    parcel_id, acreage, min_bid, closing_at, url, metadata, raw_hash
)
VALUES (
    %(source_id)s, %(external_id)s, %(state)s, %(county)s, %(title)s,
    %(parcel_id)s, %(acreage)s, %(min_bid)s, %(closing_at)s, %(url)s, %(metadata)s::jsonb, %(raw_hash)s
)
ON CONFLICT (source_id, external_id) DO UPDATE SET
    title = EXCLUDED.title,
    min_bid = EXCLUDED.min_bid,
    closing_at = EXCLUDED.closing_at,
    url = EXCLUDED.url,
    metadata = EXCLUDED.metadata,
    raw_hash = EXCLUDED.raw_hash,
    updated_at = NOW()
WHERE listings.raw_hash IS DISTINCT FROM EXCLUDED.raw_hash
RETURNING (xmax = 0) AS inserted;
"""


@celery_app.task(bind=True, max_retries=3, default_retry_delay=60)
def scrape_source(self, slug: str):
    scraper_cls = SCRAPER_REGISTRY.get(slug)
    if not scraper_cls:
        raise ValueError(f"Unknown scraper slug: {slug}")

    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, base_url FROM sources WHERE slug = %s AND is_active = TRUE;",
                (slug,),
            )
            row = cur.fetchone()
            if not row:
                raise ValueError(f"Active source not found in DB: {slug}")
            source_id, base_url = row

        try:
            listings = scraper_cls(base_url).run()
            new_count = 0
            updated_count = 0

            with conn.cursor() as cur:
                for item in listings:
                    cur.execute(
                        UPSERT_LISTING_SQL,
                        {
                            "source_id": source_id,
                            "external_id": item.external_id,
                            "state": item.state,
                            "county": item.county,
                            "title": item.title,
                            "parcel_id": item.parcel_id,
                            "acreage": item.acreage,
                            "min_bid": item.min_bid,
                            "closing_at": item.closing_at,
                            "url": str(item.url),
                            "metadata": json.dumps(item.metadata),
                            "raw_hash": item.content_hash(),
                        },
                    )
                    res = cur.fetchone()
                    if res:
                        if res[0]:
                            new_count += 1
                        else:
                            updated_count += 1

                cur.execute(
                    "UPDATE sources SET last_run_at = NOW(), last_status = 'ok' WHERE id = %s;",
                    (source_id,),
                )
            conn.commit()

            alerts_sent = dispatch_alerts()
            return {
                "slug": slug,
                "found": len(listings),
                "new": new_count,
                "updated": updated_count,
                "alerts_sent": alerts_sent,
            }

        except Exception as exc:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE sources SET last_run_at = NOW(), last_status = 'error' WHERE id = %s;",
                    (source_id,),
                )
            conn.commit()
            raise self.retry(exc=exc)