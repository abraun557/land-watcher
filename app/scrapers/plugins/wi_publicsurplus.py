import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

BASE_ORIGIN = "https://www.publicsurplus.com"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/128.0 Safari/537.36",
}


def _parse_price(text: Optional[str]) -> Optional[Decimal]:
    if not text:
        return None
    cleaned = re.sub(r"[^\d.]", "", text)
    if not cleaned:
        return None
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


def _parse_acreage(text: str) -> Optional[Decimal]:
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:\+/-\s*)?(?:acres?|ac\.?)\b", text or "", re.I)
    return Decimal(m.group(1)) if m else None


def _parse_county(text: str) -> str:
    m = re.search(r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)\s+County\b", text or "")
    return m.group(1).strip() if m else "Wisconsin"


def _parse_end_ms(card) -> Optional[datetime]:
    script = card.find("script", string=re.compile(r"updateTimeLeftSpan"))
    if not script or not script.string:
        return None
    m = re.search(
        r"updateTimeLeftSpan\([^,]+,\s*\d+,\s*\"[^\"]+\",\s*\d+,\s*(\d+)",
        script.string,
    )
    if not m:
        return None
    try:
        return datetime.fromtimestamp(int(m.group(1)) / 1000.0, tz=timezone.utc)
    except (ValueError, OSError):
        return None


@register_scraper("wi_publicsurplus")
class WiPublicSurplusScraper(BaseScraper):
    def fetch(self) -> str:
        resp = self.client.get(self.base_url, headers=HEADERS, follow_redirects=True, timeout=20.0)
        resp.raise_for_status()
        return resp.text

    def parse(self, raw_data: str) -> list[NormalizedListing]:
        soup = BeautifulSoup(raw_data, "html.parser")
        listings: list[NormalizedListing] = []
        seen_ids: set[str] = set()

        for card in soup.select("div.auction-item"):
            link = card.select_one("h6.card-title a[href]")
            if not link:
                continue

            href = link["href"]
            m_id = re.search(r"auc=(\d+)", href)
            if not m_id:
                continue
            auc_id = m_id.group(1)
            if auc_id in seen_ids:
                continue
            seen_ids.add(auc_id)

            title = (link.get("title") or link.get_text(" ", strip=True)).strip()
            price_el = card.select_one('b[id^="val_"]')
            state_el = card.select_one("span.auction-item-state")
            state = (state_el.get_text(strip=True) if state_el else "WI") or "WI"

            meta: dict = {"platform": "publicsurplus"}
            m_parcel = re.search(r"\b(?:parcel|pin|tax\s*id)[:#\s]+([A-Z0-9._-]+)", title, re.I)
            if m_parcel:
                meta["parcel_id"] = m_parcel.group(1).strip(".")

            listings.append(
                NormalizedListing(
                    external_id=auc_id,
                    url=urljoin(BASE_ORIGIN, href),
                    title=title,
                    state=state[:2].upper(),
                    county=_parse_county(title),
                    min_bid=_parse_price(price_el.get_text(strip=True) if price_el else None),
                    acreage=_parse_acreage(title),
                    closing_at=_parse_end_ms(card),
                    parcel_id=meta.get("parcel_id"),
                    metadata=meta,
                )
            )

        return listings
