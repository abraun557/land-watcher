from datetime import datetime, timezone
import json
import os
import httpx
import psycopg

DATABASE_URL = os.getenv("DATABASE_URL")

PUBLIC_LAND_ENDPOINTS = [
    "https://dnrmaps.wi.gov/arcgis/rest/services/LF_DML/LF_DNR_PUBLIC_LAND_WTM_Ext/MapServer/0/query",
    "https://dnrmaps.wi.gov/arcgis/rest/services/LF_DML/LF_DNR_PUBLIC_LAND_WTM_Ext/MapServer/1/query",
    "https://dnrmaps.wi.gov/arcgis/rest/services/LF_DML/LF_DNR_PUBLIC_LAND_WTM_Ext/MapServer/2/query",
    "https://dnrmaps.wi.gov/arcgis/rest/services/LF_DML/LF_DNR_PUBLIC_LAND_WTM_Ext/MapServer/3/query",
    "https://dnrmaps.wi.gov/arcgis/rest/services/LF_DML/LF_DNR_PUBLIC_LAND_WTM_Ext/MapServer/4/query",
    "https://dnrmaps.wi.gov/arcgis/rest/services/LF_DML/LF_DNR_PUBLIC_LAND_WTM_Ext/MapServer/5/query",
    "https://dnrmaps.wi.gov/arcgis/rest/services/LF_DML/LF_DNR_PUBLIC_LAND_WTM_Ext/MapServer/6/query",
    "https://dnrmaps.wi.gov/arcgis/rest/services/LF_DML/LF_DNR_Managed_Lands_Dissolved_WTM_Ext/MapServer/0/query",
]

MFL_ENDPOINTS = [
    "https://services5.arcgis.com/Ul9AyFFeFTjf08DW/arcgis/rest/services/X13661_FR_GIS_TAXLAW_PT_SV/FeatureServer/0/query",
]

ROAD_ENDPOINTS = [
    "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/Transportation/MapServer/2/query",
    "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/Transportation/MapServer/6/query",
    "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/Transportation/MapServer/8/query",
]

WETLAND_ENDPOINTS = [
    "https://dnrmaps.wi.gov/arcgis/rest/services/DW_Map_Dynamic/WT_Wisconsin_Wetland_Inventory_NWI_WTM_Ext_Dynamic_L16/MapServer/8/query",
]

FLOODPLAIN_ENDPOINTS = [
    "https://services.arcgis.com/P3ePLMYs2RVChkJx/arcgis/rest/services/USA_Flood_Hazard_Reduced_Set_gdb/FeatureServer/0/query",
]


def _esri_geom_to_geojson(geom: dict | None) -> dict | None:
    if not isinstance(geom, dict):
        return None
    if "type" in geom and "coordinates" in geom:
        return geom
    if "rings" in geom and geom["rings"]:
        return {"type": "Polygon", "coordinates": geom["rings"]}
    if "paths" in geom and geom["paths"]:
        return {"type": "MultiLineString", "coordinates": geom["paths"]}
    if "x" in geom and "y" in geom:
        return {"type": "Point", "coordinates": [geom["x"], geom["y"]]}
    return None


def _query_arcgis_features(client: httpx.Client, url: str, bbox: tuple[float, float, float, float], where: str = "1=1") -> list[dict]:
    xmin, ymin, xmax, ymax = bbox
    for out_fmt in ("geojson", "json"):
        params = {
            "where": where,
            "geometry": f"{xmin},{ymin},{xmax},{ymax}",
            "geometryType": "esriGeometryEnvelope",
            "inSR": "4326",
            "spatialRel": "esriSpatialRelIntersects",
            "outFields": "*",
            "returnGeometry": "true",
            "outSR": "4326",
            "f": out_fmt,
        }
        try:
            resp = client.get(url, params=params, timeout=6.0)
            if resp.status_code != 200:
                continue
            data = resp.json()
            if not isinstance(data, dict) or data.get("error"):
                continue
            raw_feats = data.get("features") or []
            if not raw_feats:
                return []
            normalized = []
            for rf in raw_feats:
                props = rf.get("properties") if "properties" in rf else (rf.get("attributes") or {})
                geom = _esri_geom_to_geojson(rf.get("geometry"))
                normalized.append({"properties": props, "geometry": geom})
            return normalized
        except Exception:
            continue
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


