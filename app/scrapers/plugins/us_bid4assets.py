import json
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

BID4ASSETS_BASE = "https://www.bid4assets.com"
TAX_SALES_URL = "https://www.bid4assets.com/county-tax-sales"
BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)

STATE_NAMES: dict[str, str] = {
    "ALABAMA": "AL", "ALASKA": "AK", "ARIZONA": "AZ", "ARKANSAS": "AR",
    "CALIFORNIA": "CA", "COLORADO": "CO", "CONNECTICUT": "CT", "DELAWARE": "DE",
    "FLORIDA": "FL", "GEORGIA": "GA", "HAWAII": "HI", "IDAHO": "ID",
    "ILLINOIS": "IL", "INDIANA": "IN", "IOWA": "IA", "KANSAS": "KS",
    "KENTUCKY": "KY", "LOUISIANA": "LA", "MAINE": "ME", "MARYLAND": "MD",
    "MASSACHUSETTS": "MA", "MICHIGAN": "MI", "MINNESOTA": "MN", "MISSISSIPPI": "MS",
    "MISSOURI": "MO", "MONTANA": "MT", "NEBRASKA": "NE", "NEVADA": "NV",
    "NEW HAMPSHIRE": "NH", "NEW JERSEY": "NJ", "NEW MEXICO": "NM", "NEW YORK": "NY",
    "NORTH CAROLINA": "NC", "NORTH DAKOTA": "ND", "OHIO": "OH", "OKLAHOMA": "OK",
    "OREGON": "OR", "PENNSYLVANIA": "PA", "RHODE ISLAND": "RI", "SOUTH CAROLINA": "SC",
    "SOUTH DAKOTA": "SD", "TENNESSEE": "TN", "TEXAS": "TX", "UTAH": "UT",
    "VERMONT": "VT", "VIRGINIA": "VA", "WASHINGTON": "WA", "WEST VIRGINIA": "WV",
    "WISCONSIN": "WI", "WYOMING": "WY",
}


def _extract_state_county(text: str) -> tuple[Optional[str], Optional[str]]:
    if not text:
        return None, None
    county: Optional[str] = None
    m_county = re.search(r"\b([A-Za-z][A-Za-z\s.'-]+?)\s+County\b", text, re.I)
    if m_county:
        county = re.sub(r"\s+", " ", m_county.group(1)).strip()

    m_st_code = re.search(
        r"(?:,\s*|\b)([A-Z]{2})(?:\s+County|\s+Tax|\s+Judicial|\s+Foreclosure|\s+Auction|\b)",
        text,
    )
    if m_st_code and m_st_code.group(1) in STATE_NAMES.values():
        return m_st_code.group(1), county

    for name, code in STATE_NAMES.items():
        if re.search(rf"\b{re.escape(name)}\b", text, re.I):
            return code, county

    return None, county


def _parse_acreage(text: str) -> Optional[Decimal]:
    if not text:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:\+/-\s*)?(?:acres?|ac\.?)\b", text, re.I)
    if not m:
        return None
    try:
        return Decimal(m.group(1))
    except InvalidOperation:
        return None


def _parse_bid(val: Any) -> Optional[Decimal]:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float, Decimal)):
        return Decimal(str(val))
    cleaned = re.sub(r"[^0-9.]", "", str(val))
    if not cleaned:
        return None
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


def _parse_dt(val: Any) -> Optional[datetime]:
    if not val:
        return None
    if isinstance(val, datetime):
        return val if val.tzinfo else val.replace(tzinfo=timezone.utc)
    s = str(val).strip()
    m_ms = re.search(r"/Date\((\d+)(?:[+-]\d+)?\)/", s)
    if m_ms:
        return datetime.fromtimestamp(int(m_ms.group(1)) / 1000.0, tz=timezone.utc)
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _extract_collection_ids(html: str) -> list[dict[str, Any]]:
    collections: list[dict[str, Any]] = []
    seen_ids: set[int] = set()

    for m in re.finditer(r'"data"\s*:\s*\{"Data"\s*:\s*(\[.*?\])\s*,\s*"Total"', html, re.S):
        try:
            arr = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        if isinstance(arr, list):
            for entry in arr:
                if not isinstance(entry, dict):
                    continue
                cid = entry.get("StorefrontCollectionId")
                if cid is not None:
                    cid_int = int(cid)
                    if cid_int not in seen_ids:
                        seen_ids.add(cid_int)
                        collections.append(entry)

    if not collections:
        for cid in re.findall(r"loadAuctionsForCollection\(\s*(\d+)", html):
            cid_int = int(cid)
            if cid_int not in seen_ids:
                seen_ids.add(cid_int)
                collections.append({"StorefrontCollectionId": cid_int})

    return collections


