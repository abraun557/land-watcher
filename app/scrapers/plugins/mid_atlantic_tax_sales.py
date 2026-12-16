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

_DC_ROW_RE = re.compile(
    r"^(\d{4}[A-Z]?)-\s*-(\d{4})\s+(?:(&IMP)\s+)?(.+?)\s+(\d+\s+[A-Z0-9\s.'/-]+?\b(?:NW|NE|SW|SE))\s+(?:[A-Z0-9-]+\s+)?([0-9][0-9,]*\.[0-9]{2})$"
)

_MD_HOWARD_ROW_RE = re.compile(
    r"\b(\d{2}-\d{6})\s+([A-Z0-9&.,'/-]+(?:\s+[A-Z0-9&.,'/-]+){0,6}?)\s+"
    r"((?:\d+[A-Z0-9-]*\s+)?[A-Z0-9][A-Z0-9\s.#/-]+?)\s+"
    r"\$([0-9,]+)\s+\$([0-9,]+\.[0-9]{2})\s+\$([0-9,]+)"
)

_DE_SUSSEX_PIN_RE = re.compile(r"TAX\s*PARCEL#?\s*([0-9]{3}-[0-9]{1,2}\.[0-9]{2}-[0-9]+(?:\.[0-9]+)?)", re.I)

CIVILVIEW_COUNTIES: list[tuple[str, str, int]] = [
    ("DE", "Kent", 4),
    ("DE", "Sussex", 12),
    ("DE", "New Castle", 24),
    ("NJ", "Camden", 1),
    ("NJ", "Essex", 2),
    ("NJ", "Burlington", 3),
    ("NJ", "Cumberland", 6),
    ("NJ", "Bergen", 7),
    ("NJ", "Monmouth", 8),
    ("NJ", "Morris", 9),
    ("NJ", "Hudson", 10),
    ("NJ", "Union", 15),
    ("NJ", "Passaic", 17),
    ("NJ", "Gloucester", 19),
    ("NJ", "Salem", 20),
    ("NJ", "Atlantic", 25),
    ("NJ", "Hunterdon", 32),
    ("NJ", "Cape May", 52),
    ("NJ", "Middlesex", 73),
    ("NJ", "Ocean", 85),
    ("PA", "Montgomery", 23),
    ("PA", "Lehigh", 51),
    ("PA", "Philadelphia", 60),
]

WV_SAMPLE_COUNTIES = ["KANAWHA", "BERKELEY", "CABELL", "WOOD", "MONONGALIA", "HARRISON", "RALEIGH", "MERCER", "PUTNAM", "JEFFERSON"]


