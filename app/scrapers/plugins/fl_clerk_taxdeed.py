from __future__ import annotations

import hashlib
import io
import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from curl_cffi import requests as cffi_requests

from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

CLERK_PORTALS: list[dict[str, str]] = [
    {
        "county": "Gulf",
        "url": "https://www.gulfclerk.com/courts/tax-deeds/",
    },
    {
        "county": "Dixie",
        "url": "https://dixieclerk.com/departments-services/court-services/tax-deed-sales/",
    },
    {
        "county": "Franklin",
        "url": "https://www.franklinclerk.com/courts/tax-deeds/",
    },
    {
        "county": "Bradford",
        "url": "https://bradfordclerk.com/tax-deeds-and-foreclosure-sales/",
    },
    {
        "county": "Union",
        "url": "https://www.unionclerk.com/tax-deeds",
    },
]

_MONEY_RE = re.compile(r"\$\s*([0-9][0-9,]*(?:\.[0-9]{2})?)")
_DATE_RE = re.compile(r"\b(\d{1,2}/\d{1,2}/\d{2,4})\b")
_CERT_RE = re.compile(r"Cert(?:ificate)?\s*(?:No\.?|#)?\s*:?\s*([0-9]{2,4}[-/][0-9]{1,6})", re.I)
_CASE_RE = re.compile(r"\b(20\d{2}-T[DX]-\d+|\d{2}-T[DX]-\d+|T[DX]#?\d{2,4}-\d+)\b", re.I)
_LABELED_PARCEL_RE = re.compile(
    r"Parcel\s*(?:ID|No\.?|#)?\s*:?\s*([0-9A-Z]{2,6}-[0-9A-Z]{2,6}(?:-[0-9A-Z.]{2,10}){0,5})",
    re.I,
)
_MULTI_PARCEL_RE = re.compile(
    r"\b([0-9A-Z]{2,6}-[0-9A-Z]{2,6}-[0-9A-Z]{2,6}(?:-[0-9A-Z.]{2,10}){1,4})\b"
)


def _parse_money(text: str) -> Decimal | None:
    m = _MONEY_RE.search(text or "")
    if not m:
        return None
    try:
        return Decimal(m.group(1).replace(",", ""))
    except Exception:
        return None


