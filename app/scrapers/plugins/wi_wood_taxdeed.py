import re
from decimal import Decimal, InvalidOperation
from typing import Optional
from urllib.parse import parse_qs, urljoin, urlparse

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


@register_scraper("wi_wood_taxdeed")
class WiWoodTaxDeedScraper(BaseScraper):
    def fetch(self) -> str:
        resp = cffi_requests.get(
            self.base_url, impersonate="chrome", allow_redirects=True, timeout=20
        )
        resp.raise_for_status()
        return resp.text

    def parse(self, raw_data: str) -> list[NormalizedListing]:
        soup = BeautifulSoup(raw_data, "html.parser")
        listings: list[NormalizedListing] = []
        seen: set[str] = set()

        anchors = soup.find_all("a", href=re.compile(r"ParcelNumber=|cmdSealedBid", re.I))
        for a in anchors:
            box = None
            curr = a.parent
            while curr is not None:
                txt = " ".join(curr.get_text(" ", strip=True).split())
                if "minimum bid:" in txt.lower() and len(txt) < 1200:
                    box = curr
                    break
                curr = curr.parent
            if not box:
                continue

            block_text = " ".join(box.get_text(" ", strip=True).split())

            parcel_id = None
            for link in box.find_all("a", href=True):
                qs = parse_qs(urlparse(link["href"]).query)
                if "ParcelNumber" in qs and qs["ParcelNumber"]:
                    parcel_id = qs["ParcelNumber"][0].strip()
                    break
            if not parcel_id:
                m_pid = re.match(r"^([A-Za-z0-9-]+)\s*-", block_text)
                if m_pid:
                    parcel_id = m_pid.group(1).strip()

            if not parcel_id or parcel_id in seen:
                continue
            seen.add(parcel_id)

            m_head = re.search(
                rf"{re.escape(parcel_id)}\s*-\s*(.+?)(?:Street Address:|Description:|Minimum Bid:|$)",
                block_text,
                re.I,
            )
            municipality = m_head.group(1).strip() if m_head else ""

            m_addr = re.search(
                r"Street Address:\s*(.+?)(?:Description:|Minimum Bid:|$)",
                block_text,
                re.I,
            )
            address = m_addr.group(1).strip() if m_addr else ""

            m_desc = re.search(
                r"Description:\s*(.+?)(?:Minimum Bid:|$)",
                block_text,
                re.I,
            )
            description = m_desc.group(1).strip() if m_desc else ""

            m_bid = re.search(
                r"Minimum Bid:\s*(\$\s*[\d,]+(?:\.\d{1,2})?)",
                block_text,
                re.I,
            )
            min_bid = _parse_money(m_bid.group(1)) if m_bid else _parse_money(block_text)

            map_url = self.base_url
            for link in box.find_all("a", href=True):
                lbl = link.get_text(" ", strip=True).lower()
                if "map" in lbl and not link["href"].lower().startswith("javascript:"):
                    map_url = urljoin(self.base_url, link["href"])
                    break

            title_parts = [p for p in (municipality, address or f"Parcel {parcel_id}") if p]
            meta: dict = {}
            if municipality:
                meta["municipality"] = municipality
            if address:
                meta["address"] = address
            if description:
                meta["description"] = description[:500]

            listings.append(
                NormalizedListing(
                    external_id=f"wood:{parcel_id}",
                    state="WI",
                    county="Wood",
                    title=" - ".join(title_parts),
                    url=map_url,
                    parcel_id=parcel_id,
                    acreage=_parse_acres(description),
                    min_bid=min_bid,
                    metadata=meta,
                )
            )

        return listings
