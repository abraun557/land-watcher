from decimal import Decimal, InvalidOperation
import io
import re
from typing import Any
from urllib.parse import urljoin

from bs4 import BeautifulSoup
import httpx
from pypdf import PdfReader

from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

HEADERS = {"User-Agent": "Mozilla/5.0"}

NEWS_URLS = [
    "https://ashlandcountywi.gov/index.asp?SEC=7FC53493-5C7B-42A9-8ADC-4A908208F33D&DE=D55D4A80-5966-45DB-A89E-12D3A5739D49",
    "https://ashlandcountywi.gov/index.asp?SEC=7FC53493-5C7B-42A9-8ADC-4A908208F33D&DE=0DF2357A-3165-4F63-B9B4-14BD68AA903F",
    "https://ashlandcountywi.gov/index.asp?SEC=7FC53493-5C7B-42A9-8ADC-4A908208F33D",
]

FALLBACK_PDF_URLS = [
    "https://ashlandcountywi.gov/uploads/dm/7589/2025_Foreclosure_Sale_Price_List_22326.pdf",
    "https://ashlandcountywi.gov/vertical/sites/%7B215E4EAC-21AA-4D0B-8377-85A847C0D0ED%7D/uploads/2025_Foreclosure_Sale_Price_List_11-19-25.pdf",
]

TAX_ID_RE = re.compile(r"^(\d{3}-\d{5}-\d{4})\s+(.*)$")
TAIL_RE = re.compile(
    r"^(?P<muni>.+?)\s+(?P<year>(?:19|20)\d{2})\s+(?P<acres>\d+(?:\.\d+)?)\s+(?P<price>[\d,]+\.\d{2}\$|To be listed with\s+.+?)(?:\s+(?P<accepted>Y))?$",
    re.DOTALL,
)


def _parse_money(val: str | None) -> Decimal | None:
    if not val:
        return None
    cleaned = val.replace("$", "").replace(",", "").strip()
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


def _parse_decimal(val: str | None) -> Decimal | None:
    if not val:
        return None
    try:
        return Decimal(val.strip())
    except InvalidOperation:
        return None


def _discover_pdf_url(client: httpx.Client, fallback_url: str) -> str:
    candidates: list[str] = []
    for page_url in NEWS_URLS:
        try:
            r = client.get(page_url, timeout=20)
            if r.status_code != 200:
                continue
            soup = BeautifulSoup(r.text, "html.parser")
            for a in soup.find_all("a", href=True):
                href = urljoin(str(r.url), a["href"].strip())
                label = " ".join(a.get_text(" ", strip=True).split()).lower()
                if ".pdf" in href.lower() and (
                    "foreclosure" in href.lower()
                    or "price_list" in href.lower()
                    or "foreclosure" in label
                    or "price list" in label
                ):
                    if href not in candidates:
                        candidates.append(href)
        except Exception:
            continue

    for url in candidates + [fallback_url] + FALLBACK_PDF_URLS:
        try:
            head = client.head(url, timeout=15)
            if head.status_code == 200:
                return url
        except Exception:
            continue

    return fallback_url


def parse_ashland_pdf_bytes(pdf_bytes: bytes, source_url: str) -> list[NormalizedListing]:
    reader = PdfReader(io.BytesIO(pdf_bytes))
    lines: list[str] = []
    skip_prefixes = (
        "Updated ",
        "Tax ID",
        "Abbreviated",
        "Description Municipality",
        "Year of",
        "Tax Deed Acres",
        "Appraised Value/",
        "Listing Price",
        "Accepted",
        "Offer",
        "County Foreclosure Sale List",
    )
    for page in reader.pages:
        raw = page.extract_text() or ""
        for ln in raw.splitlines():
            s = " ".join(ln.split())
            if not s or any(s.startswith(p) for p in skip_prefixes):
                continue
            lines.append(s)

    records: list[tuple[str, str]] = []
    cur_id: str | None = None
    cur_buf: list[str] = []

    for line in lines:
        m = TAX_ID_RE.match(line)
        if m:
            if cur_id is not None:
                records.append((cur_id, " ".join(cur_buf).strip()))
            cur_id = m.group(1)
            cur_buf = [m.group(2).strip()]
        elif cur_id is not None:
            cur_buf.append(line)

    if cur_id is not None:
        records.append((cur_id, " ".join(cur_buf).strip()))

    listings: list[NormalizedListing] = []
    for tax_id, body in records:
        tm = TAIL_RE.match(body)
        if tm:
            desc = body[: tm.start()].strip()
            muni = " ".join(tm.group("muni").split())
            deed_year = tm.group("year")
            acres = _parse_decimal(tm.group("acres"))
            raw_price = tm.group("price").strip()
            min_bid = _parse_money(raw_price)
            accepted = tm.group("accepted") == "Y"
        else:
            desc = body
            muni = ""
            deed_year = ""
            acres = None
            raw_price = ""
            min_bid = None
            accepted = False

        status = "sold" if accepted else "active"
        acres_str = f"{acres:g} ac" if acres is not None else "N/A"
        price_str = f"${min_bid:,.2f}" if min_bid is not None else raw_price
        title_parts = [p for p in (muni, desc, acres_str, f"Tax ID {tax_id}") if p]
        if accepted:
            title_parts.append("[SOLD / OFFER ACCEPTED]")
        title = " | ".join(title_parts)

        listings.append(
            NormalizedListing(
                external_id=f"ashland_pdf:{tax_id}",
                state="WI",
                county="Ashland",
                title=title[:180],
                url=source_url,
                parcel_id=tax_id,
                acreage=acres,
                min_bid=min_bid,
                metadata={
                    "source_platform": "Ashland County Foreclosure Sale Price List PDF",
                    "catalog_url": source_url,
                    "tax_id": tax_id,
                    "legal_description": desc,
                    "municipality": muni,
                    "tax_deed_year": deed_year,
                    "acres": float(acres) if acres is not None else None,
                    "acres_display": acres_str,
                    "min_bid": float(min_bid) if min_bid is not None else None,
                    "bid_display": price_str,
                    "accepted_offer": accepted,
                    "status": status,
                },
            )
        )

    return listings


@register_scraper("wi_ashland_pdf")
class WiAshlandPdfScraper(BaseScraper):
    def __init__(self, base_url: str = FALLBACK_PDF_URLS[0]):
        super().__init__(base_url)

    def fetch(self) -> tuple[str, bytes]:
        pdf_url = _discover_pdf_url(self.client, self.base_url)
        resp = self.client.get(pdf_url, timeout=30)
        resp.raise_for_status()
        return pdf_url, resp.content

    def parse(self, raw_data: Any) -> list[NormalizedListing]:
        pdf_url, pdf_bytes = raw_data
        return parse_ashland_pdf_bytes(pdf_bytes, pdf_url)
