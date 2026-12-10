import re
from decimal import Decimal, InvalidOperation
from typing import Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from curl_cffi import requests as cffi_requests

from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

BASE_ORIGIN = "https://bcpl.wisconsin.gov"

PLSS_TR_RE = re.compile(
    r"Township\s+(\d+)\s*North\s*,?\s*Range\s+(\d+)\s*(East|West)\b",
    re.IGNORECASE,
)
PLSS_SEC_RE = re.compile(r"\bSection\s+(\d{1,2})\b", re.IGNORECASE)
PLSS_QQ_LONG_RE = re.compile(
    r"\b(NE|NW|SE|SW)\s*(?:1/4|¼)\s+of\s+(?:the\s+)?(NE|NW|SE|SW)\s*(?:1/4|¼)",
    re.IGNORECASE,
)
PLSS_QQ_SLASH_RE = re.compile(r"\b(NE|NW|SE|SW)\s*/\s*(NE|NW|SE|SW)\b", re.IGNORECASE)
PLSS_Q_ONLY_RE = re.compile(r"\b(NE|NW|SE|SW)\s*(?:1/4|¼)\s+of\s+Section\b", re.IGNORECASE)


def _extract_plss(text: str) -> dict:
    if not text:
        return {}
    m_tr = PLSS_TR_RE.search(text)
    m_sec = PLSS_SEC_RE.search(text)
    if not m_tr or not m_sec:
        return {}

    plss: dict = {
        "plss_township": int(m_tr.group(1)),
        "plss_range": int(m_tr.group(2)),
        "plss_range_dir": "E" if m_tr.group(3).upper().startswith("E") else "W",
        "plss_section": int(m_sec.group(1)),
    }

    m_qq = PLSS_QQ_LONG_RE.search(text) or PLSS_QQ_SLASH_RE.search(text)
    if m_qq:
        qq = f"{m_qq.group(1).upper()}{m_qq.group(2).upper()}"
        plss["plss_qq"] = qq
        plss["plss_q"] = m_qq.group(2).upper()
    else:
        m_q = PLSS_Q_ONLY_RE.search(text)
        if m_q:
            plss["plss_q"] = m_q.group(1).upper()

    return plss


def _parse_money(text: str) -> Optional[Decimal]:
    m = re.search(r"\$\s*([\d,]+(?:\.\d{1,2})?)", text or "")
    if not m:
        return None
    try:
        return Decimal(m.group(1).replace(",", ""))
    except InvalidOperation:
        return None


def _parse_acres(text: str) -> Optional[Decimal]:
    m_two = re.search(r"\btwo\s+(\d+(?:\.\d+)?)\s*-?\s*acres?\b", text or "", re.I)
    if m_two:
        try:
            return Decimal(m_two.group(1)) * 2
        except InvalidOperation:
            pass
    m = re.search(r"(\d+(?:\.\d+)?)\s*-?\s*acres?\b", text or "", re.I)
    if not m:
        return None
    try:
        return Decimal(m.group(1))
    except InvalidOperation:
        return None


@register_scraper("wi_bcpl_surplus")
class WiBcplSurplusScraper(BaseScraper):
    def fetch(self) -> str:
        resp = cffi_requests.get(self.base_url, impersonate="chrome", timeout=20)
        resp.raise_for_status()
        return resp.text

    def parse(self, raw_data: str) -> list[NormalizedListing]:
        soup = BeautifulSoup(raw_data, "html.parser")
        listings: list[NormalizedListing] = []
        seen_ids: set[str] = set()

        for money_col in soup.select("div.sl-money-column"):
            row = money_col.parent
            if not row:
                continue

            money_text = " ".join(money_col.get_text(" ", strip=True).split())
            if "[" in money_text or "sale pending" in money_text.lower():
                continue

            h1 = row.find("div", class_="surplus-land-header1")
            h2 = row.find("div", class_="surplus-land-header2")
            h3 = row.find("div", class_="surplus-land-header3")

            raw_county = h1.get_text(" ", strip=True) if h1 else ""
            name = h2.get_text(" ", strip=True) if h2 else ""
            tract_id = h3.get_text(" ", strip=True) if h3 else ""

            if not tract_id or "[" in tract_id or "[" in raw_county:
                continue
            if tract_id in seen_ids:
                continue
            seen_ids.add(tract_id)

            county = re.sub(r"\s+County$", "", raw_county, flags=re.I).strip() or "Statewide"

            parcel_id = None
            description = ""
            resources: dict[str, str] = {}

            for col in row.find_all("div", class_="surplus-land-column", recursive=False):
                if col is money_col:
                    continue
                txt = " ".join(col.get_text(" ", strip=True).split())
                links = col.find_all("a", href=True)
                if txt.lower().startswith("tax parcel id:"):
                    val = txt.split(":", 1)[1].strip()
                    if val and "[" not in val:
                        parcel_id = val
                elif links and len(txt) < 120:
                    for a in links:
                        label = a.get_text(" ", strip=True) or "Resource"
                        resources[label] = urljoin(BASE_ORIGIN, a["href"])
                elif len(txt) > len(description):
                    description = txt

            map_url = next(
                (u for k, u in resources.items() if "map" in k.lower()),
                next(iter(resources.values()), self.base_url),
            )

            meta: dict = {
                "tract_id": tract_id,
                "description": description[:500],
            }
            meta.update(_extract_plss(description))
            if resources:
                meta["resources"] = resources

            listings.append(
                NormalizedListing(
                    external_id=f"bcpl:{tract_id}",
                    state="WI",
                    county=county,
                    title=f"{name} ({tract_id})" if name else f"BCPL Tract {tract_id}",
                    url=map_url,
                    parcel_id=parcel_id,
                    acreage=_parse_acres(description),
                    min_bid=_parse_money(money_text),
                    metadata=meta,
                )
            )

        return listings
