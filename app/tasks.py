import json
import os
import httpx
import psycopg
from app.celery_app import celery_app
import app.scrapers  # noqa: F401 - triggers plugin registration
from app.scrapers.base import SCRAPER_REGISTRY
from app.alerts import dispatch_alerts
from app.spatial import tag_parcels_spatial

DATABASE_URL = os.getenv("DATABASE_URL")
WI_PARCELS_QUERY_URL = (
    "https://services3.arcgis.com/n6uYoouQZW75n5WI/arcgis/rest/services/"
    "Wisconsin_Statewide_Parcels_DB/FeatureServer/0/query"
)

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
    parcel_id = COALESCE(EXCLUDED.parcel_id, listings.parcel_id),
    acreage = COALESCE(EXCLUDED.acreage, listings.acreage),
    min_bid = EXCLUDED.min_bid,
    closing_at = EXCLUDED.closing_at,
    url = EXCLUDED.url,
    metadata = COALESCE(listings.metadata, '{}'::jsonb) || EXCLUDED.metadata,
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
            if new_count > 0 or updated_count > 0:
                geocode_wi_parcels.delay(limit=200)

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


@celery_app.task
def geocode_wi_parcels(limit: int = 500) -> dict:
    """Batch-fetch WI parcel boundary polygons + centroids into PostGIS."""
    geocoded = 0
    checked = 0

    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, county, COALESCE(parcel_id, metadata->>'tax_id') AS pin
                FROM listings
                WHERE state = 'WI'
                  AND boundary IS NULL
                  AND COALESCE(parcel_id, metadata->>'tax_id') IS NOT NULL
                ORDER BY id DESC
                LIMIT %s;
                """,
                (limit,),
            )
            rows = cur.fetchall()

        by_county: dict[str, list[tuple[int, str]]] = {}
        for lid, county, pin in rows:
            clean_pin = pin.strip()
            if clean_pin:
                by_county.setdefault(county.strip().upper(), []).append((lid, clean_pin))

        with httpx.Client(timeout=30.0) as client:
            for county_upper, items in by_county.items():
                for i in range(0, len(items), 30):
                    batch = items[i : i + 30]
                    checked += len(batch)
                    pin_map = {pin: lid for lid, pin in batch}
                    in_clause = ",".join(f"'{p.replace(chr(39), '')}'" for p in pin_map)
                    where = (
                        f"UPPER(CONAME) = '{county_upper}' "
                        f"AND (PARCELID IN ({in_clause}) OR TAXPARCELID IN ({in_clause}))"
                    )

                    resp = client.get(
                        WI_PARCELS_QUERY_URL,
                        params={
                            "where": where,
                            "outFields": "PARCELID,TAXPARCELID,PROPCLASS,CNTASSDVALUE,GISACRES",
                            "returnGeometry": "true",
                            "outSR": "4326",
                            "f": "geojson",
                        },
                    )
                    resp.raise_for_status()
                    data = resp.json()

                    with conn.cursor() as cur:
                        for feat in data.get("features", []):
                            props = feat.get("properties") or {}
                            geom = feat.get("geometry")
                            if not geom:
                                continue

                            matched_pin = (
                                props.get("PARCELID")
                                if props.get("PARCELID") in pin_map
                                else props.get("TAXPARCELID")
                            )
                            lid = pin_map.get(matched_pin)
                            if not lid:
                                continue

                            extra_meta = {
                                "assessed_value": props.get("CNTASSDVALUE"),
                                "prop_class": props.get("PROPCLASS"),
                            }
                            cur.execute(
                                """
                                WITH g AS (
                                    SELECT ST_Multi(ST_MakeValid(ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326))) AS geom
                                ),
                                pt AS (
                                    SELECT ST_PointOnSurface(geom) AS p, geom FROM g
                                )
                                UPDATE listings
                                SET
                                    boundary = pt.geom,
                                    location = pt.p,
                                    acreage = COALESCE(acreage, %s),
                                    metadata = COALESCE(metadata, '{}'::jsonb) || %s::jsonb || jsonb_build_object(
                                        'lat', ROUND(ST_Y(pt.p)::numeric, 6),
                                        'lon', ROUND(ST_X(pt.p)::numeric, 6)
                                    )
                                FROM pt
                                WHERE listings.id = %s;
                                """,
                                (json.dumps(geom), props.get("GISACRES"), json.dumps(extra_meta), lid),
                            )
                            geocoded += 1
                    conn.commit()

    spatial_stats = {"checked": 0, "public_land": 0, "mfl_open": 0, "road_frontage": 0}
    try:
        spatial_stats = tag_parcels_spatial(limit=max(geocoded, 50))
    except Exception as exc:
        print(f"[spatial] Auto-tag failed after geocode: {exc}")

    alerts_sent = 0
    try:
        alerts_sent = dispatch_alerts()
    except Exception as exc:
        print(f"[alerts] Post-geocode dispatch failed: {exc}")

    return {"checked": checked, "geocoded": geocoded, "spatial": spatial_stats, "alerts_sent": alerts_sent}