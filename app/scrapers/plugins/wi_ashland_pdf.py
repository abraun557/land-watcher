from decimal import Decimal
import io
import re
from urllib.parse import urljoin
from bs4 import BeautifulSoup
from curl_cffi import requests as cf_requests
from pypdf import PdfReader
from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
}

MUNI_RE = re.compile(r"^((?:Town|City|Village)\s+of\s+[A-Za-z.\s'-]+)$", re.IGNORECASE)
TWP_RNG_RE = re.compile(
    r"^Township\s+(\d+)\s+North\s*,?\s*Range\s+(\d+)\s+(East|West)\s*:?$",
    re.IGNORECASE,
)
SEC_RE = re.compile(r"^Section\s+(\d{1,2})\s*:?$", re.IGNORECASE)
MONEY_END_RE = re.compile(r"\$([\d,]+(?:\.\d{2})?)\s*$")
QQ_RE = re.compile(r"\b(NE|NW|SE|SW)\s*1/4\s+(NE|NW|SE|SW)\s*1/4\b", re.IGNORECASE)
Q_RE = re.compile(r"\b(NE|NW|SE|SW)\s*1/4\b", re.IGNORECASE)
ACRES_RE = re.compile(r"(?<![-\d.])(\d+(?:\.\d+)?)\s*A\b", re.IGNORECASE)


def _pick_latest_notice_pdf(html: str, page_url: str) -> str | None:
    candidates: list[tuple[int, str]] = []
    soup = BeautifulSoup(html, "html.parser")
    for a in soup.find_all("a", href=True):
        href = urljoin(page_url, a["href"].strip())
        lower = href.lower()
        if not lower.endswith(".pdf"):
            continue
        if "tax_deed_notice" not in lower and "tax-deed-notice" not in lower:
            continue
        ym = re.search(r"(20\d{2})", lower)
        candidates.append((int(ym.group(1)) if ym else 0, href))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[-1][1]


def _extract_acres(text: str) -> float | None:
    for m in ACRES_RE.finditer(text):
        prefix = text[max(0, m.start() - 12) : m.start()].upper()
        if "LESS" in prefix:
            continue
        val = float(m.group(1))
        if 0 < val <= 5000:
            return val
    return None


