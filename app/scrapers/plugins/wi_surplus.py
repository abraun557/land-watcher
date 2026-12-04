from datetime import datetime
import re
from urllib.parse import parse_qs, urljoin, urlparse
from bs4 import BeautifulSoup
from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

TITLE_KEYWORDS = ("real estate", "tax delinquent", "tax deed", "vacant land")
DATE_RE = r"[A-Z][a-z]{2}\s+[A-Z][a-z]{2}\s+\d{1,2}\s+\d{4}\s+\d{1,2}:\d{2}\s+[AP]M"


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
    starts_match = re.search(rf"Starts\s*\.?\s*:?\s*({DATE_RE})", card_text, re.IGNORECASE)
    ends_match = re.search(rf"Ends\s*\.?\s*:?\s*({DATE_RE})", card_text, re.IGNORECASE)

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
            closing_at = datetime.strptime(ends_raw, "%a %b %d %Y %I:%M %p")
        except ValueError:
            closing_at = None

    return starts_raw, closing_at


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

            county_match = re.search(r"([A-Za-z\s]+?)\s+County", title, re.IGNORECASE)
            county = county_match.group(1).strip().title() if county_match else "Unknown"

            seen_ids.add(auction_id)
            listings.append(
                NormalizedListing(
                    external_id=auction_id,
                    state="WI",
                    county=county,
                    title=title,
                    closing_at=closing_at,
                    url=full_url,
                    metadata={
                        "source_platform": "Wisconsin Surplus",
                        "starts_at": starts_raw,
                        "snippet": card_text[:300],
                    },
                )
            )

        return listings