from datetime import datetime, timezone
import json
import os
import httpx
import psycopg

DATABASE_URL = os.getenv("DATABASE_URL")

PUBLIC_LAND_ENDPOINTS = [
    "https://dnrmaps.wi.gov/arcgis/rest/services/WM_Public_Access_Lands/WM_Public_Access_Lands_WTM_Ext/MapServer/0/query",
    "https://dnrmaps.wi.gov/arcgis/rest/services/WM_Public_Access_Lands/WM_Public_Access_Lands_WTM_Ext/MapServer/1/query",
]

MFL_ENDPOINTS = [
    "https://dnrmaps.wi.gov/arcgis/rest/services/FR_MFL_FCL_Open_Lands/FR_MFL_FCL_Open_Lands_WTM_Ext/MapServer/0/query",
    "https://dnrmaps.wi.gov/arcgis/rest/services/FR_MFL_FCL_Open_Lands/FR_MFL_FCL_Open_Lands_WTM_Ext/MapServer/1/query",
]

ROAD_ENDPOINTS = [
    "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/Transportation/MapServer/2/query",
    "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/Transportation/MapServer/6/query",
    "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/Transportation/MapServer/8/query",
]


def _query_arcgis_features(client: httpx.Client, url: str, bbox: tuple[float, float, float, float]) -> list[dict]:
    xmin, ymin, xmax, ymax = bbox
    params = {
        "where": "1=1",
        "geometry": f"{xmin},{ymin},{xmax},{ymax}",
        "geometryType": "esriGeometryEnvelope",
        "inSR": "4326",
        "spatialRel": "esriSpatialRelIntersects",
        "outFields": "*",
        "returnGeometry": "true",
        "outSR": "4326",
        "f": "geojson",
    }
    try:
        resp = client.get(url, params=params, timeout=15.0)
        if resp.status_code != 200:
            return []
        data = resp.json()
        return data.get("features") or []
    except Exception:
        return []


def _extract_label(props: dict, keys: tuple[str, ...]) -> str:
    for k in keys:
        val = props.get(k)
        if val and str(val).strip() and str(val).strip().lower() not in ("null", "none", "unknown"):
            return str(val).strip()
    return ""


def _within_meters(cur, parcel_geojson: str, feature_geom: dict, meters: float) -> bool:
    if not feature_geom:
        return False
    try:
        cur.execute(
            """
            SELECT ST_DWithin(
                ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326)::geography,
                ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326)::geography,
                %s
            );
            """,
            (parcel_geojson, json.dumps(feature_geom), meters),
        )
        row = cur.fetchone()
        return bool(row and row[0])
    except Exception:
        return False


def tag_parcels_spatial(limit: int = 500, force: bool = False) -> dict:
    checked = 0
    public_hits = 0
    mfl_hits = 0
    road_hits = 0

    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            sql = """
                SELECT
                    id,
                    ST_AsGeoJSON(COALESCE(boundary, location::geometry)),
                    ST_XMin(ST_Expand(COALESCE(boundary, location::geometry), 0.0005)),
                    ST_YMin(ST_Expand(COALESCE(boundary, location::geometry), 0.0005)),
                    ST_XMax(ST_Expand(COALESCE(boundary, location::geometry), 0.0005)),
                    ST_YMax(ST_Expand(COALESCE(boundary, location::geometry), 0.0005))
                FROM listings
                WHERE state = 'WI'
                  AND COALESCE(boundary, location::geometry) IS NOT NULL
            """
            if not force:
                sql += " AND COALESCE(metadata->>'spatial_checked_at', '') = ''"
            sql += " ORDER BY is_saved DESC, id DESC LIMIT %s;"
            cur.execute(sql, (limit,))
            rows = cur.fetchall()

        with httpx.Client(headers={"User-Agent": "LandWatcherBot/1.0"}) as client:
            for lid, parcel_geojson, xmin, ymin, xmax, ymax in rows:
                bbox = (float(xmin), float(ymin), float(xmax), float(ymax))
                borders_public = False
                public_name = ""
                borders_mfl = False
                has_road = False
                road_name = ""

                with conn.cursor() as cur:
                    for ep in PUBLIC_LAND_ENDPOINTS:
                        for feat in _query_arcgis_features(client, ep, bbox):
                            if _within_meters(cur, parcel_geojson, feat.get("geometry"), 15.0):
                                borders_public = True
                                public_name = _extract_label(
                                    feat.get("properties") or {},
                                    ("PROP_NAME", "PROPERTY_NAME", "PROJECT_NAME", "UNIT_NAME", "OWNER_TYPE", "MANAGER"),
                                )
                                break
                        if borders_public:
                            break

                    for ep in MFL_ENDPOINTS:
                        for feat in _query_arcgis_features(client, ep, bbox):
                            if _within_meters(cur, parcel_geojson, feat.get("geometry"), 15.0):
                                borders_mfl = True
                                break
                        if borders_mfl:
                            break

                    for ep in ROAD_ENDPOINTS:
                        for feat in _query_arcgis_features(client, ep, bbox):
                            if _within_meters(cur, parcel_geojson, feat.get("geometry"), 25.0):
                                has_road = True
                                road_name = _extract_label(
                                    feat.get("properties") or {},
                                    ("FULLNAME", "BASENAME", "NAME"),
                                )
                                break
                        if has_road:
                            break

                    patch = {
                        "borders_public_land": borders_public,
                        "public_land_name": public_name,
                        "borders_mfl": borders_mfl,
                        "has_road_frontage": has_road,
                        "road_name": road_name,
                        "spatial_checked_at": datetime.now(timezone.utc).isoformat(),
                    }
                    cur.execute(
                        """
                        UPDATE listings
                        SET metadata = COALESCE(metadata, '{}'::jsonb) || %s::jsonb
                        WHERE id = %s;
                        """,
                        (json.dumps(patch), lid),
                    )
                conn.commit()

                checked += 1
                if borders_public:
                    public_hits += 1
                if borders_mfl:
                    mfl_hits += 1
                if has_road:
                    road_hits += 1

    return {
        "checked": checked,
        "public_land": public_hits,
        "mfl_open": mfl_hits,
        "road_frontage": road_hits,
    }