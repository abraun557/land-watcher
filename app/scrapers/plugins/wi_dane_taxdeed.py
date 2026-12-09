import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Optional
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

BASE_ORIGIN = "https://treasurer.danecounty.gov"
CHI_TZ = ZoneInfo("America/Chicago")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/128.0 Safari/537.36",
}


def _parse_money(text: str) -> Optional[Decimal]:
    m = re.search(r"\$\s*([\d,]+(?:\.\d{1,2})?)", text or "")
    if not m:
        return None
    try:
        return Decimal(m.group(1).replace(",", ""))
    except InvalidOperation:
        return None


def _parse_bid_due(text: str) -> Optional[datetime]:
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    for fmt in ("%m/%d/%Y %I:%M %p", "%m/%d/%Y %I:%M%p", "%m/%d/%Y"):
        try:
            return datetime.strptime(cleaned, fmt).replace(tzinfo=CHI_TZ)
        except ValueError:
            continue
    return None


@register_scraper("wi_dane_taxdeed")
class WiDaneTaxDeedScraper(BaseScraper):
    def fetch(self) -> str:
        resp = self.client.get(self.base_url, headers=HEADERS, follow_redirects=True, timeout=20.0)
        resp.raise_for_status()
        return resp.text

    def parse(self, raw_data: str) -> list[NormalizedListing]:
        soup = BeautifulSoup(raw_data, "html.parser")
        table = soup.find("table", id="tblAuction")
        if not table:
            return []

        listings: list[NormalizedListing] = []
        for tr in table.find_all("tr")[1:]:
            tds = tr.find_all("td")
            if len(tds) < 4:
                continue

            address = tds[0].get_text(" ", strip=True)
            parcel_id = tds[1].get_text(" ", strip=True)
            bid_due_raw = tds[2].get_text(" ", strip=True)
            min_bid_raw = tds[3].get_text(" ", strip=True)

            if not parcel_id:
                continue

            detail_href = None
            access_dane_url = None
            bid_form_url = None
            for a in tr.find_all("a", href=True):
                href = a["href"]
                if "/TaxDeedAuction/Detail/" in href:
                    detail_href = href
                elif "accessdane.countyofdane.com" in href:
                    access_dane_url = href
                elif "/TaxDeedAuction/BidForm/" in href:
                    bid_form_url = urljoin(BASE_ORIGIN, href)

            m_id = re.search(r"/Detail/(\d+)", detail_href or "")
            external_id = m_id.group(1) if m_id else parcel_id
            url = urljoin(BASE_ORIGIN, detail_href) if detail_href else (access_dane_url or self.base_url)

            meta = {"address": address}
            if access_dane_url:
                meta["access_dane_url"] = access_dane_url
            if bid_form_url:
                meta["bid_form_url"] = bid_form_url

            listings.append(
                NormalizedListing(
                    external_id=external_id,
                    state="WI",
                    county="Dane",
                    title=f"{address} (Parcel {parcel_id})" if address else f"Dane County Parcel {parcel_id}",
                    url=url,
                    parcel_id=parcel_id,
                    min_bid=_parse_money(min_bid_raw),
                    closing_at=_parse_bid_due(bid_due_raw),
                    metadata=meta,
                )
            )

        return listings
