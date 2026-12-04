from abc import ABC, abstractmethod
from typing import Any, Type
import httpx
from app.models import NormalizedListing

SCRAPER_REGISTRY: dict[str, Type["BaseScraper"]] = {}


def register_scraper(slug: str):
    def decorator(cls: Type["BaseScraper"]):
        cls.slug = slug
        SCRAPER_REGISTRY[slug] = cls
        return cls
    return decorator


class BaseScraper(ABC):
    slug: str = ""
    timeout: float = 30.0

    def __init__(self, base_url: str):
        self.base_url = base_url
        self.client = httpx.Client(
            timeout=self.timeout,
            follow_redirects=True,
            headers={"User-Agent": "LandWatcherBot/1.0 (+https://yourdomain.com)"},
        )

    @abstractmethod
    def fetch(self) -> Any:
        raise NotImplementedError

    @abstractmethod
    def parse(self, raw_data: Any) -> list[NormalizedListing]:
        raise NotImplementedError

    def run(self) -> list[NormalizedListing]:
        try:
            raw = self.fetch()
            return self.parse(raw)
        finally:
            self.client.close()
