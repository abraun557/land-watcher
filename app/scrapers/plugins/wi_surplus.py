from datetime import datetime
import re
from urllib.parse import parse_qs, urljoin, urlparse
from bs4 import BeautifulSoup
from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

TITLE_KEYWORDS = ("real estate", "tax delinquent", "tax deed", "vacant land")
DATE_RE = r"[A-Z][a-z]{2}\s+\d{1,2},\s+\d{4}\s+\d{1,2}:\d{2}\s+[AP]M"
BID_RE = re.compile(
    r"(?:Required\s+Opening\s+Bid|Opening\s+Bid|Minimum\s+Bid)\s*:\s*\$([\d,]+(?:\.\d{2})?)",
    re.IGNORECASE,
)
ACRES_RE = re.compile(
    r"(?:Acres\s*:\s*([\d,]+(?:\.\d+)?)|([\d,]+(?:\.\d+)?)\s*(?:\+/-\s*)?Acres?)",
    re.IGNORECASE,
)
LOT_RE = re.compile(r"Lot\s*-\s*([^\s]+)", re.IGNORECASE)


def _extract_card_text(link) -> str:
    node = link
    for _ in range(5):
        if node.parent is None:
            break
        node = node.parent
        text = " ".join(node.get_text(" ", strip=True).split())
        if re.search(DATE_RE, text):
            return text
    return " ".join(link.parent.get_text(" ", strip=True).split())


def _parse_dates(card_text: str) -> tuple[str | None, datetime | None]:
    starts_match = re.search(rf"Starts\s*:\s*({DATE_RE})", card_text, re.IGNORECASE)
    ends_match = re.search(rf"Ends\s*:\s*({DATE_RE})", card_text, re.IGNORECASE)

    starts_raw = starts_match.group(1) if starts_match else None
    ends_raw = ends_match.group(1) if ends_match else None

    if not starts_raw or not ends_raw:
        all_dates = re.findall(DATE_RE, card_text)
        if len(all_dates) >= 2:
            starts_raw = starts_raw or all_dates[0]
            ends_raw = ends_raw or all_dates[1]

    closing_at = None
    if ends_raw:
        try:
            closing_at = datetime.strptime(ends_raw, "%b %d, %Y %I:%M %p")
        except ValueError:
            closing_at = None

    return starts_raw, closing_at


def _fmt_money(value: float) -> str:
    return f"${value:,.0f}" if value.is_integer() else f"${value:,.2f}"


def _fmt_acres(value: float) -> str:
    return f"{value:g}"


def _parse_catalog_summary(html: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    seen_lots: set[str] = set()
    bids: list[float] = []
    acres_list: list[float] = []

    for tr in soup.find_all("tr"):
        text = " ".join(tr.get_text(" ", strip=True).split())
        lower = text.lower()
        if "important.terms" in lower:
            continue
        if "acre" not in lower and "$" not in text:
            continue

        lot_match = LOT_RE.search(text)
        lot_key = lot_match.group(1) if lot_match else text[:80]
        if lot_key in seen_lots:
            continue
        seen_lots.add(lot_key)

        bid_match = BID_RE.search(text)
        if bid_match:
            bids.append(float(bid_match.group(1).replace(",", "")))

        acres_match = ACRES_RE.search(text)
        if acres_match:
            raw_acres = acres_match.group(1) or acres_match.group(2)
            if raw_acres:
                acres_list.append(float(raw_acres.replace(",", "")))

    summary: dict = {"parcel_count": len(seen_lots)}

    if bids:
        min_bid, max_bid = min(bids), max(bids)
        summary["min_bid"] = min_bid
        summary["max_bid"] = max_bid
        summary["bid_display"] = (
            _fmt_money(min_bid)
            if min_bid == max_bid
            else f"{_fmt_money(min_bid)} – {_fmt_money(max_bid)}"
        )

    if acres_list:
        min_ac, max_ac = min(acres_list), max(acres_list)
        summary["min_acres"] = min_ac
        summary["max_acres"] = max_ac
        summary["acres_display"] = (
            f"{_fmt_acres(min_ac)} ac"
            if min_ac == max_ac
            else f"{_fmt_acres(min_ac)} – {_fmt_acres(max_ac)} ac"
        )

    return summary


@register_scraper("wi_surplus")
class WisconsinSurplusScraper(BaseScraper):
    def fetch(self) -> str:
        endpoint = urljoin(self.base_url, "/Public/Auction/GetAuctions")
        response = self.client.get(
            endpoint,
            params={
                "pageNumber": 1,
                "filter": "All",
                "auctionTypeFilter": "",
                "pageSize": 150,
                "viewType": "List",
            },
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        response.raise_for_status()
        return response.text

    def _fetch_catalog_summary(self, auction_id: str) -> tuple[str, dict]:
        catalog_url = urljoin(
            self.base_url, f"/Public/Auction/CatalogPreview?auctionId={auction_id}"
        )
        try:
            resp = self.client.get(catalog_url, follow_redirects=True)
            resp.raise_for_status()
            return catalog_url, _parse_catalog_summary(resp.text)
        except Exception:
            return catalog_url, {}

    def parse(self, raw_data: str) -> list[NormalizedListing]:
        soup = BeautifulSoup(raw_data, "html.parser")
        listings: list[NormalizedListing] = []
        seen_ids: set[str] = set()

        for link in soup.find_all("a", href=True):
            href = link["href"]
            if "AuctionDetails" not in href:
                continue

            full_url = urljoin(self.base_url, href)
            parsed = urlparse(full_url)
            auction_id = parse_qs(parsed.query).get("AuctionId", [None])[0]
            if not auction_id or auction_id in seen_ids:
                continue

            title = " ".join(link.get_text(" ", strip=True).split())
            if not title or not any(kw in title.lower() for kw in TITLE_KEYWORDS):
                continue

            card_text = _extract_card_text(link)
            starts_raw, closing_at = _parse_dates(card_text)
            catalog_url, catalog_summary = self._fetch_catalog_summary(auction_id)

            county_match = re.search(r"([A-Za-z\s]+?)\s+County", title, re.IGNORECASE)
            county = county_match.group(1).strip().title() if county_match else "Unknown"

            seen_ids.add(auction_id)
            metadata = {
                "source_platform": "Wisconsin Surplus",
                "starts_at": starts_raw,
                "catalog_url": catalog_url,
                "snippet": card_text[:300],
                **catalog_summary,
            }
            listings.append(
                NormalizedListing(
                    external_id=auction_id,
                    state="WI",
                    county=county,
                    title=title,
                    closing_at=closing_at,
                    url=full_url,
                    metadata=metadata,
                )
            )

        return listings