from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

from bs4 import BeautifulSoup
from curl_cffi import requests as cffi_requests

from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

_COUNTY_RE = re.compile(r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)\s+County\b")
_TAX_MAP_RE = re.compile(r"(?:Tax\s*Map\s*#?|SBL|Parcel\s*ID)\s*:\s*([0-9A-Za-z.\-/]+)", re.I)
_ACRES_RE = re.compile(r"(?:Lot\s*Size|Acreage|Acres)\s*:\s*([0-9]*\.?[0-9]+)\s*\+/?-?\s*(?:X\s*)?Acres?", re.I)
_FEET_RE = re.compile(
    r"Lot\s*Size\s*:\s*(?:Ft\s*)?([0-9]*\.?[0-9]+)\s*X\s*([0-9]*\.?[0-9]+)\s*(?:Feet|Ft)?",
    re.I,
)
_BID_RE = re.compile(r"(?:High|Current|Starting|Minimum|Min)\s*Bid\s*:\s*\$\s*([0-9][0-9,]*(?:\.[0-9]{2})?)", re.I)
_FMV_RE = re.compile(r"(?:Full\s*Market|Assessed)\s*Value\s*:\s*\$\s*([0-9][0-9,]*(?:\.[0-9]{2})?)", re.I)
_INSP_RE = re.compile(r"Inspection\s*:\s*([^\n\r]+?)(?=\s*(?:School\s*Tax|Village\s*Tax|County\s*Tax|More\s*Info|$))", re.I)
_DATE_RE = re.compile(
    r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},\s+20\d{2}\b",
    re.I,
)


def _parse_closing(text: str) -> datetime:
    m = _DATE_RE.search(text or "")
    if m:
        raw = m.group(0).replace(".", "")
        for fmt in ("%b %d, %Y", "%B %d, %Y"):
            try:
                dt = datetime.strptime(raw, fmt)
                return dt.replace(hour=15, minute=0, tzinfo=timezone.utc)
            except ValueError:
                continue
    return datetime.now(timezone.utc) + timedelta(days=30)


def _parse_acres(text: str) -> Decimal | None:
    m_ac = _ACRES_RE.search(text or "")
    if m_ac:
        try:
            val = Decimal(m_ac.group(1))
            if Decimal("0.01") <= val <= Decimal("50000"):
                return val.quantize(Decimal("0.001"))
        except Exception:
            pass
    m_ft = _FEET_RE.search(text or "")
    if m_ft:
        try:
            sqft = Decimal(m_ft.group(1)) * Decimal(m_ft.group(2))
            acres = sqft / Decimal("43560")
            if Decimal("0.01") <= acres <= Decimal("5000"):
                return acres.quantize(Decimal("0.001"))
        except Exception:
            pass
    return None


