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

CT_TOWN_TO_COUNTY = {
    "bridgeport": "Fairfield", "stamford": "Fairfield", "norwalk": "Fairfield", "danbury": "Fairfield",
    "stratford": "Fairfield", "shelton": "Fairfield", "trumbull": "Fairfield", "bethel": "Fairfield",
    "hartford": "Hartford", "new britain": "Hartford", "west hartford": "Hartford", "bristol": "Hartford",
    "manchester": "Hartford", "east hartford": "Hartford", "enfield": "Hartford", "southington": "Hartford",
    "plainville": "Hartford", "windsor": "Hartford", "bloomfield": "Hartford", "berlin": "Hartford",
    "torrington": "Litchfield", "new milford": "Litchfield", "winchester": "Litchfield", "winsted": "Litchfield",
    "plymouth": "Litchfield", "thomaston": "Litchfield", "watertown": "Litchfield", "new hartford": "Litchfield",
    "middletown": "Middlesex", "clinton": "Middlesex", "cromwell": "Middlesex", "east hampton": "Middlesex",
    "old saybrook": "Middlesex", "portland": "Middlesex", "westbrook": "Middlesex", "haddam": "Middlesex",
    "new haven": "New Haven", "waterbury": "New Haven", "meriden": "New Haven", "west haven": "New Haven",
    "milford": "New Haven", "wallingford": "New Haven", "naugatuck": "New Haven", "hamden": "New Haven",
    "east haven": "New Haven", "ansonia": "New Haven", "derby": "New Haven", "seymour": "New Haven",
    "branford": "New Haven", "guilford": "New Haven", "cheshire": "New Haven", "wolcott": "New Haven",
    "new london": "New London", "norwich": "New London", "groton": "New London", "waterford": "New London",
    "east lyme": "New London", "montville": "New London", "stonington": "New London", "griswold": "New London",
    "colchester": "New London", "ledyard": "New London", "lisbon": "New London", "sprague": "New London",
    "vernon": "Tolland", "mansfield": "Tolland", "stafford": "Tolland", "tolland": "Tolland",
    "coventry": "Tolland", "ellington": "Tolland", "somers": "Tolland", "bolton": "Tolland",
    "windham": "Windham", "willimantic": "Windham", "killingly": "Windham", "plainfield": "Windham",
    "putnam": "Windham", "thompson": "Windham", "brooklyn": "Windham", "canterbury": "Windham",
    "ashford": "Windham", "sterling": "Windham", "voluntown": "New London", "woodstock": "Windham",
}

_DATE_RE = re.compile(
    r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},?\s+20\d{2}\b",
    re.I,
)
_MONEY_RE = re.compile(r"\$\s*([0-9][0-9,]*(?:\.[0-9]{2})?)")
_ACRES_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(?:±|\+/-)?\s*acres?\b", re.I)


def _detect_ct_county(text: str) -> tuple[str, str]:
    low = (text or "").lower()
    for town, county in sorted(CT_TOWN_TO_COUNTY.items(), key=lambda kv: -len(kv[0])):
        if re.search(rf"\b{re.escape(town)}\b", low):
            return town.title(), county
    return "", "Statewide"


