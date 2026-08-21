"""Lightweight Python mirror of PPR's version-1 ingestion contract.

PPR's TypeScript ingestion boundary remains authoritative. These models catch
obvious adapter mistakes before a source result is submitted to that boundary.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

INGESTION_CONTRACT_VERSION = 1

CanonicalListingStatus = Literal[
    "available",
    "under_offer",
    "unavailable",
    "unknown",
]
CanonicalTransactionType = Literal["buy", "lease", "unknown"]
CanonicalTenure = Literal[
    "freehold",
    "leasehold",
    "share_of_freehold",
    "unknown",
]

SourceSlug = Annotated[str, Field(pattern=r"^[a-z0-9_-]+$")]
NonNegativeNumber = Annotated[float, Field(ge=0, allow_inf_nan=False)]
PositiveNumber = Annotated[float, Field(gt=0, allow_inf_nan=False)]
Latitude = Annotated[float, Field(ge=-90, le=90, allow_inf_nan=False)]
Longitude = Annotated[float, Field(ge=-180, le=180, allow_inf_nan=False)]
NonNegativeInteger = Annotated[int, Field(ge=0)]

_TIMESTAMP_WITH_TIMEZONE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})"
    r"(?:\.\d+)?(?:Z|[+-](\d{2}):(\d{2}))$"
)
_HTTP_URL = re.compile(r"^https?://", re.IGNORECASE)
_CONTROL_OR_SPACE = re.compile(r"[\x00-\x20\x7f]")
_NULL_PLACEHOLDERS = {"", "-", "–", "—", "n/a"}  # noqa: RUF001


class ContractModel(BaseModel):
    """Strict base for outbound contract values without input coercion."""

    model_config = ConfigDict(strict=True, frozen=True)


class CanonicalListing(ContractModel):
    """One source-independent property observation accepted by PPR."""

    source: SourceSlug
    source_listing_id: str
    listing_url: str
    observed_at: str
    status: CanonicalListingStatus
    listed_at: str | None
    source_updated_at: str | None
    address: str | None
    postcode: str | None
    local_authority: str | None
    region: str | None
    latitude: Latitude | None
    longitude: Longitude | None
    sector: str | None
    sub_sector: str | None
    property_type: str | None
    transaction_type: CanonicalTransactionType
    tenure: CanonicalTenure
    price: NonNegativeNumber | None
    price_qualifier: str | None
    property_size_sqft: PositiveNumber | None
    site_area_acres: PositiveNumber | None
    parking_spaces: NonNegativeInteger | None
    parking_description: str | None
    description: str | None
    key_features: list[str]
    image_url: str | None
    source_diagnostics: Annotated[
        dict[str, Any] | None,
        Field(exclude_if=lambda value: value is None),
    ] = None

    @model_validator(mode="before")
    @classmethod
    def diagnostics_must_be_an_object_when_present(cls, value: object) -> object:
        if isinstance(value, Mapping) and value.get("source_diagnostics", ...) is None:
            raise ValueError("source_diagnostics must be an object when provided")
        return value

    @field_validator("source_listing_id")
    @classmethod
    def source_listing_id_must_not_be_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("source_listing_id must not be blank")
        return value

    @field_validator("listing_url", "image_url")
    @classmethod
    def urls_must_be_absolute_http_urls(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value != value.strip() or _CONTROL_OR_SPACE.search(value):
            raise ValueError("URL must not contain whitespace or control characters")
        if not _HTTP_URL.match(value):
            raise ValueError("URL must use HTTP or HTTPS")
        try:
            parsed = urlsplit(value)
            hostname = parsed.hostname
            _ = parsed.port
        except ValueError as error:
            raise ValueError("URL must be an absolute HTTP or HTTPS URL") from error
        if parsed.scheme.lower() not in {"http", "https"} or not hostname:
            raise ValueError("URL must be an absolute HTTP or HTTPS URL")
        return value

    @field_validator("observed_at", "listed_at", "source_updated_at")
    @classmethod
    def timestamps_must_include_timezones(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not _TIMESTAMP_WITH_TIMEZONE.fullmatch(value):
            raise ValueError("timestamp must be ISO 8601 with an explicit timezone")
        try:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as error:
            raise ValueError("timestamp must be a valid calendar time") from error
        return value

    @field_validator(
        "postcode",
        "local_authority",
        "region",
        "sector",
        "sub_sector",
        "property_type",
        "price_qualifier",
        "parking_description",
        "description",
    )
    @classmethod
    def nullable_strings_must_not_use_placeholders(
        cls, value: str | None
    ) -> str | None:
        if value is not None and value.strip().lower() in _NULL_PLACEHOLDERS:
            raise ValueError("use null instead of placeholder text")
        return value

    @model_validator(mode="after")
    def available_listings_have_required_facts(self) -> Self:
        if self.status != "available":
            return self
        if self.address is None or not self.address.strip():
            raise ValueError("available listings require a non-empty address")
        if self.property_size_sqft is None:
            raise ValueError("available listings require property_size_sqft")
        return self


class IngestionBatchV1(ContractModel):
    """One full-source run submitted to PPR in a single request."""

    contract_version: Literal[1]
    batch_reference: str
    source: SourceSlug
    source_complete: bool
    listings: list[CanonicalListing]

    @field_validator("batch_reference")
    @classmethod
    def batch_reference_must_not_be_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("batch_reference must not be blank")
        return value
