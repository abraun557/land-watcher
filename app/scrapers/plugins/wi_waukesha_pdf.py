import io
import re
from urllib.parse import urljoin

import httpx
from pypdf import PdfReader

from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
}

MUNI_RE = re.compile(r"^([A-Z][A-Z\s.\-']+?\s+(?:VILLAGE|CITY|TOWN))$")
TAX_KEY_RE = re.compile(r"^TAX\s+KEY:\s*(.+?)(?:\s+Map\s+Link)?$", re.I)
VALUE_RE = re.compile(r"^(\d{4})\s+\$([\d,]+(?:\.\d{2})?)$")


@register_scraper("wi_waukesha_pdf")
class WisconsinWaukeshaPdfScraper(BaseScraper):
    def fetch(self) -> dict:
        with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=30.0) as client:
            page = client.get(self.base_url)
            page.raise_for_status()
            m = re.search(
                r'href="([^"]*county-owned-property-for-sale[^"]*\.pdf)"',
                page.text,
                re.I,
            )
            if not m:
                raise RuntimeError("Could not find Waukesha County property-for-sale PDF link")
            pdf_url = urljoin(str(page.url), m.group(1))
            pdf_resp = client.get(pdf_url)
            pdf_resp.raise_for_status()
            return {"pdf_url": pdf_url, "pdf_bytes": pdf_resp.content}

    def parse(self, raw_data: dict) -> list[NormalizedListing]:
        pdf_url = raw_data["pdf_url"]
        reader = PdfReader(io.BytesIO(raw_data["pdf_bytes"]))

        lines: list[str] = []
        for page in reader.pages:
            text = page.extract_text() or ""
            for line in text.splitlines():
                cleaned = " ".join(line.split())
                if cleaned:
                    lines.append(cleaned)

        listings: list[NormalizedListing] = []
        current_muni = ""
        i = 0
        while i < len(lines):
            line = lines[i]
            m_muni = MUNI_RE.match(line)
            if m_muni:
                current_muni = m_muni.group(1).title()
                i += 1
                continue

            m_key = TAX_KEY_RE.match(line)
            if m_key:
                raw_tax_key = m_key.group(1).strip()
                norm_tax_key = re.sub(r"[^A-Za-z0-9]", "", raw_tax_key).upper()

                appraisal_year = None
                min_bid = None
                if i + 1 < len(lines):
                    m_val = VALUE_RE.match(lines[i + 1])
                    if m_val:
                        appraisal_year = int(m_val.group(1))
                        min_bid = float(m_val.group(2).replace(",", ""))
                        i += 1

                title_prefix = f"{current_muni} — " if current_muni else ""
                listings.append(
                    NormalizedListing(
                        external_id=f"waukesha:{norm_tax_key}",
                        state="WI",
                        county="Waukesha",
                        title=f"{title_prefix}Tax Key {raw_tax_key}",
                        parcel_id=norm_tax_key,
                        acreage=None,
                        min_bid=min_bid,
                        closing_at=None,
                        url=pdf_url,
                        metadata={
                            "source_platform": "Waukesha County Treasurer PDF",
                            "sale_type": "Over-the-Counter (Offer to Purchase)",
                            "municipality": current_muni or None,
                            "raw_tax_key": raw_tax_key,
                            "appraisal_year": appraisal_year,
                            "pdf_url": pdf_url,
                        },
                    )
                )
            i += 1

        return listings
