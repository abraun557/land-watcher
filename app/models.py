import hashlib
import json
from datetime import datetime
from decimal import Decimal
from typing import Any, Optional
from pydantic import BaseModel, Field, HttpUrl


class NormalizedListing(BaseModel):
    external_id: str
    state: str = Field(..., min_length=2, max_length=2)
    county: str
    title: str
    url: HttpUrl
    parcel_id: Optional[str] = None
    acreage: Optional[Decimal] = None
    min_bid: Optional[Decimal] = None
    closing_at: Optional[datetime] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    def content_hash(self) -> str:
        payload = {
            "title": self.title,
            "min_bid": str(self.min_bid),
            "closing_at": self.closing_at.isoformat() if self.closing_at else None,
            "parcel_id": self.parcel_id,
            "acreage": str(self.acreage),
            "metadata": self.metadata,
        }
        encoded = json.dumps(payload, sort_keys=True).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()
