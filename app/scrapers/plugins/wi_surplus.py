import re
from urllib.parse import parse_qs, urljoin, urlparse
from bs4 import BeautifulSoup
from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper


@register_scraper("wi_surplus")
class WisconsinSurplusScraper(BaseScraper):
    def fetch(self) -> str:
        response = self.client.get(self.base_url)
        response.raise_for_status()
        return response.text

    def parse(self, raw_data: str) -> list[NormalizedListing]:
        soup = BeautifulSoup(raw_data, "html.parser")
        listings: list[NormalizedListing] = []
        seen_ids: set[str] = set()

        for link in soup.find_all("a", href=True):
            href = link["href"]
            if "AuctionDetails" not in href and "AuctionItems" not in href:
                continue

            full_url = urljoin(self.base_url, href)
            parsed = urlparse(full_url)
            auction_id = parse_qs(parsed.query).get("AuctionId", [None])[0]
            if not auction_id or auction_id in seen_ids:
                continue

            card_text = " ".join(link.parent.get_text(" ", strip=True).split())
            title = link.get_text(" ", strip=True) or card_text[:120]

            if "real estate" not in (title + " " + card_text).lower():
                continue

            county_match = re.search(
                r"([A-Za-z\s]+?)\s+County", title + " " + card_text, re.IGNORECASE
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