@register_scraper("ny_county_taxforeclosure")
class NewYorkCountyTaxForeclosureScraper(BaseScraper):
    AAR_INDEX_URL = "https://aarauctions.com/auctions/tax-foreclosures/"
    AI_INDEX_URL = "https://www.auctionsinternational.com/liveauctions"

    def _fetch_aar(self, s: cffi_requests.Session) -> list[dict[str, Any]]:
        auctions: list[dict[str, Any]] = []
        r = s.get(self.AAR_INDEX_URL)
        if r.status_code != 200:
            return auctions

        soup = BeautifulSoup(r.text, "html.parser")
        seen_ids: set[str] = set()

        for a in soup.find_all("a", href=True):
            href = a["href"]
            if "Search.do" not in href or "auctionId=" not in href:
                continue
            full_url = urljoin(self.AAR_INDEX_URL, href)
            qs = parse_qs(urlparse(full_url).query)
            aid = (qs.get("auctionId") or [None])[0]
            if not aid or aid in seen_ids:
                continue
            seen_ids.add(aid)

            parent = a.find_parent(["div", "article", "li", "section"]) or a
            card_txt = re.sub(r"\s+", " ", parent.get_text(" ", strip=True))
            m_co = _COUNTY_RE.search(card_txt)
            county = m_co.group(1).title() if m_co else "Statewide"
            closing_at = _parse_closing(card_txt)

            pages_html: list[str] = []
            for page_num in range(1, 15):
                cat_url = f"https://aarauctions.com/servlet/Search.do?auctionId={aid}&page={page_num}"
                cr = s.get(cat_url)
                if cr.status_code != 200 or "Tax Map #:" not in cr.text:
                    break
                pages_html.append(cr.text)
                if f"page={page_num + 1}" not in cr.text and "Next" not in cr.text:
                    break

            auctions.append(
                {
                    "subplatform": "aar_nysauctions",
                    "auction_id": aid,
                    "county": county,
                    "catalog_url": f"https://aarauctions.com/servlet/Search.do?auctionId={aid}",
                    "closing_at": closing_at.isoformat(),
                    "pages": pages_html,
                }
            )
        return auctions

    def _fetch_ai(self, s: cffi_requests.Session) -> list[dict[str, Any]]:
        auctions: list[dict[str, Any]] = []
        r = s.get(self.AI_INDEX_URL)
        if r.status_code != 200:
            return auctions

        soup = BeautifulSoup(r.text, "html.parser")
        seen_urls: set[str] = set()

        for a in soup.find_all("a", href=True):
            href = a["href"]
            if "/auction/" not in href.lower():
                continue
            full_url = urljoin(self.AI_INDEX_URL, href)
            if not full_url.rstrip("/").endswith("/bidgallery"):
                full_url = full_url.rstrip("/") + "/bidgallery/"
            if full_url in seen_urls:
                continue
            seen_urls.add(full_url)

            parent = a.find_parent(["div", "article", "li", "section"]) or a
            card_txt = re.sub(r"\s+", " ", parent.get_text(" ", strip=True))
            if not any(k in f"{card_txt} {full_url}".lower() for k in ("tax", "foreclos", "county", "real-estate")):
                continue

            m_co = _COUNTY_RE.search(card_txt)
            county = m_co.group(1).title() if m_co else "Statewide"
            closing_at = _parse_closing(card_txt)
            m_aid = re.search(r"-(\d{4,7})(?:/bidgallery)?/?$", full_url)
            aid = m_aid.group(1) if m_aid else hashlib.sha1(full_url.encode()).hexdigest()[:8]

            cr = s.get(full_url)
            if cr.status_code == 200:
                auctions.append(
                    {
                        "subplatform": "auctions_international",
                        "auction_id": aid,
                        "county": county,
                        "catalog_url": full_url,
                        "closing_at": closing_at.isoformat(),
                        "pages": [cr.text],
                    }
                )
        return auctions

    def fetch(self) -> dict[str, Any]:
        auctions: list[dict[str, Any]] = []
        with cffi_requests.Session(impersonate="chrome", timeout=25) as s:
            for fetcher in (self._fetch_aar, self._fetch_ai):
                try:
                    auctions.extend(fetcher(s))
                except Exception:
                    continue
        return {"auctions": auctions}

    def _parse_aar_pages(self, auc: dict[str, Any], seen_ext: set[str]) -> list[NormalizedListing]:
        out: list[NormalizedListing] = []
        aid = auc["auction_id"]
        county = auc["county"]
        catalog_url = auc["catalog_url"]
        closing_at = datetime.fromisoformat(auc["closing_at"])

        for html in auc.get("pages") or []:
            soup = BeautifulSoup(html, "html.parser")
            blocks = []
            for el in soup.select("tr, .item, .lot, .search-result, div"):
                txt = re.sub(r"\s+", " ", el.get_text(" ", strip=True))
                if "Tax Map #:" in txt and 40 <= len(txt) <= 2200:
                    blocks.append((el, txt))

            filtered: list[tuple[Any, str]] = []
            for i, (el, txt) in enumerate(blocks):
                if any(el in other_el.parents for j, (other_el, _) in enumerate(blocks) if i != j):
                    continue
                filtered.append((el, txt))

            for el, txt in filtered:
                m_pin = _TAX_MAP_RE.search(txt)
                pin = m_pin.group(1).rstrip(".") if m_pin else None
                if not pin:
                    continue

                ext_id = f"ny-aar-{aid}-{pin}"
                if ext_id in seen_ext:
                    continue
                seen_ext.add(ext_id)

                lot_link = el.find("a", href=re.compile(r"itemId=|MoreInfo|Search\.do", re.I))
                item_url = urljoin(catalog_url, lot_link["href"]) if lot_link else catalog_url

                m_head = re.search(r"(#\d+\s*–\s*[^.]+?)(?=\s*More Info|\s*Single family|\s*Vacant|\s*Tax Map)", txt)
                loc_label = m_head.group(1).strip() if m_head else f"Tax Map {pin}"

                m_bid = _BID_RE.search(txt)
                min_bid = Decimal(m_bid.group(1).replace(",", "")) if m_bid else None

                m_fmv = _FMV_RE.search(txt)
                fmv = f"${m_fmv.group(1)}" if m_fmv else None

                acres = _parse_acres(txt)
                m_insp = _INSP_RE.search(txt)
                insp = m_insp.group(1).strip() if m_insp else ""

                meta: dict[str, Any] = {
                    "platform": "ny_county_taxforeclosure",
                    "subplatform": "aar_nysauctions",
                    "auction_id": aid,
                    "address": loc_label,
                }
                if fmv:
                    meta["assessed_value"] = fmv
                if insp:
                    meta["inspection_note"] = insp
                    if "no road" in insp.lower() or "not have access" in insp.lower():
                        meta["has_road_frontage"] = False

                out.append(
                    NormalizedListing(
                        external_id=ext_id,
                        title=f"{county} County NY Tax Foreclosure ({pin}) - {loc_label[:60]}",
                        url=item_url,
                        state="NY",
                        county=county,
                        parcel_id=pin,
                        acreage=acres,
                        min_bid=min_bid,
                        closing_at=closing_at,
                        metadata=meta,
                    )
                )
        return out

    def _parse_ai_pages(self, auc: dict[str, Any], seen_ext: set[str]) -> list[NormalizedListing]:
        out: list[NormalizedListing] = []
        aid = auc["auction_id"]
        county = auc["county"]
        catalog_url = auc["catalog_url"]
        closing_at = datetime.fromisoformat(auc["closing_at"])

        for html in auc.get("pages") or []:
            soup = BeautifulSoup(html, "html.parser")
            for el in soup.select(".lot-item, .bid-gallery-item, .auction-item, article, li"):
                txt = re.sub(r"\s+", " ", el.get_text(" ", strip=True))
                if "Current Bid:" not in txt or "Lot #" not in txt or len(txt) > 1200:
                    continue
                m_lot = re.search(r"Lot\s*#\s*(\d+)", txt, re.I)
                lot_no = m_lot.group(1) if m_lot else hashlib.sha1(txt[:80].encode()).hexdigest()[:8]
                ext_id = f"ny-ai-{aid}-{lot_no}"
                if ext_id in seen_ext:
                    continue
                seen_ext.add(ext_id)

                link_el = el.find("a", href=True)
                item_url = urljoin(catalog_url, link_el["href"]) if link_el else catalog_url
                title_el = el.select_one("h2, h3, h4, .title, a")
                addr = title_el.get_text(" ", strip=True) if title_el else f"Lot #{lot_no}"

                m_bid = _BID_RE.search(txt)
                min_bid = Decimal(m_bid.group(1).replace(",", "")) if m_bid else None
                m_pin = _TAX_MAP_RE.search(txt)
                pin = m_pin.group(1).rstrip(".") if m_pin else None
                acres = _parse_acres(txt)

                out.append(
                    NormalizedListing(
                        external_id=ext_id,
                        title=f"{county} County NY Tax Foreclosure (Lot #{lot_no}) - {addr[:60]}",
                        url=item_url,
                        state="NY",
                        county=county,
                        parcel_id=pin,
                        acreage=acres,
                        min_bid=min_bid,
                        closing_at=closing_at,
                        metadata={
                            "platform": "ny_county_taxforeclosure",
                            "subplatform": "auctions_international",
                            "auction_id": aid,
                            "address": addr,
                        },
                    )
                )
        return out

    def parse(self, raw_data: dict[str, Any]) -> list[NormalizedListing]:
        listings: list[NormalizedListing] = []
        seen_ext: set[str] = set()

        for auc in raw_data.get("auctions") or []:
            if auc.get("subplatform") == "auctions_international":
                listings.extend(self._parse_ai_pages(auc, seen_ext))
            else:
                listings.extend(self._parse_aar_pages(auc, seen_ext))
        return listings
