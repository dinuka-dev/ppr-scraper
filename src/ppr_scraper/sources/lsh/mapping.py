"""Convert LSH detail-page data into PPR's canonical listing contract."""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from typing import Any

from ppr_scraper.contracts import CanonicalListing
from ppr_scraper.sources.lsh import config
from ppr_scraper.sources.lsh.models import FetchedListing, ListingCandidate

logger = logging.getLogger(__name__)


def map_listing(
    fetched: FetchedListing,
    *,
    candidate: ListingCandidate | None = None,
    require_full_run_match: bool = False,
) -> CanonicalListing | None:
    """Map one parsed LSH listing, optionally enforcing the full-run filters."""
    page_model = fetched.page_model
    address = _nullable_text(page_model.get("address"))
    description = _normalized_text(page_model.get("description"))
    key_features = _key_features(page_model.get("key_features"))
    property_size_sqft, site_area_acres = parse_size_field(page_model.get("size_text"))
    parsed_price, price_qualifier = parse_price(page_model.get("price_text"))
    sector, sub_sector = classify_listing(
        type_labels=_string_list(page_model.get("type_labels")),
        description=description,
        key_features=key_features,
    )

    if require_full_run_match:
        rejection = _full_run_rejection(
            tenure_text=page_model.get("tenure"),
            price=parsed_price,
            property_size_sqft=property_size_sqft,
            sector=sector,
        )
        if rejection is not None:
            logger.debug(
                "LSH listing was filtered out [listing=%s reason=%s]",
                fetched.listing_id,
                rejection,
            )
            return None

    status = page_model.get("status")
    if status not in {"available", "under_offer", "unavailable"}:
        status = "unknown"
    if status == "available" and (address is None or property_size_sqft is None):
        status = "unknown"

    parking_spaces, parking_description, detected_site_area = parse_parking(
        "\n".join([description, *key_features])
    )
    if site_area_acres is None:
        site_area_acres = detected_site_area

    summary = candidate.summary if candidate else {}
    region = _infer_region(address) or (candidate.region if candidate else "")
    image_url = page_model.get("image_url") or summary.get("thumbnailUrl")

    return CanonicalListing(
        source="lsh",
        source_listing_id=fetched.listing_id,
        listing_url=fetched.listing_url,
        observed_at=_utc_now(),
        status=status,
        listed_at=None,
        source_updated_at=_timestamp(fetched.source_updated_at),
        address=address,
        postcode=_nullable_text(page_model.get("postcode")),
        local_authority=_nullable_text(fetched.local_authority),
        region=_nullable_text(region),
        latitude=_coordinate(page_model.get("latitude"), -90, 90),
        longitude=_coordinate(page_model.get("longitude"), -180, 180),
        sector=_nullable_text(sector),
        sub_sector=_nullable_text(sub_sector),
        property_type=_nullable_text(_first_string(page_model.get("type_labels"))),
        transaction_type="buy",
        tenure=normalize_tenure(page_model.get("tenure")),
        price=parsed_price,
        price_qualifier=_nullable_text(price_qualifier),
        property_size_sqft=property_size_sqft,
        site_area_acres=site_area_acres,
        parking_spaces=parking_spaces,
        parking_description=_nullable_text(parking_description),
        description=_nullable_text(description),
        key_features=key_features,
        image_url=_nullable_text(image_url),
    )


def _full_run_rejection(
    *,
    tenure_text: Any,
    price: float | None,
    property_size_sqft: float | None,
    sector: str | None,
) -> str | None:
    """Return why a listing is out of scope for a full run, or ``None`` to keep it.

    Unpriced and unsized listings are rejected rather than kept, so that one
    catalogue is judged by one standard: a listing with no size can never pass
    PPR's deterministic size gate.
    """
    if _text(tenure_text).lower() == "to let":
        return "rental_only_listing"
    if price is None:
        return "price_missing"
    if price < config.PRICE_MIN or price > config.PRICE_MAX:
        return "price_out_of_range"
    if property_size_sqft is None:
        return "size_missing"
    if property_size_sqft > config.MAX_SIZE_SQ_FT:
        return "size_over_limit"
    if not sector:
        return "sector_not_in_scope"
    return None


def classify_listing(
    *,
    type_labels: list[str],
    description: str,
    key_features: list[str],
) -> tuple[str | None, str | None]:
    """Run direct labels, label keywords, then the wider text scan."""
    for label in type_labels:
        match = config.LSH_TYPE_LABEL_MAP.get(label.strip().lower())
        if match:
            return match["sector"], match["sub_sector"]

    type_match = _scan_keywords(" ".join(type_labels).lower())
    if type_match is not None:
        return type_match

    full_text = " ".join([*type_labels, description, *key_features]).lower()
    return _scan_keywords(full_text) or (None, None)


