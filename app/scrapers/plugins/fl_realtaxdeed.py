import datetime as dt
import html as html_lib
import re
import time
from decimal import Decimal, InvalidOperation
from typing import Optional
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from curl_cffi import requests as cffi_requests

from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

FL_COUNTIES: dict[str, tuple[str, str]] = {
    # Standard *.realtaxdeed.com portals (37 counties)
    "alachua": ("Alachua", "realtaxdeed.com"),
    "bay": ("Bay", "realtaxdeed.com"),
    "broward": ("Broward", "realtaxdeed.com"),
    "calhoun": ("Calhoun", "realtaxdeed.com"),
    "citrus": ("Citrus", "realtaxdeed.com"),
    "clay": ("Clay", "realtaxdeed.com"),
    "collier": ("Collier", "realtaxdeed.com"),
    "columbia": ("Columbia", "realtaxdeed.com"),
    "desoto": ("DeSoto", "realtaxdeed.com"),
    "gadsden": ("Gadsden", "realtaxdeed.com"),
    "hamilton": ("Hamilton", "realtaxdeed.com"),
    "lafayette": ("Lafayette", "realtaxdeed.com"),
    "okaloosa": ("Okaloosa", "realtaxdeed.com"),
    "sumter": ("Sumter", "realtaxdeed.com"),
    "taylor": ("Taylor", "realtaxdeed.com"),
    "duval": ("Duval", "realtaxdeed.com"),
    "escambia": ("Escambia", "realtaxdeed.com"),
    "flagler": ("Flagler", "realtaxdeed.com"),
    "gilchrist": ("Gilchrist", "realtaxdeed.com"),
    "hardee": ("Hardee", "realtaxdeed.com"),
    "hendry": ("Hendry", "realtaxdeed.com"),
    "hernando": ("Hernando", "realtaxdeed.com"),
    "highlands": ("Highlands", "realtaxdeed.com"),
    "hillsborough": ("Hillsborough", "realtaxdeed.com"),
    "indian-river": ("Indian River", "realtaxdeed.com"),
    "jackson": ("Jackson", "realtaxdeed.com"),
    "lake": ("Lake", "realtaxdeed.com"),
    "lee": ("Lee", "realtaxdeed.com"),
    "leon": ("Leon", "realtaxdeed.com"),
    "levy": ("Levy", "realforeclose.com"),
    "marion": ("Marion", "realtaxdeed.com"),
    "martin": ("Martin", "realtaxdeed.com"),
    "monroe": ("Monroe", "realtaxdeed.com"),
    "nassau": ("Nassau", "realtaxdeed.com"),
    "okeechobee": ("Okeechobee", "realtaxdeed.com"),
    "orange": ("Orange", "realtaxdeed.com"),
    "osceola": ("Osceola", "realtaxdeed.com"),
    "palmbeach": ("Palm Beach", "realtaxdeed.com"),
    "pasco": ("Pasco", "realtaxdeed.com"),
    "pinellas": ("Pinellas", "realtaxdeed.com"),
    "polk": ("Polk", "realtaxdeed.com"),
    "putnam": ("Putnam", "realtaxdeed.com"),
    "santarosa": ("Santa Rosa", "realtaxdeed.com"),
    "sarasota": ("Sarasota", "realtaxdeed.com"),
    "seminole": ("Seminole", "realtaxdeed.com"),
    "stjohns": ("St. Johns", "realforeclose.com"),
    "suwannee": ("Suwannee", "realtaxdeed.com"),
    "volusia": ("Volusia", "realtaxdeed.com"),
    "wakulla": ("Wakulla", "realtaxdeed.com"),
    "washington": ("Washington", "realtaxdeed.com"),
    # Counties hosting Tax Deed sales on *.realforeclose.com (6 counties)
    "brevard": ("Brevard", "realforeclose.com"),
    "charlotte": ("Charlotte", "realforeclose.com"),
    "manatee": ("Manatee", "realforeclose.com"),
    "miamidade": ("Miami-Dade", "realforeclose.com"),
    "stlucie": ("St. Lucie", "realforeclose.com"),
    "walton": ("Walton", "realforeclose.com"),
}

