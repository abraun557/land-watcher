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
    "voluntown": "New London", "vernon": "Tolland", "mansfield": "Tolland", "stafford": "Tolland",
    "tolland": "Tolland", "coventry": "Tolland", "ellington": "Tolland", "somers": "Tolland",
    "bolton": "Tolland", "windham": "Windham", "willimantic": "Windham", "killingly": "Windham",
    "plainfield": "Windham", "putnam": "Windham", "thompson": "Windham", "brooklyn": "Windham",
    "canterbury": "Windham", "ashford": "Windham", "sterling": "Windham", "woodstock": "Windham",
}

_DATE_RE = re.compile(
    r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},?\s+20\d{2}\b",
    re.I,
)
_MONEY_RE = re.compile(r"\$\s*([0-9][0-9,]*(?:\.[0-9]{2})?)")
_ACRES_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(?:±|\+/-)?\s*acres?\b", re.I)
_PROP_SPLIT_RE = re.compile(
    r"((?:Mobile\s+Home\s+at\s+)?\d{1,5}(?:-\d{1,5})?\s+[A-Z0-9][A-Za-z0-9\s.'/-]+?"
    r"(?:Road|Rd|Street|St|Avenue|Ave|Drive|Dr|Lane|Ln|Way|Turnpike|Tpke|Highway|Hwy|Terrace|Ter|Circle|Cir|Court|Ct|Place|Pl|Boulevard|Blvd)\b"
    r"[^,\n]*?,\s*[A-Za-z\s]+?,?\s*CT\b)",
    re.I,
)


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
            pages.append({"url": self.UPCOMING_URL, "html": raw_data["html"]})
        for sp in raw_data.get("subpages") or []:
            pages.append({"url": sp["url"], "html": sp["html"]})

        for page in pages:
            soup = BeautifulSoup(page["html"], "html.parser")
            for tag in soup.select("nav, header, footer, aside"):
                tag.decompose()
            content = soup.select_one("main, article, .entry-content, #content") or soup

            current_town = ""
            current_county = "Statewide"
            current_date: datetime | None = None

            for el in content.find_all(["h1", "h2", "h3", "h4", "p", "li", "tr", "div"]):
                # Skip large wrapper containers that duplicate child blocks
                if el.name == "div" and el.find(["p", "li", "tr"]):
                    continue
                txt = re.sub(r"\s+", " ", el.get_text(" ", strip=True))
                if len(txt) < 15 or len(txt) > 3500:
                    continue

                if "MUNICIPALITY:" in txt.upper() or "AUCTION DATE:" in txt.upper():
                    t, c = _detect_ct_county(txt)
                    if t:
                        current_town, current_county = t, c
                    d = _parse_date(txt)
                    if d:
                        current_date = d
                    # If this block does NOT contain individual street addresses, move to next block
                    if not _PROP_SPLIT_RE.search(txt):
                        continue

                if any(w in txt.lower() for w in ("cancelled", "redeemed", "postponed")):
                    continue

                matches = list(_PROP_SPLIT_RE.finditer(txt))
                if not matches:
                    continue

                link = el.find("a", href=True)
                item_url = urljoin(page["url"], link["href"]) if link else page["url"]
                if not item_url.startswith(("http://", "https://")):
                    item_url = page["url"]

                for idx, m in enumerate(matches):
                    addr = m.group(1).strip().rstrip(",")
                    # Slice trailing segment up to next match for acreage / minimum bid / mobile home notes
                    seg_start = m.start()
                    seg_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(txt)
                    seg = txt[seg_start:seg_end]

                    town, county = _detect_ct_county(addr)
                    if not town:
                        town, county = current_town, current_county
                    if not town:
                        continue

                    closing_at = _parse_date(seg) or current_date or (now + timedelta(days=30))
                    if closing_at < now - timedelta(days=1):
                        continue

                    m_bid = _MONEY_RE.search(seg)
                    min_bid = Decimal(m_bid.group(1).replace(",", "")) if m_bid else None
                    m_ac = _ACRES_RE.search(seg)
                    acres = Decimal(m_ac.group(1)) if m_ac else None

                    norm_addr = re.sub(r"\s+", " ", addr.lower())
                    digest = hashlib.sha1(f"{town}-{norm_addr}".encode()).hexdigest()[:12]
                    ext_id = f"ct-taxsale-{town.lower().replace(' ', '-')}-{digest}"
                    if ext_id in seen_ext:
                        continue
                    seen_ext.add(ext_id)

                    listings.append(
                        NormalizedListing(
                            external_id=ext_id,
                            title=f"{town} CT Municipal Tax Sale - {addr[:68]}",
                            url=item_url,
                            state="CT",
                            county=county,
                            acreage=acres,
                            min_bid=min_bid,
                            closing_at=closing_at,
                            metadata={
                                "platform": "ct_tax_sale",
                                "subplatform": "pullman_comley",
                                "town": town,
                                "address": addr,
                                "detail_snippet": seg[:240],
                            },
                        )
                    )
        return listings
