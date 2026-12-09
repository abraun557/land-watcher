import re
from decimal import Decimal, InvalidOperation
from typing import Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from curl_cffi import requests as cffi_requests

from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

BASE_ORIGIN = "https://city.milwaukee.gov"
SQFT_PER_ACRE = Decimal("43560")


def _parse_money(text: str) -> Optional[Decimal]:
    m = re.search(r"\$\s*([\d,]+(?:\.\d{1,2})?)", text or "")
    if not m:
        return None
    try:
        return Decimal(m.group(1).replace(",", ""))
    except InvalidOperation:
        return None


def _sqft_to_acres(text: str) -> tuple[Optional[int], Optional[Decimal]]:
    m = re.search(r"([\d,]+)", text or "")
    if not m:
        return None, None
    try:
        sqft = int(m.group(1).replace(",", ""))
        acres = (Decimal(sqft) / SQFT_PER_ACRE).quantize(Decimal("0.0001"))
        return sqft, acres
    except (ValueError, InvalidOperation):
        return None, None


@register_scraper("wi_milwaukee_dcd")
class WiMilwaukeeDcdScraper(BaseScraper):
    def fetch(self) -> str:
        resp = cffi_requests.get(self.base_url, impersonate="chrome", timeout=20)
        resp.raise_for_status()
        return resp.text

    def parse(self, raw_data: str) -> list[NormalizedListing]:
        soup = BeautifulSoup(raw_data, "html.parser")
        table = soup.find("table")
        if not table:
            return []

        listings: list[NormalizedListing] = []
        seen_ids: set[str] = set()

        for tr in table.find_all("tr")[1:]:
            tds = tr.find_all("td")
            if len(tds) < 5:
                continue

            raw_addr = tds[1].get_text(" ", strip=True)
            address = re.split(
                r"\b(?:Listing Sheet|Assessor Page|Historic Land Use|Design Guidelines|Proposal Summary|Questions and Answers)\b",
                raw_addr,
                maxsplit=1,
                flags=re.I,
            )[0].strip(" -–|")
            if not address or address.upper() == "ADDRESS":
                continue

            external_id = re.sub(r"[^a-z0-9]+", "-", address.lower()).strip("-")[:64]
            if not external_id or external_id in seen_ids:
                continue
            seen_ids.add(external_id)

            prop_type = tds[2].get_text(" ", strip=True)
            sqft, acreage = _sqft_to_acres(tds[3].get_text(" ", strip=True))
            price_raw = tds[4].get_text(" ", strip=True)
            min_bid = _parse_money(price_raw)

            listing_pdf = None
            assessor_pdf = None
            for a in tr.find_all("a", href=True):
                href = urljoin(BASE_ORIGIN, a["href"])
                label = a.get_text(" ", strip=True).lower()
                if "listing sheet" in label and not listing_pdf:
                    listing_pdf = href
                elif "assessor" in label and not assessor_pdf:
                    assessor_pdf = href
                elif href.lower().endswith(".pdf") and not listing_pdf:
                    listing_pdf = href

            meta: dict = {"address": address}
            if prop_type:
                meta["property_type"] = prop_type
            if sqft is not None:
                meta["sq_ft"] = sqft
            if "reduced" in price_raw.lower():
                meta["price_reduced"] = True
            if assessor_pdf:
                meta["assessor_url"] = assessor_pdf

            listings.append(
                NormalizedListing(
                    external_id=external_id,
                    state="WI",
                    county="Milwaukee",
                    title=f"{address} ({prop_type})" if prop_type else address,
                    url=listing_pdf or self.base_url,
                    acreage=acreage,
                    min_bid=min_bid,
                    metadata=meta,
                )
            )

        return listings