def _parse_sale_date(text: str) -> datetime | None:
    m = _DATE_RE.search(text or "")
    if not m:
        return None
    raw = m.group(1)
    for fmt in ("%m/%d/%Y", "%m/%d/%y"):
        try:
            dt = datetime.strptime(raw, fmt)
            return dt.replace(hour=16, minute=0, tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _extract_parcel_id(text: str) -> str | None:
    m = _LABELED_PARCEL_RE.search(text or "")
    if m:
        return m.group(1).strip()
    m2 = _MULTI_PARCEL_RE.search(text or "")
    return m2.group(1).strip() if m2 else None


def _extract_pdf_text(pdf_bytes: bytes) -> str:
    try:
        from pypdf import PdfReader  # type: ignore

        reader = PdfReader(io.BytesIO(pdf_bytes))
        return "\n".join(page.extract_text() or "" for page in reader.pages)
    except Exception:
        pass
    try:
        import pdfplumber  # type: ignore

        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            return "\n".join(page.extract_text() or "" for page in pdf.pages)
    except Exception:
        return ""


@register_scraper("fl_clerk_taxdeed")
class FloridaClerkTaxDeedScraper(BaseScraper):
    def fetch(self) -> list[dict[str, Any]]:
        pages: list[dict[str, Any]] = []
        with cffi_requests.Session(impersonate="chrome", timeout=20) as s:
            for portal in CLERK_PORTALS:
                county = portal["county"]
                page_url = portal["url"]
                try:
                    resp = s.get(page_url)
                    if resp.status_code != 200:
                        continue
                except Exception:
                    continue

                html = resp.text
                soup = BeautifulSoup(html, "html.parser")
                pdfs: list[tuple[str, str]] = []
                for a in soup.find_all("a", href=True):
                    href = a["href"].strip()
                    label = a.get_text(" ", strip=True).lower()
                    if ".pdf" not in href.lower():
                        continue
                    if not any(k in (href.lower() + " " + label) for k in ("tax", "deed", "sale", "list", "auction", "notice", "lands")):
                        continue
                    if any(skip in (href.lower() + " " + label) for skip in ("surplus", "claim", "overbid", "policy", "form")):
                        continue
                    pdf_url = urljoin(page_url, href)
                    try:
                        pr = s.get(pdf_url)
                        if pr.status_code == 200 and pr.content[:4] == b"%PDF":
                            pdf_txt = _extract_pdf_text(pr.content)
                            if pdf_txt:
                                pdfs.append((pdf_url, pdf_txt))
                    except Exception:
                        continue

                pages.append({
                    "county": county,
                    "url": page_url,
                    "html": html,
                    "pdfs": pdfs,
                })
        return pages

    def _parse_text_blocks(
        self, county: str, source_url: str, text: str, today: datetime
    ) -> list[NormalizedListing]:
        out: list[NormalizedListing] = []
        # Normalize whitespace so "Status\nscheduled\nSale Date\n12/15/2026" becomes single-line searchable
        flat = re.sub(r"\s+", " ", text or "")
        # Split on "Status <word>" (Dixie) if present, else on "Sale Date <date>" (Gulf / PDFs)
        if re.search(r"\bStatus\s+(?:scheduled|redeemed|sold|cancelled|canceled)\b", flat, re.I):
            chunks = re.split(
                r"(?=\bStatus\s+(?:scheduled|redeemed|sold|cancelled|canceled)\b)",
                flat,
                flags=re.I,
            )
        else:
            chunks = re.split(
                r"(?=\bSale Date\s*:?\s*\d{1,2}/\d{1,2}/\d{2,4})",
                flat,
                flags=re.I,
            )

        for chunk in chunks:
            if len(chunk.strip()) < 25:
                continue
            if re.search(r"\bStatus\s+(?:redeemed|sold|cancelled|canceled)\b", chunk, re.I):
                continue
            sale_dt = _parse_sale_date(chunk)
            if not sale_dt or sale_dt.date() < today.date():
                continue

            min_bid = _parse_money(chunk)
            m_case = _CASE_RE.search(chunk)
            m_cert = _CERT_RE.search(chunk)
            parcel_id = _extract_parcel_id(chunk)

            case_no = m_case.group(1).upper() if m_case else ""
            cert_no = m_cert.group(1) if m_cert else ""
            ident = case_no or cert_no or parcel_id
            if not ident:
                continue

            loc_match = re.search(
                r"(?:Location|Property Address|Address)\s*:?\s*(.+?)(?=\s*(?:\$|Sale Date|Certificate|Cert|Case|Parcel|Opening|Est\.|Status|View on|$))",
                chunk,
                re.I,
            )
            addr = loc_match.group(1).strip(" .,-") if loc_match else None

            ext_seed = f"{county.lower()}:{ident}:{sale_dt.strftime('%Y%m%d')}"
            ext_id = f"fl-clerk-{hashlib.sha1(ext_seed.encode()).hexdigest()[:16]}"

            label_parts = [f"{county} County Tax Deed"]
            if case_no:
                label_parts.append(f"Case {case_no}")
            elif cert_no:
                label_parts.append(f"Cert {cert_no}")
            if parcel_id:
                label_parts.append(f"APN {parcel_id}")
            if addr:
                label_parts.append(addr[:50])

            out.append(
                NormalizedListing(
                    external_id=ext_id,
                    title=" - ".join(label_parts),
                    url=source_url,
                    state="FL",
                    county=county,
                    address=addr,
                    parcel_id=parcel_id,
                    min_bid=min_bid,
                    closing_at=sale_dt,
                    metadata={
                        "platform": "fl_clerk_taxdeed",
                        "case_number": case_no or None,
                        "certificate_number": cert_no or None,
                        "sale_date": sale_dt.strftime("%m/%d/%Y"),
                    },
                )
            )
        return out

    def parse(self, raw_data: list[dict[str, Any]]) -> list[NormalizedListing]:
        today = datetime.now(timezone.utc)
        listings: list[NormalizedListing] = []
        seen_ids: set[str] = set()

        for page in raw_data:
            county = page["county"]
            page_url = page["url"]
            soup = BeautifulSoup(page["html"], "html.parser")
            full_txt = soup.get_text(" ", strip=True)
            batch = self._parse_text_blocks(county, page_url, full_txt, today)

            for pdf_url, pdf_txt in page.get("pdfs") or []:
                batch.extend(self._parse_text_blocks(county, pdf_url, pdf_txt, today))

            for item in batch:
                if item.external_id not in seen_ids:
                    seen_ids.add(item.external_id)
                    listings.append(item)

        return listings
