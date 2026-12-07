from decimal import Decimal
import io
import re
from urllib.parse import urljoin
from bs4 import BeautifulSoup
from curl_cffi import requests as cf_requests
from pypdf import PdfReader
from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
}

FIELD_RE = re.compile(
    r"^(Municipality|Parcel\s+Number|Address|Description|Appraised\s+Value|Minimum\s+Bid)\s*:\s*(.*)$",
    re.IGNORECASE,
)
MONEY_RE = re.compile(r"\$([\d,]+(?:\.\d{2})?)")
ACRES_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*Acres?\b", re.IGNORECASE)


def _pick_tax_deed_pdf(html: str, page_url: str) -> str | None:
    soup = BeautifulSoup(html, "html.parser")
    candidates: list[tuple[int, str]] = []
    for a in soup.find_all("a", href=True):
        href = urljoin(page_url, a["href"].strip())
        txt = " ".join(a.get_text(" ", strip=True).split()).lower()
        lower = href.lower()
        if "tax-deed-lands-for-sale" in lower or "tax deed lands for sale" in txt:
            candidates.append((2, href))
        elif "documentcenter/view/" in lower and "tax deed" in txt and "offer" not in txt and "help" not in txt:
            candidates.append((1, href))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    return candidates[-1][1]


def _parse_money(raw: str) -> float | None:
    m = MONEY_RE.search(raw)
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", ""))
    except ValueError:
        return None


@register_scraper("wi_chippewa_pdf")
class WisconsinChippewaPdfScraper(BaseScraper):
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
        if "documentcenter/view/" not in pdf_url.lower() and not pdf_url.lower().endswith(".pdf"):
            final_page_url, html_bytes = self._get_bytes(self.base_url)
            resolved = _pick_tax_deed_pdf(html_bytes.decode("utf-8", errors="ignore"), final_page_url)
            if not resolved:
                raise ValueError(f"No Chippewa County Tax Deed Lands PDF found at {final_page_url}")
            pdf_url = resolved

        final_pdf_url, pdf_bytes = self._get_bytes(pdf_url)
        return {"pdf_url": final_pdf_url, "pdf_bytes": pdf_bytes}

    def parse(self, raw_data: dict) -> list[NormalizedListing]:
        pdf_url = raw_data["pdf_url"]
        reader = PdfReader(io.BytesIO(raw_data["pdf_bytes"]))
        pages_text = [p.extract_text() or "" for p in reader.pages]

        blocks: list[dict[str, str]] = []
        active: dict[str, str] | None = None
        last_key: str | None = None

        for page_text in pages_text:
            for raw_line in page_text.splitlines():
                line = " ".join(raw_line.split())
                if not line:
                    continue

                if line.upper().startswith(("SEALED BID DEADLINE", "SEALED BID REQUIREMENTS", "TERMS AND CONDITIONS")):
                    if active:
                        blocks.append(active)
                        active = None
                    break

                m_field = FIELD_RE.match(line)
                if m_field:
                    key = m_field.group(1).lower().replace(" ", "_")
                    val = m_field.group(2).strip()
                    if key == "municipality":
                        if active:
                            blocks.append(active)
                        active = {"municipality": val}
                    elif active is not None:
                        active[key] = val
                    last_key = key
                elif active is not None and last_key in ("description", "address", "municipality"):
                    active[last_key] = f"{active[last_key]} {line}".strip()

        if active:
            blocks.append(active)

        listings: list[NormalizedListing] = []
        for idx, blk in enumerate(blocks, start=1):
            raw_muni = blk.get("municipality", "Chippewa County")
            muni = re.sub(r"\s*-\s*20\d{2}$", "", raw_muni).strip()
            parcel_id = blk.get("parcel_number", "").strip() or None
            address = blk.get("address", "").strip()
            desc = blk.get("description", "").strip()
            appraised_val = _parse_money(blk.get("appraised_value", ""))
            min_bid_val = _parse_money(blk.get("minimum_bid", ""))

            m_acres = ACRES_RE.search(f"{desc} {address}")
            acres_val = float(m_acres.group(1)) if m_acres else None
            acres_str = f"{acres_val:g} ac" if acres_val is not None else "Acres N/A"
            bid_display = f"${min_bid_val:,.0f}" if min_bid_val is not None else "Bid N/A"

            detail_parts = [p for p in (desc, address if address.lower() != "vacant land" else "") if p]
            summary = " - ".join(detail_parts) or address or "Tax Deed Parcel"
            pin_part = f" | PIN {parcel_id}" if parcel_id else ""
            title = f"{muni} | {summary} | {acres_str}{pin_part}"

            ext_key = parcel_id or f"item_{idx}"
            ext_id = f"chippewa_pdf:{ext_key}"

            metadata: dict = {
                "source_platform": "Chippewa County Sealed Bid PDF",
                "municipality": muni,
                "catalog_url": pdf_url,
                "bid_display": bid_display,
            }
            if parcel_id:
                metadata["tax_id"] = parcel_id
            if address:
                metadata["address"] = address
            if min_bid_val is not None:
                metadata["min_bid"] = min_bid_val
            if appraised_val is not None:
                metadata["assessed_value"] = appraised_val
            if acres_val is not None:
                metadata["acres"] = acres_val
                metadata["acres_display"] = acres_str

            listings.append(
                NormalizedListing(
                    external_id=ext_id,
                    state="WI",
                    county="Chippewa",
                    title=title[:180],
                    parcel_id=parcel_id,
                    acreage=Decimal(str(acres_val)) if acres_val is not None else None,
                    min_bid=Decimal(str(min_bid_val)) if min_bid_val is not None else None,
                    closing_at=None,
                    url=pdf_url,
                    metadata=metadata,
                )
            )

        return listings