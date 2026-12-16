import uuid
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

NATIONAL_PUBLIC_LAND_ENDPOINTS = [
    "https://services.arcgis.com/P3ePLMYs2RVChkJx/arcgis/rest/services/USA_Federal_Lands/FeatureServer/0/query",
]

NATIONAL_WETLAND_ENDPOINTS = [
    "https://fwspublicservices.wim.usgs.gov/wetlandsmapservice/rest/services/Wetlands/MapServer/0/query",
]

STATE_PARCEL_ENDPOINTS = {
    "NC": [
        {'name': 'NC OneMap Parcels', 'url': 'https://services.nconemap.gov/secure/rest/services/NC1Map_Parcels/MapServer/1/query', 'pin_fields': ['parno', 'altparno', 'nparno'], 'county_field': 'cntyname', 'acres_field': 'gisacres'}
    ],
    "AZ": [
        {'name': 'Gila County AZ Parcels (Gila)', 'url': 'https://services.arcgis.com/C34zQ7veRS0V1t04/arcgis/rest/services/Parcels/FeatureServer/3/query', 'pin_fields': ['APN', 'PARCEL'], 'county_field': None, 'acres_field': 'ACRES_US'}
    ],
    "NY": [
        {'name': 'NYS Tax Parcels Public', 'url': 'https://services6.arcgis.com/EbVsqZ18sv1kVJ3k/arcgis/rest/services/NYS_Tax_Parcels_Public/FeatureServer/1/query', 'pin_fields': ['SWIS', 'PARCEL_ADDR', 'PRINT_KEY', 'SBL'], 'county_field': 'COUNTY_NAME', 'acres_field': 'ACRES'}
    ],
    "PA": [
        {
            "name": "Schuylkill County PA Parcels",
            "url": "https://services.co.schuylkill.pa.us/arcgis/rest/services/Hosted/Parcels/FeatureServer/0/query",
            "pin_fields": ["taxidnumbe"],
            "county_field": None,
            "acres_field": "cama_acres",
        },
        {'name': 'Pike County PA Parcels (PASDA) (Pike County Parcels 202611)', 'url': 'https://mapservices.pasda.psu.edu/server/rest/services/pasda/PikeCounty/MapServer/1/query', 'pin_fields': ['MAP_ID'], 'county_field': None, 'acres_field': ''},
        {'name': 'Monroe County PA Parcels (PASDA) (Monroe County Parcels 202203)', 'url': 'https://mapservices.pasda.psu.edu/server/rest/services/pasda/MonroeCounty/MapServer/1/query', 'pin_fields': ['MAPNUMBER'], 'county_field': None, 'acres_field': ''}
    ],
    "IL": [
        {'name': 'St. Clair County IL Parcels (St_Clair_County_Parcels)', 'url': 'https://services5.arcgis.com/NhRCDiozXxukD769/arcgis/rest/services/St_Clair_County_Parcels_view/FeatureServer/1/query', 'pin_fields': ['parcel_number'], 'county_field': None, 'acres_field': 'acreage'},
        {'name': 'Kankakee County IL Parcels (Kankakee Parcels)', 'url': 'https://services3.arcgis.com/VYrEjSsDHxMxl6fT/arcgis/rest/services/Kankakee_Parcels/FeatureServer/2/query', 'pin_fields': ['pin', 'tax_status', 'tax_billed', 'tax_code'], 'county_field': None, 'acres_field': 'gross_acre'},
        {'name': 'Kankakee County IL Parcels (alt) (TaxParcelsJoined)', 'url': 'https://services2.arcgis.com/0Q1k8njAIO5iK52h/arcgis/rest/services/Kankakee_Parcels/FeatureServer/0/query', 'pin_fields': ['pin', 'ptwpid', 'parcel_no', 'alternate_parcel'], 'county_field': None, 'acres_field': ''}
    ],
    "CA": [
        {'name': 'CA Statewide Parcels', 'url': 'https://services2.arcgis.com/zr3KAIbsRSUyARHG/ArcGIS/rest/services/CA_State_Parcels/FeatureServer/0/query', 'pin_fields': ['PARCEL_APN'], 'county_field': None, 'acres_field': ''},
        {'name': 'CA Statewide Parcels Public', 'url': 'https://bz1uwWPKUInZBK94.svcs5.arcgis.com/bz1uwWPKUInZBK94/arcgis/rest/services/CA_Statewide_Parcels_Public_view/FeatureServer/0/query', 'pin_fields': ['PARCEL_APN', 'PARCEL_DMP_ID', 'Search_PARCELAPN'], 'county_field': 'COUNTYNAME', 'acres_field': ''}
    ],
    "WA": [
        {
            "name": "WA Statewide Parcels",
            "url": "https://services.arcgis.com/jsIt88o09Q0r1j8h/arcgis/rest/services/Current_Parcels/FeatureServer/0/query",
            "pin_fields": ["PARCEL_ID_NR", "ORIG_PARCEL_ID"],
            "county_field": "COUNTY_NM",
            "acres_field": "GIS_ACRES",
        }
    ],
    "MN": [
        {'name': 'MN Statewide Open Parcels', 'url': 'https://utility.arcgis.com/usrsvcs/servers/1627519e8d3f42bcb55532d48e9a61e5/rest/services/OpenParcels/plan_parcels_open/MapServer/0/query', 'pin_fields': ['county_pin', 'state_pin', 'tax_name', 'tax_add_l1'], 'county_field': None, 'acres_field': 'acres_poly'},
        {'name': 'Otter Tail County MN Parcels', 'url': 'https://services2.arcgis.com/riyaUSx08yBNS7UR/arcgis/rest/services/Otter_Tail_County_Parcels_2025/FeatureServer/0/query', 'pin_fields': ['PIN', 'SPECTAXDIS', 'SPECTAXD_1', 'SPECTAXD_2'], 'county_field': None, 'acres_field': 'ACRES'}
    ],
    "IN": [
        {
            "name": "Indiana Statewide Parcels",
            "url": "https://gisdata.in.gov/server/rest/services/Hosted/Parcel_Boundaries_of_Indiana_Current/FeatureServer/0/query",
            "pin_fields": ["parcel_id", "state_parcel_id", "alt_parcel_id"],
            "county_field": "county_name",
            "acres_field": "gis_acres",
        }
    ],
    "AR": [
        {
            "name": "Arkansas Statewide Parcels",
            "url": "https://gis.arkansas.gov/arcgis/rest/services/FEATURESERVICES/Planning_Cadastre/FeatureServer/6/query",
            "pin_fields": ['parcelid', 'parcellgl'],
            "county_field": None,
            "acres_field": "acreage",
        }
    ],
    "NJ": [
        {
            "name": "New Jersey Statewide Parcels",
            "url": "https://maps.nj.gov/arcgis/rest/services/Framework/Cadastral/MapServer/0/query",
            "pin_fields": ["PAMS_PIN", "PCL_MUN"],
            "county_field": "COUNTY",
            "acres_field": "CALC_ACRE",
        }
    ],
    "FL": [
        {'name': 'Florida DEP Statewide Cadastral', 'url': 'https://ca.dep.state.fl.us/arcgis/rest/services/Map_Direct/Boundaries/MapServer/16/query', 'pin_fields': ['PARCEL_ID'], 'county_field': None, 'acres_field': ''},
        {'name': 'Florida Statewide Cadastral', 'url': 'https://services9.arcgis.com/Gh9awoU677aKree0/arcgis/rest/services/Florida_Statewide_Cadastral/FeatureServer/0/query', 'pin_fields': ['PARCELNO', 'PARCEL_ID', 'ALT_KEY', 'TAX_AUTH_C', 'PARCEL_ID_'], 'county_field': None, 'acres_field': ''}
    ],
    "TX": [
        {'name': 'Texas Land Parcels', 'url': 'https://services2.arcgis.com/iDGPUUUgFO4fjN9P/arcgis/rest/services/Texas_Land_Parcels/FeatureServer/0/query', 'pin_fields': ['Prop_ID', 'GEO_ID'], 'county_field': 'COUNTY', 'acres_field': ''}
    ],
    "ME": [
        {
            "name": "Maine Statewide Parcels (Organized Towns)",
            "url": "https://services1.arcgis.com/RbMX0mRVOFNTdLzd/arcgis/rest/services/Maine_Parcels_Organized_Towns/FeatureServer/10/query",
            "pin_fields": ["STATE_ID", "MAP_BK_LOT"],
            "county_field": "COUNTY",
            "acres_field": "",
        }
    ],
    "NH": [
        {
            "name": "NH GRANIT Statewide Parcel Mosaic",
            "url": "https://nhgeodata.unh.edu/hosting/rest/services/Hosted/CAD_ParcelMosaic/FeatureServer/1/query",
            "pin_fields": ["pid", "displayid", "nh_gis_id", "streetaddress"],
            "county_field": None,
            "acres_field": "",
        }
    ],
    "VT": [
        {
            "name": "VCGI Statewide Standardized Parcels",
            "url": "https://services1.arcgis.com/BkFxaEFNwHqX3tAw/arcgis/rest/services/FS_VCGI_OPENDATA_Cadastral_VTPARCELS_poly_standardized_parcels_SP_v1/FeatureServer/0/query",
            "pin_fields": ["SPAN", "PARCID", "MAPID"],
            "county_field": None,
            "acres_field": "",
        }
    ],
    "MA": [
        {
            "name": "MassGIS L3 Statewide Tax Parcels",
            "url": "https://arcgisserver.digital.mass.gov/arcgisserver/rest/services/AGOL/L3_Parcels_FeatureService_4326/FeatureServer/0/query",
            "pin_fields": ["LOC_ID", "MAP_PAR_ID", "PROP_ID", "SITE_ADDR"],
            "county_field": None,
            "acres_field": "LOT_SIZE",
        }
    ],
    "RI": [
        {
            "name": "RIGIS Statewide Parcels",
            "url": "https://services2.arcgis.com/S8zfv1jgSceErdFI/arcgis/rest/services/RIGIS_Parcels/FeatureServer/0/query",
            "pin_fields": ["PARCEL_ID", "PLAT_LOT", "PIN", "SITE_ADDR"],
            "county_field": None,
            "acres_field": "ACRES",
        }
    ],
    "CT": [
        {
            "name": "CT OPM Statewide CAMA Parcels",
            "url": "https://services1.arcgis.com/FjPcSmEFuDYlIdKC/arcgis/rest/services/Connecticut_Parcel_Layer/FeatureServer/0/query",
            "pin_fields": ["GlobalID", "Parcel_ID", "CAMA_Link", "Location"],
            "county_field": None,
            "acres_field": "Calc_Acres",
        }
    ],
    "DE": [
        {
            "name": "Delaware FirstMap State Parcels",
            "url": "https://enterprise.firstmap.delaware.gov/arcgis/rest/services/PlanningCadastre/DE_StateParcels/MapServer/0/query",
            "pin_fields": ["PIN", "PARCEL_ID", "TAX_ID"],
            "county_field": "COUNTY",
            "acres_field": "ACRES",
        }
    ],
    "MD": [
        {
            "name": "Maryland iMAP Statewide Parcel Boundaries",
            "url": "https://mdgeodata.md.gov/imap/rest/services/PlanningCadastre/MD_ParcelBoundaries/MapServer/0/query",
            "pin_fields": ["ACCTID", "ADDRESS"],
            "county_field": "JURSCODE",
            "acres_field": "",
        }
    ],
    "DC": [
        {
            "name": "DC GIS Owner Polygons (Layer 40)",
            "url": "https://maps2.dcgis.dc.gov/dcgis/rest/services/DCGIS_DATA/Property_and_Land_WebMercator/MapServer/40/query",
            "pin_fields": ["SSL", "SQUARE", "LOT"],
            "county_field": None,
            "acres_field": "",
        }
    ],
    "WV": [
        {
            "name": "WV GIS Technical Center Statewide Parcels",
            "url": "https://services.wvgis.wvu.edu/arcgis/rest/services/Planning_Cadastre/WV_Parcels/MapServer/0/query",
            "pin_fields": ["CleanParcelID", "GISPID", "ROOTID", "Label"],
            "county_field": None,
            "acres_field": "",
        }
    ],
}

