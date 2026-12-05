import hashlib
from urllib.parse import urljoin
from bs4 import BeautifulSoup
from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper


@register_scraper("wi_dor")
class WisconsinDORScraper(BaseScraper):
    def fetch(self) -> str:
        resp = self.client.get(self.base_url, follow_redirects=True)
        resp.raise_for_status()
        return resp.text

    def parse(self, raw_data: str) -> list[NormalizedListing]:
        soup = BeautifulSoup(raw_data, "html.parser")
        listings: list[NormalizedListing] = []

        for tr in soup.find_all("tr"):
            cells = [c.get_text(" ", strip=True) for c in tr.find_all("td")]
            if len(cells) < 4:
                continue

            county = cells[0].strip()
            date_str = cells[1].strip()
            location = cells[3].strip()
            if not county or "no scheduled auctions" in date_str.lower():
                continue

            link = tr.find("a", href=True)
            detail_url = urljoin(self.base_url, link["href"]) if link else self.base_url
            row_hash = hashlib.sha1(f"{county}:{date_str}:{location}".encode()).hexdigest()[:12]

            listings.append(
                NormalizedListing(
                    external_id=f"dor:{row_hash}",
                    state="WI",
                    county=county.title(),
                    title=f"WI DOR Public Auction ({location}) — {date_str}",
                    url=detail_url,
                    metadata={
                        "source_platform": "WI DOR Public Auctions",
                        "starts_at": date_str,
                        "catalog_url": detail_url,
                    },
                )
            )

        return listings