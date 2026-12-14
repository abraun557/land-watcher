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

NH_TOWN_TO_COUNTY = {
    "sanbornton": "Belknap",
    "laconia": "Belknap",
    "belmont": "Belknap",
    "barnstead": "Belknap",
    "alton": "Belknap",
    "gilmanton": "Belknap",
    "east kingston": "Rockingham",
    "kingston": "Rockingham",
    "exeter": "Rockingham",
    "portsmouth": "Rockingham",
    "derry": "Rockingham",
    "londonderry": "Rockingham",
    "rochester": "Strafford",
    "dover": "Strafford",
    "somersworth": "Strafford",
    "farmington": "Strafford",
    "barrington": "Strafford",
    "ossipee": "Carroll",
    "conway": "Carroll",
    "north conway": "Carroll",
    "madison": "Carroll",
    "albany": "Carroll",
    "wolfeboro": "Carroll",
    "tamworth": "Carroll",
    "wakefield": "Carroll",
    "union": "Carroll",
    "alstead": "Cheshire",
    "keene": "Cheshire",
    "swanzey": "Cheshire",
    "jaffrey": "Cheshire",
    "dorchester": "Grafton",
    "bethlehem": "Grafton",
    "littleton": "Grafton",
    "lebanon": "Grafton",
    "plymouth": "Grafton",
    "haverhill": "Grafton",
    "canaan": "Grafton",
    "bradford": "Merrimack",
    "concord": "Merrimack",
    "franklin": "Merrimack",
    "hooksett": "Merrimack",
    "boscawen": "Merrimack",
    "manchester": "Hillsborough",
    "nashua": "Hillsborough",
    "new boston": "Hillsborough",
    "new ipswich": "Hillsborough",
    "goffstown": "Hillsborough",
    "milford": "Hillsborough",
    "charlestown": "Sullivan",
    "claremont": "Sullivan",
    "newport": "Sullivan",
    "berlin": "Coos",
    "lancaster": "Coos",
    "colebrook": "Coos",
    "gorham": "Coos",
}

_ACRES_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(?:±|\+/-)?\s*acres?\b", re.I)
_ASSESSED_RE = re.compile(r"Assessed\s*(?:at|Value)?\s*:?\s*\$\s*([0-9][0-9,]*(?:\.[0-9]{2})?)", re.I)
_MIN_BID_RE = re.compile(r"(?:Minimum|Starting|Opening)\s*Bid\s*:?\s*\$\s*([0-9][0-9,]*(?:\.[0-9]{2})?)", re.I)
_MAP_LOT_RE = re.compile(r"Tax\s*Map\s*(?:&|and)?\s*Lot\s*:?\s*([0-9A-Za-z\-/\.]+)", re.I)
_ADDR_RE = re.compile(
    r"\b(\d{1,5}\s+[A-Z0-9][A-Za-z0-9\s.'-]+?(?:Road|Rd|Street|St|Avenue|Ave|Drive|Dr|Lane|Ln|Way|Turnpike|Tpke|Highway|Hwy|Hill)\b[^,\n]*,\s*[A-Za-z\s]+,\s*NH(?:\s*\d{5})?)",
    re.I,
)
_DATE_RE = re.compile(
    r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?,\s+20\d{2}\b",
    re.I,
)


def _detect_nh_county(text: str) -> tuple[str, str]:
    low = (text or "").lower()
    for town, county in sorted(NH_TOWN_TO_COUNTY.items(), key=lambda kv: -len(kv[0])):
        if re.search(rf"\b{re.escape(town)}\b", low):
            return town.title(), county
    return "", "Statewide"


