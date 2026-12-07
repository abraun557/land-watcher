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
            for raw in (pin, alt_pin):
                if not raw:
                    continue
                cleaned = raw.strip()
                stripped = cleaned.replace("-", "").replace(".", "").replace(" ", "")
                for cand in (cleaned, stripped):
                    if cand and cand not in candidates:
                        candidates.append(cand)
            if candidates:
                by_county.setdefault(county.strip().upper(), []).append((lid, candidates))

        with httpx.Client(timeout=30.0) as client:
            for county_upper, items in by_county.items():
                for i in range(0, len(items), 25):
                    batch = items[i : i + 25]
                    checked += len(batch)
                    pin_map: dict[str, int] = {}
                    for lid, cands in batch:
                        for cand in cands:
                            pin_map[cand] = lid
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