ET_TZ = ZoneInfo("America/New_York")


def _parse_money(val: Optional[str]) -> Optional[Decimal]:
    if not val:
        return None
    cleaned = re.sub(r"[^\d.]", "", val)
    if not cleaned:
        return None
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


def _parse_ret_html(ret_html: str) -> list[dict[str, str]]:
    """Decode RealTaxDeed's compressed @H/@F/@G template tokens into item dicts."""
    items: list[dict[str, str]] = []
    blocks = re.split(r'(?=<div[^>]+id="AITEM_\d+")', ret_html or "")
    for blk in blocks:
        m_id = re.search(r'id="AITEM_(\d+)"', blk)
        if not m_id:
            continue
        aid = m_id.group(1)
        fields: dict[str, str] = {"aid": aid}

        # Extract Property Appraiser link if embedded
        m_pa = re.search(r'href="(https?://[^"]+)"', blk, re.I)
        if m_pa:
            fields["pa_url"] = html_lib.unescape(m_pa.group(1))

        # Parse compressed label/value pairs: Label:@F...>Value@G (including blank-label City/ZIP continuation row)
        last_key = ""
        for m_kv in re.finditer(r"([A-Za-z0-9 #/]*?):?\s*@F[^>]*>(.*?)@G", blk, re.S):
            k = re.sub(r"\s+", " ", m_kv.group(1)).strip().lower()
            raw_v = BeautifulSoup(m_kv.group(2), "html.parser").get_text(" ", strip=True)
            v = re.sub(r"\s+", " ", raw_v).strip()
            if not v:
                continue
            if k:
                fields[k] = v
                last_key = k
            elif last_key == "property address":
                fields["property address"] = f"{fields['property address']}, {v}"

        # Fallback for standard HTML table cells if a county serves uncompressed HTML
        if "parcel id" not in fields:
            soup = BeautifulSoup(blk, "html.parser")
            for tr in soup.select("tr"):
                cells = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
                if len(cells) >= 2 and cells[0].endswith(":"):
                    fields[cells[0][:-1].strip().lower()] = cells[1].strip()

        items.append(fields)
    return items


