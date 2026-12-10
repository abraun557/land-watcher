import io
import re
from decimal import Decimal, InvalidOperation
from typing import Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from curl_cffi import requests as cf_requests
from pypdf import PdfReader

from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
}

ENTRY_RE = re.compile(
    r"(?P<municipality>(?:City|Town|Village)\s+of\s+[A-Za-z .'-]+?)\s+"
    r"(?P<parcel_id>\d{3}-\d{3}-\d{3}-\d{2,3}\.\d{2})\s+"
    r"Appraised\s+Value\s+\$(?P<appraised>[\d,]+(?:\.\d{2})?)"
    r"(?:\s+Parcel\s+(?P<case_no>[A-Z0-9-]+)\s+(?P<address>[^\n]+))?",
    re.IGNORECASE,
)


def _to_float(raw: Optional[str]) -> Optional[float]:
    if not raw:
        return None
    try:
        return float(Decimal(raw.replace(",", "")))
    except (InvalidOperation, ValueError):
        return None


@register_scraper("wi_manitowoc_taxdeed")
class WisconsinManitowocTaxDeedScraper(BaseScraper):
    def _get_bytes(self, url: str) -> tuple[str, bytes]:
        resp = self.client.get(url, headers=HEADERS, follow_redirects=True, timeout=25.0)
        if resp.status_code == 403:
            cf_resp = cf_requests.get(url, impersonate="chrome", allow_redirects=True, timeout=25)
            cf_resp.raise_for_status()
            return str(cf_resp.url), cf_resp.content
        resp.raise_for_status()
        return str(resp.url), resp.content

    def fetch(self) -> dict:
        pdf_url = self.base_url
        if not pdf_url.lower().endswith(".pdf"):
            page_url, html_bytes = self._get_bytes(self.base_url)
            soup = BeautifulSoup(html_bytes.decode("utf-8", errors="ignore"), "html.parser")
            candidates: list[str] = []
            for a in soup.find_all("a", href=True):
                label = " ".join(a.get_text(" ", strip=True).split()).lower()
                href = a["href"].strip()
                if ".pdf" not in href.lower() or "bid-form" in href.lower() or "bid form" in label:
                    continue
                full_url = urljoin(page_url, href)
                if "open-posted-notice" in href.lower() or "foreclosed properties for sale" in label:
                    candidates.insert(0, full_url)
                else:
                    candidates.append(full_url)
            if not candidates:
                raise ValueError(f"No Manitowoc foreclosed property PDF found at {page_url}")
            pdf_url = candidates[0]

        final_pdf_url, pdf_bytes = self._get_bytes(pdf_url)
        return {"pdf_url": final_pdf_url, "pdf_bytes": pdf_bytes}

    def parse(self, raw_data: dict) -> list[NormalizedListing]:
        pdf_url = raw_data["pdf_url"]
        reader = PdfReader(io.BytesIO(raw_data["pdf_bytes"]))
        full_text = "\n".join(page.extract_text() or "" for page in reader.pages)

        listings: list[NormalizedListing] = []
        seen_pins: set[str] = set()

        for m in ENTRY_RE.finditer(full_text):
            pin = m.group("parcel_id").strip()
            if pin in seen_pins:
                continue
            seen_pins.add(pin)

            municipality = " ".join(m.group("municipality").split())
            appraised = _to_float(m.group("appraised"))
            case_no = (m.group("case_no") or "").strip()
            raw_addr = " ".join((m.group("address") or "").split())

            muni_short = re.sub(r"^(?:City|Town|Village)\s+of\s+", "", municipality, flags=re.IGNORECASE).strip()
            if raw_addr.lower().endswith(muni_short.lower()):
                street = raw_addr[: -len(muni_short)].strip(" ,")
            else:
                street = raw_addr
            full_addr = f"{street}, {muni_short}, WI" if street else municipality

            meta: dict = {
                "source_platform": "Manitowoc County Foreclosed Real Estate",
                "tax_id": pin,
                "municipality": municipality,
                "address": full_addr,
                "catalog_url": pdf_url,
                "sale_type": "Open Sealed Bid (Any Reasonable Offer)",
            }
            if case_no:
                meta["case_number"] = case_no
            if appraised is not None:
                meta["appraised_value"] = appraised
                meta["est_fmv"] = appraised

            desc = street or case_no or "Tax Foreclosed Parcel"
            listings.append(
                NormalizedListing(
                    external_id=f"manitowoc_taxdeed:{pin}",
                    state="WI",
                    county="Manitowoc",
                    title=f"{municipality} - {desc} (PIN {pin})",
                    url=pdf_url,
                    parcel_id=pin,
                    min_bid=None,
                    metadata=meta,
                )
            )

        return listings
