import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Optional
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from curl_cffi import requests as cf_requests

from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

WI_TZ = ZoneInfo("America/Chicago")

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
}

DUE_DT_RE = re.compile(
    r"by\s+(?:[A-Za-z]+,\s*)?([A-Za-z]+\s+\d{1,2}(?:st|nd|rd|th)?,\s*\d{4})\s+at\s+(\d{1,2}:\d{2}\s*[ap]\.?m\.?)",
    re.IGNORECASE,
)


def _parse_money(raw: Optional[str]) -> Optional[Decimal]:
    if not raw:
        return None
    cleaned = re.sub(r"[^\d.]", "", raw)
    if not cleaned:
        return None
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


def _parse_due_dt(text: str) -> Optional[datetime]:
    m = DUE_DT_RE.search(text or "")
    if not m:
        return None
    date_part = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", m.group(1), flags=re.IGNORECASE)
    date_part = " ".join(date_part.replace(",", " ").split())
    time_part = re.sub(r"\.", "", m.group(2)).strip().upper()
    time_part = re.sub(r"\s+", " ", time_part)
    try:
        dt = datetime.strptime(f"{date_part} {time_part}", "%B %d %Y %I:%M %p")
        return dt.replace(tzinfo=WI_TZ)
    except ValueError:
        return None


@register_scraper("wi_richland_taxdeed")
class WisconsinRichlandTaxDeedScraper(BaseScraper):
    def _get_html(self, url: str) -> tuple[str, str]:
        resp = self.client.get(url, headers=HEADERS, follow_redirects=True, timeout=25.0)
        if resp.status_code == 403:
            cf_resp = cf_requests.get(url, impersonate="chrome", allow_redirects=True, timeout=25)
            cf_resp.raise_for_status()
            return str(cf_resp.url), cf_resp.text
        resp.raise_for_status()
        return str(resp.url), resp.text

    def fetch(self) -> dict:
        index_url, index_html = self._get_html(self.base_url)
        soup = BeautifulSoup(index_html, "html.parser")

        notice_urls: list[str] = []
        seen: set[str] = set()
        for a in soup.find_all("a", href=True):
            txt = " ".join(a.get_text(" ", strip=True).split())
            if "tax deed" not in txt.lower():
                continue
            full_url = urljoin(index_url, a["href"].strip())
            if full_url == index_url or full_url in seen:
                continue
            seen.add(full_url)
            notice_urls.append(full_url)

        notices: list[dict] = []
        for nu in notice_urls:
            try:
                final_nu, n_html = self._get_html(nu)
                notices.append({"url": final_nu, "html": n_html})
            except Exception as exc:
                print(f"[wi_richland_taxdeed] Failed notice {nu}: {exc}")

        return {"index_url": index_url, "index_html": index_html, "notices": notices}

    def parse(self, raw_data: dict) -> list[NormalizedListing]:
        listings: list[NormalizedListing] = []
        seen_pins: set[str] = set()

        pages = raw_data["notices"] or [{"url": raw_data["index_url"], "html": raw_data["index_html"]}]

        for page in pages:
            page_url = page["url"]
            soup = BeautifulSoup(page["html"], "html.parser")
            for tag in soup.find_all(["nav", "header", "footer", "script", "style"]):
                tag.decompose()

            text = " ".join(soup.get_text(" ", strip=True).split())
            closing_at = _parse_due_dt(text)

            bid_packet_url = None
            for a in soup.find_all("a", href=True):
                href = a["href"].strip()
                if ".pdf" in href.lower() and "bid" in f"{a.get_text()} {href}".lower():
                    bid_packet_url = urljoin(page_url, href)
                    break

            for m in re.finditer(
                r"(?:(?P<muni>(?:City|Town|Village)\s+of\s+[A-Za-z .'-]+?)\s*[–—-]\s*)?"
                r"Tax\s+Parcel\s*#?\s*(?P<pin>[0-9-]+)"
                r"(?:.*?Minimum\s+Bid(?:\s+Accepted)?\s*:\s*\$(?P<bid>[\d,]+(?:\.\d{2})?))?",
                text,
                re.IGNORECASE,
            ):
                pin = m.group("pin").strip()
                if len(pin) < 5 or pin in seen_pins:
                    continue
                seen_pins.add(pin)

                muni = " ".join((m.group("muni") or "Richland County").split())
                min_bid = _parse_money(m.group("bid"))

                legal_match = re.search(
                    r"legal\s+description\s+relating\s+to\s+this\s+parcel\s+is\s+as\s+follows:\s*(.+?)(?:Bid\s+Packet|Terms\s+and\s+Conditions|$)",
                    text[m.start() :],
                    re.IGNORECASE,
                )
                legal_desc = legal_match.group(1).strip()[:500] if legal_match else ""

                meta: dict = {
                    "source_platform": "Richland County Tax Deed Sale",
                    "tax_id": pin,
                    "municipality": muni,
                    "sale_type": "Sealed Bid",
                }
                if min_bid is not None:
                    meta["min_bid"] = float(min_bid)
                if legal_desc:
                    meta["legal_description"] = legal_desc
                if bid_packet_url:
                    meta["catalog_url"] = bid_packet_url

                listings.append(
                    NormalizedListing(
                        external_id=f"richland_taxdeed:{pin}",
                        state="WI",
                        county="Richland",
                        title=f"{muni} - Tax Deed Sale (Parcel #{pin})",
                        url=page_url,
                        parcel_id=pin,
                        min_bid=min_bid,
                        closing_at=closing_at,
                        metadata=meta,
                    )
                )

        return listings
