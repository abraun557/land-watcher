import re
from urllib.parse import parse_qs, urljoin, urlparse
from bs4 import BeautifulSoup
from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

LAND_KEYWORDS = ("real estate", "tax", "land", "parcel", "property", "acre", "lot ")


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
            if not title:
                continue

            card_container = link.find_parent(["div", "tr", "li"]) or link.parent
            card_text = " ".join(card_container.get_text(" ", strip=True).split())
            searchable = f"{title} {card_text}".lower()

            if not any(kw in searchable for kw in LAND_KEYWORDS):
                continue

            county_match = re.search(
                r"([A-Za-z\s]+?)\s+County", f"{title} {card_text}", re.IGNORECASE
            )
            county = county_match.group(1).strip().title() if county_match else "Unknown"

            seen_ids.add(auction_id)
            listings.append(
                NormalizedListing(
                    external_id=auction_id,
                    state="WI",
                    county=county,
                    title=title,
                    url=full_url,
                    metadata={
                        "source_platform": "Wisconsin Surplus",
                        "snippet": card_text[:300],
                    },
                )
            )

        return listings
