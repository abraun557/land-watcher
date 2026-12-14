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

MAINE_COUNTIES = (
    "Androscoggin", "Aroostook", "Cumberland", "Franklin", "Hancock",
    "Kennebec", "Knox", "Lincoln", "Oxford", "Penobscot", "Piscataquis",
    "Sagadahoc", "Somerset", "Waldo", "Washington", "York",
)

TOWN_TO_COUNTY = {
    "dover-foxcroft": "Piscataquis",
    "dover foxcroft": "Piscataquis",
    "bangor": "Penobscot",
    "lewiston": "Androscoggin",
    "auburn": "Androscoggin",
    "augusta": "Kennebec",
    "waterville": "Kennebec",
    "vassalboro": "Kennebec",
    "gardiner": "Kennebec",
    "presque isle": "Aroostook",
    "caribou": "Aroostook",
    "houlton": "Aroostook",
    "sanford": "York",
    "biddeford": "York",
    "ellsworth": "Hancock",
    "skowhegan": "Somerset",
    "rumford": "Oxford",
    "calais": "Washington",
    "machias": "Washington",
    "farmington": "Franklin",
    "belfast": "Waldo",
    "rockland": "Knox",
    "wiscasset": "Lincoln",
    "bath": "Sagadahoc",
    "portland": "Cumberland",
}

_MONEY_RE = re.compile(r"\$\s*([0-9][0-9,]*(?:\.[0-9]{2})?)")
_ACRES_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(?:acres?|ac\.?)\b", re.I)
_MLS_RE = re.compile(r"\bMLS\s*#?\s*:?\s*(\d{5,9})\b", re.I)
_MAP_LOT_RE = re.compile(
    r"(?:Map/Lot|Map\s*&?\s*Lot|Parcel|Tax\s*Map)\s*:?\s*([0-9A-Z]{1,5}[-/][0-9A-Z]{1,6}(?:[-/][0-9A-Z]{1,6})?)",
    re.I,
)


def _parse_money(text: str) -> Decimal | None:
    m = _MONEY_RE.search(text or "")
    if not m:
        return None
    try:
        val = Decimal(m.group(1).replace(",", ""))
        return val if val > 0 else None
    except Exception:
        return None


def _parse_acres(text: str) -> Decimal | None:
    m = _ACRES_RE.search(text or "")
    if not m:
        return None
    try:
        val = Decimal(m.group(1))
        return val if Decimal("0.01") <= val <= Decimal("50000") else None
    except Exception:
        return None


def _detect_county(text: str) -> str:
    low = (text or "").lower()
    for c in MAINE_COUNTIES:
        if re.search(rf"\b{c.lower()}\b", low):
            return c
    for town, county in TOWN_TO_COUNTY.items():
        if re.search(rf"\b{re.escape(town)}\b", low):
            return county
    return "Statewide"


