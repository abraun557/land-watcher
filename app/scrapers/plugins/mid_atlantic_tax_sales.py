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

_DC_ROW_RE = re.compile(
    r"^(\d{4}[A-Z]?)-\s*-(\d{4})\s+(?:(&IMP)\s+)?(.+?)\s+(\d+\s+[A-Z0-9\s.'/-]+?\b(?:NW|NE|SW|SE))\s+(?:[A-Z0-9-]+\s+)?([0-9][0-9,]*\.[0-9]{2})$"
)

_MD_HOWARD_ROW_RE = re.compile(
    r"\b(\d{2}-\d{6})\s+([A-Z0-9&.,'/-]+(?:\s+[A-Z0-9&.,'/-]+){0,6}?)\s+"
    r"((?:\d+[A-Z0-9-]*\s+)?[A-Z0-9][A-Z0-9\s.#/-]+?)\s+"
    r"\$([0-9,]+)\s+\$([0-9,]+\.[0-9]{2})\s+\$([0-9,]+)"
)

_DE_SUSSEX_PIN_RE = re.compile(r"TAX\s*PARCEL#?\s*([0-9]{3}-[0-9]{1,2}\.[0-9]{2}-[0-9]+(?:\.[0-9]+)?)", re.I)
_REALAUCTION_SUBDOMAIN_RE = re.compile(
    r"https://([a-z0-9-]+)\.(newjerseytaxsale|marylandtaxsale)\.com/?",
    re.I,
)


