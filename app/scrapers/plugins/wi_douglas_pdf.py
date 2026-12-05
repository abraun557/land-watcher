import io
import re
from urllib.parse import urljoin
from bs4 import BeautifulSoup
from pypdf import PdfReader
from app.models import NormalizedListing
from app.scrapers.base import BaseScraper, register_scraper

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
}

TAX_ID_RE = re.compile(r"^((?:[A-Z0-9]{2}\d{10}|[A-Z]{2}-\d{3}-\d{5}-\d{2}))\s+(.*)$")
DATE_RE = re.compile(r"\b\d{2}/\d{2}/\d{4}\b")
DECIMAL_ACRES_RE = re.compile(r"(?:^|\s)(\d+\.\d+)(?:\s+\d{2}/\d{2}/\d{4}|$)")
INT_ACRES_RE = re.compile(r"(?:^|\s)(\d{1,3})(?:\s+\d{2}/\d{2}/\d{4}|$)")
MUNI_RE = re.compile(r"\b((?:CITY|TOWN|VILLAGE)\s+OF\s+[A-Z\s]+?)(?:\s+\d|$)")


def _extract_acres(lines: list[str]) -> float | None:
    # Pass 1: Prefer explicit decimal acreage (avoids trailing reference integers like 214, 061, 4065)
    for line in reversed(lines):
        m = DECIMAL_ACRES_RE.search(line)
        if m:
            try:
                val = float(m.group(1))
                if 0 < val < 10000:
                    return val
            except ValueError:
                pass

    # Pass 2: Fallback to a small integer (1-999) only if no decimal exists
    for line in reversed(lines):
        if line.strip().isdigit() and len(line.strip()) >= 3 and line.strip().startswith("0"):
            continue
        m = INT_ACRES_RE.search(line)
        if m:
            try:
                val = float(m.group(1))
                if 0 < val < 1000:
                    return val
            except ValueError:
                pass

    return None


@register_scraper("wi_douglas_pdf")
class WisconsinDouglasPdfScraper(BaseScraper):
    def fetch(self) -> dict:
        pdf_url = self.base_url

        if "documentcenter/view" not in pdf_url.lower() and not pdf_url.lower().endswith(".pdf"):
            page_resp = self.client.get(self.base_url, headers=HEADERS, follow_redirects=True)
            page_resp.raise_for_status()
            soup = BeautifulSoup(page_resp.text, "html.parser")
            for a in soup.find_all("a", href=True):
                text = " ".join(a.get_text(" ", strip=True).split()).lower()
                if "available property" in text or "full list" in text:
                    pdf_url = urljoin(str(page_resp.url), a["href"].strip())
                    break

        pdf_resp = self.client.get(pdf_url, headers=HEADERS, follow_redirects=True, timeout=30.0)
        pdf_resp.raise_for_status()
        return {"pdf_url": str(pdf_resp.url), "pdf_bytes": pdf_resp.content}

    def parse(self, raw_data: dict) -> list[NormalizedListing]:
        pdf_url = raw_data["pdf_url"]
        reader = PdfReader(io.BytesIO(raw_data["pdf_bytes"]))

        records: list[tuple[str, list[str]]] = []
        current_id: str | None = None
        current_lines: list[str] = []

        for page in reader.pages[2:]:
            text = page.extract_text() or ""
            for raw_line in text.splitlines():
                line = " ".join(raw_line.split())
                if not line:
                    continue
                if re.match(r"^Page\s+\d+$", line, re.IGNORECASE):
                    continue
                if line.lower().startswith("tax id number"):
                    continue

                match = TAX_ID_RE.match(line)
                if match:
                    if current_id:
                        records.append((current_id, current_lines))
                    current_id = match.group(1)
                    current_lines = [match.group(2)] if match.group(2) else []
                elif current_id:
                    current_lines.append(line)

        if current_id:
            records.append((current_id, current_lines))

        listings: list[NormalizedListing] = []
        seen_ids: set[str] = set()

        for tax_id, lines in records:
            if tax_id in seen_ids:
                continue
            seen_ids.add(tax_id)

            full_text = " ".join(lines)
            dates = DATE_RE.findall(full_text)
            acres = _extract_acres(lines)

            muni_match = MUNI_RE.search(full_text)
            muni = muni_match.group(1).strip().title() if muni_match else "Douglas County"

            acres_str = f"{acres:g} ac" if acres is not None else "Acres N/A"
            legal_snippet = full_text[:90].strip()
            title = f"{muni} | {acres_str} | PIN {tax_id} — {legal_snippet}"

            listings.append(
                NormalizedListing(
                    external_id=f"douglas_pdf:{tax_id}",
                    state="WI",
                    county="Douglas",
                    title=title[:180],
                    url=pdf_url,
                    metadata={
                        "source_platform": "Douglas County Available Property PDF",
                        "tax_id": tax_id,
                        "municipality": muni,
                        "acres": acres,
                        "ad_dates": dates,
                        "gis_url": "https://douglascowi.wgxtreme.com/",
                        "catalog_url": pdf_url,
                    },
                )
            )

        return listings