import hashlib
import io
import re
from urllib.parse import unquote_plus
from datetime import datetime
from decimal import Decimal
from typing import Any, Optional
import httpx
import openpyxl
from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

REGIONS = ("nc", "ne", "nw", "se", "sw")
XLSX_URL = "https://wisconsindot.gov/Documents/doing-bus/real-estate/landsales/for-sale-{reg}.xlsx"
PAGE_URL = "https://wisconsindot.gov/Pages/doing-bus/real-estate/landsales/landsales-{reg}.aspx"


def _cell_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, datetime):
        return val.strftime("%Y-%m-%d")
    return str(val).strip()


def _extract_lat_lon(text: str) -> tuple[Optional[float], Optional[float]]:
    if not text:
        return None, None
    text = unquote_plus(text)
    # Direct "42.872473, -87.909706" or center=42.872473,-87.909706
    m = re.search(r"(-?\d{2}\.\d{3,})\s*,\s*(-?\d{2}\.\d{3,})", text)
    if m:
        return float(m.group(1)), float(m.group(2))
    # Google Maps "!3dLAT!4dLON"
    m = re.search(r"!3d(-?\d{2}\.\d+)!4d(-?\d{2}\.\d+)", text)
    if m:
        return float(m.group(1)), float(m.group(2))
    # Google Maps "@LAT,LON"
    m = re.search(r"@(-?\d{2}\.\d+),(-?\d{2}\.\d+)", text)
    if m:
        return float(m.group(1)), float(m.group(2))
    # Bing Maps "cp=LAT~LON"
    m = re.search(r"cp=(-?\d{2}\.\d+)~(-?\d{2}\.\d+)", text)
    if m:
        return float(m.group(1)), float(m.group(2))
    return None, None


@register_scraper("wi_dot_surplus")
class WiDotSurplusScraper(BaseScraper):
    timeout: float = 45.0

    def fetch(self) -> dict[str, bytes]:
        workbooks: dict[str, bytes] = {}
        for reg in REGIONS:
            resp = self.client.get(XLSX_URL.format(reg=reg))
            if resp.status_code == 200 and resp.content:
                workbooks[reg] = resp.content
        return workbooks

    def _resolve_short_map(self, url: str) -> tuple[Optional[float], Optional[float]]:
        try:
            r = self.client.get(url, follow_redirects=False, timeout=8.0)
            loc = r.headers.get("location", "")
            lat, lon = _extract_lat_lon(loc)
            if lat is not None:
                return lat, lon
            if loc:
                r2 = self.client.get(loc, follow_redirects=True, timeout=8.0)
                return _extract_lat_lon(str(r2.url))
            return None, None
        except httpx.HTTPError:
            return None, None

    def parse(self, raw_data: dict[str, bytes]) -> list[NormalizedListing]:
        listings: list[NormalizedListing] = []
        seen_ids: set[str] = set()

        for reg, content in raw_data.items():
            wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True)
            ws = wb[wb.sheetnames[0]]
            rows = [row for row in ws.iter_rows() if any(c.value is not None for c in row)]
            if len(rows) < 2:
                continue

            headers = {
                _cell_str(c.value).lower(): idx
                for idx, c in enumerate(rows[0])
                if _cell_str(c.value)
            }

            def get_cell(row, *names):
                for name in names:
                    idx = headers.get(name)
                    if idx is not None and idx < len(row):
                        return row[idx]
                return None

            for row in rows[1:]:
                status_cell = get_cell(row, "status")
                status = _cell_str(status_cell.value if status_cell else None)
                if status.lower() != "active":
                    continue

                county_cell = get_cell(row, "county")
                county = _cell_str(county_cell.value if county_cell else None)
                if not county:
                    continue
                county = county.title().replace(" Du ", " du ")

                project = _cell_str(getattr(get_cell(row, "project"), "value", None))
                parcel_num = _cell_str(getattr(get_cell(row, "parcel #", "parcel"), "value", None))
                file_num = _cell_str(getattr(get_cell(row, "file #", "file"), "value", None))
                highway = _cell_str(getattr(get_cell(row, "highway"), "value", None))
                marketability = _cell_str(getattr(get_cell(row, "marketability"), "value", None))
                notes = _cell_str(getattr(get_cell(row, "notes"), "value", None))

                acres_raw = _cell_str(getattr(get_cell(row, "acres"), "value", None))
                acreage: Optional[Decimal] = None
                m_acres = re.search(r"(\d+(?:\.\d+)?)", acres_raw)
                if m_acres:
                    acreage = Decimal(m_acres.group(1))

                val_raw = _cell_str(
                    getattr(get_cell(row, "appraisal/estimated value", "appraised value"), "value", None)
                )
                min_bid: Optional[Decimal] = None
                m_val = re.search(r"([\d,]+(?:\.\d{2})?)", val_raw)
                if m_val:
                    min_bid = Decimal(m_val.group(1).replace(",", ""))

                listing_cell = get_cell(row, "listing")
                listing_url = ""
                if listing_cell:
                    if listing_cell.hyperlink and listing_cell.hyperlink.target:
                        listing_url = listing_cell.hyperlink.target.strip()
                    else:
                        v = _cell_str(listing_cell.value)
                        if v.startswith("http"):
                            listing_url = v

                loc_cell = get_cell(row, "location")
                loc_val = _cell_str(loc_cell.value if loc_cell else None)
                loc_link = (
                    loc_cell.hyperlink.target.strip()
                    if loc_cell and loc_cell.hyperlink and loc_cell.hyperlink.target
                    else (loc_val if loc_val.startswith("http") else "")
                )

                lat, lon = _extract_lat_lon(f"{loc_link} {loc_val}")
                if lat is None and ("maps.app.goo.gl" in loc_link or "goo.gl/maps" in loc_link):
                    lat, lon = self._resolve_short_map(loc_link)

                url = listing_url if listing_url.startswith("http") else PAGE_URL.format(reg=reg)

                key_parts = [reg, county.lower(), file_num or project, parcel_num, highway]
                raw_key = "|".join(p for p in key_parts if p)
                ext_id = f"dot-{reg}-{hashlib.sha1(raw_key.encode()).hexdigest()[:10]}"
                if ext_id in seen_ids:
                    continue
                seen_ids.add(ext_id)

                title_parts = [f"WisDOT Surplus ({reg.upper()})"]
                if highway:
                    title_parts.append(highway)
                if parcel_num:
                    title_parts.append(f"Parcel {parcel_num}")
                title = " - ".join(title_parts)

                metadata = {
                    "region": reg.upper(),
                    "project": project,
                    "highway": highway,
                    "marketability": marketability,
                }
                if file_num:
                    metadata["dot_file"] = file_num
                if loc_link:
                    metadata["map_url"] = loc_link
                if notes:
                    metadata["notes"] = notes[:500]

                listings.append(
                    NormalizedListing(
                        external_id=ext_id,
                        state="WI",
                        county=county,
                        title=title,
                        url=url,
                        parcel_id=parcel_num or None,
                        acreage=acreage,
                        min_bid=min_bid,
                        latitude=lat,
                        longitude=lon,
                        metadata=metadata,
                    )
                )

        return listings
