import json
import os
import re
import time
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
WI_PLSS_QQ_QUERY_URL = (
    "https://dnrmaps.wi.gov/arcgis/rest/services/DW_Map_Dynamic/"
    "EN_PLSS_Boundaries_WTM_Ext/MapServer/2/query"
)
Q_NUM_MAP = {"NE": "1", "NW": "2", "SW": "3", "SE": "4"}

UPSERT_LISTING_SQL = """
INSERT INTO listings (
    source_id, external_id, state, county, title,
    parcel_id, acreage, min_bid, closing_at, url, location, metadata, raw_hash
)
VALUES (
    %(source_id)s, %(external_id)s, %(state)s, %(county)s, %(title)s,
    %(parcel_id)s, %(acreage)s, %(min_bid)s, %(closing_at)s, %(url)s,
    CASE
        WHEN %(longitude)s::double precision IS NOT NULL AND %(latitude)s::double precision IS NOT NULL
        THEN ST_SetSRID(ST_MakePoint(%(longitude)s::double precision, %(latitude)s::double precision), 4326)::geography
        ELSE NULL
    END,
    %(metadata)s::jsonb, %(raw_hash)s
)
ON CONFLICT (source_id, external_id) DO UPDATE SET
    state = COALESCE(EXCLUDED.state, listings.state),
    county = EXCLUDED.county,
    title = EXCLUDED.title,
    parcel_id = COALESCE(EXCLUDED.parcel_id, listings.parcel_id),
    acreage = COALESCE(EXCLUDED.acreage, listings.acreage),
    min_bid = EXCLUDED.min_bid,
    closing_at = EXCLUDED.closing_at,
    status = CASE
        WHEN COALESCE(EXCLUDED.metadata->>'status', '') = 'sold'
          OR NULLIF(EXCLUDED.metadata->>'winning_bid', '') IS NOT NULL
          OR STRPOS(LOWER(EXCLUDED.title), '[sold') > 0 THEN 'sold'
        WHEN EXCLUDED.closing_at IS NOT NULL AND EXCLUDED.closing_at < NOW() THEN 'closed'
        ELSE 'active'
    END,
    url = EXCLUDED.url,
    location = CASE
        WHEN listings.state IS DISTINCT FROM COALESCE(EXCLUDED.state, listings.state)
          OR listings.county IS DISTINCT FROM EXCLUDED.county
          OR listings.parcel_id IS DISTINCT FROM COALESCE(EXCLUDED.parcel_id, listings.parcel_id)
        THEN EXCLUDED.location
        ELSE COALESCE(listings.location, EXCLUDED.location)
    END,
    boundary = CASE
        WHEN listings.state IS DISTINCT FROM COALESCE(EXCLUDED.state, listings.state)
          OR listings.county IS DISTINCT FROM EXCLUDED.county
          OR listings.parcel_id IS DISTINCT FROM COALESCE(EXCLUDED.parcel_id, listings.parcel_id)
        THEN NULL
        ELSE listings.boundary
    END,
    metadata = CASE
        WHEN listings.state IS DISTINCT FROM COALESCE(EXCLUDED.state, listings.state)
          OR listings.county IS DISTINCT FROM EXCLUDED.county
          OR listings.parcel_id IS DISTINCT FROM COALESCE(EXCLUDED.parcel_id, listings.parcel_id)
        THEN (COALESCE(listings.metadata, '{}'::jsonb) - ARRAY['point_geocode_attempted', 'addr_geocode_attempted', 'spatial_checked_at', 'geocode_precision']) || EXCLUDED.metadata
        ELSE COALESCE(listings.metadata, '{}'::jsonb) || EXCLUDED.metadata
    END,
    raw_hash = EXCLUDED.raw_hash,
    updated_at = NOW()
WHERE listings.raw_hash IS DISTINCT FROM EXCLUDED.raw_hash
   OR (listings.location IS NULL AND EXCLUDED.location IS NOT NULL)
   OR listings.state IS DISTINCT FROM COALESCE(EXCLUDED.state, listings.state)
   OR listings.county IS DISTINCT FROM EXCLUDED.county
   OR listings.parcel_id IS DISTINCT FROM COALESCE(EXCLUDED.parcel_id, listings.parcel_id)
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

        started = time.monotonic()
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
                            "county": re.sub(r"[\u200b\u200c\u200d\ufeff]", "", item.county or "").strip(),
                            "title": item.title,
                            "parcel_id": item.parcel_id,
                            "acreage": item.acreage,
                            "min_bid": item.min_bid,
                            "closing_at": item.closing_at,
                            "url": str(item.url),
                            "latitude": item.latitude,
                            "longitude": item.longitude,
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

                duration_ms = int((time.monotonic() - started) * 1000)
                cur.execute(
                    """
                    UPDATE sources
                    SET last_run_at = NOW(),
                        last_status = 'ok',
                        last_found_count = %s,
                        last_new_count = %s,
                        last_updated_count = %s,
                        last_duration_ms = %s,
                        last_error = NULL
                    WHERE id = %s;
                    """,
                    (len(listings), new_count, updated_count, duration_ms, source_id),
                )
                cur.execute(
                    """
                    UPDATE listings
                    SET status = CASE
                            WHEN COALESCE(metadata->>'status', '') = 'sold'
                              OR NULLIF(metadata->>'winning_bid', '') IS NOT NULL
                              OR STRPOS(LOWER(title), '[sold') > 0 THEN 'sold'
                            ELSE 'closed'
                        END,
                        updated_at = NOW()
                    WHERE status = 'active'
                      AND (
                          COALESCE(metadata->>'status', '') = 'sold'
                          OR NULLIF(metadata->>'winning_bid', '') IS NOT NULL
                          OR STRPOS(LOWER(title), '[sold') > 0
                          OR (closing_at IS NOT NULL AND closing_at < NOW())
                      );
                    """
                )
            conn.commit()

            alerts_sent = dispatch_alerts()
            if new_count > 0 or updated_count > 0:
                geocode_wi_parcels.delay(limit=500)
                geocode_county_centroids.delay()

            return {
                "slug": slug,
                "found": len(listings),
                "new": new_count,
                "updated": updated_count,
                "alerts_sent": alerts_sent,
            }

        except Exception as exc:
            duration_ms = int((time.monotonic() - started) * 1000)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE sources
                    SET last_run_at = NOW(),
                        last_status = 'error',
                        last_duration_ms = %s,
                        last_error = %s
                    WHERE id = %s;
                    """,
                    (duration_ms, str(exc)[:1000], source_id),
                )
            conn.commit()
            raise self.retry(exc=exc)


