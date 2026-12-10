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
    "https://www.sawyercounty.gov/DocumentCenter/View/87599/"
    "2026-Notice-for-2026-In-Rem-Properties-pdf"
)

ROW_RE = re.compile(
    r"\b(?P<legacy_pin>\d{10,13})\s+"
    r"(?P<tax_id>\d{2,6})\s+"
    r"(?P<legal>.+?)\s+"
    r"(?P<municipality>(?:Town|Village|City)\s+of\s+[A-Za-z .'-]+?)\s+"
    r"(?P<section>S\d{1,2})\s+"
    r"(?P<town>T\d{1,2}[NS])\s+"
    r"(?P<range>R\d{1,2}[EW])\s+"
    r"(?P<acreage>\d+(?:\.\d+)?)\s+"
    r"\$\s*(?P<min_bid>[\d,]+(?:\.\d{2})?)"
)


def _to_decimal(val: str) -> Optional[Decimal]:
    try:
        return Decimal(val.replace(",", ""))
    except (InvalidOperation, AttributeError):
        return None


@register_scraper("wi_sawyer_taxdeed")
class WiSawyerTaxDeedScraper(BaseScraper):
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
                        ("in rem" in label or "in-rem" in href.lower())
                        and "instruction" not in label
                        and "application" not in label
                        and ("pdf" in label or "documentcenter" in href.lower())
                    ):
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
        raw_pages = [page.extract_text() or "" for page in reader.pages]
        full_text = " ".join(" ".join(raw_pages).split())

        deadline = None
        m_dead = re.search(
            r"ending\s+([A-Za-z]+\s+\d{1,2}(?:st|nd|rd|th)?,\s+\d{4}(?:,?\s+at\s+\d+\s*[AP]M)?)",
            full_text,
            re.I,
        )
        if m_dead:
            deadline = m_dead.group(1).strip()

        listings: list[NormalizedListing] = []
        seen_tax_ids: set[str] = set()

        for m in ROW_RE.finditer(full_text):
            tax_id = m.group("tax_id").strip()
            if tax_id in seen_tax_ids:
                continue
            seen_tax_ids.add(tax_id)

            legacy_pin = m.group("legacy_pin").strip()
            legal = m.group("legal").strip()
            municipality = m.group("municipality").strip()
            plss = f"{m.group('section')} {m.group('town')} {m.group('range')}"

            meta: dict = {
                "tax_id": tax_id,
                "legacy_parcel_id": legacy_pin,
                "municipality": municipality,
                "legal_description": legal,
                "plss": plss,
            }
            if deadline:
                meta["bid_deadline"] = deadline

            listings.append(
                NormalizedListing(
                    external_id=f"sawyer:{tax_id}",
                    state="WI",
                    county="Sawyer",
                    title=f"{municipality} - {legal[:65]} (Tax ID {tax_id})",
                    url=raw_data["pdf_url"],
                    parcel_id=legacy_pin,
                    acreage=_to_decimal(m.group("acreage")),
                    min_bid=_to_decimal(m.group("min_bid")),
                    metadata=meta,
                )
            )

        return listings