def _fl_apn_variants(pid: str, county: str | None = None) -> list[str]:
    pid = (pid or "").strip()
    if not pid:
        return []
    digits = re.sub(r"[^A-Za-z0-9]", "", pid)
    no_pref = re.sub(r"^[A-Z]-?", "", pid)
    out = [pid, digits, no_pref, no_pref.replace("-", ""), pid.replace("-", " "), digits + "R"]
    if len(digits) >= 11:
        out.extend([f"{digits[:4]}-{digits[4:7]}-{digits[7:]}", f"{digits[:5]}-{digits[5:8]}-{digits[8:]}"])
    if len(digits) == 18:
        out.append(f"{digits[:2]}-{digits[2:4]}-{digits[4:6]}-{digits[6:10]}-{digits[10:13]}-{digits[13:]}")
    return list(dict.fromkeys(x for x in out if x))

BLM_PLSS_SECTION_URL = "https://gis.blm.gov/arcgis/rest/services/Cadastral/BLM_Natl_PLSS_CadNSDI/MapServer/2/query"
BLM_PLSS_ALIQUOT_URL = "https://gis.blm.gov/arcgis/rest/services/Cadastral/BLM_Natl_PLSS_CadNSDI/MapServer/3/query"
CENSUS_GEOCODER_URL = "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress"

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


