from __future__ import annotations

import io
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from curl_cffi import requests as cffi_requests
from pypdf import PdfReader

from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

_SCHUYLKILL_ROW_RE = re.compile(
    r"^(\d{2}-\d{2}-\d{4}\.\d{3})\s+(.+?)\s+([0-9][0-9,]*\.[0-9]{2})\$$"
)
_MUNICIPALITY_RE = re.compile(
    r"^([A-Z][A-Za-z.\s'-]+?(?:Township|Borough|City))\s*$"
)
_BLAIR_PIN_RE = re.compile(r"\b(\d{2}\.\d{2}-\d{2}-\d{2,4}(?:\.\d{3})?)\b")
_MONEY_RE = re.compile(r"\$?\s*([0-9][0-9,]*\.[0-9]{2})\s*\$?")


@register_scraper("pa_tax_claim")
class PennsylvaniaTaxClaimScraper(BaseScraper):
    SCHUYLKILL_INDEX = "https://schuylkillcountytaxclaim.com/repository/"
    BLAIR_REPO_URL = "https://www.blaircountypa.gov/departments/tax-claim/repository-list-sales"

    def fetch(self) -> dict[str, Any]:
        schuylkill_pdf_bytes: bytes | None = None
        schuylkill_pdf_url = ""
        blair_html = ""

        with cffi_requests.Session(impersonate="chrome", timeout=25) as s:
            try:
                r = s.get(self.SCHUYLKILL_INDEX)
                if r.status_code == 200:
                    soup = BeautifulSoup(r.text, "html.parser")
                    for a in soup.find_all("a", href=True):
                        href = a["href"]
                        if "repository-as-of" in href.lower() and href.lower().endswith(".pdf"):
                            schuylkill_pdf_url = urljoin(self.SCHUYLKILL_INDEX, href)
                            break
                    if not schuylkill_pdf_url:
                        schuylkill_pdf_url = "https://schuylkillcountytaxclaim.com/wp-content/uploads/2026/07/Schuylkill-Repository-as-of-7-13-26.pdf"
                    pr = s.get(schuylkill_pdf_url)
                    if pr.status_code == 200 and pr.content[:4] == b"%PDF":
                        schuylkill_pdf_bytes = pr.content
            except Exception:
                pass

            try:
                br = s.get(self.BLAIR_REPO_URL)
                if br.status_code == 200:
                    blair_html = br.text
            except Exception:
                pass

        return {
            "schuylkill_pdf_url": schuylkill_pdf_url,
            "schuylkill_pdf_bytes": schuylkill_pdf_bytes,
            "blair_html": blair_html,
        }

    def _parse_schuylkill(self, pdf_bytes: bytes | None, pdf_url: str) -> list[NormalizedListing]:
        if not pdf_bytes:
            return []
        out: list[NormalizedListing] = []
        seen: set[str] = set()
        closing_at = datetime.now(timezone.utc) + timedelta(days=60)
        municipality = ""

        reader = PdfReader(io.BytesIO(pdf_bytes))
        for page in reader.pages:
            text = page.extract_text() or ""
            for raw_line in text.splitlines():
                line = re.sub(r"\s+", " ", raw_line).strip()
                if not line or line.startswith("PARCEL "):
                    continue

                m_muni = _MUNICIPALITY_RE.match(line)
                if m_muni and not re.search(r"\d", line):
                    municipality = m_muni.group(1).strip()
                    continue

                m_row = _SCHUYLKILL_ROW_RE.match(line)
                if not m_row:
                    continue

                pin, mid_txt, bid_str = m_row.groups()
                ext_id = f"pa-schuylkill-repo-{pin}"
                if ext_id in seen:
                    continue
                seen.add(ext_id)

                min_bid = Decimal(bid_str.replace(",", ""))
                loc_clean = mid_txt.strip()
                title_loc = f"{loc_clean}, {municipality}" if municipality else loc_clean

                out.append(
                    NormalizedListing(
                        external_id=ext_id,
                        title=f"Schuylkill County PA Repository ({pin}) - {title_loc[:60]}",
                        url=pdf_url,
                        state="PA",
                        county="Schuylkill",
                        parcel_id=pin,
                        min_bid=min_bid,
                        closing_at=closing_at,
                        metadata={
                            "platform": "pa_tax_claim",
                            "subplatform": "schuylkill_repository",
                            "sale_type": "repository_otc",
                            "municipality": municipality,
                            "address": title_loc,
                        },
                    )
                )
        return out

    def _parse_blair(self, html: str) -> list[NormalizedListing]:
        if not html:
            return []
        out: list[NormalizedListing] = []
        seen: set[str] = set()
        closing_at = datetime.now(timezone.utc) + timedelta(days=60)
        soup = BeautifulSoup(html, "html.parser")

        for tr in soup.select("table tr"):
            cells = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)) for td in tr.find_all(["td", "th"])]
            if len(cells) < 2:
                continue
            row_txt = " | ".join(cells)
            m_pin = _BLAIR_PIN_RE.search(row_txt)
            if not m_pin:
                continue
            pin = m_pin.group(1)
            ext_id = f"pa-blair-repo-{pin}"
            if ext_id in seen:
                continue
            seen.add(ext_id)

            m_bid = _MONEY_RE.search(row_txt)
            min_bid = Decimal(m_bid.group(1).replace(",", "")) if m_bid else None
            addr = next((c for c in cells if pin not in c and not _MONEY_RE.fullmatch(c) and len(c) > 3), pin)

            out.append(
                NormalizedListing(
                    external_id=ext_id,
                    title=f"Blair County PA Repository ({pin}) - {addr[:60]}",
                    url=self.BLAIR_REPO_URL,
                    state="PA",
                    county="Blair",
                    parcel_id=pin,
                    min_bid=min_bid,
                    closing_at=closing_at,
                    metadata={
                        "platform": "pa_tax_claim",
                        "subplatform": "blair_repository",
                        "sale_type": "repository_otc",
                        "address": addr,
                    },
                )
            )
        return out

    def parse(self, raw_data: dict[str, Any]) -> list[NormalizedListing]:
        return (
            self._parse_schuylkill(raw_data.get("schuylkill_pdf_bytes"), raw_data.get("schuylkill_pdf_url") or self.SCHUYLKILL_INDEX)
            + self._parse_blair(raw_data.get("blair_html") or "")
        )
