import io
import re
from decimal import Decimal, InvalidOperation
from typing import Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from curl_cffi import requests as cffi_requests
from pypdf import PdfReader

from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

FALLBACK_PDF_URL = (
    "https://www.waukeshacounty.gov/media/fejnal5d/"
    "county-owned-property-for-sale-as-of-120826.pdf"
)

MUNI_RE = re.compile(r"^[A-Z][A-Z\s.'-]+?\b(?:VILLAGE|CITY|TOWN)\s*$")
TAX_KEY_RE = re.compile(r"^TAX\s*KEY:\s*(.+?)(?:\s+Map\s+Link)?\s*$", re.I)
PRICE_RE = re.compile(
    r"^(?P<year>(?:19|20)\d{2})\s+\$\s*(?P<amount>[\d,]+(?:\.\d{1,2})?)\s*$"
)


def _to_decimal(val: str) -> Optional[Decimal]:
    try:
        return Decimal(val.replace(",", ""))
    except (InvalidOperation, AttributeError):
        return None


def _parse_acres(text: str) -> Optional[Decimal]:
    m = re.search(r"(\d+(?:\.\d+)?)\s*-?\s*acres?\b", text or "", re.I)
    if not m:
        return None
    return _to_decimal(m.group(1))


@register_scraper("wi_waukesha_taxdeed")
class WiWaukeshaTaxDeedScraper(BaseScraper):
    def fetch(self) -> dict:
        pdf_url = FALLBACK_PDF_URL
        try:
            page_resp = cffi_requests.get(
                self.base_url, impersonate="chrome", allow_redirects=True, timeout=20
            )
            if page_resp.status_code == 200:
                soup = BeautifulSoup(page_resp.text, "html.parser")
                for a in soup.find_all("a", href=True):
                    label = a.get_text(" ", strip=True).lower()
                    href = a["href"]
                    if (
                        "county owned property" in label
                        or "county-owned-property" in href.lower()
                    ) and ".pdf" in href.lower():
                        pdf_url = urljoin(str(page_resp.url), href)
                        break
        except Exception:
            pass

        pdf_resp = cffi_requests.get(
            pdf_url, impersonate="chrome", allow_redirects=True, timeout=25
        )
        pdf_resp.raise_for_status()
        return {"pdf_url": pdf_url, "pdf_bytes": pdf_resp.content}

    def parse(self, raw_data: dict) -> list[NormalizedListing]:
        reader = PdfReader(io.BytesIO(raw_data["pdf_bytes"]))
        lines: list[str] = []
        for page in reader.pages:
            for raw_line in (page.extract_text() or "").splitlines():
                cleaned = " ".join(raw_line.split()).strip()
                if cleaned:
                    lines.append(cleaned)

        listings: list[NormalizedListing] = []
        seen_keys: set[str] = set()
        current_muni = "Waukesha County"

        i = 0
        while i < len(lines):
            line = lines[i]
            if MUNI_RE.match(line):
                current_muni = line.title()
                i += 1
                continue

            m_key = TAX_KEY_RE.match(line)
            if not m_key:
                i += 1
                continue

            tax_key = m_key.group(1).strip()
            compact_key = re.sub(r"[^A-Za-z0-9]+", "", tax_key).lower()
            if not compact_key or compact_key in seen_keys:
                i += 1
                continue

            appraisal_year = None
            min_bid = None
            extra_notes: list[str] = []
            j = i + 1
            while j < min(i + 7, len(lines)):
                nxt = lines[j]
                if MUNI_RE.match(nxt) or TAX_KEY_RE.match(nxt):
                    break
                m_price = PRICE_RE.match(nxt)
                if m_price:
                    appraisal_year = m_price.group("year")
                    min_bid = _to_decimal(m_price.group("amount"))
                    j += 1
                    break
                extra_notes.append(nxt)
                j += 1

            seen_keys.add(compact_key)
            note_text = " ".join(extra_notes).strip()

            meta: dict = {
                "municipality": current_muni,
                "tax_key_compact": compact_key.upper(),
            }
            if appraisal_year:
                meta["appraisal_year"] = appraisal_year
            if note_text:
                meta["notes"] = note_text[:400]

            listings.append(
                NormalizedListing(
                    external_id=f"waukesha:{compact_key}",
                    state="WI",
                    county="Waukesha",
                    title=f"{current_muni} - Tax Key {tax_key}",
                    url=raw_data["pdf_url"],
                    parcel_id=tax_key,
                    acreage=_parse_acres(note_text),
                    min_bid=min_bid,
                    metadata=meta,
                )
            )
            i = j

        return listings