def _calc_polygon_overlap(
    cur,
    parcel_geojson: str,
    feats: list[dict],
    label_keys: tuple[str, ...],
) -> tuple[bool, float | None, list[str]]:
    geoms = [json.dumps(f["geometry"]) for f in feats if f.get("geometry")]
    if not geoms:
        return False, 0.0, []
    try:
        cur.execute(
            """
            WITH p AS (
                SELECT ST_MakeValid(ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326)) AS geom
            ),
            w AS (
                SELECT ST_Union(ST_MakeValid(ST_SetSRID(ST_GeomFromGeoJSON(g), 4326))) AS geom
                FROM unnest(%s::text[]) AS g
            )
            SELECT
                ST_Intersects(p.geom, w.geom) AS intersects,
                CASE
                    WHEN GeometryType(p.geom) IN ('POLYGON', 'MULTIPOLYGON')
                         AND ST_Area(p.geom::geography) > 0
                    THEN ROUND(
                        (ST_Area(ST_Intersection(p.geom, w.geom)::geography)
                         / ST_Area(p.geom::geography) * 100.0)::numeric,
                        1
                    )
                    ELSE NULL
                END AS pct
            FROM p, w;
            """,
            (parcel_geojson, geoms),
        )
        row = cur.fetchone()
        if not row or not row[0]:
            return False, 0.0, []
        pct = float(row[1]) if row[1] is not None else None
        types = sorted({
            _extract_label(f.get("properties") or {}, label_keys)
            for f in feats
        } - {""})
        return True, pct, types
    except Exception:
        cur.connection.rollback()
        return False, None, []


def tag_parcels_spatial(limit: int = 500, force: bool = False) -> dict:
    checked = 0
    public_hits = 0
    mfl_hits = 0
    road_hits = 0
    wetland_hits = 0
    flood_hits = 0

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

        with conn.cursor() as cur, httpx.Client(headers={"User-Agent": "LandWatcherBot/1.0"}) as client:
            for lid, parcel_geojson, xmin, ymin, xmax, ymax in rows:
                bbox = (float(xmin), float(ymin), float(xmax), float(ymax))
                borders_public = False
                public_name = ""
                borders_mfl = False
                has_road = False
                road_name = ""

                for ep in PUBLIC_LAND_ENDPOINTS:
                    for feat in _query_arcgis_features(client, ep, bbox):
                        if _within_meters(cur, parcel_geojson, feat.get("geometry"), 15.0):
                            borders_public = True
                            public_name = _extract_label(
                                feat.get("properties") or {},
                                ("PROP_NAME_LABEL", "FR_PROP_NAME", "PROP_NAME", "PROPERTY_NAME", "PROJECT_NAME", "UNIT_NAME", "OWNER_TYPE", "MANAGER"),
                            ) or "Public Land"
                            break
                    if borders_public:
                        break

                mfl_bbox = (bbox[0] - 0.005, bbox[1] - 0.005, bbox[2] + 0.005, bbox[3] + 0.005)
                for ep in MFL_ENDPOINTS:
                    for feat in _query_arcgis_features(client, ep, mfl_bbox, where="AC_OP_PLS > 0"):
                        if _within_meters(cur, parcel_geojson, feat.get("geometry"), 420.0):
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

                wetland_feats = []
                for ep in WETLAND_ENDPOINTS:
                    wetland_feats.extend(_query_arcgis_features(client, ep, bbox))
                has_wetlands, wetland_pct, wetland_types = _calc_polygon_overlap(
                    cur, parcel_geojson, wetland_feats, ("WETLAND_CLASS_DESC", "CURRENT_WET_CODE")
                )

                flood_feats = []
                for ep in FLOODPLAIN_ENDPOINTS:
                    flood_feats.extend(_query_arcgis_features(client, ep, bbox, where="SFHA_TF = 'T'"))
                in_floodplain, floodplain_pct, flood_zones = _calc_polygon_overlap(
                    cur, parcel_geojson, flood_feats, ("FLD_ZONE",)
                )

                patch = {
                    "borders_public_land": borders_public,
                    "public_land_name": public_name,
                    "borders_mfl": borders_mfl,
                    "has_road_frontage": has_road,
                    "road_name": road_name,
                    "has_wetlands": has_wetlands,
                    "wetland_pct": wetland_pct,
                    "wetland_types": wetland_types,
                    "in_floodplain": in_floodplain,
                    "floodplain_pct": floodplain_pct,
                    "flood_zones": flood_zones,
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
                if has_wetlands:
                    wetland_hits += 1
                if in_floodplain:
                    flood_hits += 1

    return {
        "checked": checked,
        "public_land": public_hits,
        "mfl_open": mfl_hits,
        "road_frontage": road_hits,
        "wetlands": wetland_hits,
        "floodplain": flood_hits,
    }