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

MUNI_HEADER_RE = re.compile(r"^((?:CITY|TOWN|VILLAGE)\s+OF\s+[A-Z\s]+)$")
PIN_START_RE = re.compile(r"^(\d{3}-\d{5}\.\d{3})(?:\s+(.*))?$")
MONEY_RE = re.compile(r"\$([\d,]+(?:\.\d{2})?)")
ACRES_DESC_RE = re.compile(r"(?:^|\s)(\d+\.\d+)\s+([A-Z][A-Z0-9\s/&,.'#()-]+)$")
INT_ACRES_DESC_RE = re.compile(
    r"(?:^|\s)(\d{1,4})\s+((?:VACANT|CABIN|HOUSE|GARAGE|BAR|OFFICE|LAND|LOT|BUILDING|WOODED|HUNTING|WATERFRONT)[A-Z0-9\s/&,.'#()-]+)$"
)


def _fmt_money(value: float) -> str:
    return f"${value:,.0f}" if value.is_integer() else f"${value:,.2f}"


def _pick_latest_sale_pdf(html: str, page_url: str) -> str | None:
    candidates: list[tuple[int, str]] = []
    soup = BeautifulSoup(html, "html.parser")

    for a in soup.find_all("a", href=True):
        href = urljoin(page_url, a["href"].strip())
        lower = href.lower()
        if not lower.endswith(".pdf"):
            continue
        if any(skip in lower for skip in ("sold_price", "sold_amounts", "winning_bids", "general_info")):
            continue
        if "land_sale" not in lower and "land-sale" not in lower:
            continue

        year_match = re.search(r"(20\d{2})", lower)
        year = int(year_match.group(1)) if year_match else 0
        candidates.append((year, href))

    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[-1][1]


@register_scraper("wi_marinette_pdf")
class WisconsinMarinettePdfScraper(BaseScraper):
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
        if not pdf_url.lower().endswith(".pdf"):
            final_page_url, html_bytes = self._get_bytes(self.base_url)
            resolved = _pick_latest_sale_pdf(html_bytes.decode("utf-8", errors="ignore"), final_page_url)
            if not resolved:
                raise ValueError(f"No Marinette land sale PDF found at {final_page_url}")
            pdf_url = resolved

        final_pdf_url, pdf_bytes = self._get_bytes(pdf_url)
        return {"pdf_url": final_pdf_url, "pdf_bytes": pdf_bytes}

    def parse(self, raw_data: dict) -> list[NormalizedListing]:
        pdf_url = raw_data["pdf_url"]
        reader = PdfReader(io.BytesIO(raw_data["pdf_bytes"]))

        records: list[dict] = []
        current_muni = "Marinette County"
        current_rec: dict | None = None

        for page in reader.pages:
            text = page.extract_text() or ""
            for raw_line in text.splitlines():
                line = " ".join(raw_line.split())
                if not line:
                    continue
                if line.lower().startswith("parcel #"):
                    continue
                if re.match(r"^(?:land sale list\s+\d{4}|page\s+\d+)$", line, re.IGNORECASE):
                    continue

                muni_match = MUNI_HEADER_RE.match(line)
                if muni_match:
                    if current_rec:
                        records.append(current_rec)
                        current_rec = None
                    current_muni = muni_match.group(1).strip().title()
                    continue

                pin_match = PIN_START_RE.match(line)
                if pin_match:
                    # Handle multi-PIN parcels formatted across two lines ("018-00891.000 &" + "018-00892.000")
                    if current_rec and current_rec["lines"] and current_rec["lines"][-1].endswith("&"):
                        current_rec["lines"].append(line)
                        continue
                    if current_rec:
                        records.append(current_rec)
                    current_rec = {
                        "pin": pin_match.group(1),
                        "muni": current_muni,
                        "lines": [pin_match.group(2)] if pin_match.group(2) else [],
                    }
                elif current_rec:
                    current_rec["lines"].append(line)

        if current_rec:
            records.append(current_rec)

        listings: list[NormalizedListing] = []
        seen_pins: set[str] = set()

        for rec in records:
            pin = rec["pin"]
            if pin in seen_pins:
                continue
            seen_pins.add(pin)

            muni = rec["muni"]
            full_text = " ".join(rec["lines"])

            amounts = [float(x.replace(",", "")) for x in MONEY_RE.findall(full_text)]
            min_bid = amounts[0] if amounts else None
            winning_bid = amounts[1] if len(amounts) > 1 else None

            pre_dollar = full_text.split("$", 1)[0].strip()
            acres: float | None = None
            desc = pre_dollar

            ad_match = ACRES_DESC_RE.search(pre_dollar) or INT_ACRES_DESC_RE.search(pre_dollar)
            if ad_match:
                acres = float(ad_match.group(1))
                desc = ad_match.group(2).strip(" -")

            acres_str = f"{acres:g} ac" if acres is not None else "Acres N/A"
            bid_display = _fmt_money(min_bid) if min_bid is not None else None
            status_tag = f" [Sold {_fmt_money(winning_bid)}]" if winning_bid is not None else ""
            title = f"{muni} | {acres_str} | {desc} (PIN {pin}){status_tag}"

            metadata: dict = {
                "source_platform": "Marinette County Tax Deed Land Sale PDF",
                "tax_id": pin,
                "municipality": muni,
                "catalog_url": pdf_url,
                "gis_url": "https://ascent.marinettecountywi.gov/LandRecords/",
                "status": "sold" if winning_bid is not None else "active",
            }
            if acres is not None:
                metadata["acres"] = acres
                metadata["acres_display"] = acres_str
            if min_bid is not None:
                metadata["min_bid"] = min_bid
                metadata["bid_display"] = bid_display
            if winning_bid is not None:
                metadata["winning_bid"] = winning_bid

            listings.append(
                NormalizedListing(
                    external_id=f"marinette_pdf:{pin}",
                    state="WI",
                    county="Marinette",
                    title=title[:180],
                    parcel_id=pin,
                    acreage=Decimal(str(acres)) if acres is not None else None,
                    min_bid=Decimal(str(min_bid)) if min_bid is not None else None,
                    url=pdf_url,
                    metadata=metadata,
                )
            )

        return listings