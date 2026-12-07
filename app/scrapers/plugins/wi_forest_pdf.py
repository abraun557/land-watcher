from datetime import datetime
from decimal import Decimal
import io
import re
from urllib.parse import urljoin
from zoneinfo import ZoneInfo
from bs4 import BeautifulSoup
from curl_cffi import requests as cf_requests
from pypdf import PdfReader
from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
}

MUNI_RE = re.compile(r"^((?:TOWN|CITY|VILLAGE)\s+OF\s+[A-Z.\s'-]+)$", re.IGNORECASE)
ITEM_START_RE = re.compile(r"^No\.\s*(\d+)\s+(.*)$", re.IGNORECASE)
MONEY_RE = re.compile(r"\$([\d,]+(?:\.\d{2})?)")
PARCEL_RE = re.compile(r"\bParcel\s+([0-9]{3}-[0-9]{5}-[0-9]{4})\b", re.IGNORECASE)
ALT_PIN_RE = re.compile(r"\b(\d{2}\.\d{6}\.\d{3}\.\d{3}\.\d{4})\b")
ACRES_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*Acres?\b", re.IGNORECASE)
ASSESSED_RE = re.compile(r"Assessed\s+Value\s+\$([\d,]+(?:\.\d{2})?)", re.IGNORECASE)
PLSS_RE = re.compile(
    r"Section\s+(\d{1,2})\s*,\s*Town\s+(\d+)\s*N\s*,\s*Range\s*(\d+)\s*(E|W)",
    re.IGNORECASE,
)
OPEN_DT_RE = re.compile(
    r"Bids\s+will\s+be\s+opened\s+([A-Za-z]+\s+\d{1,2},\s+20\d{2})\s+at\s+(\d{1,2}:\d{2}\s*[AP]\.?M\.?)",
    re.IGNORECASE,
)
POSTED_DT_RE = re.compile(r"Land\s+Sale\s+posted\s+([A-Za-z]+\s+\d{1,2},\s+20\d{2})", re.IGNORECASE)


def _pick_notice_pdf(html: str, page_url: str) -> str | None:
    soup = BeautifulSoup(html, "html.parser")
    candidates: list[tuple[int, str]] = []
    for a in soup.find_all("a", href=True):
        href = urljoin(page_url, a["href"].strip())
        txt = " ".join(a.get_text(" ", strip=True).split()).lower()
        lower = href.lower()
        if ".pdf" not in lower:
            continue
        if "notice" not in lower and "notice" not in txt:
            continue
        ym = re.search(r"(20\d{2})", f"{txt} {lower}")
        candidates.append((int(ym.group(1)) if ym else 0, href))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[-1][1]


def _parse_closing_at(full_text: str) -> datetime | None:
    m = OPEN_DT_RE.search(full_text)
    if not m:
        return None
    date_part = " ".join(m.group(1).split())
    time_part = m.group(2).replace(".", "").upper().strip()
    try:
        dt = datetime.strptime(f"{date_part} {time_part}", "%B %d, %Y %I:%M %p")
        return dt.replace(tzinfo=ZoneInfo("America/Chicago"))
    except ValueError:
        return None


