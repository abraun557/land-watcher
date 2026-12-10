import re
from urllib.parse import urlparse

from bs4 import BeautifulSoup
from curl_cffi import requests as cf_requests

from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper


def _parse_flexmls_slug(url: str) -> tuple[str, str, str, str]:
    path_parts = [p for p in urlparse(url).path.split("/") if p]
    slug = path_parts[-1] if path_parts else ""
    tokens = slug.split("-")
    zip_code = tokens[-1] if tokens and re.match(r"^\d{5}$", tokens[-1]) else ""
    if zip_code:
        tokens = tokens[:-1]
    if tokens and tokens[-1].upper() == "WI":
        tokens = tokens[:-1]

    known_cities = [
        ("South", "Milwaukee"),
        ("West", "Allis"),
        ("Whitefish", "Bay"),
        ("Fox", "Point"),
        ("River", "Hills"),
        ("St", "Francis"),
        ("Saint", "Francis"),
        ("Oak", "Creek"),
        ("Wauwatosa",),
        ("Greenfield",),
        ("Greendale",),
        ("Cudahy",),
        ("Franklin",),
        ("Glendale",),
        ("Shorewood",),
        ("Brown", "Deer"),
        ("Hales", "Corners"),
        ("Bayside",),
        ("Milwaukee",),
    ]
    city = "Milwaukee County"
    for city_tokens in known_cities:
        n = len(city_tokens)
        if len(tokens) > n and [t.lower() for t in tokens[-n:]] == [c.lower() for c in city_tokens]:
            city = " ".join(city_tokens)
            tokens = tokens[:-n]
            break

    street = " ".join(tokens).strip()
    full_addr = ", ".join(part for part in [street, city, f"WI {zip_code}".strip()] if part)
    return slug, street, city, full_addr


@register_scraper("wi_milwaukee_county")
class WisconsinMilwaukeeCountyScraper(BaseScraper):
    def fetch(self) -> dict:
        resp = cf_requests.get(
            self.base_url, impersonate="chrome", allow_redirects=True, timeout=25
        )
        resp.raise_for_status()
        return {"url": str(resp.url), "html": resp.text}

    def parse(self, raw_data: dict) -> list[NormalizedListing]:
        page_url = raw_data["url"]
        soup = BeautifulSoup(raw_data["html"], "html.parser")
        for tag in soup.find_all(["nav", "header", "footer", "script", "style"]):
            tag.decompose()

        listings: list[NormalizedListing] = []
        seen_slugs: set[str] = set()

        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if "flexmls.com/share/" not in href.lower():
                continue

            slug, street, city, full_addr = _parse_flexmls_slug(href)
            if not slug or slug in seen_slugs:
                continue
            seen_slugs.add(slug)

            card = a.parent
            for _ in range(4):
                if card and card.parent and len(card.find_all("a", href=True)) < 2:
                    card = card.parent
                else:
                    break

            offer_url = None
            offer_note = None
            if card:
                for link in card.find_all("a", href=True):
                    l_href = link["href"].strip()
                    l_txt = " ".join(link.get_text(" ", strip=True).split())
                    if "bonfirehub.com" in l_href.lower():
                        offer_url = l_href
                    if "submit offer" in l_txt.lower():
                        offer_note = l_txt

            meta: dict = {
                "source_platform": "Milwaukee County Foreclosed Properties",
                "municipality": city,
                "address": full_addr,
                "street_address": street,
                "flexmls_url": href,
                "county_listings_page": page_url,
            }
            if offer_url:
                meta["offer_url"] = offer_url
            if offer_note:
                meta["offer_terms"] = offer_note

            listings.append(
                NormalizedListing(
                    external_id=f"milwaukee_county:{slug.lower()}",
                    state="WI",
                    county="Milwaukee",
                    title=f"{city} - {full_addr}",
                    url=href,
                    metadata=meta,
                )
            )

        return listings
