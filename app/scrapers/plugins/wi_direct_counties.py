import hashlib
import json
from pathlib import Path
from urllib.parse import urljoin
from bs4 import BeautifulSoup
from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

REGISTRY_PATH = Path(__file__).resolve().parent.parent / "data" / "wi_counties.json"

LINK_KEYWORDS = (
    "available property",
    "available parcel",
    "property list",
    "parcel list",
    "tax deed",
    "land sale",
    "over the counter",
    "otc",
    "for sale",
    "bid packet",
    "sale list",
)

IGNORE_TEXT = {
    "view parcel",
    "view parcel details",
    "bid form",
    "details",
    "more info",
}


@register_scraper("wi_direct_counties")
class WisconsinDirectCountiesScraper(BaseScraper):
    def fetch(self) -> list[dict]:
        if not REGISTRY_PATH.exists():
            return []
        counties = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
        results: list[dict] = []
        for entry in counties:
            try:
                resp = self.client.get(entry["url"], follow_redirects=True)
                resp.raise_for_status()
                results.append(
                    {
                        "county": entry["county"],
                        "url": str(resp.url),
                        "html": resp.text,
                    }
                )
            except Exception as exc:
                print(f"[wi_direct_counties] Failed {entry['county']}: {exc}")
        return results

    def parse(self, raw_data: list[dict]) -> list[NormalizedListing]:
        listings: list[NormalizedListing] = []

        for page in raw_data:
            county = page["county"]
            page_url = page["url"]
            soup = BeautifulSoup(page["html"], "html.parser")

            for tag in soup.find_all(["nav", "header", "footer"]):
                tag.decompose()

            seen_urls: set[str] = set()

            for a in soup.find_all("a", href=True):
                text = " ".join(a.get_text(" ", strip=True).split())
                href = a["href"].strip()
                text_lower = text.lower()
                if not text or text_lower in IGNORE_TEXT or href.startswith(("#", "mailto:", "tel:", "javascript:")):
                    continue

                full_url = urljoin(page_url, href)
                if full_url in seen_urls:
                    continue

                combined = f"{text} {href}".lower()
                is_doc = any(ext in href.lower() for ext in (".pdf", ".xls", ".xlsx", ".csv", "documentcenter/view"))
                has_kw = any(kw in combined for kw in LINK_KEYWORDS)

                if not (has_kw and is_doc):
                    continue

                seen_urls.add(full_url)
                url_hash = hashlib.sha1(full_url.encode("utf-8")).hexdigest()[:12]

                listings.append(
                    NormalizedListing(
                        external_id=f"direct:{county.lower()}:{url_hash}",
                        state="WI",
                        county=county,
                        title=f"[Direct] {text[:150]}",
                        url=full_url,
                        metadata={
                            "source_platform": f"{county} County Website",
                            "catalog_url": full_url,
                            "county_page": page_url,
                        },
                    )
                )

        return listings