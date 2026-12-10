import re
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

ELECTRIC_UTILITY_ENDPOINTS = [
    "https://webportal.co.marquette.wi.us/publicags/rest/services/Spillman/SpillmanZonesPro/FeatureServer/6/query",
    "https://gis.co.pierce.wi.us/arcgis/rest/services/Pierce_Public_BaseData/MapServer/45/query",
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



WI_PARCELS_V12_ENDPOINT = (
    "https://services3.arcgis.com/n6uYoouQZW75n5WI/arcgis/rest/services/"
    "Wisconsin_Statewide_Parcels_DB/FeatureServer/0/query"
)

PROP_CLASS_LABELS = {
    "1": "Residential",
    "2": "Commercial",
    "3": "Manufacturing",
    "4": "Agricultural",
    "5": "Undeveloped / Swamp",
    "5M": "Ag Forest",
    "6": "Productive Forest",
    "7": "Other",
}


def _to_float(val):
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _extract_pin(title: str, meta: dict) -> str:
    for key in ("pin", "parcel_id", "tax_parcel_id"):
        raw = str(meta.get(key) or "").strip()
        for tok in re.split(r"[\s,;()]+", raw):
            cleaned = re.sub(r"[^A-Za-z0-9]", "", tok)
            if len(cleaned) >= 5:
                return cleaned
    m = re.search(r"\b(?:PIN|PARCEL(?:\s+ID)?)[:#\s]+([A-Za-z0-9\-\.]{5,})", title or "", re.I)
    if m:
        return re.sub(r"[^A-Za-z0-9]", "", m.group(1))
    return ""


def _lookup_v12_parcel(client: httpx.Client, county: str, title: str, meta: dict, lon: float, lat: float):
    out_fields = (
        "PARCELID,TAXPARCELID,CONAME,ESTFMKVALUE,LNDVALUE,IMPVALUE,"
        "CNTASSDVALUE,NETPRPTA,PROPCLASS,AUXCLASS,GISACRES"
    )
    co = re.sub(r"[^A-Za-z\s]", "", (county or "")).strip().upper()
    pin = _extract_pin(title, meta)
    features = []

    if pin:
        pin_like = f"(PARCELID LIKE '%{pin}%' OR TAXPARCELID LIKE '%{pin}%')"
        where = f"CONAME = '{co}' AND {pin_like}" if (co and co != "STATEWIDE") else pin_like
        try:
            resp = client.get(
                WI_PARCELS_V12_ENDPOINT,
                params={
                    "where": where,
                    "outFields": out_fields,
                    "returnGeometry": "true",
                    "outSR": "4326",
                    "f": "geojson",
                },
                timeout=15,
            )
            if resp.status_code == 200:
                features = resp.json().get("features") or []
        except Exception:
            features = []

    if not features and lon is not None and lat is not None:
        try:
            resp = client.get(
                WI_PARCELS_V12_ENDPOINT,
                params={
                    "where": "1=1",
                    "geometry": f"{lon},{lat}",
                    "geometryType": "esriGeometryPoint",
                    "inSR": "4326",
                    "spatialRel": "esriSpatialRelIntersects",
                    "outFields": out_fields,
                    "returnGeometry": "true",
                    "outSR": "4326",
                    "f": "geojson",
                },
                timeout=15,
            )
            if resp.status_code == 200:
                features = resp.json().get("features") or []
        except Exception:
            features = []

    return features[0] if features else None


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
                    COALESCE(NULLIF(TRIM(state), ''), 'WI') AS st,
                    county,
                    title,
                    COALESCE(metadata, '{}'::jsonb),
                    min_bid,
                    (boundary IS NOT NULL) AS has_boundary,
                    ST_X(ST_PointOnSurface(COALESCE(boundary, location::geometry))),
                    ST_Y(ST_PointOnSurface(COALESCE(boundary, location::geometry))),
                    ST_AsGeoJSON(COALESCE(boundary, location::geometry)),
                    ST_XMin(ST_Expand(COALESCE(boundary, location::geometry), 0.0005)),
                    ST_YMin(ST_Expand(ST_Expand(COALESCE(boundary, location::geometry), 0.0005), 0)),
                    ST_XMax(ST_Expand(COALESCE(boundary, location::geometry), 0.0005)),
                    ST_YMax(ST_Expand(COALESCE(boundary, location::geometry), 0.0005))
                FROM listings
                WHERE COALESCE(boundary, location::geometry) IS NOT NULL
                  AND COALESCE(metadata->>'geocode_precision', '') NOT IN ('county_centroid', 'place_centroid')
            """
            if not force:
                sql += " AND COALESCE(metadata->>'spatial_checked_at', '') = ''"
            sql += " ORDER BY is_saved DESC, id DESC LIMIT %s;"
            cur.execute(sql, (limit,))
            rows = cur.fetchall()

        with conn.cursor() as cur, httpx.Client(headers={"User-Agent": "LandWatcherBot/1.0"}) as client:
            for lid, st, county, title, meta, min_bid, has_boundary, clon, clat, parcel_geojson, xmin, ymin, xmax, ymax in rows:
                st = (st or "WI").strip().upper()
                v12_patch = {}
                if st == "WI":
                    v12_patch = {"v12_checked": True}
                    v12_feat = _lookup_v12_parcel(client, county, title, meta or {}, clon, clat)
                else:
                    v12_feat = None
                if v12_feat:
                    props = v12_feat.get("properties") or {}
                    est_fmv = _to_float(props.get("ESTFMKVALUE"))
                    lnd_val = _to_float(props.get("LNDVALUE"))
                    imp_val = _to_float(props.get("IMPVALUE"))
                    assd_val = _to_float(props.get("CNTASSDVALUE"))
                    net_tax = _to_float(props.get("NETPRPTA"))
                    gis_acres = _to_float(props.get("GISACRES"))
                    pclass = str(props.get("PROPCLASS") or "").strip()
                    bid_val = _to_float(min_bid) or _to_float((meta or {}).get("min_bid"))
                    fmv_ref = est_fmv or assd_val
                    bid_to_fmv = round((bid_val / fmv_ref) * 100.0, 1) if (bid_val and fmv_ref and fmv_ref > 0) else None

                    v12_patch.update({
                        "v12_matched": True,
                        "tax_parcel_id": str(props.get("TAXPARCELID") or props.get("PARCELID") or "").strip(),
                        "est_fmv": est_fmv,
                        "land_value": lnd_val,
                        "improvement_value": imp_val,
                        "assessed_value": assd_val,
                        "annual_tax": net_tax,
                        "gis_acres": round(gis_acres, 2) if gis_acres is not None else None,
                        "prop_class": pclass,
                        "prop_class_label": PROP_CLASS_LABELS.get(pclass, pclass),
                        "has_improvements": bool(imp_val and imp_val > 0),
                        "bid_to_fmv_pct": bid_to_fmv,
                    })

                    v12_geom = v12_feat.get("geometry")
                    prec = str((meta or {}).get("geocode_precision") or "")
                    if v12_geom and v12_geom.get("type") in ("Polygon", "MultiPolygon") and (not has_boundary or prec in ("plss_qq", "plss_q", "plss_sec", "county")):
                        cur.execute(
                            """
                            UPDATE listings
                            SET boundary = ST_Multi(ST_MakeValid(ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326))),
                                location = ST_PointOnSurface(ST_MakeValid(ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326)))::geography,
                                acreage = COALESCE(acreage, %s)
                            WHERE id = %s
                            RETURNING
                                ST_AsGeoJSON(boundary),
                                ST_XMin(ST_Expand(boundary, 0.0005)),
                                ST_YMin(ST_Expand(boundary, 0.0005)),
                                ST_XMax(ST_Expand(boundary, 0.0005)),
                                ST_YMax(ST_Expand(boundary, 0.0005));
                            """,
                            (json.dumps(v12_geom), json.dumps(v12_geom), gis_acres, lid),
                        )
                        upgraded = cur.fetchone()
                        if upgraded and upgraded[0]:
                            parcel_geojson, xmin, ymin, xmax, ymax = upgraded
                            v12_patch["geocode_precision"] = "v12_parcel_polygon"

                bbox = (float(xmin), float(ymin), float(xmax), float(ymax))
                borders_public = False
                public_name = ""
                borders_mfl = False
                has_road = False
                road_name = ""

                if st == "WI":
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

                if st == "WI":
                    wetland_feats = []
                    for ep in WETLAND_ENDPOINTS:
                        wetland_feats.extend(_query_arcgis_features(client, ep, bbox))
                    has_wetlands, wetland_pct, wetland_types = _calc_polygon_overlap(
                        cur, parcel_geojson, wetland_feats, ("WETLAND_CLASS_DESC", "CURRENT_WET_CODE")
                    )
                else:
                    has_wetlands, wetland_pct, wetland_types = False, None, []

                flood_feats = []
                for ep in FLOODPLAIN_ENDPOINTS:
                    flood_feats.extend(_query_arcgis_features(client, ep, bbox, where="SFHA_TF = 'T'"))
                in_floodplain, floodplain_pct, flood_zones = _calc_polygon_overlap(
                    cur, parcel_geojson, flood_feats, ("FLD_ZONE",)
                )

                utility_name = ""
                utility_contact = ""
                utility_url = ""
                if st == "WI":
                    for ep in ELECTRIC_UTILITY_ENDPOINTS:
                        for feat in _query_arcgis_features(client, ep, bbox):
                            props = feat.get("properties") or {}
                            u_name = _extract_label(props, ("Name", "NAME", "UTIL_LAB", "UTILITY", "PROVIDER", "ELECTRIC"))
                            if u_name and (
                                feat.get("geometry") is None
                                or _within_meters(cur, parcel_geojson, feat.get("geometry"), 50.0)
                            ):
                                utility_name = u_name
                                utility_contact = _extract_label(props, ("Contact", "CONTACT", "PHONE"))
                                utility_url = _extract_label(props, ("URL", "Url", "url", "WEBSITE"))
                                break
                        if utility_name:
                            break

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
                    "electric_utility": utility_name,
                    "electric_utility_contact": utility_contact,
                    "electric_utility_url": utility_url,
                    "spatial_checked_at": datetime.now(timezone.utc).isoformat(),
                    **v12_patch,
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