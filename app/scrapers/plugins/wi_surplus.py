from datetime import datetime
from decimal import Decimal
import re
from urllib.parse import parse_qs, urljoin, urlparse
from bs4 import BeautifulSoup
from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

TITLE_KEYWORDS = ("real estate", "tax delinquent", "tax deed", "vacant land", "surplus land", "land auction")
DATE_RE = r"[A-Z][a-z]{2}\s+\d{1,2},\s+\d{4}\s+\d{1,2}:\d{2}\s+[AP]M"
BID_RE = re.compile(
    r"(?:Required\s+Opening\s+Bid|Opening\s+Bid|Minimum\s+Bid|Current\s+Bid)\s*:\s*\$([\d,]+(?:\.\d{2})?)",
    re.IGNORECASE,
)
ACRES_RE = re.compile(
    r"(?:Acres\s*:\s*([\d,]+(?:\.\d+)?)|([\d,]+(?:\.\d+)?)\s*(?:\+/-\s*)?Acres?)",
    re.IGNORECASE,
)
LOT_RE = re.compile(r"Lot\s*[-#:]?\s*([A-Za-z0-9_.-]+)", re.IGNORECASE)
PARCEL_RE = re.compile(r"Parcel\s*(?:(?:ID|#|No\.?|Number)\s*[:#]?|[:#])\s*([A-Za-z0-9.-]*\d[A-Za-z0-9.-]*\d[A-Za-z0-9.-]*\d[A-Za-z0-9.-]*)", re.IGNORECASE)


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


def _parse_catalog_lots(html: str, base_url: str, catalog_url: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    seen_lots: set[str] = set()
    lots: list[dict] = []

    for idx, tr in enumerate(soup.find_all("tr"), start=1):
        text = " ".join(tr.get_text(" ", strip=True).split())
        lower = text.lower()
        if not text or "important.terms" in lower:
            continue
        if "acre" not in lower and "$" not in text and not LOT_RE.search(text):
            continue

        lot_match = LOT_RE.search(text)
        lot_key = lot_match.group(1) if lot_match else f"row{idx}"
        if lot_key in seen_lots:
            continue
        seen_lots.add(lot_key)

        bid_val = None
        bid_match = BID_RE.search(text)
        if bid_match:
            bid_val = float(bid_match.group(1).replace(",", ""))

        acres_val = None
        acres_match = ACRES_RE.search(text)
        if acres_match:
            raw_acres = acres_match.group(1) or acres_match.group(2)
            if raw_acres:
                acres_val = float(raw_acres.replace(",", ""))

        parcel_match = PARCEL_RE.search(text)
        parcel_id = parcel_match.group(1) if parcel_match else lot_key

        lot_link = tr.find("a", href=True)
        lot_url = urljoin(base_url, lot_link["href"]) if lot_link else catalog_url

        # Build a concise, readable lot title
        short_desc = text[:160].rstrip(" ,;-")
        lot_title = short_desc if short_desc.lower().startswith("lot") else f"Lot {lot_key}: {short_desc}"

        lots.append(
            {
                "lot_key": lot_key,
                "parcel_id": parcel_id,
                "title": lot_title,
                "url": lot_url,
                "min_bid": bid_val,
                "bid_display": _fmt_money(bid_val) if bid_val is not None else None,
                "acres": acres_val,
                "acres_display": f"{_fmt_acres(acres_val)} ac" if acres_val is not None else None,
            }
        )

    return lots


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

    def _fetch_catalog_lots(self, auction_id: str) -> tuple[str, list[dict]]:
        catalog_url = urljoin(
            self.base_url, f"/Public/Auction/CatalogPreview?auctionId={auction_id}"
        )
        try:
            resp = self.client.get(catalog_url, follow_redirects=True)
            resp.raise_for_status()
            return catalog_url, _parse_catalog_lots(resp.text, self.base_url, catalog_url)
        except Exception:
            return catalog_url, []

    def parse(self, raw_data: str) -> list[NormalizedListing]:
        soup = BeautifulSoup(raw_data, "html.parser")
        listings: list[NormalizedListing] = []
        seen_auctions: set[str] = set()

        for link in soup.find_all("a", href=True):
            href = link["href"]
            if "AuctionDetails" not in href:
                continue

            full_url = urljoin(self.base_url, href)
            parsed = urlparse(full_url)
            auction_id = parse_qs(parsed.query).get("AuctionId", [None])[0]
            if not auction_id or auction_id in seen_auctions:
                continue

            auction_title = " ".join(link.get_text(" ", strip=True).split())
            if not auction_title or not any(kw in auction_title.lower() for kw in TITLE_KEYWORDS):
                continue

            seen_auctions.add(auction_id)
            card_text = _extract_card_text(link)
            starts_raw, closing_at = _parse_dates(card_text)
            catalog_url, lots = self._fetch_catalog_lots(auction_id)

            county_match = re.search(r"([A-Za-z\s]+?)\s+County", auction_title, re.IGNORECASE)
            county = county_match.group(1).strip().title() if county_match else "Unknown"

            if lots:
                for lot in lots:
                    metadata = {
                        "source_platform": "Wisconsin Surplus",
                        "auction_id": auction_id,
                        "auction_title": auction_title,
                        "lot_number": lot["lot_key"],
                        "starts_at": starts_raw,
                        "catalog_url": lot["url"],
                    }
                    if lot["min_bid"] is not None:
                        metadata["min_bid"] = lot["min_bid"]
                        metadata["bid_display"] = lot["bid_display"]
                    if lot["acres_display"]:
                        metadata["acres_display"] = lot["acres_display"]

                    listings.append(
                        NormalizedListing(
                            external_id=f"{auction_id}:{lot['lot_key']}",
                            state="WI",
                            county=county,
                            title=lot["title"],
                            parcel_id=lot["parcel_id"],
                            acreage=Decimal(str(lot["acres"])) if lot["acres"] is not None else None,
                            min_bid=Decimal(str(lot["min_bid"])) if lot["min_bid"] is not None else None,
                            closing_at=closing_at,
                            url=lot["url"],
                            metadata=metadata,
                        )
                    )
            else:
                # Fallback if the auction has no published catalog lots yet
                listings.append(
                    NormalizedListing(
                        external_id=auction_id,
                        state="WI",
                        county=county,
                        title=auction_title,
                        closing_at=closing_at,
                        url=full_url,
                        metadata={
                            "source_platform": "Wisconsin Surplus",
                            "starts_at": starts_raw,
                            "catalog_url": catalog_url,
                            "snippet": card_text[:300],
                        },
                    )
                )

        return listings