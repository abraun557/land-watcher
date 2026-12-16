from __future__ import annotations

import hashlib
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

# DC OTR PDF row: "0067- -0808 KRIKSTEINE, HARRY 0 P ST NW 31,384.65"
_DC_ROW_RE = re.compile(
    r"^(\d{4}[A-Z]?)-\s*-(\d{4})\s+(?:(&IMP)\s+)?(.+?)\s+(\d+\s+[A-Z0-9\s.'/-]+?\b(?:NW|NE|SW|SE))\s+(?:[A-Z0-9-]+\s+)?([0-9][0-9,]*\.[0-9]{2})$"
)

# Howard County MD row: "15-034882 101 BOW GREEN TRUST 10286 DAYSTAR CT $299,900 $5,523.45 $119,960"
_MD_HOWARD_ROW_RE = re.compile(
    r"\b(\d{2}-\d{6})\s+([A-Z0-9&.,'/-]+(?:\s+[A-Z0-9&.,'/-]+){0,6}?)\s+"
    r"((?:\d+[A-Z0-9-]*\s+)?[A-Z0-9][A-Z0-9\s.#/-]+?)\s+"
    r"\$([0-9,]+)\s+\$([0-9,]+\.[0-9]{2})\s+\$([0-9,]+)"
)


@register_scraper("mid_atlantic_tax_sales")
class MidAtlanticTaxSalesScraper(BaseScraper):
    """Direct parcel-level ingestion for DC OTR, Delaware CivilView, and Maryland County Tax Sales."""

    DC_INDEX_URL = "https://otr.cfo.dc.gov/page/real-property-tax-sale"
    DE_SUSSEX_URL = "https://salesweb.civilview.com/Sales/SalesSearch?countyId=12"
    MD_HOWARD_URL = "https://taxsale.howardcountymd.gov/Public/Propertylist.aspx"

    def fetch(self) -> dict[str, Any]:
        dc_pdf_bytes: bytes | None = None
        dc_pdf_url = ""
        de_sussex_html = ""
        md_howard_html = ""

        with cffi_requests.Session(impersonate="chrome", timeout=25) as s:
            # 1. DC OTR latest Tax Lien Sale PDF
            try:
                r = s.get(self.DC_INDEX_URL)
                if r.status_code == 200:
                    soup = BeautifulSoup(r.text, "html.parser")
                    for a in soup.find_all("a", href=True):
                        href = urljoin(self.DC_INDEX_URL, a["href"])
                        txt = a.get_text(" ", strip=True).lower()
                        if href.lower().endswith(".pdf") and ("tax sale list" in txt or "tax%20sale%20list" in href.lower()):
                            dc_pdf_url = href
                            break
                    if not dc_pdf_url:
                        dc_pdf_url = "https://otr.cfo.dc.gov/sites/default/files/dc/sites/otr/page_content/attachments/2026%20Tax%20Sale%20list%208.18.2026.pdf"
                    pr = s.get(dc_pdf_url)
                    if pr.status_code == 200 and pr.content[:4] == b"%PDF":
                        dc_pdf_bytes = pr.content
            except Exception:
                pass

            # 2. Delaware Sussex County CivilView
            try:
                dr = s.get(self.DE_SUSSEX_URL)
                if dr.status_code == 200:
                    de_sussex_html = dr.text
            except Exception:
                pass

            # 3. Maryland Howard County Propertylist
            try:
                mr = s.get(self.MD_HOWARD_URL)
                if mr.status_code == 200:
                    md_howard_html = mr.text
            except Exception:
                pass

        return {
            "dc_pdf_url": dc_pdf_url or self.DC_INDEX_URL,
            "dc_pdf_bytes": dc_pdf_bytes,
            "de_sussex_html": de_sussex_html,
            "md_howard_html": md_howard_html,
        }

    def _parse_dc(self, pdf_bytes: bytes | None, pdf_url: str) -> list[NormalizedListing]:
        if not pdf_bytes:
            return []
        out: list[NormalizedListing] = []
        seen: set[str] = set()
        closing_at = datetime.now(timezone.utc) + timedelta(days=45)

        reader = PdfReader(io.BytesIO(pdf_bytes))
        for page in reader.pages:
            text = page.extract_text() or ""
            for raw_line in text.splitlines():
                line = re.sub(r"\s+", " ", raw_line).strip()
                m = _DC_ROW_RE.match(line)
                if not m:
                    continue
                sq, lot, imp_flag, owner, addr, tax_str = m.groups()
                ssl_compact = f"{sq}-{lot}"
                ssl_dcgis = f"{sq.ljust(4)}    {lot}"
                ext_id = f"dc-otr-{sq}-{lot}"
                if ext_id in seen:
                    continue
                seen.add(ext_id)

                min_bid = Decimal(tax_str.replace(",", ""))
                is_vacant = imp_flag is None
                label = "Vacant Land" if is_vacant else "Improved"

                out.append(
                    NormalizedListing(
                        external_id=ext_id,
                        title=f"DC OTR Tax Sale ({ssl_compact}, {label}) - {addr}, Washington DC",
                        url=pdf_url,
                        state="DC",
                        county="District of Columbia",
                        parcel_id=ssl_dcgis,
                        min_bid=min_bid,
                        closing_at=closing_at,
                        metadata={
                            "platform": "mid_atlantic_tax_sales",
                            "subplatform": "dc_otr",
                            "ssl": ssl_compact,
                            "ssl_dcgis": ssl_dcgis,
                            "improved": not is_vacant,
                            "owner": owner.strip(),
                            "address": f"{addr}, Washington, DC",
                        },
                    )
                )
        return out

    def _parse_de_sussex(self, html: str) -> list[NormalizedListing]:
        if not html:
            return []
        out: list[NormalizedListing] = []
        seen: set[str] = set()
        now = datetime.now(timezone.utc)
        soup = BeautifulSoup(html, "html.parser")

        for tr in soup.select("table tr"):
            cells = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)) for td in tr.find_all("td")]
            if len(cells) < 6:
                continue
            _, sheriff_id, date_str, plaintiff, defendant, addr = cells[:6]
            if not sheriff_id or sheriff_id in seen:
                continue
            seen.add(sheriff_id)

            try:
                closing_at = datetime.strptime(date_str.strip(), "%m/%d/%Y").replace(hour=15, minute=0, tzinfo=timezone.utc)
            except ValueError:
                closing_at = now + timedelta(days=30)
            if closing_at < now - timedelta(days=1):
                continue

            is_tax_monition = "DEPARTMENT OF FINANCE" in plaintiff.upper() or "TAX" in plaintiff.upper()
            sale_kind = "Monition Tax Sale" if is_tax_monition else "Sheriff Foreclosure"
            link = tr.find("a", href=True)
            item_url = urljoin(self.DE_SUSSEX_URL, link["href"]) if link else self.DE_SUSSEX_URL
            if not item_url.startswith(("http://", "https://")):
                item_url = self.DE_SUSSEX_URL

            out.append(
                NormalizedListing(
                    external_id=f"de-sussex-{sheriff_id}",
                    title=f"Sussex County DE {sale_kind} (#{sheriff_id}) - {addr[:62]}",
                    url=item_url,
                    state="DE",
                    county="Sussex",
                    closing_at=closing_at,
                    metadata={
                        "platform": "mid_atlantic_tax_sales",
                        "subplatform": "de_sussex_civilview",
                        "sale_type": "monition_tax_sale" if is_tax_monition else "sheriff_sale",
                        "plaintiff": plaintiff,
                        "defendant": defendant,
                        "address": addr,
                    },
                )
            )
        return out

    def _parse_md_howard(self, html: str) -> list[NormalizedListing]:
        if not html:
            return []
        out: list[NormalizedListing] = []
        seen: set[str] = set()
        closing_at = datetime.now(timezone.utc) + timedelta(days=45)
        soup = BeautifulSoup(html, "html.parser")
        flat_txt = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))

        for m in _MD_HOWARD_ROW_RE.finditer(flat_txt):
            acct_short, owner, addr, assessed_str, sale_str, hbp_str = m.groups()
            ext_id = f"md-howard-{acct_short}"
            if ext_id in seen:
                continue
            seen.add(ext_id)

            # Howard County MD iMAP ACCTID uses 2-digit county prefix "14" + 8-digit district/account
            imap_acctid = "14" + acct_short.replace("-", "")
            min_bid = Decimal(sale_str.replace(",", ""))

            out.append(
                NormalizedListing(
                    external_id=ext_id,
                    title=f"Howard County MD Tax Sale ({acct_short}) - {addr.strip()[:58]}",
                    url=self.MD_HOWARD_URL,
                    state="MD",
                    county="Howard",
                    parcel_id=imap_acctid,
                    min_bid=min_bid,
                    closing_at=closing_at,
                    metadata={
                        "platform": "mid_atlantic_tax_sales",
                        "subplatform": "md_howard_taxsale",
                        "howard_parcel_no": acct_short,
                        "assessed_value": f"${assessed_str}",
                        "high_bid_premium": f"${hbp_str}",
                        "owner": owner.strip(),
                        "address": f"{addr.strip()}, Howard County, MD",
                    },
                )
            )
        return out

    def parse(self, raw_data: dict[str, Any]) -> list[NormalizedListing]:
        return (
            self._parse_dc(raw_data.get("dc_pdf_bytes"), raw_data.get("dc_pdf_url") or self.DC_INDEX_URL)
            + self._parse_de_sussex(raw_data.get("de_sussex_html") or "")
            + self._parse_md_howard(raw_data.get("md_howard_html") or "")
        )
