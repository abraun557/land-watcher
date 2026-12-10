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

PARCEL_INLINE_RE = re.compile(
    r"((?:City|Town|Village)\s+of\s+[A-Za-z .'-]+?)\s+Parcel\s*#\s*([0-9.-]+)",
    re.IGNORECASE,
)


def _to_decimal(raw: Optional[str]) -> Optional[Decimal]:
    if not raw:
        return None
    cleaned = re.sub(r"[^\d.]", "", raw)
    if not cleaned:
        return None
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


@register_scraper("wi_juneau_taxdeed")
class WisconsinJuneauTaxDeedScraper(BaseScraper):
    def _fetch_bytes(self, url: str) -> tuple[str, bytes]:
        resp = self.client.get(url, headers=HEADERS, follow_redirects=True, timeout=25.0)
        if resp.status_code == 403:
            cf_resp = cf_requests.get(url, impersonate="chrome", allow_redirects=True, timeout=25)
            cf_resp.raise_for_status()
            return str(cf_resp.url), cf_resp.content
        resp.raise_for_status()
        return str(resp.url), resp.content

    def fetch(self) -> dict:
        page_url, html_bytes = self._fetch_bytes(self.base_url)
        html = html_bytes.decode("utf-8", errors="ignore")
        soup = BeautifulSoup(html, "html.parser")

        pdf_entries: list[dict] = []
        seen_urls: set[str] = set()

        for a in soup.find_all("a", href=True):
            label = " ".join(a.get_text(" ", strip=True).split())
            href = a["href"].strip()
            combined = f"{label} {href}".lower()
            if ".pdf" not in href.lower():
                continue
            if "parcel#" not in combined and "parcel #" not in combined and "website info" not in combined:
                continue
            full_url = urljoin(page_url, href)
            if full_url in seen_urls:
                continue
            seen_urls.add(full_url)
            try:
                final_pdf_url, pdf_bytes = self._fetch_bytes(full_url)
                pdf_entries.append({"label": label, "url": final_pdf_url, "bytes": pdf_bytes})
            except Exception as exc:
                print(f"[wi_juneau_taxdeed] Failed PDF {full_url}: {exc}")

        return {"page_url": page_url, "html": html, "pdfs": pdf_entries}

    def parse(self, raw_data: dict) -> list[NormalizedListing]:
        listings: list[NormalizedListing] = []
        seen_pins: set[str] = set()

        for item in raw_data["pdfs"]:
            reader = PdfReader(io.BytesIO(item["bytes"]))
            text = "\n".join(page.extract_text() or "" for page in reader.pages)

            m_pin = re.search(r"Parcel#\s*([0-9.-]+)", text, re.IGNORECASE)
            if not m_pin:
                m_pin = re.search(r"Parcel#\s*([0-9.-]+)", item["label"], re.IGNORECASE)
            if not m_pin:
                continue

            pin = m_pin.group(1).strip()
            if pin in seen_pins:
                continue
            seen_pins.add(pin)

            m_muni = re.search(r"((?:CITY|TOWN|VILLAGE)\s+OF\s+[A-Z .'-]+?)(?:\s+MINIMUM BID|\n)", text, re.IGNORECASE)
            if not m_muni:
                m_muni = re.search(r"((?:City|Town|Village)\s+of\s+[A-Za-z .'-]+)", item["label"], re.IGNORECASE)
            municipality = m_muni.group(1).strip().title() if m_muni else "Juneau County"

            m_bid = re.search(r"Parcel#\s*[0-9.-]+\s+\$\s*([\d,]+(?:\.\d{2})?)", text, re.IGNORECASE)
            min_bid = _to_decimal(m_bid.group(1)) if m_bid else None

            m_addr = re.search(r"PROPERTY ADDRESS\s+([^\n]+)", text, re.IGNORECASE)
            address = m_addr.group(1).strip() if m_addr else ""

            m_acres = re.search(r"TOTAL ACRES\s+([\d.]+)", text, re.IGNORECASE)
            acres_dec = _to_decimal(m_acres.group(1)) if m_acres else None
            if acres_dec is not None and acres_dec <= 0:
                acres_dec = None

            m_assessed = re.search(r"ASSESSED VALUE\s*(?:\(\d{4}\))?\s*\$\s*([\d,]+(?:\.\d{2})?)", text, re.IGNORECASE)
            m_fmv = re.search(r"EST FAIR MARKET VALUE\s*(?:\(\d{4}\))?\s*\$\s*([\d,]+(?:\.\d{2})?)", text, re.IGNORECASE)
            m_back = re.search(r"AMOUNT OF BACK TAXES\s*\$\s*([\d,]+(?:\.\d{2})?)", text, re.IGNORECASE)

            meta: dict = {
                "source_platform": "Juneau County Sealed Bid Land Sale",
                "tax_id": pin,
                "municipality": municipality,
                "catalog_url": item["url"],
            }
            if address:
                meta["address"] = address
            if min_bid is not None:
                meta["min_bid"] = float(min_bid)
            if m_assessed:
                meta["assessed_value"] = float(_to_decimal(m_assessed.group(1)) or 0)
            if m_fmv:
                meta["est_fmv"] = float(_to_decimal(m_fmv.group(1)) or 0)
            if m_back:
                meta["back_taxes"] = float(_to_decimal(m_back.group(1)) or 0)

            desc = address or item["label"]
            listings.append(
                NormalizedListing(
                    external_id=f"juneau_taxdeed:{pin}",
                    state="WI",
                    county="Juneau",
                    title=f"{municipality} - {desc[:75]} (Parcel #{pin})",
                    url=item["url"],
                    parcel_id=pin,
                    acreage=acres_dec,
                    min_bid=min_bid,
                    metadata=meta,
                )
            )

        soup = BeautifulSoup(raw_data["html"], "html.parser")
        page_text = " ".join(soup.get_text(" ", strip=True).split())
        for m in PARCEL_INLINE_RE.finditer(page_text):
            municipality = m.group(1).strip().title()
            pin = m.group(2).strip()
            if pin in seen_pins:
                continue
            seen_pins.add(pin)
            listings.append(
                NormalizedListing(
                    external_id=f"juneau_taxdeed:{pin}",
                    state="WI",
                    county="Juneau",
                    title=f"{municipality} - Sealed Bid Parcel #{pin}",
                    url=raw_data["page_url"],
                    parcel_id=pin,
                    metadata={
                        "source_platform": "Juneau County Sealed Bid Land Sale",
                        "tax_id": pin,
                        "municipality": municipality,
                    },
                )
            )

        return listings
