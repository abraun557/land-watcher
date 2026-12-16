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
_STREET_ADDR_RE = re.compile(
    r"\b(\d{1,5}(?:-\d{1,5})?\s+[A-Z0-9][A-Za-z0-9\s.'-]+?"
    r"(?:Road|Rd|Street|St|Avenue|Ave|Drive|Dr|Lane|Ln|Way|Turnpike|Tpke|Highway|Hwy|Terrace|Ter|Circle|Cir|Court|Ct|Place|Pl|Parkway|Pkwy)\b"
    r"[^,\n]*,\s*[A-Za-z\s]+,\s*(?:MA|NH|RI|CT|VT|ME)(?:\s*\d{5})?)",
    re.I,
)
_DEPOSIT_RE = re.compile(r"(?:Deposit|Minimum\s*Bid|Opening\s*Bid)\s*:?\s*\$\s*([0-9][0-9,]*(?:\.[0-9]{2})?)", re.I)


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
        rows: list[dict[str, str]] = []
        seen_urls: set[str] = set()
        now = datetime.now(timezone.utc)

        with cffi_requests.Session(impersonate="chrome", timeout=25) as s:
            for tag, url in self.URLS:
                try:
                    r = s.get(url)
                    if r.status_code != 200:
                        continue
                    soup = BeautifulSoup(r.text, "html.parser")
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
                        item_url = urljoin(url, link["href"].strip())
                        if not item_url.startswith(("http://", "https://")) or item_url in seen_urls:
                            continue
                        closing_at = _parse_date(row_txt)
                        if closing_at < now - timedelta(days=1):
                            continue
                        seen_urls.add(item_url)

                        detail_html = ""
                        try:
                            dr = s.get(item_url)
                            if dr.status_code == 200:
                                detail_html = dr.text
                        except Exception:
                            pass

                        rows.append({
                            "tag": tag,
                            "url": item_url,
                            "row_txt": row_txt,
                            "loc_cell": next((c for c in cells if _STATE_RE.search(c)), cells[1] if len(cells) > 1 else cells[0]),
                            "detail_html": detail_html,
                        })
                except Exception:
                    continue
        return {"rows": rows}

    def parse(self, raw_data: dict[str, Any]) -> list[NormalizedListing]:
        listings: list[NormalizedListing] = []
        for item in raw_data.get("rows") or []:
            tag = item["tag"]
            item_url = item["url"]
            row_txt = item["row_txt"]
            loc_cell = item["loc_cell"]

            detail_txt = ""
            if item.get("detail_html"):
                dsoup = BeautifulSoup(item["detail_html"], "html.parser")
                for t in dsoup.select("nav, header, footer, aside"):
                    t.decompose()
                main = dsoup.select_one("main, article, .entry-content, #content") or dsoup
                detail_txt = re.sub(r"\s+", " ", main.get_text(" ", strip=True))

            combined = f"{row_txt} {detail_txt[:2500]}"
            m_st = _STATE_RE.search(combined)
            state = m_st.group(1) if m_st else (tag if tag in ("MA", "NH", "RI") else "MA")

            m_addr = _STREET_ADDR_RE.search(detail_txt)
            address = m_addr.group(1).strip() if m_addr else loc_cell

            m_ac = _ACRES_RE.search(combined)
            acres = Decimal(m_ac.group(1)) if m_ac else None

            m_dep = _DEPOSIT_RE.search(detail_txt)
            deposit = f"${m_dep.group(1)}" if m_dep else None

            slug = hashlib.sha1(item_url.encode()).hexdigest()[:14]
            meta: dict[str, Any] = {
                "platform": "new_england_sullivan",
                "subplatform": f"sullivan_{tag.lower()}",
                "address": address,
                "town_label": loc_cell,
            }
            if deposit:
                meta["deposit_required"] = deposit

            listings.append(
                NormalizedListing(
                    external_id=f"ne-sullivan-{slug}",
                    title=f"{state} Tax/Foreclosure Auction - {address[:68]}",
                    url=item_url,
                    state=state,
                    county="Statewide",
                    acreage=acres,
                    closing_at=_parse_date(row_txt),
                    metadata=meta,
                )
            )
        return listings