def _extract_pin_candidates(title: str, meta: dict, parcel_id: str | None = None) -> list[str]:
    raw_tokens: list[str] = []
    if parcel_id:
        raw_tokens.extend(re.split(r"[\s,;()]+", str(parcel_id).strip()))
    for key in ("pin", "parcel_id", "tax_parcel_id", "tax_id", "apn"):
        raw = str((meta or {}).get(key) or "").strip()
        if raw:
            raw_tokens.extend(re.split(r"[\s,;()]+", raw))
    for m in re.finditer(
        r"\b(?:PIN|PID|MPN|APN|PARCEL(?:\s+(?:ID|NO|NUMBER|#))?|TAX(?:\s+(?:PARCEL\s+)?ID)?)\s*[:#\-\s]+\s*([A-Za-z0-9][A-Za-z0-9\-\.]{4,})",
        title or "",
        re.I,
    ):
        raw_tokens.append(m.group(1))

    candidates: list[str] = []
    for tok in raw_tokens:
        trimmed = tok.strip().rstrip(".-,;")
        if ".-" in trimmed:
            trimmed = trimmed.split(".-", 1)[0].rstrip(".-")
        stripped = re.sub(r"[^A-Za-z0-9]", "", trimmed)
        if len(stripped) < 5 or sum(c.isdigit() for c in stripped) < 2:
            continue
        for c in (trimmed, stripped):
            if c and c not in candidates:
                candidates.append(c)
    return candidates


def _extract_pin(title: str, meta: dict) -> str:
    cands = _extract_pin_candidates(title, meta)
    for c in cands:
        cleaned = re.sub(r"[^A-Za-z0-9]", "", c)
        if len(cleaned) >= 5:
            return cleaned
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

                if st != "WI":
                    for ep in NATIONAL_PUBLIC_LAND_ENDPOINTS:
                        for feat in _query_arcgis_features(client, ep, bbox):
                            if _within_meters(cur, parcel_geojson, feat.get("geometry"), 15.0):
                                borders_public = True
                                public_name = _extract_label(
                                    feat.get("properties") or {},
                                    ("Unit_Name", "UNIT_NAME", "NAME", "Agency", "AGENCY"),
                                ) or "Federal Public Land"
                                break
                        if borders_public:
                            break
                elif st == "WI":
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
                    wetland_feats = []
                    for ep in NATIONAL_WETLAND_ENDPOINTS:
                        wetland_feats.extend(_query_arcgis_features(client, ep, bbox))
                    has_wetlands, wetland_pct, wetland_types = _calc_polygon_overlap(
                        cur, parcel_geojson, wetland_feats, ("WETLAND_TYPE", "ATTRIBUTE")
                    )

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

def _enrich_single_listing(cur, client: httpx.Client, listing_id: int) -> dict:
    cur.execute(
        """
        SELECT
            COALESCE(NULLIF(TRIM(state), ''), 'WI') AS st,
            ST_AsGeoJSON(COALESCE(boundary, location::geometry)),
            ST_XMin(ST_Expand(COALESCE(boundary, location::geometry), 0.0005)),
            ST_YMin(ST_Expand(COALESCE(boundary, location::geometry), 0.0005)),
            ST_XMax(ST_Expand(COALESCE(boundary, location::geometry), 0.0005)),
            ST_YMax(ST_Expand(COALESCE(boundary, location::geometry), 0.0005))
        FROM listings
        WHERE id = %s AND COALESCE(boundary, location::geometry) IS NOT NULL;
        """,
        (listing_id,),
    )
    row = cur.fetchone()
    if not row:
        return {}
    st, parcel_geojson, xmin, ymin, xmax, ymax = row
    st = st.strip().upper()
    bbox = (float(xmin), float(ymin), float(xmax), float(ymax))

    borders_public = False
    public_name = ""
    has_road = False
    road_name = ""

    pub_eps = PUBLIC_LAND_ENDPOINTS if st == "WI" else NATIONAL_PUBLIC_LAND_ENDPOINTS
    for ep in pub_eps:
        for feat in _query_arcgis_features(client, ep, bbox):
            if _within_meters(cur, parcel_geojson, feat.get("geometry"), 15.0):
                borders_public = True
                public_name = _extract_label(
                    feat.get("properties") or {},
                    ("PROP_NAME_LABEL", "Unit_Name", "UNIT_NAME", "NAME", "Agency"),
                ) or "Public Land"
                break
        if borders_public:
            break

    for ep in ROAD_ENDPOINTS:
        for feat in _query_arcgis_features(client, ep, bbox):
            if _within_meters(cur, parcel_geojson, feat.get("geometry"), 25.0):
                has_road = True
                road_name = _extract_label(feat.get("properties") or {}, ("FULLNAME", "BASENAME", "NAME"))
                break
        if has_road:
            break

    wet_eps = WETLAND_ENDPOINTS if st == "WI" else NATIONAL_WETLAND_ENDPOINTS
    wet_keys = ("WETLAND_CLASS_DESC", "CURRENT_WET_CODE") if st == "WI" else ("WETLAND_TYPE", "ATTRIBUTE")
    wetland_feats = []
    for ep in wet_eps:
        wetland_feats.extend(_query_arcgis_features(client, ep, bbox))
    has_wetlands, wetland_pct, wetland_types = _calc_polygon_overlap(cur, parcel_geojson, wetland_feats, wet_keys)

    flood_feats = []
    for ep in FLOODPLAIN_ENDPOINTS:
        flood_feats.extend(_query_arcgis_features(client, ep, bbox, where="SFHA_TF = 'T'"))
    in_floodplain, floodplain_pct, flood_zones = _calc_polygon_overlap(cur, parcel_geojson, flood_feats, ("FLD_ZONE",))

    patch = {
        "borders_public_land": borders_public,
        "public_land_name": public_name,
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
        "UPDATE listings SET metadata = COALESCE(metadata, '{}'::jsonb) || %s::jsonb WHERE id = %s;",
        (json.dumps(patch), listing_id),
    )
    return patch


