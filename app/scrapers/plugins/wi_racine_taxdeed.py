import re
from decimal import Decimal, InvalidOperation
from typing import Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from curl_cffi import requests as cffi_requests

from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

BASE_ORIGIN = "https://www.racinecounty.gov"


def _parse_min_bid(text: str) -> Optional[Decimal]:
    m = re.search(r"Minimum\s+Bid\s+Price\s*:\s*\$\s*([\d,]+(?:\.\d{1,2})?)", text or "", re.I)
    if not m:
        return None
    try:
        return Decimal(m.group(1).replace(",", ""))
    except InvalidOperation:
        return None


def _parse_total_acres(text: str) -> Optional[Decimal]:
    matches = re.findall(r"(\d+(?:\.\d+)?)\s*Acres?\b", text or "", re.I)
    if not matches:
        return None
    total = Decimal("0")
    for val in matches:
        try:
            total += Decimal(val)
        except InvalidOperation:
            continue
    return total if total > 0 else None


@register_scraper("wi_racine_taxdeed")
class WiRacineTaxDeedScraper(BaseScraper):
    def fetch(self) -> str:
        resp = cffi_requests.get(self.base_url, impersonate="chrome", timeout=20)
        resp.raise_for_status()
        return resp.text

    def parse(self, raw_data: str) -> list[NormalizedListing]:
        soup = BeautifulSoup(raw_data, "html.parser")
        listings: list[NormalizedListing] = []
        seen_ids: set[str] = set()

        for table in soup.find_all("table"):
            for tr in table.find_all("tr"):
                text = " ".join(tr.get_text(" ", strip=True).split())
                parcel_ids = re.findall(r"Parcel\s*:\s*([0-9A-Za-z-]+)", text, re.I)
                if not parcel_ids:
                    continue

                primary_parcel = parcel_ids[0]
                if primary_parcel in seen_ids:
                    continue
                seen_ids.add(primary_parcel)

                title_clean = re.split(
                    r"\b(?:Minimum\s+Bid\s+Price|Parcel\s*:|RC\s+Mapbook)\b",
                    text,
                    maxsplit=1,
                    flags=re.I,
                )[0].strip(" -–,")
                if not title_clean:
                    title_clean = f"Racine County Parcel {primary_parcel}"

                land_records_url = None
                mapbook_url = None
                interior_url = None
                for a in tr.find_all("a", href=True):
                    href = a["href"]
                    if "ascent.racinecounty.gov" in href and not land_records_url:
                        land_records_url = href
                    elif "experience.arcgis.com" in href and not mapbook_url:
                        mapbook_url = href
                    elif "showpublisheddocument" in href.lower() and not interior_url:
                        interior_url = urljoin(BASE_ORIGIN, href)

                meta: dict = {"parcel_ids": parcel_ids}
                if mapbook_url:
                    meta["mapbook_url"] = mapbook_url
                if interior_url:
                    meta["interior_pictures_url"] = interior_url

                listings.append(
                    NormalizedListing(
                        external_id=primary_parcel,
                        state="WI",
                        county="Racine",
                        title=title_clean[:200],
                        url=land_records_url or self.base_url,
                        parcel_id=primary_parcel,
                        acreage=_parse_total_acres(text),
                        min_bid=_parse_min_bid(text),
                        metadata=meta,
                    )
                )

        return listings
