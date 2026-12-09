import re
from decimal import Decimal
from typing import Optional
from urllib.parse import urljoin
from bs4 import BeautifulSoup
from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper


@register_scraper("wi_bcpl")
class WiBcplScraper(BaseScraper):
    def fetch(self) -> str:
        resp = self.client.get(self.base_url)
        resp.raise_for_status()
        return resp.text

    def parse(self, raw_data: str) -> list[NormalizedListing]:
        soup = BeautifulSoup(raw_data, "html.parser")
        listings: list[NormalizedListing] = []

        for row in soup.find_all("div", class_="surplus-land-container"):
            county_el = row.find("div", class_="surplus-land-header1")
            title_el = row.find("div", class_="surplus-land-header2")
            file_el = row.find("div", class_="surplus-land-header3")
            cols = row.find_all("div", class_="surplus-land-column")
            if not (county_el and title_el and file_el) or len(cols) < 4:
                continue

            county = re.sub(r"\bcounty\b", "", county_el.get_text(" ", strip=True), flags=re.I).strip()
            title = title_el.get_text(" ", strip=True)
            file_num = file_el.get_text(" ", strip=True)
            if not county or not file_num or county.startswith("[") or file_num.startswith("["):
                continue

            price_text = cols[2].get_text(" ", strip=True)
            if "SALE PENDING" in price_text.upper() or "SOLD" in price_text.upper():
                continue

            min_bid: Optional[Decimal] = None
            m_price = re.search(r"\$([\d,]+(?:\.\d{2})?)", price_text)
            if m_price:
                min_bid = Decimal(m_price.group(1).replace(",", ""))

            raw_tax = re.sub(r"Tax Parcel ID:\s*", "", cols[0].get_text(" ", strip=True), flags=re.I).strip()
            tax_tokens = [t.strip(".,;") for t in re.split(r"[\s,;]+", raw_tax) if re.search(r"\d", t)]
            parcel_id = tax_tokens[0] if tax_tokens else None
            alt_tax_id = tax_tokens[1] if len(tax_tokens) > 1 else None

            desc = cols[1].get_text(" ", strip=True)
            acreage: Optional[Decimal] = None
            m_acres = re.search(r"(\d+(?:\.\d+)?)\s*(?:-|\s)?acres?\b", f"{title} {desc}", flags=re.I)
            if m_acres:
                acreage = Decimal(m_acres.group(1))

            link = cols[3].find("a", href=True)
            url = urljoin(self.base_url, link["href"]) if link else self.base_url

            metadata = {
                "bcpl_file": file_num,
                "notes": desc[:500],
            }
            if parcel_id:
                metadata["tax_id"] = parcel_id
            if alt_tax_id:
                metadata["alt_tax_id"] = alt_tax_id

            listings.append(
                NormalizedListing(
                    external_id=file_num,
                    state="WI",
                    county=county,
                    title=title,
                    url=url,
                    parcel_id=parcel_id,
                    acreage=acreage,
                    min_bid=min_bid,
                    metadata=metadata,
                )
            )

        return listings