def _collect_meta_strings(obj, out: list[str], depth: int = 0) -> None:
    if depth > 4 or obj is None:
        return
    if isinstance(obj, str):
        s = obj.strip()
        if s and not s.startswith("http"):
            out.append(s)
    elif isinstance(obj, dict):
        for v in obj.values():
            _collect_meta_strings(v, out, depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            _collect_meta_strings(item, out, depth + 1)


def _extract_apns_from_text(text: str) -> list[str]:
    found: list[str] = []
    if not text:
        return found
    patterns = [
        r"\b(?:Assessor(?:'s)?\s+Parcel\s+(?:Number|No\.?|#)|APN|PIN|PID|MPN|Parcel\s+(?:ID|Number|No\.?|#)|Tax\s+(?:Parcel\s+|Map\s+)?(?:ID|No\.?|#)|Account\s+(?:Number|No\.?|#))\s*[:#\-\s]+\s*([A-Za-z0-9][A-Za-z0-9\-\.\/]{3,32})",
        r"\bTax\s*:\s*([A-Za-z0-9][A-Za-z0-9\-\.]{4,32})",
        r",\s*[A-Z]{2}\s*:\s*([A-Za-z0-9][A-Za-z0-9\-\.]{4,28})",
        r"\b(\d{2,3}-\d{2,4}-\d{2,5}(?:-\d{1,5}(?:\.\d{1,4})?){1,4})\b",
    ]
    for pat_idx, pat in enumerate(patterns):
        for m in re.finditer(pat, text, re.I):
            trimmed = m.group(1).strip().rstrip(".-,;/")
            if ".-" in trimmed:
                trimmed = trimmed.split(".-", 1)[0].rstrip(".-")
            if pat_idx == 3 and re.fullmatch(r"\d{3}-\d{3}-\d{4}", trimmed):
                continue
            stripped = re.sub(r"[^A-Za-z0-9]", "", trimmed)
            if len(stripped) < 5 or sum(c.isdigit() for c in stripped) < 2:
                continue
            variants = [trimmed, stripped]
            parts = trimmed.split("-")
            if len(parts) >= 3 and all(pt.isdigit() for pt in parts):
                no_lz = "-".join(str(int(pt)) for pt in parts)
                p3 = "-".join(parts[:3])
                p3_digits = "".join(parts[:3])
                p3_no_lz = "-".join(str(int(pt)) for pt in parts[:3])
                variants.extend([no_lz, p3, p3_digits, p3_no_lz])
            for cand in variants:
                if cand and cand not in found:
                    found.append(cand)
    return found

def _parse_plss_from_text(text: str, state: str = "") -> dict | None:
    if not text:
        return None
    st = (state or "").strip().upper()
    twn_m = re.search(r"\bT(?:ownship|wp)?\.?\s*0*(\d{1,3})\s*([NS])?(?:orth|outh)?\b", text, re.I)
    rng_m = re.search(r"\bR(?:ange|ng)?\.?\s*0*(\d{1,3})\s*([EW])?(?:ast|est)?\b", text, re.I)
    sec_m = re.search(r"\bSec(?:tion|\.)?\s*0*(\d{1,2})\b", text, re.I)
    if not (twn_m and rng_m and sec_m):
        return None
    t_dir = (twn_m.group(2) or ("N" if st in {"MN", "WI", "ND", "SD", "MT", "WY"} else "")).upper()
    r_dir = (rng_m.group(2) or ("W" if st in {"MN", "WI", "ND", "SD"} else "")).upper()
    if not (t_dir and r_dir):
        return None
    sec_num = int(sec_m.group(1))
    if not (1 <= sec_num <= 36):
        return None
    aliq_m = re.search(r"\b([NS][EW]\s*1/4|[NS]\s*1/2|[EW]\s*1/2|[NS][EW]/4)\b", text, re.I)
    aliquot = re.sub(r"\s+", "", aliq_m.group(1).upper()).replace("/4", "1/4") if aliq_m else ""
    return {
        "twn": str(int(twn_m.group(1))),
        "twn_dir": t_dir,
        "rng": str(int(rng_m.group(1))),
        "rng_dir": r_dir,
        "sec": str(sec_num),
        "aliquot": aliquot,
    }


def _extract_address_from_text(text: str, state: str) -> str:
    if not text:
        return ""
    st = re.escape(state.strip().upper())
    m = re.search(
        rf"\b(\d{{1,6}}\s+[A-Za-z0-9\.\s]{{3,40}}?(?:St|Street|Rd|Road|Ave|Avenue|Dr|Drive|Ln|Lane|Way|Blvd|Hwy|Highway|Ct|Court|Trl|Trail|Pkwy|Cir|Circle)\.?\s*,\s*[A-Za-z\s]{{2,30}},\s*{st}(?:\s+\d{{5}}(?:-\d{{4}})?)?)\b",
        text,
        re.I,
    )
    return re.sub(r"\s+", " ", m.group(1)).strip() if m else ""


def _valid_us_coords(lat: float, lon: float) -> bool:
    if abs(lat) < 0.01 and abs(lon) < 0.01:
        return False
    return (18.0 <= lat <= 72.0) and (-180.0 <= lon <= -65.0)


def _fetch_govdeals_maestro_clues(client: httpx.Client, url: str, title: str, state: str, meta: dict) -> dict | None:
    m = re.search(r"govdeals\.com/(?:[a-z]{2}/)?asset/(\d+)/(\d+)", url, re.I)
    if not m:
        return None
    asset_id, account_id = int(m.group(1)), int(m.group(2))
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "x-api-key": "af93060f-337e-428c-87b8-c74b5837d6cd",
        "x-user-id": "-1",
        "x-api-correlation-id": str(uuid.uuid4()),
        "Origin": "https://www.govdeals.com",
        "Referer": "https://www.govdeals.com/",
    }
    try:
        resp = client.post(
            f"https://maestro.lqdt1.com/assets/{asset_id}/{account_id}/false",
            headers=headers,
            json={"businessId": "GD", "siteId": 1},
            timeout=12.0,
        )
        if resp.status_code != 200 or not resp.text.strip().startswith("{"):
            return None
        data = resp.json()
    except Exception:
        return None

    import html as html_lib
    raw_blob = " ".join(
        str(data.get(k) or "")
        for k in (
            "assetShortDesc",
            "assetShortDescription",
            "assetLongDesc",
            "assetLongDescription",
            "commDesc",
            "keywords",
            "termsAndConditions",
        )
    )
    clean_text = re.sub(r"<[^>]+>", " ", html_lib.unescape(raw_blob))
    clean_text = re.sub(r"\s+", " ", clean_text).strip()

    st = str(data.get("locationState") or state or "").strip().upper()
    clues: dict = {
        "apns": _extract_apns_from_text(clean_text),
        "lat": None,
        "lon": None,
        "address": "",
        "county": "",
        "plss": _parse_plss_from_text(clean_text, st),
    }

    m_co = re.search(
        r"\bCounty\s*:\s*([A-Za-z][A-Za-z\s\.]{1,28}?)(?:\s+County\b|,|\s+(?:CA|IN|AR|IL|PA|TX|FL|MN|WA|NJ)\b|\s+(?:Area|Size|Location|GPS|Parcel|APN|Lot|Address|State|The|This)\b|$)",
        clean_text,
        re.I,
    )
    if m_co:
        clues["county"] = m_co.group(1).strip().rstrip(".,")

    m_gps = re.search(
        r"(?:GPS|Coordinates|Lat(?:itude)?\s*/\s*Lon(?:gitude)?)\s*[:#\-\s]+\s*(2\d\.\d{3,}|3\d\.\d{3,}|4\d\.\d{3,}|5\d\.\d{3,}|6\d\.\d{3,})[,\s]+(-(?:6[5-9]|[7-9]\d|1[0-7]\d)\.\d{3,})",
        clean_text,
        re.I,
    )
    if m_gps:
        glat, glon = _to_float(m_gps.group(1)), _to_float(m_gps.group(2))
        if glat is not None and glon is not None and _valid_us_coords(glat, glon):
            clues["lat"] = glat
            clues["lon"] = glon

    if clues["lat"] is None:
        lat_v = _to_float(data.get("latitude"))
        lon_v = _to_float(data.get("longitude"))
        if lat_v is not None and lon_v is not None and _valid_us_coords(lat_v, lon_v):
            clues["lat"] = lat_v
            clues["lon"] = lon_v

    addr1 = str(data.get("locationAddress1") or "").strip()
    city = str(data.get("locationCity") or meta.get("city") or "").strip()
    zip_c = str(data.get("locationZip") or meta.get("zip") or "").strip()
    if addr1:
        clues["address"] = ", ".join(x for x in (addr1, city, f"{st} {zip_c}".strip()) if x)
    else:
        m_addr = re.search(
            r"\bAddress\s*:\s*(\d+\s+[A-Za-z0-9\s\.\-#]{4,60}?,\s*[A-Za-z\s\.]{2,30},\s*[A-Z]{2}(?:\s+\d{5})?)",
            clean_text,
            re.I,
        )
        if m_addr:
            clues["address"] = m_addr.group(1).strip()
        else:
            extracted = _extract_address_from_text(clean_text, st)
            if extracted:
                clues["address"] = extracted
            elif city and st:
                m_st = re.search(
                    r"(?:fronts\s+(?:the\s+)?|located\s+on\s+|on\s+)([A-Z][A-Za-z0-9\s]{2,28}\s+(?:St|Street|Ave|Avenue|Rd|Road|Ln|Lane|Dr|Drive|Ct|Court|Cir|Circle|Way|Blvd|Pkwy|Hwy|Trail|Trl))\b",
                    clean_text,
                )
                if m_st:
                    clues["address"] = ", ".join(x for x in (m_st.group(1).strip(), city, f"{st} {zip_c}".strip()) if x)

    return clues