@register_scraper("mid_atlantic_tax_sales")
class MidAtlanticTaxSalesScraper(BaseScraper):
    """Direct parcel-level ingestion across DC OTR, DE & NJ CivilView counties, MD Howard County, WVSAO, and VT municipal tax sales."""

    DC_INDEX_URL = "https://otr.cfo.dc.gov/page/real-property-tax-sale"
    CIVILVIEW_BASE = "https://salesweb.civilview.com/Sales/SalesSearch?countyId="
    MD_HOWARD_URL = "https://taxsale.howardcountymd.gov/Public/Propertylist.aspx"
    WVSAO_URL = "https://www.wvsao.gov/CountyCollections/"
    VT_NEWPORT_PDF = "https://www.newportvermont.org/wp-content/uploads/2026/12/NOTICE-OF-TAX-SALE-12012026.pdf"

    def fetch(self) -> dict[str, Any]:
        dc_pdf_bytes: bytes | None = None
        dc_pdf_url = ""
        cv_pages: list[tuple[str, str, int, str]] = []
        md_howard_html = ""
        wv_pages: list[tuple[str, str]] = []
        vt_pdf_bytes: bytes | None = None

        with cffi_requests.Session(impersonate="chrome", timeout=20) as s:
            # 1. DC OTR Tax Lien Sale PDF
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

            # 2. All 20 DE & NJ CivilView County Sale Tables
            for st, county, cid in CIVILVIEW_COUNTIES:
                try:
                    dr = s.get(f"{self.CIVILVIEW_BASE}{cid}")
                    if dr.status_code == 200:
                        cv_pages.append((st, county, cid, dr.text))
                except Exception:
                    pass

            # 3. Maryland Howard County Propertylist
            try:
                mr = s.get(self.MD_HOWARD_URL)
                if mr.status_code == 200:
                    md_howard_html = mr.text
            except Exception:
                pass

            # 4. WV State Auditor Certified-to-State Inquiry across top WV counties
            try:
                w0 = s.get(self.WVSAO_URL)
                if w0.status_code == 200:
                    s0 = BeautifulSoup(w0.text, "html.parser")
                    hidden = {inp.get("name"): inp.get("value", "") for inp in s0.find_all("input", type="hidden") if inp.get("name")}
                    year_sel = s0.find("select", {"name": "ctl00$FixedWidthContent$YearDD"})
                    year_val = ""
                    if year_sel:
                        for opt in year_sel.find_all("option"):
                            val = (opt.get("value") or "").strip()
                            if val and "choose" not in val.lower():
                                year_val = val
                                break
                    if year_val:
                        for wv_c in WV_SAMPLE_COUNTIES:
                            try:
                                wr = s.post(
                                    self.WVSAO_URL,
                                    data={
                                        **hidden,
                                        "ctl00$FixedWidthContent$YearDD": year_val,
                                        "ctl00$FixedWidthContent$CountyDD": wv_c,
                                        "ctl00$FixedWidthContent$CertTB": "",
                                        "ctl00$FixedWidthContent$StatusDD": "CERTIFIED",
                                        "ctl00$FixedWidthContent$SearchBTN": "Search",
                                    },
                                )
                                if wr.status_code == 200:
                                    wv_pages.append((wv_c, wr.text))
                            except Exception:
                                pass
            except Exception:
                pass

            # 5. Vermont Municipal Tax Sale Warrant PDF (City of Newport Dec 2026)
            try:
                vr = s.get(self.VT_NEWPORT_PDF)
                if vr.status_code == 200 and vr.content[:4] == b"%PDF":
                    vt_pdf_bytes = vr.content
            except Exception:
                pass

            # 6. New York State Tax Foreclosure Real Estate Auctions
            ny_html = ""
            try:
                nyr = s.get("https://www.nysauctions.com/auctions/real-estate/")
                if nyr.status_code == 200:
                    ny_html = nyr.text
            except Exception:
                pass

        return {
            "dc_pdf_url": dc_pdf_url or self.DC_INDEX_URL,
            "ny_html": ny_html,
            "dc_pdf_bytes": dc_pdf_bytes,
            "cv_pages": cv_pages,
            "md_howard_html": md_howard_html,
            "wv_pages": wv_pages,
            "vt_pdf_bytes": vt_pdf_bytes,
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

    def _parse_civilview_pages(self, cv_pages: list[tuple[str, str, int, str]]) -> list[NormalizedListing]:
        out: list[NormalizedListing] = []
        seen: set[str] = set()
        now = datetime.now(timezone.utc)

        for state, county, cid, html in cv_pages:
            base_url = f"{self.CIVILVIEW_BASE}{cid}"
            soup = BeautifulSoup(html, "html.parser")
            headers: list[str] = []
            for tr in soup.select("table tr"):
                ths = [re.sub(r"\s+", " ", th.get_text(" ", strip=True)).lower() for th in tr.find_all("th")]
                if ths and any("sheriff" in h or "sale" in h or "address" in h for h in ths):
                    headers = ths
                    continue
                cells = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)) for td in tr.find_all("td")]
                if len(cells) < 5:
                    continue

                row_map = {headers[i]: cells[i] for i in range(min(len(headers), len(cells))) if headers[i]} if headers else {}
                status_txt = row_map.get("status", "")
                if "cancel" in status_txt.lower() or "postpon" in status_txt.lower() or "stay" in status_txt.lower():
                    continue

                sheriff_id = row_map.get("sheriff #") or row_map.get("sheriff number") or (cells[1] if len(cells) > 1 else "")
                if not sheriff_id:
                    continue
                ext_id = f"cv-{state.lower()}-{cid}-{sheriff_id}"
                if ext_id in seen:
                    continue
                seen.add(ext_id)

                date_str = (row_map.get("sale date") or row_map.get("sales date") or (cells[2] if len(cells) > 2 else "")).split()[0]
                try:
                    closing_at = datetime.strptime(date_str, "%m/%d/%Y").replace(hour=15, minute=0, tzinfo=timezone.utc)
                except ValueError:
                    closing_at = now + timedelta(days=30)
                if closing_at < now - timedelta(days=1):
                    continue

                plaintiff = row_map.get("plaintiff") or (cells[3] if len(cells) > 3 else "")
                defendant = row_map.get("defendant") or (cells[4] if len(cells) > 4 else "")
                addr = (row_map.get("address") or cells[-1]).lstrip("* ").strip()
                raw_parcel = row_map.get("parcel #") or row_map.get("parcel") or ""

                is_tax = any(k in plaintiff.upper() for k in ("COUNTY", "DEPARTMENT OF FINANCE", "CITY OF", "TOWNSHIP OF", "BOROUGH OF", "TAX"))
                sale_kind = "Tax / Monition Sale" if is_tax else "Sheriff Sale"

                pin_clean: str | None = None
                if raw_parcel:
                    pin_clean = re.sub(r"[^A-Za-z0-9.-]", "", raw_parcel).strip() or None
                if not pin_clean:
                    m_pin = _DE_SUSSEX_PIN_RE.search(f"{defendant} {addr}")
                    if m_pin:
                        pin_clean = m_pin.group(1)

                link = tr.find("a", href=True)
                item_url = urljoin(base_url, link["href"]) if link else base_url
                if not item_url.startswith(("http://", "https://")):
                    item_url = base_url

                out.append(
                    NormalizedListing(
                        external_id=ext_id,
                        title=f"{county} County {state} {sale_kind} (#{sheriff_id}) - {addr[:58]}",
                        url=item_url,
                        state=state,
                        county=county,
                        parcel_id=pin_clean,
                        closing_at=closing_at,
                        metadata={
                            "platform": "mid_atlantic_tax_sales",
                            "subplatform": f"civilview_{state.lower()}",
                            "sale_type": "tax_sale" if is_tax else "sheriff_sale",
                            "raw_parcel_no": raw_parcel,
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

    def _parse_wv(self, wv_pages: list[tuple[str, str]]) -> list[NormalizedListing]:
        out: list[NormalizedListing] = []
        seen: set[str] = set()
        closing_at = datetime.now(timezone.utc) + timedelta(days=60)

        for county_upper, html in wv_pages:
            county_title = county_upper.title()
            soup = BeautifulSoup(html, "html.parser")
            for tbl in soup.select("table"):
                headers = [re.sub(r"\s+", " ", th.get_text(" ", strip=True)).lower() for th in tbl.find_all("th")]
                if not headers or not any("cert" in h or "parcel" in h or "map" in h for h in headers):
                    continue
                for tr in tbl.select("tr"):
                    cells = [re.sub(r"\s+", " ", td.get_text(" ", strip=True)) for td in tr.find_all("td")]
                    if len(cells) < 4:
                        continue
                    row_map = {headers[i]: cells[i] for i in range(min(len(headers), len(cells)))}
                    cert = row_map.get("certificate number") or row_map.get("cert") or cells[0]
                    if not cert or "certificate" in cert.lower():
                        continue
                    ext_id = f"wv-sao-{county_upper.lower()}-{cert}"
                    if ext_id in seen:
                        continue
                    seen.add(ext_id)

                    dist = row_map.get("district", "")
                    mp = row_map.get("map", "")
                    pcl = row_map.get("parcel", "")
                    desc = row_map.get("description") or cells[-1]
                    pin = "-".join(p for p in (dist, mp, pcl) if p) or None

                    out.append(
                        NormalizedListing(
                            external_id=ext_id,
                            title=f"{county_title} County WV State Auditor Certified Parcel ({cert}) - {desc[:55]}",
                            url=self.WVSAO_URL,
                            state="WV",
                            county=county_title,
                            parcel_id=pin,
                            closing_at=closing_at,
                            metadata={
                                "platform": "mid_atlantic_tax_sales",
                                "subplatform": "wvsao_certified",
                                "certificate": cert,
                                "district": dist,
                                "map": mp,
                                "parcel": pcl,
                                "description": desc,
                            },
                        )
                    )
        return out

    def _parse_vt_newport(self, pdf_bytes: bytes | None) -> list[NormalizedListing]:
        if not pdf_bytes:
            return []
        out: list[NormalizedListing] = []
        seen: set[str] = set()
        closing_at = datetime(2027, 1, 28, 15, 0, tzinfo=timezone.utc)
        reader = PdfReader(io.BytesIO(pdf_bytes))
        full_txt = "\n".join(p.extract_text() or "" for p in reader.pages)

        # Match street addresses & SPAN numbers in Newport VT Combined Notice of Tax Sale
        for m in re.finditer(r"(\d{1,5}\s+[A-Z0-9\s.'-]+?(?:STREET|ST|ROAD|RD|AVENUE|AVE|DRIVE|DR|LANE|LN|COURT|CT|WAY))\s*,?\s*NEWPORT", full_txt, re.I):
            addr = re.sub(r"\s+", " ", m.group(1)).strip().title()
            ext_id = f"vt-newport-{re.sub(r'[^a-z0-9]+', '-', addr.lower())}"
            if ext_id in seen:
                continue
            seen.add(ext_id)
            out.append(
                NormalizedListing(
                    external_id=ext_id,
                    title=f"Newport VT Municipal Tax Sale - {addr}, Newport, VT",
                    url=self.VT_NEWPORT_PDF,
                    state="VT",
                    county="Orleans",
                    closing_at=closing_at,
                    metadata={
                        "platform": "mid_atlantic_tax_sales",
                        "subplatform": "vt_municipal_warrant",
                        "town": "Newport",
                        "address": f"{addr}, Newport, VT 05855",
                    },
                )
            )
        return out

    def parse(self, raw_data: dict[str, Any]) -> list[NormalizedListing]:
        return (
            self._parse_dc(raw_data.get("dc_pdf_bytes"), raw_data.get("dc_pdf_url") or self.DC_INDEX_URL)
            + self._parse_civilview_pages(raw_data.get("cv_pages") or [])
            + self._parse_md_howard(raw_data.get("md_howard_html") or "")
            + self._parse_wv(raw_data.get("wv_pages") or [])
            + self._parse_vt_newport(raw_data.get("vt_pdf_bytes"))
            + self._parse_ny_auctions(raw_data.get("ny_html") or "")
        )

    def _parse_ny_auctions(self, html: str) -> list[NormalizedListing]:
        if not html:
            return []
        out: list[NormalizedListing] = []
        seen: set[str] = set()
        closing_at = datetime.now(timezone.utc) + timedelta(days=30)
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.find_all("a", href=True):
            href = urljoin("https://www.nysauctions.com/auctions/real-estate/", a["href"])
            txt = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
            if not txt or len(txt) < 10:
                continue
            if not any(k in href.lower() for k in ("/auction/", "/auctions/", "aarauctions.com")):
                continue
            if any(skip in href.rstrip("/").lower() for skip in ("/auctions", "/real-estate", "/personal-property", "/storage")):
                continue
            slug = re.sub(r"[^a-z0-9]+", "-", txt.lower()).strip("-")[:60]
            ext_id = f"ny-auc-{slug}"
            if not slug or ext_id in seen:
                continue
            seen.add(ext_id)
            cm = re.search(r"([A-Z][a-z]+)\s+County", txt)
            county = cm.group(1) if cm else "New York"
            out.append(
                NormalizedListing(
                    external_id=ext_id,
                    title=f"NY Tax Foreclosure Auction - {txt[:75]}",
                    url=href,
                    state="NY",
                    county=county,
                    closing_at=closing_at,
                    metadata={
                        "platform": "mid_atlantic_tax_sales",
                        "subplatform": "nysauctions_real_estate",
                        "raw_title": txt,
                    },
                )
            )
        return out