def _parse_date(text: str) -> datetime | None:
    m = _DATE_RE.search(text or "")
    if not m:
        return None
    raw = re.sub(r"(\d)(?:st|nd|rd|th)\b", r"\1", m.group(0).replace(".", ""), flags=re.I)
    for fmt in ("%b %d, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(raw, fmt).replace(hour=19, minute=0, tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


@register_scraper("nh_tax_deed")
class NewHampshireTaxDeedScraper(BaseScraper):
    UPCOMING_URL = "https://nhtaxdeedauctions.com/upcoming_auctions/"
    SULLIVAN_MUNI_URL = "https://sullivan-auctioneers.com/municipal-state/"

    def fetch(self) -> dict[str, Any]:
        detail_pages: list[dict[str, str]] = []
        sullivan_html = ""
        now = datetime.now(timezone.utc)

        with cffi_requests.Session(impersonate="chrome", timeout=20) as s:
            r = s.get(self.UPCOMING_URL)
            if r.status_code == 200:
                soup = BeautifulSoup(r.text, "html.parser")
                seen_urls: set[str] = set()
                for a in soup.find_all("a", href=True):
                    href = a["href"].strip()
                    full_url = urljoin(self.UPCOMING_URL, href)
                    if not full_url.startswith("https://nhtaxdeedauctions.com/"):
                        continue
                    slug = full_url.rstrip("/").split("/")[-1].lower()
                    if not slug or slug in (
                        "upcoming_auctions",
                        "auction_faqs_for_municipalities",
                        "auction-policies-and-faqs-for-bidders",
                        "contact",
                        "about",
                        "past-auctions",
                    ):
                        continue
                    # Skip clearly past-year slugs (2020-2025)
                    m_yr = re.search(r"20(\d{2})", slug)
                    if m_yr and int(f"20{m_yr.group(1)}") < now.year:
                        continue
                    if full_url in seen_urls:
                        continue
                    seen_urls.add(full_url)

                    dr = s.get(full_url)
                    if dr.status_code == 200:
                        detail_pages.append({"url": full_url, "html": dr.text})

            try:
                sr = s.get(self.SULLIVAN_MUNI_URL)
                if sr.status_code == 200:
                    sullivan_html = sr.text
            except Exception:
                pass

        return {"detail_pages": detail_pages, "sullivan_html": sullivan_html}

    def parse(self, raw_data: dict[str, Any]) -> list[NormalizedListing]:
        listings: list[NormalizedListing] = []
        seen_ext: set[str] = set()
        now = datetime.now(timezone.utc)

        for item in raw_data.get("detail_pages") or []:
            url = item["url"]
            soup = BeautifulSoup(item["html"], "html.parser")
            h1 = soup.find("h1")
            heading = h1.get_text(" ", strip=True) if h1 else url.rstrip("/").split("/")[-1]
            full_txt = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))

            # Skip vehicle-only auctions
            if "vehicle auction" in heading.lower():
                continue

            closing_at = _parse_date(full_txt)
            # Keep active/upcoming or placeholder ("More information to follow") municipal sales
            if closing_at and closing_at < now - timedelta(days=1):
                continue

            town, county = _detect_nh_county(f"{heading} {full_txt[:1500]}")
            m_addr = _ADDR_RE.search(full_txt)
            address = m_addr.group(1).strip() if m_addr else heading

            m_ac = _ACRES_RE.search(full_txt)
            acres = Decimal(m_ac.group(1)) if m_ac else None

            m_pin = _MAP_LOT_RE.search(full_txt)
            pin = m_pin.group(1).strip() if m_pin else None

            m_ass = _ASSESSED_RE.search(full_txt)
            assessed = f"${m_ass.group(1)}" if m_ass else None

            m_bid = _MIN_BID_RE.search(full_txt)
            min_bid = Decimal(m_bid.group(1).replace(",", "")) if m_bid else (
                Decimal("1.00") if "no minimum bid" in full_txt.lower() else None
            )

            slug = url.rstrip("/").split("/")[-1]
            ext_id = f"nh-taxdeed-{slug}"
            if ext_id in seen_ext:
                continue
            seen_ext.add(ext_id)

            meta: dict[str, Any] = {
                "platform": "nh_tax_deed",
                "subplatform": "nhtaxdeedauctions",
                "town": town,
                "address": address,
            }
            if assessed:
                meta["assessed_value"] = assessed
            if "no minimum bid" in full_txt.lower():
                meta["absolute_auction"] = True

            listings.append(
                NormalizedListing(
                    external_id=ext_id,
                    title=f"{town or county} NH Tax-Deed Auction - {address[:65]}",
                    url=url,
                    state="NH",
                    county=county,
                    parcel_id=pin,
                    acreage=acres,
                    min_bid=min_bid,
                    closing_at=closing_at or (now + timedelta(days=45)),
                    metadata=meta,
                )
            )

        return listings
