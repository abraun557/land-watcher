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

ENTRY_START_RE = re.compile(
    r"(?<!\d)(\d{11,12})\s+(\d{1,6})\s+(?=[A-Z0-9\x27\"])",
)
TAIL_RE = re.compile(
    r"^(.*?)\s+"
    r"((?:Town|Village|City)\s+of\s+[A-Za-z\s]+?)\s+"
    r"S(\d{1,2})\s+T(\d{1,2})N\s+R(\d{1,2})(E|W)\s+"
    r"(\d+(?:\.\d+)?)\s+\$\s*([\d,]+(?:\.\d{2})?)\s*$",
    re.IGNORECASE,
)
DEADLINE_RE = re.compile(
    r"ending\s+([A-Za-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?,\s*(20\d{2}),?\s+at\s+(\d{1,2}(?::\d{2})?\s*[AP]M)",
    re.IGNORECASE,
)


def _pick_sawyer_pdf(html: str, page_url: str) -> str | None:
    soup = BeautifulSoup(html, "html.parser")
    candidates: list[tuple[int, str]] = []
    for a in soup.find_all("a", href=True):
        href = urljoin(page_url, a["href"].strip())
        txt = " ".join(a.get_text(" ", strip=True).split()).lower()
        lower = href.lower()
        if "in-rem" in lower or "in rem" in txt or "properties" in txt:
            ym = re.search(r"(20\d{2})", f"{txt} {lower}")
            candidates.append((int(ym.group(1)) if ym else 0, href))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[-1][1]


def _parse_closing_at(text: str) -> datetime | None:
    m = DEADLINE_RE.search(text)
    if not m:
        return None
    month_day = f"{m.group(1)} {int(m.group(2))} {m.group(3)}"
    time_raw = m.group(4).upper().strip()
    if ":" not in time_raw:
        time_raw = time_raw[:-2].strip() + ":00 " + time_raw[-2:].strip()
    for fmt in ("%B %d %Y %I:%M %p", "%b %d %Y %I:%M %p"):
        try:
            dt = datetime.strptime(f"{month_day} {time_raw}", fmt)
            return dt.replace(tzinfo=ZoneInfo("America/Chicago"))
        except ValueError:
            continue
    return None


@register_scraper("wi_sawyer_pdf")
class WisconsinSawyerPdfScraper(BaseScraper):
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
        if "documentcenter" not in pdf_url.lower() and ".pdf" not in pdf_url.lower():
            final_page_url, html_bytes = self._get_bytes(self.base_url)
            resolved = _pick_sawyer_pdf(html_bytes.decode("utf-8", errors="ignore"), final_page_url)
            if not resolved:
                raise ValueError(f"No Sawyer County In Rem PDF found at {final_page_url}")
            pdf_url = resolved

        final_pdf_url, pdf_bytes = self._get_bytes(pdf_url)
        return {"pdf_url": final_pdf_url, "pdf_bytes": pdf_bytes}

    def parse(self, raw_data: dict) -> list[NormalizedListing]:
        pdf_url = raw_data["pdf_url"]
        reader = PdfReader(io.BytesIO(raw_data["pdf_bytes"]))
        pages_text = [p.extract_text() or "" for p in reader.pages]
        full_text = "\n".join(pages_text)
        closing_at = _parse_closing_at(full_text)

        flat_text = " ".join(full_text.split())
        matches = list(ENTRY_START_RE.finditer(flat_text))

        listings: list[NormalizedListing] = []
        for i, m_start in enumerate(matches):
            raw_pin = m_start.group(1).strip()
            tax_id = m_start.group(2).strip()
            body_start = m_start.end()
            body_end = matches[i + 1].start() if i + 1 < len(matches) else len(flat_text)
            chunk = flat_text[body_start:body_end].strip()

            m_tail = TAIL_RE.match(chunk)
            if not m_tail:
                continue

            pin_12 = raw_pin.zfill(12)
            legal_desc = " ".join(m_tail.group(1).split())
            muni = " ".join(m_tail.group(2).split()).title()
            sec = int(m_tail.group(3))
            twp = int(m_tail.group(4))
            rng = int(m_tail.group(5))
            rng_dir = m_tail.group(6).upper()
            acres_val = float(m_tail.group(7))
            min_bid_val = float(m_tail.group(8).replace(",", ""))

            acres_str = f"{acres_val:g} ac"
            bid_display = f"${min_bid_val:,.2f}"
            title = f"{muni} | {legal_desc} | {acres_str} | PIN {pin_12}"

            metadata: dict = {
                "source_platform": "Sawyer County Sealed Bid PDF",
                "municipality": muni,
                "catalog_url": pdf_url,
                "bid_display": bid_display,
                "min_bid": min_bid_val,
                "acres": acres_val,
                "acres_display": acres_str,
                "tax_id": pin_12,
                "alt_tax_id": tax_id,
                "plss_section": sec,
                "plss_township": twp,
                "plss_range": rng,
                "plss_range_dir": rng_dir,
            }

            listings.append(
                NormalizedListing(
                    external_id=f"sawyer_pdf:{pin_12}",
                    state="WI",
                    county="Sawyer",
                    title=title[:180],
                    parcel_id=pin_12,
                    acreage=Decimal(str(acres_val)),
                    min_bid=Decimal(str(min_bid_val)),
                    closing_at=closing_at,
                    url=pdf_url,
                    metadata=metadata,
                )
            )

        return listings
