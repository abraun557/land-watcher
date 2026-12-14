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

# Kerigan Marketing Associates (KMA) WordPress REST API (/wp-json/kma/v1/taxdeeds)
KMA_PORTALS: list[dict[str, str]] = [
    {"county": "Dixie", "base_url": "https://dixieclerk.com"},
    {"county": "Franklin", "base_url": "https://www.franklinclerk.com"},
    {"county": "Glades", "base_url": "https://gladesclerk.com"},
    {"county": "Hardee", "base_url": "https://www.hardeeclerk.com"},
    {"county": "Jefferson", "base_url": "https://www.jeffersonclerk.com"},
    {"county": "Liberty", "base_url": "https://libertyclerk.com"},
    {"county": "Madison", "base_url": "https://www.madisonclerk.com"},
    {"county": "Taylor", "base_url": "https://www.taylorclerk.com"},
]

# Non-KMA Clerk of Court HTML/PDF portals
CLERK_PORTALS: list[dict[str, str]] = [
    {
        "county": "Baker",
        "url": "https://bakerclerk.com/taxdeeds/",
    },
    {
        "county": "Bradford",
        "url": "https://bradfordclerk.com/tax-deeds-and-foreclosure-sales/",
    },
    {
        "county": "Gulf",
        "url": "https://www.gulfclerk.com/courts/tax-deeds/",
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
    if not text:
        return None
    cleaned = str(text).replace("$", "").replace(",", "").strip()
    try:
        val = Decimal(cleaned)
        return val if val > 0 else None
    except Exception:
        m = _MONEY_RE.search(str(text))
        if not m:
            return None
        try:
            return Decimal(m.group(1).replace(",", ""))
        except Exception:
            return None


def _parse_sale_date(text: str) -> datetime | None:
    if not text:
        return None
    raw = str(text).strip()
    for fmt in (
        "%b %d, %Y %I:%M %p",
        "%B %d, %Y %I:%M %p",
        "%b %d, %Y",
        "%B %d, %Y",
        "%m/%d/%Y",
        "%m/%d/%y",
    ):
        try:
            dt = datetime.strptime(raw, fmt)
            if dt.hour == 0 and dt.minute == 0:
                dt = dt.replace(hour=16, minute=0)
            return dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    m = _DATE_RE.search(raw)
    if m:
        for fmt in ("%m/%d/%Y", "%m/%d/%y"):
            try:
                dt = datetime.strptime(m.group(1), fmt)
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
    def fetch(self) -> dict[str, Any]:
        kma_batches: list[dict[str, Any]] = []
        html_pages: list[dict[str, Any]] = []

        with cffi_requests.Session(impersonate="chrome", timeout=20) as s:
            for portal in KMA_PORTALS:
                county = portal["county"]
                base_url = portal["base_url"].rstrip("/")
                api_url = f"{base_url}/wp-json/kma/v1/taxdeeds"
                try:
                    resp = s.get(api_url)
                    if resp.status_code == 200:
                        items = resp.json()
                        if isinstance(items, list):
                            kma_batches.append({
                                "county": county,
                                "base_url": base_url,
                                "items": items,
                            })
                except Exception:
                    continue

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
                    if not any(k in (href.lower() + " " + label) for k in ("tax", "deed", "sale", "list", "auction", "notice")):
                        continue
                    if any(skip in (href.lower() + " " + label) for skip in ("surplus", "claim", "overbid", "policy", "form", "lands-available")):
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

                html_pages.append({
                    "county": county,
                    "url": page_url,
                    "html": html,
                    "pdfs": pdfs,
                })

        return {"kma": kma_batches, "html": html_pages}

    def _parse_kma_items(
        self, county: str, base_url: str, items: list[dict[str, Any]], today: datetime
    ) -> list[NormalizedListing]:
        out: list[NormalizedListing] = []
        for row in items:
            if not isinstance(row, dict):
                continue
            status = str(row.get("status") or "").strip().lower()
            if status and status not in ("scheduled", "active", "upcoming"):
                continue

            sale_dt = _parse_sale_date(str(row.get("sale_date") or ""))
            if not sale_dt or sale_dt.date() < today.date():
                continue

            case_no = str(row.get("case") or row.get("file") or row.get("title") or "").strip()
            cert_no = str(row.get("cert") or "").strip()
            if cert_no.lower() == "not listed":
                cert_no = ""
            parcel_id = re.sub(r"\s+", "", str(row.get("parcel") or "")).strip() or None
            ident = case_no or cert_no or parcel_id or str(row.get("ID") or "")
            if not ident:
                continue

            min_bid = _parse_money(str(row.get("opening_bid") or ""))
            notes = re.sub(r"\s+", " ", str(row.get("notes") or "")).strip() or None
            item_url = str(row.get("link") or "").strip() or f"{base_url}/"
            pa_link = str(row.get("property_appraiser_link") or "").strip() or None

            ext_seed = f"{county.lower()}:{ident}:{sale_dt.strftime('%Y%m%d')}"
            ext_id = f"fl-clerk-{hashlib.sha1(ext_seed.encode()).hexdigest()[:16]}"

            label_parts = [f"{county} County Tax Deed"]
            if case_no:
                label_parts.append(f"Case {case_no}")
            elif cert_no:
                label_parts.append(f"Cert {cert_no}")
            if parcel_id:
                label_parts.append(f"APN {parcel_id}")
            if notes:
                label_parts.append(notes[:55])

            out.append(
                NormalizedListing(
                    external_id=ext_id,
                    title=" - ".join(label_parts),
                    url=item_url,
                    state="FL",
                    county=county,
                    address=notes[:140] if notes else None,
                    parcel_id=parcel_id,
                    min_bid=min_bid,
                    closing_at=sale_dt,
                    metadata={
                        "platform": "fl_clerk_taxdeed",
                        "subplatform": "kma_rest",
                        "case_number": case_no or None,
                        "certificate_number": cert_no or None,
                        "sale_date": sale_dt.strftime("%m/%d/%Y"),
                        "property_appraiser_link": pa_link,
                    },
                )
            )
        return out

    def _parse_html_tables(
        self, county: str, source_url: str, soup: BeautifulSoup, today: datetime
    ) -> list[NormalizedListing]:
        out: list[NormalizedListing] = []
        for tr in soup.find_all("tr"):
            cells = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)) for td in tr.find_all(["td", "th"])]
            if len(cells) < 3:
                continue
            row_txt = " | ".join(cells)
            if re.search(r"\b(?:redeemed|sold|cancelled|canceled)\b", row_txt, re.I):
                continue
            sale_dt = _parse_sale_date(row_txt)
            if not sale_dt or sale_dt.date() < today.date():
                continue

            min_bid = _parse_money(row_txt)
            m_case = _CASE_RE.search(row_txt)
            m_cert = _CERT_RE.search(row_txt)
            parcel_id = _extract_parcel_id(row_txt)
            ident = (m_case.group(1).upper() if m_case else "") or (m_cert.group(1) if m_cert else "") or (parcel_id or "")
            if not ident:
                continue

            text_cells = [
                c for c in cells
                if not _DATE_RE.search(c) and not _MONEY_RE.search(c) and len(c) > 6
            ]
            addr = max(text_cells, key=len)[:120] if text_cells else None

            ext_seed = f"{county.lower()}:{ident}:{sale_dt.strftime('%Y%m%d')}"
            ext_id = f"fl-clerk-{hashlib.sha1(ext_seed.encode()).hexdigest()[:16]}"

            out.append(
                NormalizedListing(
                    external_id=ext_id,
                    title=f"{county} County Tax Deed ({ident})" + (f" - {addr[:50]}" if addr else ""),
                    url=source_url,
                    state="FL",
                    county=county,
                    address=addr,
                    parcel_id=parcel_id,
                    min_bid=min_bid,
                    closing_at=sale_dt,
                    metadata={
                        "platform": "fl_clerk_taxdeed",
                        "case_number": m_case.group(1).upper() if m_case else None,
                        "certificate_number": m_cert.group(1) if m_cert else None,
                        "sale_date": sale_dt.strftime("%m/%d/%Y"),
                    },
                )
            )
        return out

    def _parse_text_blocks(
        self, county: str, source_url: str, text: str, today: datetime
    ) -> list[NormalizedListing]:
        out: list[NormalizedListing] = []
        flat = re.sub(r"\s+", " ", text or "")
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

    def parse(self, raw_data: dict[str, Any]) -> list[NormalizedListing]:
        today = datetime.now(timezone.utc)
        listings: list[NormalizedListing] = []
        seen_ids: set[str] = set()

        for batch_info in raw_data.get("kma") or []:
            for item in self._parse_kma_items(
                batch_info["county"],
                batch_info["base_url"],
                batch_info["items"],
                today,
            ):
                if item.external_id not in seen_ids:
                    seen_ids.add(item.external_id)
                    listings.append(item)

        for page in raw_data.get("html") or []:
            county = page["county"]
            page_url = page["url"]
            soup = BeautifulSoup(page["html"], "html.parser")

            batch = self._parse_html_tables(county, page_url, soup, today)
            if not batch:
                full_txt = soup.get_text(" ", strip=True)
                batch = self._parse_text_blocks(county, page_url, full_txt, today)

            for pdf_url, pdf_txt in page.get("pdfs") or []:
                batch.extend(self._parse_text_blocks(county, pdf_url, pdf_txt, today))

            for item in batch:
                if item.external_id not in seen_ids:
                    seen_ids.add(item.external_id)
                    listings.append(item)

        return listings