@register_scraper("mid_atlantic_tax_sales")
class MidAtlanticTaxSalesScraper(BaseScraper):
    """Direct parcel-level ingestion for DC OTR, Delaware CivilView (New Castle & Sussex), MD, NJ RealAuction, and WVSAO."""

    DC_INDEX_URL = "https://otr.cfo.dc.gov/page/real-property-tax-sale"
    DE_NEW_CASTLE_URL = "https://salesweb.civilview.com/Sales/SalesSearch?countyId=24"
    DE_SUSSEX_URL = "https://salesweb.civilview.com/Sales/SalesSearch?countyId=12"
    MD_HOWARD_URL = "https://taxsale.howardcountymd.gov/Public/Propertylist.aspx"
    REALAUCTION_NEWS_URL = "https://www.realauction.com/"
    WVSAO_URL = "https://www.wvsao.gov/CountyCollections/"

    def fetch(self) -> dict[str, Any]:
        dc_pdf_bytes: bytes | None = None
        dc_pdf_url = ""
        de_ncc_html = ""
        de_sussex_html = ""
        md_howard_html = ""
        ra_html = ""
        wvsao_html = ""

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

            # 2. Delaware New Castle (countyId=24) & Sussex (countyId=12) CivilView
            for attr_name, url in (("ncc", self.DE_NEW_CASTLE_URL), ("sussex", self.DE_SUSSEX_URL)):
                try:
                    dr = s.get(url)
                    if dr.status_code == 200:
                        if attr_name == "ncc":
                            de_ncc_html = dr.text
                        else:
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

            # 4. RealAuction active NJ & MD county/municipal portals
            try:
                rr = s.get(self.REALAUCTION_NEWS_URL)
                if rr.status_code == 200:
                    ra_html = rr.text
            except Exception:
                pass

            # 5. WV State Auditor County Collections landing
            try:
                wr = s.get(self.WVSAO_URL)
                if wr.status_code == 200:
                    wvsao_html = wr.text
            except Exception:
                pass

        return {
            "dc_pdf_url": dc_pdf_url or self.DC_INDEX_URL,
            "dc_pdf_bytes": dc_pdf_bytes,
            "de_ncc_html": de_ncc_html,
            "de_sussex_html": de_sussex_html,
            "md_howard_html": md_howard_html,
            "ra_html": ra_html,
            "wvsao_html": wvsao_html,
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

    def _parse_de_new_castle(self, html: str) -> list[NormalizedListing]:
        if not html:
            return []
        out: list[NormalizedListing] = []
        seen: set[str] = set()
        now = datetime.now(timezone.utc)
        soup = BeautifulSoup(html, "html.parser")

        # Table columns: ['', 'Status', 'Sale Date', 'Sheriff #', 'Attorney', 'Plaintiff', 'Parcel #', 'Defendant', 'Address']
        for tr in soup.select("table tr"):
            cells = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)) for td in tr.find_all("td")]
            if len(cells) < 9:
                continue
            _, status_txt, date_str, sheriff_id, attorney, plaintiff, parcel_no, defendant, addr = cells[:9]
            if not sheriff_id or sheriff_id in seen:
                continue
            if "cancel" in status_txt.lower() or "postpon" in status_txt.lower():
                continue
            seen.add(sheriff_id)

            date_clean = date_str.strip().split()[0]
            try:
                closing_at = datetime.strptime(date_clean, "%m/%d/%Y").replace(hour=14, minute=0, tzinfo=timezone.utc)
            except ValueError:
                closing_at = now + timedelta(days=30)
            if closing_at < now - timedelta(days=1):
                continue

            is_tax_monition = "NEW CASTLE COUNTY" in plaintiff.upper() or "TAX" in plaintiff.upper()
            sale_kind = "Monition Tax Sale" if is_tax_monition else "Sheriff Foreclosure"
            pin_clean = re.sub(r"[^A-Za-z0-9]", "", parcel_no or "") or None
            addr_clean = addr.lstrip("* ").strip()

            link = tr.find("a", href=True)
            item_url = urljoin(self.DE_NEW_CASTLE_URL, link["href"]) if link else self.DE_NEW_CASTLE_URL
            if not item_url.startswith(("http://", "https://")):
                item_url = self.DE_NEW_CASTLE_URL

            out.append(
                NormalizedListing(
                    external_id=f"de-ncc-{sheriff_id}",
                    title=f"New Castle County DE {sale_kind} (#{sheriff_id}) - {addr_clean[:58]}",
                    url=item_url,
                    state="DE",
                    county="New Castle",
                    parcel_id=pin_clean,
                    closing_at=closing_at,
                    metadata={
                        "platform": "mid_atlantic_tax_sales",
                        "subplatform": "de_ncc_civilview",
                        "sale_type": "monition_tax_sale" if is_tax_monition else "sheriff_sale",
                        "raw_parcel_no": parcel_no,
                        "attorney": attorney,
                        "plaintiff": plaintiff,
                        "defendant": defendant,
                        "address": addr_clean,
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
            m_pin = _DE_SUSSEX_PIN_RE.search(f"{defendant} {addr}")
            pin_clean = m_pin.group(1) if m_pin else None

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
                    parcel_id=pin_clean,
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

    def _parse_realauction_portals(self, html: str) -> list[NormalizedListing]:
        if not html:
            return []
        out: list[NormalizedListing] = []
        seen: set[str] = set()
        closing_at = datetime.now(timezone.utc) + timedelta(days=30)

        for m in _REALAUCTION_SUBDOMAIN_RE.finditer(html):
            sub, domain = m.group(1).lower(), m.group(2).lower()
            state = "NJ" if "newjersey" in domain else "MD"
            portal_url = f"https://{sub}.{domain}.com/"
            ext_id = f"ra-{state.lower()}-{sub}"
            if ext_id in seen:
                continue
            seen.add(ext_id)

            muni_title = sub.replace("-", " ").title()
            out.append(
                NormalizedListing(
                    external_id=ext_id,
                    title=f"{muni_title} {state} RealAuction Tax Lien Sale Portal",
                    url=portal_url,
                    state=state,
                    county=muni_title,
                    closing_at=closing_at,
                    metadata={
                        "platform": "mid_atlantic_tax_sales",
                        "subplatform": f"realauction_{state.lower()}",
                        "municipality": muni_title,
                        "portal_url": portal_url,
                    },
                )
            )
        return out

    def parse(self, raw_data: dict[str, Any]) -> list[NormalizedListing]:
        return (
            self._parse_dc(raw_data.get("dc_pdf_bytes"), raw_data.get("dc_pdf_url") or self.DC_INDEX_URL)
            + self._parse_de_new_castle(raw_data.get("de_ncc_html") or "")
            + self._parse_de_sussex(raw_data.get("de_sussex_html") or "")
            + self._parse_md_howard(raw_data.get("md_howard_html") or "")
            + self._parse_realauction_portals(raw_data.get("ra_html") or "")
        )