def _parse_date(text: str) -> datetime | None:
    m = _DATE_RE.search(text or "")
    if not m:
        return None
    raw = m.group(0).replace(".", "").replace(",", "")
    for fmt in ("%b %d %Y", "%B %d %Y"):
        try:
            return datetime.strptime(raw, fmt).replace(hour=15, minute=0, tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


@register_scraper("ct_tax_sale")
class ConnecticutTaxSaleScraper(BaseScraper):
    UPCOMING_URL = "https://cttaxsales.com/upcoming-tax-sales/"

    def fetch(self) -> dict[str, Any]:
        with cffi_requests.Session(impersonate="chrome", timeout=25) as s:
            r = s.get(self.UPCOMING_URL)
            html = r.text if r.status_code == 200 else ""
            # Also follow any town sub-pages linked from upcoming-tax-sales
            subpages: list[dict[str, str]] = []
            if html:
                soup = BeautifulSoup(html, "html.parser")
                for tag in soup.select("nav, header, footer"):
                    tag.decompose()
                seen: set[str] = set()
                for a in soup.find_all("a", href=True):
                    full = urljoin(self.UPCOMING_URL, a["href"]).split("#")[0]
                    if not full.startswith("https://cttaxsales.com/") or full.rstrip("/") == self.UPCOMING_URL.rstrip("/"):
                        continue
                    if any(skip in full.lower() for skip in (".pdf", "postponed", "recently-completed", "excess-proceeds", "contact", "about")):
                        continue
                    if full in seen:
                        continue
                    seen.add(full)
                    sr = s.get(full)
                    if sr.status_code == 200:
                        subpages.append({"url": full, "html": sr.text})
        return {"html": html, "subpages": subpages}

    def parse(self, raw_data: dict[str, Any]) -> list[NormalizedListing]:
        listings: list[NormalizedListing] = []
        seen_ext: set[str] = set()
        now = datetime.now(timezone.utc)

        pages = []
        if raw_data.get("html"):
            pages.append({"url": self.UPCOMING_URL, "html": raw_data["html"], "is_index": True})
        for sp in raw_data.get("subpages") or []:
            pages.append({"url": sp["url"], "html": sp["html"], "is_index": False})

        for page in pages:
            soup = BeautifulSoup(page["html"], "html.parser")
            for tag in soup.select("nav, header, footer, aside"):
                tag.decompose()
            content = soup.select_one("main, article, .entry-content, #content") or soup

            for block in content.select("tr, article, .wp-block-group, p, li"):
                txt = re.sub(r"\s+", " ", block.get_text(" ", strip=True))
                if len(txt) < 25 or len(txt) > 1200:
                    continue
                if "cancelled" in txt.lower() or "redeemed" in txt.lower() or "postponed" in txt.lower():
                    continue

                town, county = _detect_ct_county(txt)
                if not town:
                    continue
                closing_at = _parse_date(txt)
                if closing_at and closing_at < now - timedelta(days=1):
                    continue

                # Require either an address/street indicator, a dollar bid, or a date
                has_addr = bool(re.search(r"\b\d{1,5}\s+[A-Z0-9][A-Za-z0-9\s.'-]+?(?:Road|Rd|Street|St|Avenue|Ave|Drive|Dr|Lane|Ln|Way|Turnpike|Tpke|Highway|Hwy|Terrace|Ter|Circle|Cir|Court|Ct)\b", txt, re.I))
                m_bid = _MONEY_RE.search(txt)
                if not (has_addr or m_bid or closing_at):
                    continue

                link = block.find("a", href=True)
                item_url = urljoin(page["url"], link["href"]) if link else page["url"]
                min_bid = Decimal(m_bid.group(1).replace(",", "")) if m_bid else None
                m_ac = _ACRES_RE.search(txt)
                acres = Decimal(m_ac.group(1)) if m_ac else None

                digest = hashlib.sha1(f"{town}-{txt[:100]}".encode()).hexdigest()[:12]
                ext_id = f"ct-taxsale-{town.lower().replace(' ', '-')}-{digest}"
                if ext_id in seen_ext:
                    continue
                seen_ext.add(ext_id)

                listings.append(
                    NormalizedListing(
                        external_id=ext_id,
                        title=f"{town} CT Municipal Tax Sale - {txt[:65]}",
                        url=item_url,
                        state="CT",
                        county=county,
                        acreage=acres,
                        min_bid=min_bid,
                        closing_at=closing_at or (now + timedelta(days=30)),
                        metadata={
                            "platform": "ct_tax_sale",
                            "subplatform": "pullman_comley",
                            "town": town,
                            "address": txt[:140],
                        },
                    )
                )
        return listings