@register_scraper("me_tax_acquired")
class MaineTaxAcquiredScraper(BaseScraper):
    def fetch(self) -> dict[str, Any]:
        pages: dict[str, str] = {}
        urls = {
            "mcallister_muni": "https://mcallisterrealestate.com/by-property-type/municipal-tax-acquired/",
            "onpoint_ut": "https://onpointrealtyme.com/state-tax-acquired-properties/",
            "govdeals_me": "https://www.govdeals.com/en/real-estate-buildings-structures/maine",
            "municibid_re": "https://municibid.com/Browse/C1606024/Real_Estate",
        }
        with cffi_requests.Session(impersonate="chrome", timeout=20) as s:
            for key, url in urls.items():
                try:
                    r = s.get(url)
                    if r.status_code == 200:
                        pages[key] = r.text
                except Exception:
                    continue
        return pages

    def _parse_mcallister_muni(self, html: str) -> list[NormalizedListing]:
        """Parse Maine municipal tax-acquired listings from McAllister Real Estate (/listing/X...)."""
        out: list[NormalizedListing] = []
        base_url = "https://mcallisterrealestate.com/by-property-type/municipal-tax-acquired/"
        soup = BeautifulSoup(html, "html.parser")
        detail_urls: list[str] = []
        seen_urls: set[str] = set()

        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if not re.search(r"/listing/[A-Z0-9]+/?$", href, re.I):
                continue
            item_url = urljoin(base_url, href)
            if item_url not in seen_urls:
                seen_urls.add(item_url)
                detail_urls.append(item_url)

        if not detail_urls:
            return out

        with cffi_requests.Session(impersonate="chrome", timeout=20) as s:
            for item_url in detail_urls[:30]:
                try:
                    dr = s.get(item_url)
                    if dr.status_code != 200:
                        continue
                    dsoup = BeautifulSoup(dr.text, "html.parser")
                    page_title = (dsoup.title.string or "").strip() if dsoup.title else ""
                    h1 = dsoup.find("h1")
                    addr_title = h1.get_text(" ", strip=True) if h1 else page_title.split("|")[0].strip()
                    full_txt = re.sub(r"\s+", " ", dsoup.get_text(" ", strip=True))

                    price = _parse_money(full_txt)
                    acres = _parse_acres(full_txt)
                    county = _detect_county(f"{addr_title} {full_txt[:1500]}")
                    m_mls = _MLS_RE.search(full_txt)
                    m_pin = _MAP_LOT_RE.search(full_txt)

                    lat = lon = None
                    m_lat = re.search(r'"latitude"\s*:\s*(-?\d+\.\d+)', dr.text)
                    m_lon = re.search(r'"longitude"\s*:\s*(-?\d+\.\d+)', dr.text)
                    if m_lat and m_lon:
                        lat, lon = float(m_lat.group(1)), float(m_lon.group(1))

                    slug_id = item_url.rstrip("/").split("/")[-1]
                    meta: dict[str, Any] = {
                        "platform": "me_tax_acquired",
                        "subplatform": "mcallister_municipal",
                        "address": addr_title,
                        "mls_number": m_mls.group(1) if m_mls else slug_id,
                    }
                    if lat is not None and lon is not None:
                        meta["lat"] = lat
                        meta["lon"] = lon
                        meta["geocode_precision"] = "broker_listing_coords"

                    out.append(
                        NormalizedListing(
                            external_id=f"me-mcallister-{slug_id}",
                            title=f"Maine Municipal Tax-Acquired - {addr_title[:70]}",
                            url=item_url,
                            state="ME",
                            county=county,
                            parcel_id=m_pin.group(1) if m_pin else None,
                            acreage=acres,
                            min_bid=price,
                            closing_at=datetime.now(timezone.utc) + timedelta(days=30),
                            metadata=meta,
                        )
                    )
                except Exception:
                    continue
        return out

    def _parse_onpoint_ut(self, html: str) -> list[NormalizedListing]:
        """Parse Maine Revenue Services Unorganized Territory properties listed on On Point Realty."""
        out: list[NormalizedListing] = []
        base_url = "https://onpointrealtyme.com/state-tax-acquired-properties/"
        soup = BeautifulSoup(html, "html.parser")

        cards = soup.select(".listing, .property-item, .idx-listing, article, .et_pb_blurb, .wp-block-group")
        seen_keys: set[str] = set()

        for card in cards:
            txt = re.sub(r"\s+", " ", card.get_text(" ", strip=True))
            if len(txt) < 30 or "couldn't find mls" in txt.lower():
                continue
            if not any(k in txt.lower() for k in ("mls", "twp", "township", "acre", "houlton", "unorganized")):
                continue

            m_mls = _MLS_RE.search(txt)
            price = _parse_money(txt)
            acres = _parse_acres(txt)
            if not (m_mls or (price and acres)):
                continue

            ident = m_mls.group(1) if m_mls else hashlib.sha1(txt[:120].encode()).hexdigest()[:10]
            if ident in seen_keys:
                continue
            seen_keys.add(ident)

            link_el = card.find("a", href=True)
            item_url = urljoin(base_url, link_el["href"]) if link_el else base_url
            county = _detect_county(txt)
            m_pin = _MAP_LOT_RE.search(txt)

            out.append(
                NormalizedListing(
                    external_id=f"me-ut-{ident}",
                    title=f"Maine State UT Tax-Acquired - {txt[:70]}",
                    url=item_url,
                    state="ME",
                    county=county,
                    parcel_id=m_pin.group(1) if m_pin else None,
                    acreage=acres,
                    min_bid=price,
                    closing_at=datetime.now(timezone.utc) + timedelta(days=30),
                    metadata={
                        "platform": "me_tax_acquired",
                        "subplatform": "mrs_onpoint_ut",
                        "mls_number": m_mls.group(1) if m_mls else None,
                    },
                )
            )
        return out

    def _parse_municibid_me(self, html: str) -> list[NormalizedListing]:
        """Parse Maine municipal real estate auctions from Municibid."""
        out: list[NormalizedListing] = []
        base_url = "https://municibid.com/Browse/C1606024/Real_Estate"
        soup = BeautifulSoup(html, "html.parser")

        for el in soup.select(".listing, .auction-item, article, [data-listing-id]"):
            txt = re.sub(r"\s+", " ", el.get_text(" ", strip=True))
            if not re.search(r",\s*(?:ME|Maine)\b", txt):
                continue
            title_el = el.select_one("h2, h3, .title, a")
            title = title_el.get_text(" ", strip=True) if title_el else txt[:75]
            link_el = el.find("a", href=True)
            item_url = urljoin(base_url, link_el["href"]) if link_el else base_url
            price = _parse_money(txt)
            acres = _parse_acres(txt)
            county = _detect_county(txt)
            ext_id = f"me-municibid-{hashlib.sha1(item_url.encode()).hexdigest()[:14]}"

            out.append(
                NormalizedListing(
                    external_id=ext_id,
                    title=f"Maine Municipal Surplus - {title[:70]}",
                    url=item_url,
                    state="ME",
                    county=county,
                    acreage=acres,
                    min_bid=price,
                    closing_at=datetime.now(timezone.utc) + timedelta(days=14),
                    metadata={
                        "platform": "me_tax_acquired",
                        "subplatform": "municibid",
                    },
                )
            )
        return out

    def _parse_govdeals_me(self, html: str) -> list[NormalizedListing]:
        """Parse State of Maine / municipal real estate listings on GovDeals."""
        out: list[NormalizedListing] = []
        base_url = "https://www.govdeals.com/en/real-estate-buildings-structures/maine"
        soup = BeautifulSoup(html, "html.parser")

        for a in soup.find_all("a", href=True):
            href = a["href"]
            if "/asset/" not in href.lower():
                continue
            card = a.find_parent(["article", "div", "li"]) or a
            txt = re.sub(r"\s+", " ", card.get_text(" ", strip=True))
            if len(txt) < 15:
                continue
            item_url = urljoin(base_url, href)
            price = _parse_money(txt)
            acres = _parse_acres(txt)
            county = _detect_county(txt)
            ext_id = f"me-govdeals-{hashlib.sha1(item_url.encode()).hexdigest()[:14]}"

            out.append(
                NormalizedListing(
                    external_id=ext_id,
                    title=f"Maine Surplus Real Estate - {txt[:70]}",
                    url=item_url,
                    state="ME",
                    county=county,
                    acreage=acres,
                    min_bid=price,
                    closing_at=datetime.now(timezone.utc) + timedelta(days=14),
                    metadata={
                        "platform": "me_tax_acquired",
                        "subplatform": "govdeals_me",
                    },
                )
            )
        return out

    def parse(self, raw_data: dict[str, Any]) -> list[NormalizedListing]:
        listings: list[NormalizedListing] = []
        seen: set[str] = set()

        for batch in (
            self._parse_mcallister_muni(raw_data.get("mcallister_muni") or ""),
            self._parse_onpoint_ut(raw_data.get("onpoint_ut") or ""),
            self._parse_govdeals_me(raw_data.get("govdeals_me") or ""),
            self._parse_municibid_me(raw_data.get("municibid_re") or ""),
        ):
            for item in batch:
                if item.external_id not in seen:
                    seen.add(item.external_id)
                    listings.append(item)
        return listings
