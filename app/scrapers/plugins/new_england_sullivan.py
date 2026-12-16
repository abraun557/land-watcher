from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from curl_cffi import requests as cffi_requests

from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

_DATE_RE = re.compile(
    r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},?\s+20\d{2}\b",
    re.I,
)
_ACRES_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(?:±|\+/-)?\s*acres?\b", re.I)
_STATE_RE = re.compile(r",\s*(MA|NH|RI|CT|VT|ME)\b")


def _parse_date(text: str) -> datetime:
    m = _DATE_RE.search(text or "")
    if m:
        raw = m.group(0).replace(".", "").replace(",", "")
        for fmt in ("%b %d %Y", "%B %d %Y"):
            try:
                return datetime.strptime(raw, fmt).replace(hour=16, minute=0, tzinfo=timezone.utc)
            except ValueError:
                continue
    return datetime.now(timezone.utc) + timedelta(days=30)


@register_scraper("new_england_sullivan")
class NewEnglandSullivanScraper(BaseScraper):
    URLS = [
        ("MA", "https://sullivan-auctioneers.com/massachusetts/"),
        ("NH", "https://sullivan-auctioneers.com/new-hampshire/"),
        ("RI", "https://sullivan-auctioneers.com/rhode-island/"),
        ("MUNI", "https://sullivan-auctioneers.com/municipal-state/"),
    ]

    def fetch(self) -> dict[str, Any]:
        pages: list[dict[str, str]] = []
        with cffi_requests.Session(impersonate="chrome", timeout=25) as s:
            for tag, url in self.URLS:
                try:
                    r = s.get(url)
                    if r.status_code == 200:
                        pages.append({"tag": tag, "url": url, "html": r.text})
                except Exception:
                    continue
        return {"pages": pages}

    def parse(self, raw_data: dict[str, Any]) -> list[NormalizedListing]:
        listings: list[NormalizedListing] = []
        seen_urls: set[str] = set()
        now = datetime.now(timezone.utc)

        for page in raw_data.get("pages") or []:
            tag = page["tag"]
            base_url = page["url"]
            soup = BeautifulSoup(page["html"], "html.parser")

            for tr in soup.select("table tr"):
                cells = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)) for td in tr.find_all(["td", "th"])]
                if len(cells) < 2:
                    continue
                row_txt = " | ".join(cells)
                if "auction date" in row_txt.lower() and "location" in row_txt.lower():
                    continue
                if any(w in row_txt.lower() for w in ("cancelled", "postponed", "sold")):
                    continue

                link = tr.find("a", href=True)
                if not link:
                    continue
                item_url = urljoin(base_url, link["href"].strip())
                if item_url in seen_urls or item_url.rstrip("/") == base_url.rstrip("/"):
                    continue
                seen_urls.add(item_url)

                m_st = _STATE_RE.search(row_txt)
                state = m_st.group(1) if m_st else (tag if tag in ("MA", "NH", "RI") else "MA")

                closing_at = _parse_date(row_txt)
                if closing_at < now - timedelta(days=1):
                    continue

                m_ac = _ACRES_RE.search(row_txt)
                acres = Decimal(m_ac.group(1)) if m_ac else None

                # Extract city/town from location cell
                loc_cell = next((c for c in cells if _STATE_RE.search(c)), cells[1] if len(cells) > 1 else cells[0])
                slug = hashlib.sha1(item_url.encode()).hexdigest()[:14]

                listings.append(
                    NormalizedListing(
                        external_id=f"ne-sullivan-{slug}",
                        title=f"{state} Tax/Foreclosure Auction - {loc_cell[:70]}",
                        url=item_url,
                        state=state,
                        county="Statewide",
                        acreage=acres,
                        closing_at=closing_at,
                        metadata={
                            "platform": "new_england_sullivan",
                            "subplatform": f"sullivan_{tag.lower()}",
                            "address": loc_cell,
                            "raw_row": row_txt[:300],
                        },
                    )
                )
        return listings
