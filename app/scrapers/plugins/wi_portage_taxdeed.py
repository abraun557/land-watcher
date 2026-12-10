import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Optional
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from curl_cffi import requests as cf_requests

from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

WI_TZ = ZoneInfo("America/Chicago")

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
}

SALE_ENDS_RE = re.compile(
    r"Sale\s+ends:\s*(?:[A-Za-z]+,\s*)?([A-Za-z]+\s+\d{1,2}\s*,\s*\d{4})",
    re.IGNORECASE,
)
PIN_RE = re.compile(r"^\d{6,18}$")


def _parse_money(raw: str) -> Optional[Decimal]:
    cleaned = re.sub(r"[^\d.]", "", raw or "")
    if not cleaned:
        return None
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


def _parse_sale_end(text: str) -> Optional[datetime]:
    m = SALE_ENDS_RE.search(text or "")
    if not m:
        return None
    normalized = " ".join(m.group(1).replace(",", " ").split())
    try:
        dt = datetime.strptime(normalized, "%B %d %Y")
        return dt.replace(hour=16, minute=0, tzinfo=WI_TZ)
    except ValueError:
        return None


@register_scraper("wi_portage_taxdeed")
class WisconsinPortageTaxDeedScraper(BaseScraper):
    def fetch(self) -> dict:
        resp = self.client.get(self.base_url, headers=HEADERS, follow_redirects=True, timeout=25.0)
        if resp.status_code == 403:
            cf_resp = cf_requests.get(self.base_url, impersonate="chrome", allow_redirects=True, timeout=25)
            cf_resp.raise_for_status()
            return {"url": str(cf_resp.url), "html": cf_resp.text}
        resp.raise_for_status()
        return {"url": str(resp.url), "html": resp.text}

    def parse(self, raw_data: dict) -> list[NormalizedListing]:
        page_url = raw_data["url"]
        soup = BeautifulSoup(raw_data["html"], "html.parser")
        full_text = " ".join(soup.get_text(" ", strip=True).split())
        closing_at = _parse_sale_end(full_text)

        listings: list[NormalizedListing] = []
        seen_pins: set[str] = set()

        for table in soup.find_all("table"):
            for tr in table.find_all("tr"):
                cells = [" ".join(td.get_text(" ", strip=True).split()) for td in tr.find_all(["th", "td"])]
                if len(cells) < 4:
                    continue
                pin = cells[0].strip()
                if not PIN_RE.match(pin) or pin in seen_pins:
                    continue
                seen_pins.add(pin)

                addr_or_legal = cells[1].strip()
                municipality = cells[2].strip()
                min_bid = _parse_money(cells[3])

                is_legal = addr_or_legal.lower().startswith("legal description:")
                clean_desc = re.sub(r"^Legal Description:\s*", "", addr_or_legal, flags=re.IGNORECASE).strip()

                meta: dict = {
                    "source_platform": "Portage County Tax Deed Land Sale",
                    "tax_id": pin,
                    "municipality": municipality,
                    "sale_channel": "Wisconsin Surplus Online Auction",
                }
                if is_legal:
                    meta["legal_description"] = clean_desc
                else:
                    meta["address"] = clean_desc
                if min_bid is not None:
                    meta["min_bid"] = float(min_bid)

                listings.append(
                    NormalizedListing(
                        external_id=f"portage_taxdeed:{pin}",
                        state="WI",
                        county="Portage",
                        title=f"{municipality} - {clean_desc[:75]} (PIN {pin})",
                        url=page_url,
                        parcel_id=pin,
                        min_bid=min_bid,
                        closing_at=closing_at,
                        metadata=meta,
                    )
                )

        return listings