@register_scraper("fl_realtaxdeed")
class FlRealTaxDeedScraper(BaseScraper):
    def fetch(self) -> str:
        import json

        today = dt.datetime.now(ET_TZ).date()
        cal_months = [
            today.replace(day=1),
            (today.replace(day=28) + dt.timedelta(days=4)).replace(day=1),
        ]
        results: list[dict] = []

        with cffi_requests.Session(impersonate="chrome", timeout=20) as s:
            for sub, (county_name, domain) in FL_COUNTIES.items():
                origin = f"https://{sub}.{domain}"
                auction_days: dict[str, str] = {}

                for m_dt in cal_months:
                    cal_url = f"{origin}/index.cfm?zaction=user&zmethod=calendar&selCalDate={m_dt.strftime('%m/%d/%Y')}"
                    try:
                        r = s.get(cal_url)
                        if r.status_code != 200:
                            continue
                        soup = BeautifulSoup(r.text, "html.parser")
                        for box in soup.select("[dayid]"):
                            day_str = (box.get("dayid") or "").strip()
                            txt = " ".join(box.get_text(" ", strip=True).split())
                            if not day_str or not re.search(r"tax\s*deed", txt, re.I):
                                continue
                            # Skip past auction days or days with 0 active items
                            try:
                                d_obj = dt.datetime.strptime(day_str, "%m/%d/%Y").date()
                            except ValueError:
                                continue
                            if d_obj < today:
                                continue
                            m_cnt = re.search(r"(\d+)\s*/\s*(\d+)", txt)
                            if m_cnt and int(m_cnt.group(1)) == 0:
                                continue
                            auction_days[day_str] = txt
                    except Exception:
                        continue

                for day_str, day_txt in sorted(auction_days.items()):
                    prev_url = f"{origin}/index.cfm?zaction=AUCTION&zmethod=PREVIEW&AuctionDate={day_str}"
                    try:
                        s.get(prev_url)
                    except Exception:
                        continue

                    seen_aids: set[str] = set()
                    for page_idx in range(50):
                        page_dir = 0 if page_idx == 0 else 1
                        do_r = 1 if page_idx == 0 else 0
                        upd_url = (
                            f"{origin}/index.cfm?zaction=AUCTION&Zmethod=UPDATE&FNC=LOAD"
                            f"&AREA=W&PageDir={page_dir}&doR={do_r}&tx={int(time.time() * 1000)}&bypassPage=0"
                        )
                        try:
                            ur = s.get(
                                upd_url,
                                headers={"Referer": prev_url, "X-Requested-With": "XMLHttpRequest"},
                            )
                            payload = ur.json()
                        except Exception:
                            break

                        parsed_items = _parse_ret_html(payload.get("retHTML") or "")
                        if not parsed_items:
                            break

                        added_this_page = 0
                        for item in parsed_items:
                            aid = item["aid"]
                            if aid in seen_aids:
                                continue
                            seen_aids.add(aid)
                            added_this_page += 1
                            results.append(
                                {
                                    "subdomain": sub,
                                    "county": county_name,
                                    "origin": origin,
                                    "preview_url": prev_url,
                                    "auction_date": day_str,
                                    "day_text": day_txt,
                                    "item": item,
                                }
                            )
                        if added_this_page == 0:
                            break

        return json.dumps(results)

    def parse(self, raw_data: str) -> list[NormalizedListing]:
        import json

        rows = json.loads(raw_data)
        listings: list[NormalizedListing] = []
        seen_ext: set[str] = set()

        for row in rows:
            sub = row["subdomain"]
            county = row["county"]
            item = row["item"]
            aid = item["aid"]
            ext_id = f"{sub}-{aid}"
            if ext_id in seen_ext:
                continue
            seen_ext.add(ext_id)

            parcel_id = item.get("parcel id") or item.get("alternate key") or item.get("alt key")
            if parcel_id and parcel_id.upper() in ("N/A", "NONE", "MULTIPLE"):
                parcel_id = None

            addr = item.get("property address") or ""
            is_unassigned = not addr or "UNASSIGNED" in addr.upper()
            case_no = item.get("case #") or item.get("certificate #") or aid
            min_bid = _parse_money(item.get("opening bid"))

            # Parse closing timestamp (default 10:00 AM ET unless day_text specifies)
            closing_at: Optional[dt.datetime] = None
            try:
                d_part = dt.datetime.strptime(row["auction_date"], "%m/%d/%Y")
                m_tm = re.search(r"(\d{1,2}:\d{2}\s*[AP]M)", row.get("day_text") or "", re.I)
                if m_tm:
                    t_part = dt.datetime.strptime(m_tm.group(1).upper().replace(" ", ""), "%I:%M%p").time()
                else:
                    t_part = dt.time(10, 0)
                closing_at = dt.datetime.combine(d_part.date(), t_part, tzinfo=ET_TZ)
            except ValueError:
                pass

            loc_label = f"{county} County, FL" if is_unassigned else f"{addr.title()}, {county} County, FL"
            title = f"{county} County Tax Deed ({parcel_id or case_no}) - {loc_label}"

            meta = {
                "auction_type": item.get("auction type") or "TAXDEED",
                "case_number": case_no,
                "certificate_number": item.get("certificate #"),
                "address": None if is_unassigned else addr,
                "assessed_value": item.get("assessed value"),
                "pa_url": item.get("pa_url"),
                "auction_date": row["auction_date"],
            }

            listings.append(
                NormalizedListing(
                    external_id=ext_id,
                    url=f"{row['origin']}/index.cfm?zaction=user&zmethod=calendar&selCalDate={row['auction_date']}",
                    title=title,
                    state="FL",
                    county=county,
                    parcel_id=parcel_id,
                    min_bid=min_bid,
                    closing_at=closing_at,
                    metadata={k: v for k, v in meta.items() if v is not None},
                )
            )

        return listings