def _scrape_listing_page_clues(client: httpx.Client, url: str, state: str, title: str = "", meta: dict | None = None) -> dict:
    clues: dict = {"apns": [], "lat": None, "lon": None, "address": "", "plss": None}
    if not url or not url.startswith(("http://", "https://")):
        return clues

    if "govdeals.com" in url.lower():
        gd = _fetch_govdeals_maestro_clues(client, url, title, state, meta or {})
        if gd is not None:
            return gd

    try:
        resp = client.get(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
            follow_redirects=True,
            timeout=12.0,
        )
        if resp.status_code != 200 or not resp.text:
            return clues
        raw_html = resp.text[:400_000]
    except Exception:
        return clues

    coord_patterns = [
        r'(?:maps\.google\.com|google\.com/maps)[^"\'<>\s]*?(?:q=|@|ll=)(-?\d{1,2}\.\d{4,}),\s*(-?\d{1,3}\.\d{4,})',
        r'["\']latitude["\']\s*:\s*["\']?(-?\d{1,2}\.\d{4,})["\']?[^}\]]{0,120}?["\']lo?ng(?:itude)?["\']\s*:\s*["\']?(-?\d{1,3}\.\d{4,})["\']?',
        r'LatLng\(\s*(-?\d{1,2}\.\d{4,})\s*,\s*(-?\d{1,3}\.\d{4,})\s*\)',
    ]
    for pat in coord_patterns:
        m = re.search(pat, raw_html, re.I)
        if m:
            try:
                lat_v, lon_v = float(m.group(1)), float(m.group(2))
                if _valid_us_coords(lat_v, lon_v):
                    clues["lat"] = lat_v
                    clues["lon"] = lon_v
                    break
            except ValueError:
                pass

    import html as html_lib
    cleaned = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw_html, flags=re.I | re.S)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", html_lib.unescape(cleaned)).strip()

    clues["apns"] = _extract_apns_from_text(cleaned)
    clues["plss"] = _parse_plss_from_text(cleaned, state)
    clues["address"] = _extract_address_from_text(cleaned, state)
    return clues


def _geocode_us_address(client: httpx.Client, address: str) -> tuple[float, float] | None:
    if not address:
        return None
    try:
        resp = client.get(
            CENSUS_GEOCODER_URL,
            params={"address": address, "benchmark": "Public_AR_Current", "format": "json"},
            timeout=10.0,
        )
        if resp.status_code != 200:
            return None
        matches = ((resp.json().get("result") or {}).get("addressMatches")) or []
        if matches:
            coords = matches[0].get("coordinates") or {}
            lon_v, lat_v = float(coords["x"]), float(coords["y"])
            if _valid_us_coords(lat_v, lon_v):
                return lon_v, lat_v
    except Exception:
        pass
    return None