def _geocode_plss_parcels(conn, client: httpx.Client, limit: int) -> tuple[int, int]:
    checked = 0
    geocoded = 0

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                id,
                (metadata->>'plss_township')::int,
                (metadata->>'plss_range')::int,
                UPPER(COALESCE(metadata->>'plss_range_dir', 'W')),
                (metadata->>'plss_section')::int,
                UPPER(COALESCE(metadata->>'plss_qq', '')),
                UPPER(COALESCE(metadata->>'plss_q', ''))
            FROM listings
            WHERE state = 'WI'
              AND boundary IS NULL
              AND metadata->>'plss_township' IS NOT NULL
              AND metadata->>'plss_range' IS NOT NULL
              AND metadata->>'plss_section' IS NOT NULL
            ORDER BY id DESC
            LIMIT %s;
            """,
            (limit,),
        )
        rows = cur.fetchall()

    by_section: dict[tuple[int, int, str, int], list[tuple[int, str, str]]] = {}
    for lid, twp, rng, rng_dir, sec, plss_qq, plss_q in rows:
        by_section.setdefault((twp, rng, rng_dir, sec), []).append((lid, plss_qq, plss_q))

    for (twp, rng, rng_dir, sec), items in by_section.items():
        checked += len(items)
        dir_code = 2 if rng_dir == "W" else 4
        where = (
            f"PLSS_TWN_ID = {twp} AND PLSS_RNG_ID = {rng} "
            f"AND PLSS_RNG_DIR_NUM_CODE = {dir_code} AND PLSS_SCTN_ID = {sec}"
        )
        try:
            resp = client.get(
                WI_PLSS_QQ_QUERY_URL,
                params={
                    "where": where,
                    "outFields": "PLSS_Q1_SCTN_NUM_CODE,PLSS_Q2_SCTN_NUM_CODE",
                    "returnGeometry": "true",
                    "outSR": "4326",
                    "f": "geojson",
                },
            )
            resp.raise_for_status()
            features = resp.json().get("features") or []
        except Exception as exc:
            print(f"[plss] Query failed T{twp}N R{rng}{rng_dir} S{sec}: {exc}")
            continue

        if not features:
            continue

        with conn.cursor() as cur:
            for lid, plss_qq, plss_q in items:
                matched_geoms: list[str] = []
                precision = "plss_section"

                if len(plss_qq) == 4 and plss_qq[:2] in Q_NUM_MAP and plss_qq[2:] in Q_NUM_MAP:
                    q2_target = Q_NUM_MAP[plss_qq[:2]]
                    q1_target = Q_NUM_MAP[plss_qq[2:]]
                    for feat in features:
                        props = feat.get("properties") or {}
                        if (
                            str(props.get("PLSS_Q1_SCTN_NUM_CODE")) == q1_target
                            and str(props.get("PLSS_Q2_SCTN_NUM_CODE")) == q2_target
                            and feat.get("geometry")
                        ):
                            matched_geoms.append(json.dumps(feat["geometry"]))
                    if matched_geoms:
                        precision = "plss_qq"

                if not matched_geoms and len(plss_q) == 2 and plss_q in Q_NUM_MAP:
                    q1_target = Q_NUM_MAP[plss_q]
                    for feat in features:
                        props = feat.get("properties") or {}
                        if str(props.get("PLSS_Q1_SCTN_NUM_CODE")) == q1_target and feat.get("geometry"):
                            matched_geoms.append(json.dumps(feat["geometry"]))
                    if matched_geoms:
                        precision = "plss_q"

                if not matched_geoms:
                    matched_geoms = [json.dumps(f["geometry"]) for f in features if f.get("geometry")]
                    precision = "plss_section"

                if not matched_geoms:
                    continue

                cur.execute(
                    """
                    WITH raw_geoms AS (
                        SELECT ST_MakeValid(ST_SetSRID(ST_GeomFromGeoJSON(elem), 4326)) AS g
                        FROM unnest(%s::text[]) AS elem
                    ),
                    u AS (
                        SELECT ST_Multi(ST_MakeValid(ST_Union(g))) AS geom
                        FROM raw_geoms
                    ),
                    pt AS (
                        SELECT ST_PointOnSurface(geom) AS p, geom
                        FROM u
                    )
                    UPDATE listings
                    SET
                        boundary = pt.geom,
                        location = pt.p,
                        metadata = COALESCE(metadata, '{}'::jsonb) || %s::jsonb || jsonb_build_object(
                            'lat', ROUND(ST_Y(pt.p)::numeric, 6),
                            'lon', ROUND(ST_X(pt.p)::numeric, 6)
                        )
                    FROM pt
                    WHERE listings.id = %s
                      AND pt.geom IS NOT NULL;
                    """,
                    (matched_geoms, json.dumps({"geocode_precision": precision}), lid),
                )
                geocoded += 1
        conn.commit()

    return checked, geocoded



def _geocode_point_parcels(conn, client: httpx.Client, limit: int = 200) -> tuple[int, int]:
    """Fallback: intersect existing point coordinates with WI statewide parcel polygons."""
    checked = 0
    geocoded = 0
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                id,
                county,
                ST_X(location::geometry) AS lon,
                ST_Y(location::geometry) AS lat
            FROM listings
            WHERE state = 'WI'
              AND boundary IS NULL
              AND location IS NOT NULL
              AND COALESCE(metadata->>'point_geocode_attempted', '') = ''
            ORDER BY id DESC
            LIMIT %s;
            """,
            (limit,),
        )
        rows = cur.fetchall()

    for lid, county, lon, lat in rows:
        checked += 1
        county_upper = re.sub(r"[^A-Za-z\s]", "", (county or "")).strip().upper()
        try:
            resp = client.get(
                WI_PARCELS_QUERY_URL,
                params={
                    "where": f"CONAME = '{county_upper}'" if county_upper else "1=1",
                    "geometry": f"{lon},{lat}",
                    "geometryType": "esriGeometryPoint",
                    "inSR": "4326",
                    "spatialRel": "esriSpatialRelIntersects",
                    "outFields": "PARCELID,TAXPARCELID,PROPCLASS,CNTASSDVALUE,GISACRES",
                    "returnGeometry": "true",
                    "outSR": "4326",
                    "f": "geojson",
                },
                timeout=20.0,
            )
            resp.raise_for_status()
            feats = resp.json().get("features") or []
        except Exception:
            continue

        with conn.cursor() as cur:
            if not feats or not feats[0].get("geometry"):
                cur.execute(
                    """
                    UPDATE listings
                    SET metadata = COALESCE(metadata, '{}'::jsonb) || '{"point_geocode_attempted": true}'::jsonb
                    WHERE id = %s;
                    """,
                    (lid,),
                )
            else:
                feat = feats[0]
                props = feat.get("properties") or {}
                geom = feat["geometry"]
                extra_meta = {
                    "assessed_value": props.get("CNTASSDVALUE"),
                    "prop_class": props.get("PROPCLASS"),
                    "geocode_precision": "point_intersect",
                    "point_geocode_attempted": True,
                }
                cur.execute(
                    """
                    WITH g AS (
                        SELECT ST_Multi(ST_MakeValid(ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326))) AS geom
                    )
                    UPDATE listings
                    SET
                        boundary = g.geom,
                        parcel_id = COALESCE(parcel_id, %s),
                        acreage = COALESCE(NULLIF(acreage, 0), %s),
                        metadata = (COALESCE(metadata, '{}'::jsonb) - 'spatial_checked_at') || %s::jsonb
                    FROM g
                    WHERE listings.id = %s;
                    """,
                    (
                        json.dumps(geom),
                        props.get("PARCELID") or props.get("TAXPARCELID"),
                        props.get("GISACRES"),
                        json.dumps(extra_meta),
                        lid,
                    ),
                )
                geocoded += 1
        conn.commit()

    return checked, geocoded


