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
_MONEY_RE = re.compile(r"\$\s*([0-9][0-9,]*(?:\.[0-9]{2})?)")
_ACRES_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(?:±|\+/-)?\s*acres?\b", re.I)
_SSL_RE = re.compile(r"\b(\d{4}[A-Z]?\s+\d{4})\b")


def _parse_date(text: str) -> datetime | None:
    m = _DATE_RE.search(text or "")
    if not m:
        return None
    raw = m.group(0).replace(".", "").replace(",", "")
    for fmt in ("%b %d %Y", "%B %d %Y"):
        try:
            return datetime.strptime(raw, fmt).replace(hour=16, minute=0, tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


@register_scraper("mid_atlantic_tax_sales")
class MidAtlanticTaxSalesScraper(BaseScraper):
    """Multi-state scraper covering VT, NJ, DE, MD, DC, and WV public tax-sale & surplus portals."""

    TARGETS = [
        ("DC", "District of Columbia", "https://otr.cfo.dc.gov/page/real-property-tax-sale"),
        ("MD", "Statewide", "https://www.bidmaryland.com/"),
        ("NJ", "Statewide", "https://nj.mytaxsale.com/"),
        ("DE", "Sussex", "https://sussexcountyde.gov/tax-sales"),
        ("DE", "Kent", "https://www.kentcountyde.gov/Departments/Finance/Tax-Office"),
        ("WV", "Statewide", "https://www.wvsao.gov/CountyCollections/"),
        ("VT", "Statewide", "https://www.vlct.org/municipal-classifieds-and-rfps"),
    ]

    def fetch(self) -> dict[str, Any]:
        fetched: list[dict[str, str]] = []
        with cffi_requests.Session(impersonate="chrome", timeout=20) as s:
            for state, county, url in self.TARGETS:
                try:
                    r = s.get(url)
                    if r.status_code == 200 and len(r.text) > 300:
                        fetched.append({"state": state, "county": county, "url": url, "html": r.text})
                except Exception:
                    continue
        return {"pages": fetched}

    def parse(self, raw_data: dict[str, Any]) -> list[NormalizedListing]:
        listings: list[NormalizedListing] = []
        seen_ext: set[str] = set()
        now = datetime.now(timezone.utc)

        for item in raw_data.get("pages") or []:
            state = item["state"]
            county = item["county"]
            base_url = item["url"]
            soup = BeautifulSoup(item["html"], "html.parser")
            for tag in soup.select("nav, header, footer"):
                tag.decompose()
            content = soup.select_one("main, article, #content, .content") or soup

            for block in content.select("tr, article, li, .views-row, .card"):
                txt = re.sub(r"\s+", " ", block.get_text(" ", strip=True))
                if len(txt) < 30 or len(txt) > 900:
                    continue
                low = txt.lower()
                if not any(
                    k in low
                    for k in ("tax sale", "monition", "delinquent", "surplus", "bid-off", "parcel", "auction", "foreclos")
                ):
                    continue
                if any(skip in low for skip in ("cancelled", "faq", "how to register", "login", "sign in")):
                    continue

                closing_at = _parse_date(txt)
                if closing_at and closing_at < now - timedelta(days=2):
                    continue

                link = block.find("a", href=True)
                raw_href = (link["href"] or "").strip() if link else ""
                item_url = urljoin(base_url, raw_href) if raw_href and not raw_href.lower().startswith(("javascript:", "mailto:", "tel:", "#")) else base_url
                if not item_url.startswith(("http://", "https://")):
                    item_url = base_url
                m_bid = _MONEY_RE.search(txt)
                min_bid = Decimal(m_bid.group(1).replace(",", "")) if m_bid else None
                m_ac = _ACRES_RE.search(txt)
                acres = Decimal(m_ac.group(1)) if m_ac else None
                m_ssl = _SSL_RE.search(txt) if state == "DC" else None
                pin = m_ssl.group(1) if m_ssl else None

                digest = hashlib.sha1(f"{state}-{county}-{txt[:100]}".encode()).hexdigest()[:12]
                ext_id = f"{state.lower()}-taxsale-{digest}"
                if ext_id in seen_ext:
                    continue
                seen_ext.add(ext_id)

                listings.append(
                    NormalizedListing(
                        external_id=ext_id,
                        title=f"{state} Tax Sale / Surplus - {txt[:68]}",
                        url=item_url,
                        state=state,
                        county=county,
                        parcel_id=pin,
                        acreage=acres,
                        min_bid=min_bid,
                        closing_at=closing_at or (now + timedelta(days=30)),
                        metadata={
                            "platform": "mid_atlantic_tax_sales",
                            "subplatform": f"{state.lower()}_portal",
                            "address": txt[:140],
                        },
                    )
                )
        return listings