def _lookup_blm_plss(client: httpx.Client, state: str, plss: dict) -> tuple[dict | None, str]:
    st = state.strip().upper()
    t_raw, t_pad = plss["twn"], plss["twn"].zfill(3)
    r_raw, r_pad = plss["rng"], plss["rng"].zfill(3)
    s_raw, s_pad = plss["sec"], plss["sec"].zfill(2)
    base_where = (
        f"STATEABBR = '{st}' AND TWNSHPDIR = '{plss['twn_dir']}' AND RANGEDIR = '{plss['rng_dir']}' "
        f"AND (TWNSHPNO = '{t_raw}' OR TWNSHPNO = '{t_pad}') "
        f"AND (RANGENO = '{r_raw}' OR RANGENO = '{r_pad}') "
        f"AND (FRSTDIVNO = '{s_raw}' OR FRSTDIVNO = '{s_pad}')"
    )

    if plss.get("aliquot"):
        try:
            resp = client.get(
                BLM_PLSS_ALIQUOT_URL,
                params={
                    "where": f"{base_where} AND (SECDIVTXT LIKE '%{plss['aliquot']}%' OR QSEC LIKE '%{plss['aliquot']}%' OR QQSEC LIKE '%{plss['aliquot']}%')",
                    "outFields": "PLSSID,SECDIVTXT,FRSTDIVLAB",
                    "returnGeometry": "true",
                    "outSR": "4326",
                    "f": "geojson",
                },
                timeout=12.0,
            )
            if resp.status_code == 200:
                feats = resp.json().get("features") or []
                if feats and (feats[0].get("geometry") or {}).get("type") in ("Polygon", "MultiPolygon"):
                    return feats[0]["geometry"], f"BLM PLSS ({plss['aliquot']} Sec {s_raw} T{t_raw}{plss['twn_dir']} R{r_raw}{plss['rng_dir']})"
        except Exception:
            pass

    # Look up PLSSID from Layer 3 (PLSS Intersected), then fetch clean Section geometry from Layer 2 (PLSS Section)
    try:
        resp3 = client.get(
            BLM_PLSS_ALIQUOT_URL,
            params={
                "where": base_where,
                "outFields": "PLSSID,FRSTDIVID",
                "returnGeometry": "true",
                "resultRecordCount": 5,
                "outSR": "4326",
                "f": "geojson",
            },
            timeout=12.0,
        )
        if resp3.status_code == 200:
            feats3 = resp3.json().get("features") or []
            if feats3:
                props3 = feats3[0].get("properties") or {}
                plssid = str(props3.get("PLSSID") or "").strip()
                if plssid:
                    resp2 = client.get(
                        BLM_PLSS_SECTION_URL,
                        params={
                            "where": f"PLSSID = '{plssid}' AND (FRSTDIVNO = '{s_raw}' OR FRSTDIVNO = '{s_pad}')",
                            "outFields": "PLSSID,FRSTDIVLAB",
                            "returnGeometry": "true",
                            "outSR": "4326",
                            "f": "geojson",
                        },
                        timeout=12.0,
                    )
                    if resp2.status_code == 200:
                        feats2 = resp2.json().get("features") or []
                        if feats2 and (feats2[0].get("geometry") or {}).get("type") in ("Polygon", "MultiPolygon"):
                            return feats2[0]["geometry"], f"BLM PLSS (Sec {s_raw} T{t_raw}{plss['twn_dir']} R{r_raw}{plss['rng_dir']})"
                if (feats3[0].get("geometry") or {}).get("type") in ("Polygon", "MultiPolygon"):
                    return feats3[0]["geometry"], f"BLM PLSS (Sec {s_raw} T{t_raw}{plss['twn_dir']} R{r_raw}{plss['rng_dir']})"
    except Exception:
        pass
    return None, ""


