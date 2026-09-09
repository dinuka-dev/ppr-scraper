"""Canonical mapping for Vail Williams property details."""

from __future__ import annotations

import re
from datetime import UTC, datetime

from ppr_scraper.contracts import CanonicalListing
from ppr_scraper.sources.vailwilliams import config
from ppr_scraper.sources.vailwilliams.models import (
    PostcodeGeography,
    VailWilliamsListing,
)

_TAXONOMY = (
    (
        "Healthcare",
        (
            ("care_home", ("care home", "nursing home", "residential care")),
            (
                "healthcare",
                (
                    "healthcare",
                    "medical",
                    "clinic",
                    "surgery",
                    "hospital",
                    "dental",
                    "dentist",
                    "pharmacy",
                    "veterinary",
                    "health centre",
                ),
            ),
        ),
    ),
    (
        "Education",
        (
            (
                "education",
                (
                    "education",
                    "school",
                    "college",
                    "academy",
                    "nursery",
                    "training",
                    "university",
                    "campus",
                ),
            ),
        ),
    ),
    (
        "Small Industrial Sites",
        (
            (
                "light_industrial",
                (
                    "industrial",
                    "industrial unit",
                    "light industrial",
                    "warehouse",
                    "workshop",
                    "distribution",
                    "logistics",
                ),
            ),
        ),
    ),
    (
        "Leisure",
        (
            ("hotel", ("hotel", "guest house")),
            ("pub", ("public house", "pub", "bar", "club")),
            ("restaurant", ("restaurant", "cafe", "café")),
            ("leisure", ("leisure", "hospitality", "gym", "fitness", "spa", "cinema")),
        ),
    ),
    (
        "Offices",
        (
            (
                "office",
                (
                    "serviced office",
                    "workspace",
                    "co-working",
                    "coworking",
                    "flexspace",
                    "office",
                ),
            ),
        ),
    ),
)


def map_listing(
    fetched: VailWilliamsListing,
    *,
    observed_at: str | None = None,
) -> CanonicalListing:
    """Build a fetch-only listing without applying catalogue eligibility."""
    metadata = fetched.metadata
    detail = fetched.detail
    status = detail.status
    if status == "available" and (
        detail.address is None or detail.property_size_sqft is None
    ):
        status = "unknown"

    property_types = detail.property_types or metadata.property_types
    sector, sub_sector = classify_listing(
        property_types,
        detail.description,
        detail.key_features,
    )
    property_type = ", ".join(property_types) or None

    return CanonicalListing(
        source="vailwilliams",
        source_listing_id=metadata.listing_id,
        listing_url=metadata.listing_url,
        observed_at=observed_at or _utc_now(),
        status=status,
        listed_at=metadata.listed_at or detail.listed_at,
        source_updated_at=metadata.source_updated_at or detail.source_updated_at,
        address=detail.address,
        postcode=detail.postcode,
        local_authority=fetched.local_authority,
        region=fetched.region,
        latitude=detail.latitude,
        longitude=detail.longitude,
        sector=sector,
        sub_sector=sub_sector,
        property_type=property_type,
        transaction_type=_allowed_transaction(detail.transaction_type),
        tenure=_allowed_tenure(detail.tenure),
        price=detail.price,
        price_qualifier=detail.price_qualifier,
        property_size_sqft=detail.property_size_sqft,
        site_area_acres=detail.site_area_acres,
        parking_spaces=detail.parking_spaces,
        parking_description=detail.parking_description,
        description=detail.description,
        key_features=list(detail.key_features),
        image_url=detail.image_url,
    )


def map_catalogue_listing(
    fetched: VailWilliamsListing,
    *,
    observed_at: str,
) -> CanonicalListing | None:
    """Map a listing only when it satisfies every full-run catalogue gate."""
    listing = map_listing(fetched, observed_at=observed_at)
    if not is_catalogue_candidate(listing):
        return None
    if listing.region is None:
        return None
    return listing


def is_catalogue_candidate(listing: CanonicalListing) -> bool:
    """Apply all deterministic full-run gates except verified geography."""
    return (
        listing.status in config.ELIGIBLE_STATUSES
        and listing.transaction_type == config.ELIGIBLE_TRANSACTION_TYPE
        and listing.price is not None
        and config.MIN_PRICE <= listing.price <= config.MAX_PRICE
        and listing.property_size_sqft is not None
        and listing.property_size_sqft <= config.MAX_PROPERTY_SIZE_SQFT
        and listing.sector is not None
        and listing.postcode is not None
    )


def matched_geography(
    geography: PostcodeGeography | None,
) -> tuple[str | None, str] | None:
    """Return canonical geography when postcode evidence is in agreed scope."""
    if geography is None:
        return None
    local_authority = geography.local_authority
    district = _fold(local_authority)
    county = _fold(geography.county)
    police_force = _fold(geography.police_force)
    region = _fold(geography.region)

    if region == "london":
        return local_authority, "London"
    if (
        county == "essex"
        or district in {"essex", "southend-on-sea", "thurrock"}
        or police_force == "essex"
    ):
        return local_authority, "East of England"
    if county == "hertfordshire" or police_force == "hertfordshire":
        return local_authority, "East of England"
    if district in {
        "bracknell forest",
        "reading",
        "slough",
        "west berkshire",
        "windsor and maidenhead",
        "wokingham",
    }:
        return local_authority, "South East"
    if district in {"buckinghamshire", "milton keynes"}:
        return local_authority, "South East"
    if county == "kent" or district in {"kent", "medway"}:
        return local_authority, "South East"
    if county == "surrey" or district == "surrey":
        return local_authority, "South East"
    if region == "south east":
        return local_authority, "South East"
    return None


def classify_listing(
    property_types: tuple[str, ...],
    description: str | None,
    key_features: tuple[str, ...],
) -> tuple[str | None, str | None]:
    """Classify direct type evidence first, preserving industrial precedence."""
    direct = " ".join(property_types)
    if result := _taxonomy_match(direct):
        return result
    fallback = " ".join((*key_features, description or ""))
    return _taxonomy_match(fallback) or (None, None)


def _taxonomy_match(value: str) -> tuple[str, str] | None:
    text = value.casefold()
    for sector, sub_sectors in _TAXONOMY:
        for sub_sector, keywords in sub_sectors:
            if any(_contains_keyword(text, keyword) for keyword in keywords):
                return sector, sub_sector
    return None


def _contains_keyword(text: str, keyword: str) -> bool:
    return (
        re.search(rf"(?<!\w){re.escape(keyword.casefold())}s?(?!\w)", text) is not None
    )


def _allowed_transaction(value: str) -> str:
    return value if value in {"buy", "lease", "unknown"} else "unknown"


def _allowed_tenure(value: str) -> str:
    return (
        value
        if value
        in {
            "freehold",
            "leasehold",
            "share_of_freehold",
            "unknown",
        }
        else "unknown"
    )


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _fold(value: str | None) -> str:
    return " ".join((value or "").casefold().split())