def _geocode_address_parcels(conn, client: httpx.Client, limit: int = 200) -> tuple[int, int]:
    """Fallback: match street addresses against WI statewide parcel SITEADRESS."""
    checked = 0
    geocoded = 0
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                id,
                county,
                COALESCE(
                    NULLIF(metadata->>'street_address', ''),
                    NULLIF(SPLIT_PART(metadata->>'address', ',', 1), '')
                ) AS street,
                UPPER(COALESCE(metadata->>'municipality', '')) AS muni
            FROM listings
            WHERE state = 'WI'
              AND boundary IS NULL
              AND COALESCE(
                  NULLIF(metadata->>'street_address', ''),
                  NULLIF(SPLIT_PART(metadata->>'address', ',', 1), '')
              ) IS NOT NULL
              AND COALESCE(metadata->>'addr_geocode_attempted', '') = ''
            ORDER BY id DESC
            LIMIT %s;
            """,
            (limit,),
        )
        rows = cur.fetchall()

    suffix_map = {
        "STREET": "ST", "AVENUE": "AVE", "ROAD": "RD", "DRIVE": "DR",
        "COURT": "CT", "LANE": "LN", "BOULEVARD": "BLVD", "PLACE": "PL",
        "TERRACE": "TER", "CIRCLE": "CIR", "PARKWAY": "PKWY", "HIGHWAY": "HWY",
        "NORTH": "N", "SOUTH": "S", "EAST": "E", "WEST": "W",
    }

    def _norm_tokens(s: str) -> list[str]:
        cleaned = re.sub(r"[^A-Z0-9\s]", " ", (s or "").upper()).split()
        return [suffix_map.get(tok, tok) for tok in cleaned]

    for lid, county, street, muni in rows:
        checked += 1
        tokens = _norm_tokens(street)
        if len(tokens) < 2 or not tokens[0].isdigit():
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE listings
                    SET metadata = COALESCE(metadata, '{}'::jsonb) || '{"addr_geocode_attempted": true}'::jsonb
                    WHERE id = %s;
                    """,
                    (lid,),
                )
            conn.commit()
            continue

        house_num = tokens[0]
        target_set = set(tokens[1:])
        county_upper = re.sub(r"[^A-Za-z\s]", "", (county or "")).strip().upper()
        where = (
            f"CONAME = '{county_upper}' AND SITEADRESS LIKE '{house_num} %'"
            if county_upper
            else f"SITEADRESS LIKE '{house_num} %'"
        )
        try:
            resp = client.get(
                WI_PARCELS_QUERY_URL,
                params={
                    "where": where,
                    "outFields": "PARCELID,TAXPARCELID,SITEADRESS,PLACENAME,PROPCLASS,CNTASSDVALUE,GISACRES",
                    "returnGeometry": "true",
                    "outSR": "4326",
                    "f": "geojson",
                },
                timeout=20.0,
            )
            resp.raise_for_status()
            feats = resp.json().get("features") or []
        except Exception:
            continue

        best_feat = None
        best_score = 0
        muni_clean = re.sub(r"^(?:CITY|TOWN|VILLAGE)\s+OF\s+", "", muni).strip()
        for feat in feats:
            if not feat.get("geometry"):
                continue
            props = feat.get("properties") or {}
            cand_tokens = _norm_tokens(props.get("SITEADRESS") or "")
            if not cand_tokens or cand_tokens[0] != house_num:
                continue
            overlap = len(target_set & set(cand_tokens[1:]))
            if overlap == 0:
                continue
            score = overlap * 10
            place = (props.get("PLACENAME") or "").upper()
            if muni_clean and muni_clean in place:
                score += 5
            if score > best_score:
                best_score = score
                best_feat = feat

        with conn.cursor() as cur:
            if not best_feat:
                cur.execute(
                    """
                    UPDATE listings
                    SET metadata = COALESCE(metadata, '{}'::jsonb) || '{"addr_geocode_attempted": true}'::jsonb
                    WHERE id = %s;
                    """,
                    (lid,),
                )
            else:
                props = best_feat.get("properties") or {}
                geom = best_feat["geometry"]
                extra_meta = {
                    "assessed_value": props.get("CNTASSDVALUE"),
                    "prop_class": props.get("PROPCLASS"),
                    "matched_site_address": props.get("SITEADRESS"),
                    "geocode_precision": "street_address",
                    "addr_geocode_attempted": True,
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
                        parcel_id = COALESCE(parcel_id, %s),
                        acreage = COALESCE(NULLIF(acreage, 0), %s),
                        metadata = (COALESCE(metadata, '{}'::jsonb) - 'spatial_checked_at') || %s::jsonb || jsonb_build_object(
                            'lat', ROUND(ST_Y(pt.p)::numeric, 6),
                            'lon', ROUND(ST_X(pt.p)::numeric, 6)
                        )
                    FROM pt
                    WHERE listings.id = %s;
                    """,
                    (
                        json.dumps(geom),
                        props.get("PARCELID") or props.get("TAXPARCELID"),
                        props.get("GISACRES"),
                        json.dumps(extra_meta),
                        lid,
                    ),
                )
                geocoded += 1
        conn.commit()

    return checked, geocoded


@celery_app.task
def geocode_wi_parcels(limit: int = 500) -> dict:
    """Batch-fetch WI parcel boundary polygons (PIN or PLSS) + centroids into PostGIS."""
    geocoded = 0
    checked = 0

    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    id,
                    county,
                    COALESCE(parcel_id, metadata->>'tax_id') AS pin,
                    NULLIF(metadata->>'alt_tax_id', '') AS alt_pin
                FROM listings
                WHERE state = 'WI'
                  AND boundary IS NULL
                  AND COALESCE(parcel_id, metadata->>'tax_id', metadata->>'alt_tax_id') IS NOT NULL
                ORDER BY id DESC
                LIMIT %s;
                """,
                (limit,),
            )
            rows = cur.fetchall()

        by_county: dict[str, list[tuple[int, list[str]]]] = {}
        for lid, county, pin, alt_pin in rows:
            candidates: list[str] = []
            county_up = re.sub(r"[^A-Za-z\s]", "", (county or "")).strip().upper()
            for raw in (pin, alt_pin):
                if not raw:
                    continue
                cleaned = raw.strip()
                split_toks = [
                    t for t in re.split(r"[\s,;()]+", cleaned)
                    if len(re.sub(r"[^A-Za-z0-9]", "", t)) >= 5
                ]
                tokens = split_toks if len(split_toks) > 1 else [cleaned]
                for tok in tokens:
                    stripped = re.sub(r"[^A-Za-z0-9]", "", tok)
                    extra = []
                    if county_up == "WAUKESHA":
                        m_wk = re.match(r"^([A-Z]{3})(\d+)$", stripped.upper())
                        if m_wk:
                            pfx, digs = m_wk.group(1), m_wk.group(2)
                            extra.extend([f"{pfx} {digs}", f"{pfx[:2]} {pfx[2]}{digs}"])
                        m_wk4 = re.match(r"^([A-Z]{4})(\d{8,})$", stripped.upper())
                        if m_wk4:
                            extra.append(stripped.upper()[:-3])
                    elif county_up == "PRICE" and "-" in tok:
                        prefix = tok.split("-", 1)[0].strip()
                        if len(re.sub(r"[^A-Za-z0-9]", "", prefix)) >= 5:
                            extra.append(prefix)
                    elif county_up == "SAWYER" and stripped.isdigit() and len(stripped) < 12:
                        extra.append(stripped.zfill(12))
                    for cand in (tok, stripped, *extra):
                        if cand and cand not in candidates:
                            candidates.append(cand)
            if candidates:
                by_county.setdefault(county_up, []).append((lid, candidates))

        with httpx.Client(timeout=60.0) as client:
            for county_upper, items in by_county.items():
                for i in range(0, len(items), 25):
                    batch = items[i : i + 25]
                    checked += len(batch)
                    pin_map: dict[str, int] = {}
                    for lid, cands in batch:
                        for cand in cands:
                            pin_map[cand] = lid
                    in_clause = ",".join(f"'{p.replace(chr(39), '')}'" for p in pin_map)
                    pin_filter = f"(PARCELID IN ({in_clause}) OR TAXPARCELID IN ({in_clause}))"
                    where = (
                        f"CONAME = '{county_upper}' AND {pin_filter}"
                        if county_upper and county_upper != "STATEWIDE"
                        else pin_filter
                    )

                    resp = client.post(
                        WI_PARCELS_QUERY_URL,
                        data={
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
                                "geocode_precision": "parcel_pin",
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
                                    acreage = COALESCE(NULLIF(acreage, 0), %s),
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

            plss_checked, plss_geocoded = _geocode_plss_parcels(conn, client, limit=limit)
            checked += plss_checked
            geocoded += plss_geocoded

            pt_checked, pt_geocoded = _geocode_point_parcels(conn, client, limit=limit)
            checked += pt_checked
            geocoded += pt_geocoded

            addr_checked, addr_geocoded = _geocode_address_parcels(conn, client, limit=limit)
            checked += addr_checked
            geocoded += addr_geocoded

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


@celery_app.task
def enrich_spatial_parcels(limit: int = 100, force: bool = False) -> dict:
    """Enrich unchecked WI parcels with DNR public land and TIGERweb road frontage, then dispatch alerts."""
    result = tag_parcels_spatial(limit=limit, force=force)
    alerts_sent = dispatch_alerts() if result.get("checked", 0) > 0 else 0
    result["alerts_sent"] = alerts_sent
    return result


STATE_FIPS = {
    "AL": "01", "AK": "02", "AZ": "04", "AR": "05", "CA": "06", "CO": "08", "CT": "09", "DE": "10",
    "FL": "12", "GA": "13", "HI": "15", "ID": "16", "IL": "17", "IN": "18", "IA": "19", "KS": "20",
    "KY": "21", "LA": "22", "ME": "23", "MD": "24", "MA": "25", "MI": "26", "MN": "27", "MS": "28",
    "MO": "29", "MT": "30", "NE": "31", "NV": "32", "NH": "33", "NJ": "34", "NM": "35", "NY": "36",
    "NC": "37", "ND": "38", "OH": "39", "OK": "40", "OR": "41", "PA": "42", "RI": "44", "SC": "45",
    "SD": "46", "TN": "47", "TX": "48", "UT": "49", "VT": "50", "VA": "51", "WA": "53", "WV": "54",
    "WI": "55", "WY": "56",
}
TIGER_COUNTY_URL = "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/State_County/MapServer/1/query"


@celery_app.task
def geocode_county_centroids() -> dict:
    """Populate county-centroid coordinates via Census TIGERweb for non-WI listings missing geometry."""
    counties_checked = 0
    counties_matched = 0
    updated_total = 0

    with psycopg.connect(DATABASE_URL) as conn, httpx.Client(timeout=20.0) as client:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT DISTINCT state, county
                FROM listings
                WHERE state IS NOT NULL AND state <> 'WI'
                  AND county IS NOT NULL AND county <> '' AND county <> 'Unknown'
                  AND location IS NULL;
                """
            )
            pairs = cur.fetchall()

        for st, county in pairs:
            fips = STATE_FIPS.get(st.upper())
            if not fips:
                continue
            counties_checked += 1
            clean_co = re.sub(r"\s+(?:County|Parish|Borough)$", "", county, flags=re.I).strip()
            if not clean_co or clean_co.upper() == st.upper():
                continue
            norm_co = re.sub(r"\bSaint\b", "St.", clean_co, flags=re.I)
            aliases = {
                "29 PALMS": "Twentynine Palms",
                "CAHOKIA": "Cahokia Heights",
                "ALORTON": "Cahokia Heights",
            }
            norm_co = aliases.get(norm_co.upper(), norm_co)
            sql_co = norm_co.replace("'", "''")

            tiger_endpoints = [
                (TIGER_COUNTY_URL, "county_centroid"),
                ("https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/Places_CouSub_ConCity_SubMCD/MapServer/4/query", "place_centroid"),
                ("https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/Places_CouSub_ConCity_SubMCD/MapServer/5/query", "place_centroid"),
                ("https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/Places_CouSub_ConCity_SubMCD/MapServer/1/query", "place_centroid"),
            ]
            lat = lon = None
            precision = "county_centroid"
            for ep_url, ep_prec in tiger_endpoints:
                try:
                    r = client.get(
                        ep_url,
                        params={
                            "where": f"STATE='{fips}' AND UPPER(BASENAME)=UPPER('{sql_co}')",
                            "outFields": "BASENAME,CENTLAT,CENTLON",
                            "returnGeometry": "false",
                            "f": "json",
                        },
                    )
                    feats = (r.json().get("features") or []) if r.status_code == 200 else []
                    if feats:
                        attrs = feats[0].get("attributes") or {}
                        lat, lon = float(attrs["CENTLAT"]), float(attrs["CENTLON"])
                        precision = ep_prec
                        break
                except Exception:
                    continue

            if lat is None:
                import time
                try:
                    r = client.get(
                        "https://nominatim.openstreetmap.org/search",
                        params={"q": f"{norm_co}, {st}, USA", "format": "json", "limit": "1"},
                        headers={"User-Agent": "LandWatcherBot/1.0"},
                    )
                    time.sleep(1.1)
                    hits = r.json() if r.status_code == 200 else []
                    if hits:
                        lat, lon = float(hits[0]["lat"]), float(hits[0]["lon"])
                        precision = "place_centroid"
                except Exception:
                    continue

            if lat is None:
                continue
            counties_matched += 1
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE listings
                    SET location = ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography,
                        metadata = COALESCE(metadata, '{}'::jsonb) || jsonb_build_object(
                            'lat', %s::double precision, 'lon', %s::double precision, 'geocode_precision', %s::text
                        )
                    WHERE state = %s AND county = %s AND location IS NULL;
                    """,
                    (lon, lat, round(lat, 6), round(lon, 6), precision, st, county),
                )
                updated_total += cur.rowcount
            conn.commit()

    return {
        "counties_checked": counties_checked,
        "counties_matched": counties_matched,
        "updated": updated_total,
    }


@celery_app.task
def recompute_deal_scores() -> int:
    """Recompute price_per_acre, bid_to_assessed_ratio, and deal_score in PostgreSQL."""
    with psycopg.connect(DATABASE_URL) as conn, conn.cursor() as cur:
        cur.execute("SELECT public.compute_listing_scores();")
        count = cur.fetchone()[0]
        conn.commit()
    return int(count or 0)


@celery_app.task
def fetch_listing_boundary(listing_id: int) -> dict:
    """Background task to fetch parcel boundary and run spatial enrichment on save."""
    from app.spatial import fetch_non_wi_parcel_boundary
    res = fetch_non_wi_parcel_boundary(listing_id)
    recompute_deal_scores()
    return res


@celery_app.task
def enrich_non_wi_batch(batch_size: int = 25) -> dict:
    """Enrich active non-WI listings in rate-limited batches, prioritizing rows with APN/PLSS clues."""
    import time
    from app.spatial import fetch_non_wi_parcel_boundary

    safe_limit = max(1, min(int(batch_size), 100))
    with psycopg.connect(DATABASE_URL) as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT id
            FROM listings
            WHERE status = 'active'
              AND TRIM(state) <> 'WI'
              AND boundary IS NULL
              AND COALESCE(metadata->>'boundary_attempted', '') <> 'true'
            ORDER BY
              (CASE WHEN parcel_id IS NOT NULL AND parcel_id <> '' THEN 0 ELSE 1 END),
              (CASE WHEN title ~* '(APN|PIN|PID|Parcel|Sec\\s*\\d|T\d+[NS])' THEN 0 ELSE 1 END),
              id DESC
            LIMIT %s;
            """,
            (safe_limit,),
        )
        ids = [r[0] for r in cur.fetchall()]

    found_count = 0
    for lid in ids:
        try:
            res = fetch_non_wi_parcel_boundary(lid)
            if res.get("found"):
                found_count += 1
        except Exception:
            pass
        with psycopg.connect(DATABASE_URL) as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE listings
                SET metadata = COALESCE(metadata, '{}'::jsonb) || '{"boundary_attempted": true}'::jsonb
                WHERE id = %s;
                """,
                (lid,),
            )
            conn.commit()
        time.sleep(0.4)

    scored = recompute_deal_scores() if ids else 0
    alerts_sent = 0
    if found_count > 0:
        try:
            from app.alerts import dispatch_alerts
            alerts_sent = dispatch_alerts()
        except Exception:
            pass
    return {"processed": len(ids), "found": found_count, "rescored": scored, "alerts_sent": alerts_sent}


celery_app.conf.beat_schedule = {
    **(getattr(celery_app.conf, "beat_schedule", None) or {}),
    "enrich-non-wi-parcels-every-15m": {
        "task": "app.tasks.enrich_non_wi_batch",
        "schedule": 900.0,
        "args": (25,),
    },
}
