import json
import re
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

MAESTRO_URL = "https://maestro.lqdt1.com/search/list"
MAESTRO_API_KEY = "af93060f-337e-428c-87b8-c74b5837d6cd"
EXCLUDE_CATEGORIES = {"980"}


def _parse_parcel_id(text: str) -> Optional[str]:
    m = re.search(
        r"(?:parcel(?:\s*(?:id|no|number|#))?|apn|pin|tax\s*id)\s*[:#-]?\s*([A-Z0-9]{1,4}(?:-[A-Z0-9]{2,6}){2,6})",
        text or "",
        re.I,
    )
    return m.group(1).strip() if m else None

def _parse_acreage(text: str) -> Optional[Decimal]:
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:\+/-\s*)?(?:acres?|ac\.?)\b", text or "", re.I)
    return Decimal(m.group(1)) if m else None


def _parse_iso_dt(val: Optional[str]) -> Optional[datetime]:
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


@register_scraper("us_govdeals")
class UsGovDealsScraper(BaseScraper):
    def fetch(self) -> str:
        headers = {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/128.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "x-api-key": MAESTRO_API_KEY,
            "x-user-id": "-1",
            "x-api-correlation-id": str(uuid.uuid4()),
            "Origin": "https://www.govdeals.com",
            "Referer": "https://www.govdeals.com/",
        }
        all_results = []
        seen_ids = set()
        filter_sets = [
            ['{!tag=product_category_external_id}product_category_external_id:"t11"'],
            ['{!tag=product_category_external_id}product_category_external_id:"t11"', '{!tag=state}state:"FL"'],
        ]
        for ffilter in filter_sets:
            max_pages = 8 if len(ffilter) == 1 else 5
            for page in range(1, max_pages + 1):
                payload = {
                    "categoryIds": "",
                    "businessId": "GD",
                    "searchText": "*",
                    "isQAL": False,
                    "page": page,
                    "displayRows": 100,
                    "sortField": "adate",
                    "sortOrder": "desc",
                    "sessionId": str(uuid.uuid4()),
                    "requestType": "search",
                    "responseStyle": "json",
                    "facets": ["categoryName", "state"],
                    "facetsFilter": ffilter,
                }
                resp = self.client.post(MAESTRO_URL, json=payload, headers=headers, timeout=20.0)
                resp.raise_for_status()
                batch = resp.json().get("assetSearchResults") or []
                if not batch:
                    break
                for row in batch:
                    key = f"{row.get('accountId')}-{row.get('assetId')}"
                    if key not in seen_ids:
                        seen_ids.add(key)
                        all_results.append(row)
                if len(batch) < 100:
                    break
        return json.dumps({"assetSearchResults": all_results})

    def parse(self, raw_data: str) -> list[NormalizedListing]:
        data = json.loads(raw_data)
        listings: list[NormalizedListing] = []
        seen: set[str] = set()

        for item in data.get("assetSearchResults") or []:
            if str(item.get("assetCategory") or "") in EXCLUDE_CATEGORIES:
                continue

            st = (item.get("locationState") or item.get("state") or "").strip().upper()
            if not st or len(st) != 2 or st == "WI":
                continue

            asset_id = item.get("assetId")
            account_id = item.get("accountId")
            if not asset_id or not account_id:
                continue

            ext_id = f"{account_id}-{asset_id}"
            if ext_id in seen:
                continue
            seen.add(ext_id)

            title = (item.get("assetShortDescription") or item.get("categoryDescription") or f"GovDeals {st} Property").strip()
            desc = (item.get("assetLongDescription") or "").strip()
            bid = item.get("currentBid") or item.get("assetBidPrice")
            price = Decimal(str(bid)) if bid is not None else None
            lat = item.get("latitude")
            lon = item.get("longitude")

            addr_parts = [str(item.get("locationAddress1") or "").strip(), str(item.get("locationAddress2") or "").strip()]
            street_addr = ", ".join(x for x in addr_parts if x)
            meta = {
                "seller": item.get("displaySellerName") or item.get("companyName"),
                "city": item.get("locationCity"),
                "zip": item.get("locationZip"),
                "address": street_addr or None,
                "description": desc[:4000] if desc else None,
                "category": item.get("categoryDescription"),
                "lot_number": item.get("lotNumber"),
            }
            if lat is not None and lon is not None:
                meta["lat"] = float(lat)
                meta["lon"] = float(lon)

            listings.append(
                NormalizedListing(
                    external_id=ext_id,
                    url=f"https://www.govdeals.com/en/asset/{asset_id}/{account_id}",
                    title=title,
                    state=st,
                    county=(item.get("locationCity") or st).strip(),
                    min_bid=price,
                    parcel_id=_parse_parcel_id(f"{title} {desc}"),
                    acreage=_parse_acreage(f"{title} {desc}"),
                    closing_at=_parse_iso_dt(item.get("assetAuctionEndDateUtc")),
                    latitude=float(lat) if lat is not None else None,
                    longitude=float(lon) if lon is not None else None,
                    metadata={k: v for k, v in meta.items() if v is not None},
                )
            )

        return listings