@register_scraper("us_bid4assets")
class UsBid4AssetsScraper(BaseScraper):
    slug = "us_bid4assets"

    def fetch(self) -> str:
        base_headers = {
            "User-Agent": BROWSER_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }
        ajax_headers = {
            "User-Agent": BROWSER_UA,
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Content-Type": "application/json; charset=utf-8",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": BID4ASSETS_BASE,
        }

        resp = self.client.get(TAX_SALES_URL, headers=base_headers)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        storefronts: dict[str, dict[str, Any]] = {}
        for a in soup.select('a[href*="/storefront/"]'):
            href = (a.get("href") or "").strip()
            if not href or "propertylistdownload" in href.lower():
                continue
            full_url = urljoin(BID4ASSETS_BASE, href.split("?")[0])
            label = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()
            if full_url not in storefronts:
                storefronts[full_url] = {"url": full_url, "label": label}
            elif label and not storefronts[full_url]["label"]:
                storefronts[full_url]["label"] = label

        collected_rows: list[dict[str, Any]] = []

        for sf_url, meta in list(storefronts.items())[:40]:
            try:
                sf_resp = self.client.get(sf_url, headers=base_headers)
                if sf_resp.status_code != 200:
                    continue
            except Exception:
                continue

            sf_html = sf_resp.text
            sf_soup = BeautifulSoup(sf_html, "html.parser")
            page_title = (sf_soup.title.string.strip() if sf_soup.title and sf_soup.title.string else "")
            context_text = " ".join(filter(None, [meta.get("label"), page_title, sf_url]))
            st_code, county_name = _extract_state_county(context_text)

            if st_code == "WI":
                continue

            m_disp = re.search(r"/storefront/taxsales/getauctiondisplay/(\d+)", sf_html)
            storefront_id: Optional[int] = int(m_disp.group(1)) if m_disp else None

            collections = _extract_collection_ids(sf_html)
            if not storefront_id and collections:
                raw_sf_id = collections[0].get("StorefrontId")
                if raw_sf_id is not None:
                    storefront_id = int(raw_sf_id)

            if not storefront_id:
                continue

            col_targets = collections if collections else [{"StorefrontCollectionId": None}]
            for col in col_targets:
                col_id = col.get("StorefrontCollectionId")
                if col_id is not None:
                    try:
                        disp_url = (
                            f"{BID4ASSETS_BASE}/storefront/taxsales/getauctiondisplay/"
                            f"{storefront_id}?storefrontCollectionId={col_id}"
                        )
                        self.client.get(
                            disp_url,
                            headers={
                                "User-Agent": BROWSER_UA,
                                "X-Requested-With": "XMLHttpRequest",
                                "Referer": sf_url,
                            },
                        )
                    except Exception:
                        pass

                payload = {
                    "storefrontId": storefront_id,
                    "storefrontCollectionId": int(col_id) if col_id is not None else None,
                }
                try:
                    idx_resp = self.client.post(
                        f"{BID4ASSETS_BASE}/api/storefront/auctions/index?take=9999&skip=0&page=1&pageSize=9999",
                        headers={**ajax_headers, "Referer": sf_url},
                        json=payload,
                    )
                    if idx_resp.status_code != 200:
                        continue
                    body = idx_resp.json()
                    rows = body.get("data") or body.get("Data") or []
                    for row in rows:
                        if isinstance(row, dict):
                            row["_storefront_url"] = sf_url
                            row["_storefront_label"] = meta.get("label") or page_title
                            row["_state"] = st_code
                            row["_county"] = county_name
                            row["_collection_name"] = col.get("CollectionName")
                            collected_rows.append(row)
                except Exception:
                    continue

        return json.dumps({"auctions": collected_rows}, default=str)

    def parse(self, raw_data: str) -> list[NormalizedListing]:
        payload = json.loads(raw_data)
        listings: list[NormalizedListing] = []
        seen: set[str] = set()

        for row in payload.get("auctions") or []:
            auction_id = row.get("auctionID") or row.get("AuctionID")
            if not auction_id:
                continue

            ext_id = str(auction_id).strip()
            if ext_id in seen:
                continue
            seen.add(ext_id)

            title = re.sub(
                r"\s+",
                " ",
                str(row.get("asset_title") or row.get("Asset_title") or f"Bid4Assets Auction #{ext_id}"),
            ).strip()

            st = (
                row.get("LocatedState")
                or row.get("locatedState")
                or row.get("_state")
                or ""
            ).strip().upper()
            if not st:
                st, _ = _extract_state_county(f"{title} {row.get('_storefront_label') or ''}")
            if st == "WI":
                continue

            county = row.get("_county")
            if not county:
                _, county = _extract_state_county(f"{title} {row.get('_storefront_label') or ''}")
            county = (str(county).strip() if county else "") or "Unknown"

            bid_val = row.get("currentBidAmount")
            if bid_val is None:
                bid_val = row.get("CurrentBidAmount")
            if bid_val is None:
                bid_val = row.get("currentBidAmountString") or row.get("CurrentBidAmountString")

            closing_val = (
                row.get("actualCloseTime")
                or row.get("ActualCloseTime")
                or row.get("bidCloseTime")
                or row.get("BidCloseTime")
            )

            combined_text = f"{title} {row.get('_collection_name') or ''} {row.get('_storefront_label') or ''}"
            acreage = _parse_acreage(combined_text)

            m_apn = re.search(
                r"\b(?:APN|PARCEL|PIN|TAX\s*ID)[:#\s-]*([A-Z0-9.-]{4,30})\b",
                title,
                re.I,
            )
            parcel_id = m_apn.group(1) if m_apn else None

            listings.append(
                NormalizedListing(
                    external_id=ext_id,
                    state=st or None,
                    county=county,
                    title=title,
                    url=f"{BID4ASSETS_BASE}/auction/{ext_id}",
                    parcel_id=parcel_id,
                    acreage=acreage,
                    min_bid=_parse_bid(bid_val),
                    closing_at=_parse_dt(closing_val),
                    latitude=None,
                    longitude=None,
                    metadata={
                        "source": "us_bid4assets",
                        "storefront_id": row.get("storefrontId") or row.get("StorefrontId"),
                        "storefront_url": row.get("_storefront_url"),
                        "collection_name": row.get("_collection_name"),
                    },
                )
            )

        return listings