@register_scraper("wi_forest_pdf")
class WisconsinForestPdfScraper(BaseScraper):
    def _get_bytes(self, url: str) -> tuple[str, bytes]:
        resp = self.client.get(url, headers=HEADERS, follow_redirects=True, timeout=30.0)
        if resp.status_code == 403:
            cf_resp = cf_requests.get(url, impersonate="chrome", timeout=30)
            cf_resp.raise_for_status()
            return str(cf_resp.url), cf_resp.content
        resp.raise_for_status()
        return str(resp.url), resp.content

    def fetch(self) -> dict:
        pdf_url = self.base_url
        if ".pdf" not in pdf_url.lower():
            final_page_url, html_bytes = self._get_bytes(self.base_url)
            resolved = _pick_notice_pdf(html_bytes.decode("utf-8", errors="ignore"), final_page_url)
            if not resolved:
                raise ValueError(f"No Forest County Notice of Sale PDF found at {final_page_url}")
            pdf_url = resolved

        final_pdf_url, pdf_bytes = self._get_bytes(pdf_url)
        return {"pdf_url": final_pdf_url, "pdf_bytes": pdf_bytes}

    def parse(self, raw_data: dict) -> list[NormalizedListing]:
        pdf_url = raw_data["pdf_url"]
        reader = PdfReader(io.BytesIO(raw_data["pdf_bytes"]))
        pages_text = [p.extract_text() or "" for p in reader.pages]
        full_text = "\n".join(pages_text)

        closing_at = _parse_closing_at(full_text)
        posted_match = POSTED_DT_RE.search(full_text)
        sale_tag = posted_match.group(1).replace(" ", "_").replace(",", "") if posted_match else "2026"

        current_muni = "Forest County"
        blocks: list[dict] = []
        active: dict | None = None

        for page_text in pages_text:
            for raw_line in page_text.splitlines():
                line = " ".join(raw_line.split())
                if not line:
                    continue

                if line.lower().startswith("for description, that is more detailed"):
                    if active:
                        blocks.append(active)
                        active = None
                    break

                m_muni = MUNI_RE.match(line)
                if m_muni:
                    if active:
                        blocks.append(active)
                        active = None
                    current_muni = m_muni.group(1).strip().title()
                    continue

                m_item = ITEM_START_RE.match(line)
                if m_item:
                    if active:
                        blocks.append(active)
                    active = {
                        "muni": current_muni,
                        "item_no": m_item.group(1),
                        "lines": [m_item.group(2).strip()],
                    }
                    continue

                if active is not None:
                    active["lines"].append(line)

        if active:
            blocks.append(active)

        listings: list[NormalizedListing] = []
        for blk in blocks:
            muni = blk["muni"]
            item_no = blk["item_no"]
            lines = blk["lines"]
            joined = " ".join(lines)

            first_line = lines[0]
            m_bid = MONEY_RE.search(first_line) or MONEY_RE.search(joined)
            min_bid_val = float(m_bid.group(1).replace(",", "")) if m_bid else None
            desc = first_line[: m_bid.start()].strip() if (m_bid and m_bid.re.search(first_line)) else first_line

            m_pin = PARCEL_RE.search(joined)
            m_alt_pin = ALT_PIN_RE.search(joined)
            parcel_id = m_pin.group(1) if m_pin else (m_alt_pin.group(1) if m_alt_pin else None)

            m_acres = ACRES_RE.search(joined)
            acres_val = float(m_acres.group(1)) if m_acres else None

            m_assessed = ASSESSED_RE.search(joined)
            assessed_val = float(m_assessed.group(1).replace(",", "")) if m_assessed else None

            m_plss = PLSS_RE.search(joined)
            address = lines[1] if len(lines) > 1 and not lines[1].lower().startswith(("section ", "parcel ")) else ""

            acres_str = f"{acres_val:g} ac" if acres_val is not None else "Acres N/A"
            bid_display = f"${min_bid_val:,.2f}" if min_bid_val is not None else "Bid N/A"
            pin_part = f" | PIN {parcel_id}" if parcel_id else ""
            addr_part = f" ({address})" if address else ""
            title = f"{muni} | #{item_no}: {desc}{addr_part} | {acres_str}{pin_part}"

            ext_key = parcel_id or f"{sale_tag}:no_{item_no}"
            ext_id = f"forest_pdf:{ext_key}"

            metadata: dict = {
                "source_platform": "Forest County Sealed Bid PDF",
                "municipality": muni,
                "catalog_url": pdf_url,
                "bid_display": bid_display,
            }
            if parcel_id:
                metadata["tax_id"] = parcel_id
            if m_alt_pin:
                metadata["alt_tax_id"] = m_alt_pin.group(1)
            if min_bid_val is not None:
                metadata["min_bid"] = min_bid_val
            if acres_val is not None:
                metadata["acres"] = acres_val
                metadata["acres_display"] = acres_str
            if assessed_val is not None:
                metadata["assessed_value"] = assessed_val
            if address:
                metadata["address"] = address
            if m_plss:
                metadata["plss_section"] = int(m_plss.group(1))
                metadata["plss_township"] = int(m_plss.group(2))
                metadata["plss_range"] = int(m_plss.group(3))
                metadata["plss_range_dir"] = m_plss.group(4).upper()

            listings.append(
                NormalizedListing(
                    external_id=ext_id,
                    state="WI",
                    county="Forest",
                    title=title[:180],
                    parcel_id=parcel_id,
                    acreage=Decimal(str(acres_val)) if acres_val is not None else None,
                    min_bid=Decimal(str(min_bid_val)) if min_bid_val is not None else None,
                    closing_at=closing_at,
                    url=pdf_url,
                    metadata=metadata,
                )
            )

        return listings