import re
from decimal import Decimal, InvalidOperation
from typing import Optional

from bs4 import BeautifulSoup
from curl_cffi import requests as cffi_requests

from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper


def _parse_money(text: str) -> Optional[Decimal]:
    m = re.search(r"\$\s*([\d,]+(?:\.\d{1,2})?)", text or "")
    if not m:
        return None
    try:
        return Decimal(m.group(1).replace(",", ""))
    except InvalidOperation:
        return None


def _parse_acres(text: str) -> Optional[Decimal]:
    m = re.search(r"(\d+(?:\.\d+)?)\s*-?\s*acres?\b", text or "", re.I)
    if not m:
        return None
    try:
        return Decimal(m.group(1))
    except InvalidOperation:
        return None


@register_scraper("wi_stcroix_taxdeed")
class WiStCroixTaxDeedScraper(BaseScraper):
    def fetch(self) -> str:
        resp = cffi_requests.get(self.base_url, impersonate="chrome", timeout=20)
        resp.raise_for_status()
        return resp.text

    def parse(self, raw_data: str) -> list[NormalizedListing]:
        soup = BeautifulSoup(raw_data, "html.parser")
        listings: list[NormalizedListing] = []
        seen: set[str] = set()

        for pin_node in soup.find_all(string=re.compile(r"PIN#\s*[\d-]+", re.I)):
            m_pin = re.search(r"PIN#\s*([\d-]+)", str(pin_node), re.I)
            if not m_pin:
                continue
            pin = m_pin.group(1).strip()
            if pin in seen:
                continue
            seen.add(pin)

            container = pin_node.find_parent("ul") or pin_node.find_parent("div")
            block_text = " ".join(container.get_text(" ", strip=True).split()) if container else str(pin_node)

            m_desc = re.search(r"Description:\s*(.+?)(?:Minimum Bid Required:|$)", block_text, re.I)
            description = m_desc.group(1).strip() if m_desc else ""

            m_bid = re.search(r"Minimum Bid Required:\s*(\$\s*[\d,]+(?:\.\d{1,2})?)", block_text, re.I)
            min_bid = _parse_money(m_bid.group(1)) if m_bid else _parse_money(block_text)

            municipality = ""
            if container:
                prev = container.find_previous(["h3", "h4", "p", "strong"])
                if prev:
                    cand = " ".join(prev.get_text(" ", strip=True).split())
                    if re.search(r"\b(Town|City|Village)\s+of\b", cand, re.I) and len(cand) < 80:
                        municipality = cand

            title_parts = [p for p in (municipality, f"PIN {pin}") if p]
            listings.append(
                NormalizedListing(
                    external_id=f"stcroix:{pin}",
                    state="WI",
                    county="St. Croix",
                    title=" - ".join(title_parts),
                    url=self.base_url,
                    parcel_id=pin,
                    acreage=_parse_acres(description),
                    min_bid=min_bid,
                    metadata={"description": description[:500]} if description else {},
                )
            )

        return listings