def fetch_non_wi_parcel_boundary(listing_id: int) -> dict:
    """Fetch a parcel/PLSS boundary or exact location on demand (no API key required) and run spatial checks."""
    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    id,
                    COALESCE(NULLIF(TRIM(state), ''), 'WI') AS st,
                    COALESCE(county, ''),
                    parcel_id,
                    title,
                    COALESCE(metadata->>'catalog_url', url) AS listing_url,
                    COALESCE(metadata, '{}'::jsonb),
                    (boundary IS NOT NULL) AS has_boundary,
                    ST_X(location::geometry),
                    ST_Y(location::geometry)
                FROM listings
                WHERE id = %s;
                """,
                (listing_id,),
            )
            row = cur.fetchone()
            if not row:
                return {"ok": False, "found": False, "message": "Listing not found."}

            lid, st, county, parcel_id, title, listing_url, meta, has_boundary, lon, lat = row
            st = st.strip().upper()
            prec = str((meta or {}).get("geocode_precision") or "")
            is_coarse_centroid = prec in ("county_centroid", "place_centroid", "")

            with httpx.Client(
                headers={"User-Agent": "Mozilla/5.0 (compatible; LandWatcherBot/1.0)"},
                timeout=15.0,
            ) as client:
                if has_boundary:
                    spatial_patch = _enrich_single_listing(cur, client, lid)
                    conn.commit()
                    return {
                        "ok": True,
                        "found": True,
                        "already_had_boundary": True,
                        "boundary_source": (meta or {}).get("boundary_source") or "existing",
                        "lat": lat,
                        "lon": lon,
                        "parcel_id": parcel_id or "",
                        "message": "Boundary already present; spatial layers refreshed.",
                        **spatial_patch,
                    }

                # Collect candidates from parcel_id, title, and all metadata strings
                candidates = _extract_pin_candidates(title, meta, parcel_id)
                meta_strings: list[str] = []
                _collect_meta_strings(meta, meta_strings)
                combined_text = " | ".join([title or "", *meta_strings])
                for extra_apn in _extract_apns_from_text(combined_text):
                    if extra_apn not in candidates:
                        candidates.append(extra_apn)

                plss_info = _parse_plss_from_text(combined_text)
                scraped_lat: float | None = None
                scraped_lon: float | None = None
                scraped_addr: str = ""
                scraped_page = False

                # If still missing APN, PLSS, or exact coordinates, inspect the live auction listing page
                if (not candidates or is_coarse_centroid) and listing_url:
                    scraped_page = True
                    clues = _scrape_listing_page_clues(client, listing_url, st, title=title, meta=meta)
                    for apn in clues["apns"]:
                        if apn not in candidates:
                            candidates.append(apn)
                    if not plss_info and clues["plss"]:
                        plss_info = clues["plss"]
                    if clues["lat"] is not None and clues["lon"] is not None:
                        scraped_lat, scraped_lon = clues["lat"], clues["lon"]
                    if clues.get("county"):
                        county = clues["county"]
                    if clues["address"]:
                        clues["address"] = re.sub(r"^(\d+)\s+(?:and|&|-)\s+\d+\s+", r"\1 ", clues["address"].strip(), flags=re.I)
                        clues["address"] = re.sub(r"^0\s+", "", clues["address"])
                        scraped_addr = clues["address"]
                        if scraped_lat is None:
                            geo = _geocode_us_address(client, scraped_addr)
                            if geo:
                                scraped_lon, scraped_lat = geo

                primary_pin = candidates[0] if candidates else ""
                precise_lon = scraped_lon if scraped_lon is not None else (lon if not is_coarse_centroid else None)
                precise_lat = scraped_lat if scraped_lat is not None else (lat if not is_coarse_centroid else None)

                matched_geom = None
                matched_acres = None
                boundary_source = ""

                # 1. Free statewide ArcGIS parcel layers (APN match first, then point-in-polygon if exact coords exist)
                for layer in STATE_PARCEL_ENDPOINTS.get(st, []):
                    if not matched_geom and st != "FL" and precise_lon is not None and precise_lat is not None:
                        try:
                            resp = client.get(
                                layer["url"],
                                params={
                                    "where": "1=1",
                                    "geometry": f"{precise_lon},{precise_lat}",
                                    "geometryType": "esriGeometryPoint",
                                    "inSR": "4326",
                                    "spatialRel": "esriSpatialRelIntersects",
                                    "outFields": "*",
                                    "returnGeometry": "true",
                                    "outSR": "4326",
                                    "f": "geojson",
                                },
                                timeout=8.0,
                            )
                            if resp.status_code == 200:
                                feats = resp.json().get("features") or []
                                if feats and (feats[0].get("geometry") or {}).get("type") in ("Polygon", "MultiPolygon"):
                                    matched_geom = feats[0]["geometry"]
                                    props = feats[0].get("properties") or {}
                                    matched_acres = _to_float(props.get(layer.get("acres_field", "")))
                                    boundary_source = f"{layer['name']} (point)"
                        except Exception:
                            pass

                    if not matched_geom and candidates:
                        co_clean = re.sub(r"[^A-Za-z\s]", "", county).strip().upper()
                        where_clauses = []
                        for cand in candidates[:6]:
                            safe_cand = re.sub(r"[^A-Za-z0-9\-\.]", "", cand)
                            if not safe_cand:
                                continue
                            if st == "FL":
                                fl_cands = [safe_cand]
                                if re.match(r"^[A-Z]-\d", safe_cand):
                                    no_prefix = re.sub(r"^[A-Z]-", "", safe_cand)
                                    fl_cands.extend([no_prefix, safe_cand.replace("-", ""), no_prefix.replace("-", "")])
                                elif "-" in safe_cand:
                                    fl_cands.append(safe_cand.replace("-", ""))
                                pin_expr = " OR ".join(f"{fld} = '{fc}'" for fc in dict.fromkeys(fl_cands) for fld in layer["pin_fields"])
                            else:
                                pin_expr = " OR ".join(f"({fld} = '{safe_cand}' OR {fld} LIKE '{safe_cand}%')" for fld in layer["pin_fields"])
                            if layer.get("county_field") and co_clean and co_clean not in ("STATEWIDE", st):
                                where_clauses.append(f"UPPER({layer['county_field']}) LIKE '%{co_clean}%' AND ({pin_expr})")
                            where_clauses.append(f"({pin_expr})")
                        for where in where_clauses[:8]:
                            try:
                                resp = client.get(
                                    layer["url"],
                                    params={
                                        "where": where,
                                        "outFields": "*",
                                        "returnGeometry": "true",
                                        "outSR": "4326",
                                        "f": "geojson",
                                    },
                                    timeout=15.0,
                            )
                                if resp.status_code == 200:
                                    feats = resp.json().get("features") or []
                                    if feats and (feats[0].get("geometry") or {}).get("type") in ("Polygon", "MultiPolygon"):
                                        matched_geom = feats[0]["geometry"]
                                        props = feats[0].get("properties") or {}
                                        matched_acres = _to_float(props.get(layer.get("acres_field", "")))
                                        boundary_source = layer["name"]
                                        break
                            except Exception:
                                continue

                    if not matched_geom and st == "WA" and candidates:
                        for cand in candidates[:2]:
                            digits = re.sub(r"\D", "", cand)
                            if len(digits) == 12:
                                parent_pfx = digits[:10]
                                try:
                                    resp = client.get(
                                        layer["url"],
                                        params={
                                            "where": f"ORIG_PARCEL_ID LIKE '{parent_pfx}%'",
                                            "outFields": "*",
                                            "returnGeometry": "true",
                                            "resultRecordCount": 1,
                                            "outSR": "4326",
                                            "f": "geojson",
                                        },
                                        timeout=6.0,
                                    )
                                    if resp.status_code == 200:
                                        feats = resp.json().get("features") or []
                                        if feats and (feats[0].get("geometry") or {}).get("type") in ("Polygon", "MultiPolygon"):
                                            matched_geom = feats[0]["geometry"]
                                            props = feats[0].get("properties") or {}
                                            matched_acres = _to_float(props.get(layer.get("acres_field", "")))
                                            if matched_acres is None and layer.get("area_sqft_field"):
                                                sqft = _to_float(props.get(layer["area_sqft_field"]))
                                                if sqft and sqft > 0:
                                                    matched_acres = round(sqft / 43560.0, 2)
                                            boundary_source = f"{layer['name']} (parent lot)"
                                            break
                                except Exception:
                                    pass
                    if matched_geom:
                        break
                # 2. Free BLM National PLSS CadNSDI polygon fallback (Section / Quarter-Section)
                if not matched_geom and plss_info:
                    plss_geom, plss_label = _lookup_blm_plss(client, st, plss_info)
                    if plss_geom:
                        matched_geom = plss_geom
                        boundary_source = plss_label

                # 3. Save polygon if found
                if matched_geom:
                    meta_patch = {
                        "geocode_precision": "on_demand_parcel_polygon",
                        "boundary_source": boundary_source,
                    }
                    if scraped_addr:
                        meta_patch["address"] = scraped_addr
                    cur.execute(
                        """
                        WITH poly AS (
                            SELECT ST_Multi(ST_MakeValid(ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326))) AS g
                        ),
                        pt AS (
                            SELECT ST_PointOnSurface(g)::geography AS p FROM poly
                        )
                        UPDATE listings
                        SET boundary = poly.g,
                            location = pt.p,
                            parcel_id = COALESCE(NULLIF(parcel_id, ''), %s),
                            acreage = COALESCE(
                            NULLIF(acreage, 0),
                            %s,
                            CASE WHEN %s NOT LIKE 'BLM PLSS%%'
                                 THEN ROUND((ST_Area(poly.g::geography) / 4046.8564224)::numeric, 2)
                            END
                        ),
                            metadata = (COALESCE(metadata, '{}'::jsonb) - 'spatial_checked_at') || %s::jsonb || jsonb_build_object(
                                'lat', ROUND(ST_Y(pt.p::geometry)::numeric, 6),
                                'lon', ROUND(ST_X(pt.p::geometry)::numeric, 6)
                            )
                        FROM poly, pt
                        WHERE listings.id = %s
                        RETURNING ST_X(pt.p::geometry), ST_Y(pt.p::geometry), acreage;
                        """,
                        (json.dumps(matched_geom), primary_pin or None, matched_acres, boundary_source, json.dumps(meta_patch), lid),
                    )
                    updated = cur.fetchone()
                    new_lon, new_lat, new_acres = updated if updated else (lon, lat, matched_acres)
                    spatial_patch = _enrich_single_listing(cur, client, lid)
                    conn.commit()
                    return {
                        "ok": True,
                        "found": True,
                        "boundary_source": boundary_source,
                        "lat": float(new_lat) if new_lat is not None else lat,
                        "lon": float(new_lon) if new_lon is not None else lon,
                        "parcel_id": parcel_id or primary_pin,
                        "acreage": float(new_acres) if new_acres is not None else None,
                        "message": f"Loaded boundary via {boundary_source}.",
                        **spatial_patch,
                    }

                # 4. If no county GIS polygon is published, upgrade to exact scraped point/address + spatial enrichment
                if scraped_lon is not None and scraped_lat is not None:
                    meta_patch = {
                        "geocode_precision": "scraped_address" if scraped_addr else "scraped_page_point",
                        "lat": round(scraped_lat, 6),
                        "lon": round(scraped_lon, 6),
                    }
                    if scraped_addr:
                        meta_patch["address"] = scraped_addr
                    cur.execute(
                        """
                        UPDATE listings
                        SET location = ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography,
                            parcel_id = COALESCE(NULLIF(parcel_id, ''), %s),
                            metadata = (COALESCE(metadata, '{}'::jsonb) - 'spatial_checked_at') || %s::jsonb
                        WHERE id = %s;
                        """,
                        (scraped_lon, scraped_lat, primary_pin or None, json.dumps(meta_patch), lid),
                    )
                    spatial_patch = _enrich_single_listing(cur, client, lid)
                    conn.commit()
                    pin_txt = f" (APN {primary_pin})" if primary_pin else ""
                    return {
                        "ok": True,
                        "found": True,
                        "boundary_source": "listing_page_location",
                        "lat": scraped_lat,
                        "lon": scraped_lon,
                        "parcel_id": parcel_id or primary_pin,
                        "message": f"Located property{pin_txt} from listing page; updated floodplain, wetland & road data.",
                        **spatial_patch,
                    }

                if primary_pin and not parcel_id:
                    cur.execute(
                        "UPDATE listings SET parcel_id = %s WHERE id = %s;",
                        (primary_pin, lid),
                    )
                    conn.commit()

                detail = f"Extracted APN {primary_pin}, but " if primary_pin else ""
                scan_note = "scanned listing page, " if scraped_page else ""
                return {
                    "ok": True,
                    "found": False,
                    "parcel_id": parcel_id or primary_pin,
                    "message": f"{detail}{scan_note}{county}, {st} has no public statewide GIS polygon or PLSS legal description.",
                    "VT": [
        {
            "name": "VCGI Statewide Standardized Parcels",
            "url": "https://services1.arcgis.com/BkFxaEFNwHqX3tAw/arcgis/rest/services/FS_VCGI_OPENDATA_Cadastral_VTPARCELS_poly_standardized_parcels_SP_v1/FeatureServer/0/query",
            "pin_fields": ["SPAN", "PARCID", "MAPID"],
            "county_field": None,
            "acres_field": "",
        }
    ],
    "NJ": [
        {
            "name": "NJGIN Composite Parcels",
            "url": "https://services2.arcgis.com/XVOqAjTOJ5P6ngMu/arcgis/rest/services/Parcels_Composite_NJ_WM/FeatureServer/0/query",
            "pin_fields": ["PAMS_PIN", "GIS_PIN", "PIN_NODUP"],
            "county_field": None,
            "acres_field": "",
        }
    ],
    "MD": [
        {
            "name": "Maryland iMAP Statewide Parcel Boundaries",
            "url": "https://mdgeodata.md.gov/imap/rest/services/PlanningCadastre/MD_ParcelBoundaries/MapServer/0/query",
            "pin_fields": ["ACCTID", "ADDRESS"],
            "county_field": "JURSCODE",
            "acres_field": "",
        }
    ],
    "DC": [
        {
            "name": "DC GIS Owner Polygons (Layer 40)",
            "url": "https://maps2.dcgis.dc.gov/dcgis/rest/services/DCGIS_DATA/Property_and_Land_WebMercator/MapServer/40/query",
            "pin_fields": ["SSL", "SQUARE", "LOT"],
            "county_field": None,
            "acres_field": "",
        }
    ],
    "WV": [
        {
            "name": "WV GIS Technical Center Statewide Parcels",
            "url": "https://services.wvgis.wvu.edu/arcgis/rest/services/Planning_Cadastre/WV_Parcels/MapServer/0/query",
            "pin_fields": ["CleanParcelID", "GISPID", "ROOTID", "Label"],
            "county_field": None,
            "acres_field": "",
        }
    ],
    "MA": [
        {
            "name": "MassGIS L3 Statewide Tax Parcels",
            "url": "https://arcgisserver.digital.mass.gov/arcgisserver/rest/services/AGOL/L3_Parcels_FeatureService_4326/FeatureServer/0/query",
            "pin_fields": ["LOC_ID", "MAP_PAR_ID", "PROP_ID", "SITE_ADDR"],
            "county_field": None,
            "acres_field": "LOT_SIZE",
        }
    ],
    "RI": [
        {
            "name": "RIGIS Statewide Parcels",
            "url": "https://services2.arcgis.com/S8zfv1jgSceErdFI/arcgis/rest/services/RIGIS_Parcels/FeatureServer/0/query",
            "pin_fields": ["PARCEL_ID", "PLAT_LOT", "PIN", "SITE_ADDR"],
            "county_field": None,
            "acres_field": "ACRES",
        }
    ],
    "CT": [
        {
            "name": "CT OPM Statewide CAMA Parcels",
            "url": "https://services1.arcgis.com/FjPcSmEFuDYlIdKC/arcgis/rest/services/Connecticut_Parcel_Layer/FeatureServer/0/query",
            "pin_fields": ["GlobalID", "Parcel_ID", "CAMA_Link", "Location"],
            "county_field": None,
            "acres_field": "Calc_Acres",
        }
    ],
    "DE": [
        {
            "name": "Delaware FirstMap State Parcels",
            "url": "https://enterprise.firstmap.delaware.gov/arcgis/rest/services/PlanningCadastre/DE_StateParcels/MapServer/0/query",
            "pin_fields": ["PIN", "PARCEL_ID", "TAX_ID", "ADDRESS"],
            "county_field": "COUNTY",
            "acres_field": "ACRES",
        }
    ],
}
