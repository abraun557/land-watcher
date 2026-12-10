import hashlib
import json
from pathlib import Path
from urllib.parse import urljoin
from bs4 import BeautifulSoup
from curl_cffi import requests as cf_requests
from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

REGISTRY_PATH = Path(__file__).resolve().parent.parent / "data" / "wi_counties.json"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

DEDICATED_COUNTIES = {
    "Ashland",
    "Chippewa",
    "Dane",
    "Douglas",
    "Forest",
    "Juneau",
    "Manitowoc",
    "Marinette",
    "Milwaukee",
    "Portage",
    "Racine",
    "Richland",
    "Sawyer",
    "St. Croix",
    "Waukesha",
    "Wood",
}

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
    "foreclos",
    "delinquent",
    "in rem",
    "in-rem",
    "sealed bid",
    "minimum bid",
    "notice of sale",
    "real estate sale",
    "surplus property",
)

IGNORE_TEXT = {
    "view parcel",
    "view parcel details",
    "bid form",
    "details",
    "more info",
    "instructions to bidders",
    "frequently asked questions",
}


@register_scraper("wi_direct_counties")
class WisconsinDirectCountiesScraper(BaseScraper):
    def fetch(self) -> list[dict]:
        if not REGISTRY_PATH.exists():
            return []
        counties = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
        results: list[dict] = []
        for entry in counties:
            if entry["county"] in DEDICATED_COUNTIES:
                continue
            try:
                resp = self.client.get(entry["url"], headers=HEADERS, follow_redirects=True, timeout=15.0)
                if resp.status_code == 403:
                    cf_resp = cf_requests.get(entry["url"], impersonate="chrome", timeout=15)
                    cf_resp.raise_for_status()
                    results.append(
                        {
                            "county": entry["county"],
                            "url": str(cf_resp.url),
                            "html": cf_resp.text,
                        }
                    )
                    continue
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
                if (not text or text_lower in IGNORE_TEXT or any(skip in text_lower for skip in ("bid form", "bid sheet", "notification form")) or href.startswith(("#", "mailto:", "tel:", "javascript:"))):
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