@register_scraper("wi_ashland_pdf")
class WisconsinAshlandPdfScraper(BaseScraper):
    def _get_bytes(self, url: str) -> tuple[str, bytes]:
        resp = self.client.get(url, headers=HEADERS, follow_redirects=True, timeout=30.0)
        if resp.status_code == 403:
            cf_resp = cf_requests.get(url, impersonate="chrome", timeout=30)
            cf_resp.raise_for_status()
            return str(cf_resp.url), cf_resp.content
        resp.raise_for_status()
        return str(resp.url), resp.content

    def fetch(self) -> dict:
        pdf_url = self.base_url
        if not pdf_url.lower().endswith(".pdf"):
            final_page_url, html_bytes = self._get_bytes(self.base_url)
            resolved = _pick_latest_notice_pdf(html_bytes.decode("utf-8", errors="ignore"), final_page_url)
            if not resolved:
                raise ValueError(f"No Ashland Tax Deed Notice PDF found at {final_page_url}")
            pdf_url = resolved

        final_pdf_url, pdf_bytes = self._get_bytes(pdf_url)
        return {"pdf_url": final_pdf_url, "pdf_bytes": pdf_bytes}

    def parse(self, raw_data: dict) -> list[NormalizedListing]:
        pdf_url = raw_data["pdf_url"]
        reader = PdfReader(io.BytesIO(raw_data["pdf_bytes"]))

        current_muni = "Ashland County"
        current_twp: int | None = None
        current_rng: int | None = None
        current_rng_dir: str | None = None
        current_sec: int | None = None
        in_listings = False
        buf: list[str] = []
        raw_items: list[dict] = []

        for page in reader.pages:
            text = page.extract_text() or ""
            for raw_line in text.splitlines():
                line = " ".join(raw_line.split())
                if not line:
                    continue

                m_muni = MUNI_RE.match(line)
                if m_muni:
                    buf = []
                    current_muni = m_muni.group(1).strip().title()
                    current_twp = None
                    current_rng = None
                    current_rng_dir = None
                    current_sec = None
                    in_listings = True
                    continue

                if not in_listings:
                    continue

                m_tr = TWP_RNG_RE.match(line)
                if m_tr:
                    buf = []
                    current_twp = int(m_tr.group(1))
                    current_rng = int(m_tr.group(2))
                    current_rng_dir = m_tr.group(3)[0].upper()
                    current_sec = None
                    continue

                m_sec = SEC_RE.match(line)
                if m_sec:
                    buf = []
                    current_sec = int(m_sec.group(1))
                    continue

                buf.append(line)
                joined = " ".join(buf)
                m_money = MONEY_END_RE.search(joined)
                if m_money:
                    amount = float(m_money.group(1).replace(",", ""))
                    desc = joined[: m_money.start()].strip()
                    raw_items.append(
                        {
                            "muni": current_muni,
                            "twp": current_twp,
                            "rng": current_rng,
                            "rng_dir": current_rng_dir,
                            "sec": current_sec,
                            "desc": desc,
                            "amount": amount,
                        }
                    )
                    buf = []

        listings: list[NormalizedListing] = []
        plss_counts: dict[str, int] = {}

        for item in raw_items:
            muni = item["muni"]
            twp = item["twp"]
            rng = item["rng"]
            rng_dir = item["rng_dir"]
            sec = item["sec"]
            desc = item["desc"]
            amount = item["amount"]

            acres = _extract_acres(desc)
            qq_match = QQ_RE.search(desc)
            q_matches = Q_RE.findall(desc)

            plss_qq = f"{qq_match.group(1).upper()}{qq_match.group(2).upper()}" if qq_match else None
            plss_q = qq_match.group(2).upper() if qq_match else (q_matches[-1].upper() if q_matches else None)

            if twp is not None and rng is not None and rng_dir and sec is not None:
                base_code = f"T{twp:02d}N-R{rng:02d}{rng_dir}-S{sec:02d}"
                if plss_qq:
                    base_code = f"{base_code}-{plss_qq}"
                elif plss_q:
                    base_code = f"{base_code}-{plss_q}"
                plss_label = f"T{twp}N R{rng}{rng_dir} Sec {sec}" + (f" ({plss_qq or plss_q})" if (plss_qq or plss_q) else "")
            else:
                slug_muni = re.sub(r"[^A-Z0-9]+", "_", muni.upper()).strip("_")
                base_code = f"{slug_muni}-LOT"
                plss_label = ""

            seq = plss_counts.get(base_code, 0) + 1
            plss_counts[base_code] = seq
            ext_id = f"ashland_pdf:{base_code}:{seq}"

            acres_str = f"{acres:g} ac" if acres is not None else "Acres N/A"
            bid_display = f"${amount:,.2f} (Redemption)"
            loc_part = plss_label or muni
            title = f"{muni} | {loc_part} | {acres_str} | {desc} [Redemption]"

            metadata: dict = {
                "source_platform": "Ashland County Tax Deed Redemption Notice PDF",
                "municipality": muni,
                "catalog_url": pdf_url,
                "gis_url": "https://experience.arcgis.com/experience/61405568ac9b48d285ae0cd5ff5379c8/",
                "status": "redemption",
                "redemption_deadline": "2026-09-01",
                "min_bid": amount,
                "bid_display": bid_display,
            }
            if acres is not None:
                metadata["acres"] = acres
                metadata["acres_display"] = acres_str
            if twp is not None:
                metadata["plss_township"] = twp
            if rng is not None:
                metadata["plss_range"] = rng
            if rng_dir:
                metadata["plss_range_dir"] = rng_dir
            if sec is not None:
                metadata["plss_section"] = sec
            if plss_qq:
                metadata["plss_qq"] = plss_qq
            if plss_q:
                metadata["plss_q"] = plss_q
            if plss_label:
                metadata["plss_label"] = plss_label

            listings.append(
                NormalizedListing(
                    external_id=ext_id,
                    state="WI",
                    county="Ashland",
                    title=title[:180],
                    parcel_id=None,
                    acreage=Decimal(str(acres)) if acres is not None else None,
                    min_bid=Decimal(str(amount)),
                    url=pdf_url,
                    metadata=metadata,
                )
            )

        return listings