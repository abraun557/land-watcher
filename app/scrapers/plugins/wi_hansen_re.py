import re
from datetime import datetime
from decimal import Decimal
from typing import Optional
from urllib.parse import parse_qs, urljoin, urlparse
from zoneinfo import ZoneInfo
from bs4 import BeautifulSoup
from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

CHI_TZ = ZoneInfo("America/Chicago")


def _parse_end_dt(text: str) -> Optional[datetime]:
    m = re.search(r"([A-Z][a-z]{2})\s+(\d{1,2})\s*@\s*(\d{1,2}:\d{2}\s*[ap]m)", text, flags=re.I)
    if not m:
        return None
    now = datetime.now(CHI_TZ)
    dt_str = f"{m.group(1)} {m.group(2)} {now.year} {m.group(3).upper()}"
    try:
        dt = datetime.strptime(dt_str, "%b %d %Y %I:%M%p").replace(tzinfo=CHI_TZ)
    except ValueError:
        return None
    # Handle year rollover (e.g. scraping in Dec for a Jan closing date)
    if (now - dt).days > 180:
        dt = dt.replace(year=now.year + 1)
    return dt


@register_scraper("wi_hansen_re")
class WiHansenReScraper(BaseScraper):
    def fetch(self) -> str:
        resp = self.client.get(self.base_url)
        resp.raise_for_status()
        return resp.text

    def parse(self, raw_data: str) -> list[NormalizedListing]:
        soup = BeautifulSoup(raw_data, "html.parser")
        listings: list[NormalizedListing] = []

        for card in soup.find_all("div", class_="equal-height-column"):
            h3 = card.find("h3")
            link = h3.find("a", href=True) if h3 else None
            if not link:
                continue

            title = link.get_text(" ", strip=True)
            href = link["href"].strip()
            url = urljoin(self.base_url, href)
            ext_id = urlparse(url).path.rstrip("/").split("/")[-1]
            if not ext_id:
                continue

            address = ""
            lat: Optional[float] = None
            lon: Optional[float] = None
            for a in card.find_all("a", href=True):
                if "maps.google.com" in a["href"]:
                    if not address and a.get_text(strip=True).lower() != "map":
                        address = a.get_text(" ", strip=True)
                    q = parse_qs(urlparse(a["href"]).query).get("q", [""])[0]
                    m_ll = re.match(r"^\s*(-?\d+\.\d+)\s*,\s*(-?\d+\.\d+)\s*$", q)
                    if m_ll:
                        lat, lon = float(m_ll.group(1)), float(m_ll.group(2))

            # Filter to Wisconsin listings only (skip MN/etc.)
            if not re.search(r",\s*WI\b", f"{title} {address}"):
                continue

            m_county = re.search(r"[-–]\s*([A-Za-z\s]+?)\s+County\b", title, flags=re.I)
            county = m_county.group(1).strip() if m_county else "Unknown"

            acreage: Optional[Decimal] = None
            m_acres = re.search(r"(\d+(?:\.\d+)?)\s*±?\s*acres?\b", title, flags=re.I)
            if m_acres:
                acreage = Decimal(m_acres.group(1))

            closing_at: Optional[datetime] = None
            for li in card.find_all("li"):
                txt = li.get_text(" ", strip=True)
                if "(End)" in txt:
                    closing_at = _parse_end_dt(txt)
                    break

            metadata = {"platform": "Hansen Auction Group"}
            if address:
                metadata["address"] = address

            listings.append(
                NormalizedListing(
                    external_id=ext_id,
                    state="WI",
                    county=county,
                    title=title,
                    url=url,
                    acreage=acreage,
                    closing_at=closing_at,
                    latitude=lat,
                    longitude=lon,
                    metadata=metadata,
                )
            )

        return listings