def normalize_tenure(value: Any) -> str:
    """Normalize LSH tenure labels onto the canonical enum."""
    tenure = _text(value).lower().replace("-", " ").replace("_", " ")
    if tenure == "long leasehold" or "leasehold" in tenure:
        return "leasehold"
    if "share of freehold" in tenure:
        return "share_of_freehold"
    if "freehold" in tenure:
        return "freehold"
    return "unknown"


def parse_size_field(value: Any) -> tuple[float | None, float | None]:
    """Return square feet and site acres from one LSH size label."""
    text = _text(value)
    if not text:
        return None, None

    number = _largest_number(text)
    if number is None:
        return None, None

    lower = text.lower()
    if re.search(r"\bsq\.?\s*ft\b|\bsquare feet?\b", lower):
        return number, None
    if re.search(
        r"\bsq\.?\s*m(?:etres?)?\b|\bsqm\b|\bsquare metres?\b",
        lower,
    ):
        return round(number * 10.7639), None
    if "hectare" in lower or re.search(r"\bha\b", lower):
        return None, round(number * 2.47105, 2)
    if "acre" in lower:
        return None, round(number, 2)
    return None, None


def parse_price(value: Any) -> tuple[float | None, str | None]:
    """Parse a plain, qualified, or POA LSH price label."""
    text = _text(value)
    if not text:
        return None, None
    if re.search(r"\bpoa\b", text, flags=re.IGNORECASE):
        qualifier = re.sub(r"\s+", " ", text).strip()
        return None, qualifier or "POA"

    match = re.search(r"£\s*([\d,]+(?:\.\d+)?)", text)
    if match is None:
        return None, text

    price = float(match.group(1).replace(",", ""))
    qualifier = (text[: match.start()] + " " + text[match.end() :]).strip()
    qualifier = re.sub(r"\s+", " ", qualifier)
    return price, qualifier or None


def parse_parking(text: str) -> tuple[int | None, str | None, float | None]:
    """Extract parking facts and an acreage mention from free text."""
    parking_spaces = None
    parking_description = None
    site_area_acres = None

    lines = re.split(r"\n|(?<=[.!?])\s+", text)
    for line in lines:
        if re.search(r"\bparking\b|\bcar park\b", line, flags=re.IGNORECASE):
            count_match = re.search(
                r"(\d+)\s*(?:(?:allocated|on-site)\s+)?"
                r"(?:car\s+)?(?:parking\s+)?spaces?\b",
                line,
                flags=re.IGNORECASE,
            )
            if count_match and parking_spaces is None:
                parking_spaces = int(count_match.group(1))
            if parking_description is None:
                parking_description = line.strip()

        acres_match = re.search(
            r"(\d+(?:\.\d+)?)\s*acres?\b", line, flags=re.IGNORECASE
        )
        if acres_match and site_area_acres is None:
            site_area_acres = float(acres_match.group(1))

    return parking_spaces, parking_description, site_area_acres


def _scan_keywords(text: str) -> tuple[str, str] | None:
    for sector_entry in config.KEYWORD_TAXONOMY:
        sector = sector_entry["sector"]
        for sub_sector_entry in sector_entry["sub_sectors"]:
            for keyword in sub_sector_entry["keywords"]:
                if keyword in text:
                    return sector, sub_sector_entry["sub_sector"]
    return None


def _key_features(value: Any) -> list[str]:
    return [text for item in _string_list(value) if (text := _normalized_text(item))]


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _first_string(value: Any) -> str:
    values = _string_list(value)
    return values[0] if values else ""


def _largest_number(value: str) -> float | None:
    numbers = re.findall(r"\d+(?:,\d{3})*(?:\.\d+)?", value)
    if not numbers:
        return None
    return max(float(number.replace(",", "")) for number in numbers)


def _infer_region(address: str | None) -> str:
    lower_address = (address or "").lower()
    for location in config.LOCATIONS:
        location_name = location["name"]
        if location_name != "South East" and location_name.lower() in lower_address:
            return str(location["region"])
    if "east of england" in lower_address:
        return "East of England"
    if "south east" in lower_address:
        return "South East"
    return ""


def _coordinate(value: Any, minimum: float, maximum: float) -> float | None:
    try:
        coordinate = float(value)
    except (TypeError, ValueError):
        return None
    return coordinate if minimum <= coordinate <= maximum else None


def _normalized_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return re.sub(r"\s+", " ", value).strip()


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _nullable_text(value: Any) -> str | None:
    text = _normalized_text(value)
    return text or None


def _timestamp(value: Any) -> str | None:
    text = _text(value)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")
