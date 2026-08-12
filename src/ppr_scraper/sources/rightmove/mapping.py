"""Convert Rightmove property data into PPR's canonical listing contract."""

from __future__ import annotations

import html
import re
from datetime import UTC, datetime
from typing import Any

from ppr_scraper.contracts import CanonicalListing
from ppr_scraper.sources.rightmove import config
from ppr_scraper.sources.rightmove.models import FetchedListing, ListingCandidate
from ppr_scraper.sources.rightmove.parsing import page_body_text

_POSTCODE = re.compile(
    r"\b[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2}\b",
    flags=re.IGNORECASE,
)
_SQFT = re.compile(r"([\d,]+(?:\.\d+)?)\s*sq\.?\s*ft", flags=re.IGNORECASE)


def is_sector_candidate(summary: dict[str, Any]) -> bool:
    """Return whether a search result contains any configured sector keyword."""
    text_parts = [
        summary.get("propertySubType"),
        summary.get("propertyTypeFullDescription"),
        summary.get("heading"),
        summary.get("summary"),
        summary.get("displayAddress"),
    ]
    searchable_text = _join_text(text_parts).lower()

    for subsectors in config.SECTOR_KEYWORDS.values():
        for keywords in subsectors.values():
            if any(_contains_keyword(searchable_text, keyword) for keyword in keywords):
                return True
    return False


def map_listing(
    fetched: FetchedListing,
    *,
    candidate: ListingCandidate | None = None,
    require_full_run_match: bool,
) -> CanonicalListing | None:
    """Map one fetched listing, optionally enforcing the full-run filters."""
    property_data = fetched.page_model.get("propertyData")
    if not isinstance(property_data, dict):
        return None

    summary = candidate.summary if candidate else {}
    analytics = _analytics_property(fetched.page_model)

    description = normalize_text(_nested_value(property_data, "text", "description"))
    key_features = _key_features(property_data)
    display_address = _first_text(
        _nested_value(property_data, "address", "displayAddress"),
        summary.get("displayAddress"),
    )
    postcode = _extract_postcode(property_data, display_address)

    property_size_sqft = _property_size_sqft(property_data, summary, analytics)
    site_area_acres = _property_size(property_data, "ac")
    price = _listing_price(property_data, summary, analytics)
    sector, sub_sector = _classify_sector(
        property_data=property_data,
        summary=summary,
        description=description,
        key_features=key_features,
        property_size_sqft=property_size_sqft,
    )

    if require_full_run_match and not _passes_full_run_filters(
        price=price,
        property_size_sqft=property_size_sqft,
        sector=sector,
    ):
        return None

    status = _listing_status(property_data, summary, analytics)
    if status == "available" and (not display_address or property_size_sqft is None):
        # Inspection should still return incomplete listings, but must not call
        # them available because the canonical contract requires these facts.
        status = "unknown"

    latitude, longitude = _coordinates(property_data, fetched.page)
    parking_spaces, parking_description = _parking(
        property_data, key_features, description
    )

    source_region = candidate.region if candidate else ""
    region = source_region or _infer_region(display_address)

    return CanonicalListing(
        source="rightmove",
        source_listing_id=fetched.listing_id,
        listing_url=fetched.listing_url,
        observed_at=_utc_now(),
        status=status,
        listed_at=_timestamp(
            _first_value(summary.get("firstVisibleDate"), analytics.get("added"))
        ),
        source_updated_at=_timestamp(summary.get("updateDate")),
        address=_nullable_text(display_address),
        postcode=_nullable_text(postcode),
        local_authority=_nullable_text(_local_authority(description)),
        region=_nullable_text(region),
        latitude=latitude,
        longitude=longitude,
        sector=_nullable_text(sector),
        sub_sector=_nullable_text(sub_sector),
        property_type=_nullable_text(
            _first_text(
                property_data.get("propertySubType"),
                summary.get("propertySubType"),
                analytics.get("propertySubType"),
            )
        ),
        transaction_type=_transaction_type(property_data, summary),
        tenure=_tenure(property_data, summary),
        price=price,
        price_qualifier=_nullable_text(
            _price_qualifier(property_data, summary, analytics)
        ),
        property_size_sqft=property_size_sqft,
        site_area_acres=site_area_acres,
        parking_spaces=parking_spaces,
        parking_description=_nullable_text(parking_description),
        description=_nullable_text(description),
        key_features=key_features,
        image_url=_nullable_text(_image_url(property_data, summary)),
    )


def normalize_text(value: Any) -> str:
    """Turn small HTML fragments and repeated whitespace into plain text."""
    if not isinstance(value, str) or not value:
        return ""
    text = html.unescape(value)
    text = re.sub(r"<br\s*/?>", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _passes_full_run_filters(
    *,
    price: float | None,
    property_size_sqft: float | None,
    sector: str | None,
) -> bool:
    if price is None or not config.MIN_PRICE <= price <= config.MAX_PRICE:
        return False
    if property_size_sqft is None:
        return False
    if property_size_sqft > config.MAX_PROPERTY_SIZE_SQFT:
        return False
    return sector is not None


def _analytics_property(page_model: dict[str, Any]) -> dict[str, Any]:
    analytics = page_model.get("analyticsInfo")
    if not isinstance(analytics, dict):
        return {}
    analytics_property = analytics.get("analyticsProperty")
    return analytics_property if isinstance(analytics_property, dict) else {}


def _key_features(property_data: dict[str, Any]) -> list[str]:
    raw_features = property_data.get("keyFeatures")
    if not isinstance(raw_features, list):
        return []

    features: list[str] = []
    for raw_feature in raw_features:
        feature = normalize_text(raw_feature)
        if feature:
            features.append(feature)
    return features


def _extract_postcode(property_data: dict[str, Any], display_address: str) -> str:
    address = property_data.get("address")
    if isinstance(address, dict):
        outcode = _text(address.get("outcode"))
        incode = _text(address.get("incode"))
        if outcode and incode:
            return f"{outcode} {incode}"

    match = _POSTCODE.search(display_address)
    if not match:
        return ""
    compact_postcode = re.sub(r"\s+", "", match.group(0).upper())
    return f"{compact_postcode[:-3]} {compact_postcode[-3:]}"


def _property_size_sqft(
    property_data: dict[str, Any],
    summary: dict[str, Any],
    analytics: dict[str, Any],
) -> float | None:
    size = _property_size(property_data, "sqft")
    if size is not None:
        return size

    analytics_size = _positive_float(
        _first_value(analytics.get("maxSizeFt"), analytics.get("minSizeFt"))
    )
    if analytics_size is not None:
        return analytics_size

    display_size = _text(summary.get("displaySize"))
    match = _SQFT.search(display_size)
    if not match:
        return None
    return _positive_float(match.group(1).replace(",", ""))


def _property_size(property_data: dict[str, Any], unit: str) -> float | None:
    sizings = property_data.get("sizings")
    if not isinstance(sizings, list):
        return None

    for sizing in sizings:
        if not isinstance(sizing, dict) or sizing.get("unit") != unit:
            continue
        raw_size = _first_value(sizing.get("maximumSize"), sizing.get("minimumSize"))
        return _positive_float(raw_size)
    return None


def _listing_price(
    property_data: dict[str, Any],
    summary: dict[str, Any],
    analytics: dict[str, Any],
) -> float | None:
    summary_price = _nested_value(summary, "price", "amount")
    price = _non_negative_float(_first_value(summary_price, analytics.get("price")))
    if price is not None:
        return price

    primary_price = _nested_value(property_data, "prices", "primaryPrice")
    if not isinstance(primary_price, str):
        return None
    digits = re.sub(r"[^\d]", "", primary_price)
    return _non_negative_float(digits) if digits else None


def _classify_sector(
    *,
    property_data: dict[str, Any],
    summary: dict[str, Any],
    description: str,
    key_features: list[str],
    property_size_sqft: float | None,
) -> tuple[str | None, str | None]:
    primary_text = _join_text(
        [
            property_data.get("propertySubType"),
            summary.get("propertySubType"),
            summary.get("propertyTypeFullDescription"),
            summary.get("heading"),
        ]
    ).lower()
    secondary_text = _join_text(
        [
            summary.get("summary"),
            summary.get("displayAddress"),
            *key_features,
            description,
        ]
    ).lower()

    for sector, subsectors in config.SECTOR_KEYWORDS.items():
        searchable_text = primary_text
        if sector not in {"Healthcare", "Education"}:
            searchable_text = f"{primary_text} {secondary_text}"

        for sub_sector, keywords in subsectors.items():
            if not any(
                _contains_keyword(searchable_text, keyword) for keyword in keywords
            ):
                continue
            if (
                sector == "Small Industrial Sites"
                and property_size_sqft is not None
                and property_size_sqft > config.MAX_PROPERTY_SIZE_SQFT
            ):
                return None, None
            return sector, sub_sector

    return None, None


def _listing_status(
    property_data: dict[str, Any],
    summary: dict[str, Any],
    analytics: dict[str, Any],
) -> str:
    status_data = property_data.get("status")
    if (
        isinstance(status_data, dict)
        and status_data.get("archived")
        and not status_data.get("published")
    ):
        return "unavailable"

    display_status = _text(summary.get("displayStatus")).lower()
    if any(
        phrase in display_status for phrase in ("under offer", "sstc", "sold stc")
    ) or analytics.get("soldSTC"):
        return "under_offer"
    if any(
        phrase in display_status
        for phrase in ("sold", "withdrawn", "unavailable", "let agreed")
    ):
        return "unavailable"
    return "available"


def _transaction_type(
    property_data: dict[str, Any],
    summary: dict[str, Any],
) -> str:
    raw_value = _first_text(
        property_data.get("transactionType"), summary.get("transactionType")
    ).lower()
    if any(word in raw_value for word in ("rent", "let", "lease")):
        return "lease"
    if any(word in raw_value for word in ("buy", "sale")):
        return "buy"
    return "unknown"


def _tenure(property_data: dict[str, Any], summary: dict[str, Any]) -> str:
    raw_value = _nested_value(property_data, "tenure", "tenureType")
    if raw_value is None:
        raw_value = _nested_value(summary, "tenure", "tenureType")
    tenure = _text(raw_value).lower().replace("-", " ").replace("_", " ")

    if "share of freehold" in tenure:
        return "share_of_freehold"
    if "freehold" in tenure:
        return "freehold"
    if "leasehold" in tenure:
        return "leasehold"
    return "unknown"


def _price_qualifier(
    property_data: dict[str, Any],
    summary: dict[str, Any],
    analytics: dict[str, Any],
) -> str:
    display_prices = _nested_value(summary, "price", "displayPrices")
    summary_qualifier = ""
    if isinstance(display_prices, list) and display_prices:
        first_price = display_prices[0]
        if isinstance(first_price, dict):
            summary_qualifier = _text(first_price.get("displayPriceQualifier"))

    qualifier = _first_text(
        summary_qualifier,
        _nested_value(property_data, "prices", "displayPriceQualifier"),
        analytics.get("priceQualifier"),
    )
    return "" if qualifier.lower() == "none" else qualifier


def _coordinates(
    property_data: dict[str, Any],
    page: Any,
) -> tuple[float | None, float | None]:
    latitude = _float(_nested_value(property_data, "location", "latitude"))
    longitude = _float(_nested_value(property_data, "location", "longitude"))

    if latitude is None or longitude is None:
        coordinate_match = re.search(
            r"latitude=([-+]?\d+(?:\.\d+)?)&(?:amp;)?longitude=([-+]?\d+(?:\.\d+)?)",
            page_body_text(page),
            flags=re.IGNORECASE,
        )
        if coordinate_match:
            latitude = _float(coordinate_match.group(1))
            longitude = _float(coordinate_match.group(2))

    if latitude is None or not -90 <= latitude <= 90:
        latitude = None
    if longitude is None or not -180 <= longitude <= 180:
        longitude = None
    if latitude is None or longitude is None:
        return None, None
    return latitude, longitude


def _parking(
    property_data: dict[str, Any],
    key_features: list[str],
    description: str,
) -> tuple[int | None, str]:
    structured_texts = _parking_feature_texts(property_data)
    all_texts = [*structured_texts, *key_features, description]
    searchable_text = _join_text(all_texts)

    if re.search(r"\bno parking\b", searchable_text, flags=re.IGNORECASE):
        return 0, "No parking"

    parking_count_patterns = (
        r"\b(?:up to\s+)?(\d{1,4})\s+(?:on-site\s+|allocated\s+)?"
        r"(?:car\s+)?parking spaces?\b",
        r"\bparking (?:for|of)\s+(?:up to\s+)?(\d{1,4})\s+(?:cars?|vehicles?)\b",
        r"\b(\d{1,4})\s+(?:allocated\s+)?car spaces?\b",
    )
    parking_spaces = None
    for pattern in parking_count_patterns:
        match = re.search(pattern, searchable_text, flags=re.IGNORECASE)
        if match:
            parking_spaces = int(match.group(1))
            break

    description_text = _first_parking_text([*structured_texts, *key_features])
    if description_text:
        return parking_spaces, description_text
    if re.search(r"\bgarage\b", searchable_text, flags=re.IGNORECASE):
        return parking_spaces, "Garage"
    if re.search(
        r"\b(on[- ]street|off[- ]street|parking|car park|driveway|car port)\b",
        searchable_text,
        flags=re.IGNORECASE,
    ):
        return parking_spaces, "Parking mentioned in listing"
    return parking_spaces, ""


def _parking_feature_texts(property_data: dict[str, Any]) -> list[str]:
    parking_features = _nested_value(property_data, "features", "parking")
    if isinstance(parking_features, dict):
        parking_features = [parking_features]
    if not isinstance(parking_features, list):
        return []

    texts: list[str] = []
    for feature in parking_features:
        if not isinstance(feature, dict):
            continue
        text = _first_text(feature.get("displayText"), feature.get("alias"))
        if text:
            texts.append(text)
    return texts


def _first_parking_text(texts: list[str]) -> str:
    for text in texts:
        if re.search(
            r"\b(parking|car park|car spaces?|garage|driveway|car port)\b",
            text,
            flags=re.IGNORECASE,
        ):
            return text[:500]
    return ""


def _image_url(property_data: dict[str, Any], summary: dict[str, Any]) -> str:
    detail_images = property_data.get("images")
    if isinstance(detail_images, list) and detail_images:
        first_image = detail_images[0]
        if isinstance(first_image, dict):
            image_url = _text(first_image.get("url"))
            if image_url:
                return image_url

    summary_images = _nested_value(summary, "propertyImages", "images")
    if isinstance(summary_images, list) and summary_images:
        first_image = summary_images[0]
        if isinstance(first_image, dict):
            return _first_text(first_image.get("srcUrl"), first_image.get("url"))
    return ""


def _local_authority(description: str) -> str:
    explicit_match = re.search(
        r"\b([A-Z][A-Za-z&\-\s]+?)\s+Council\b(?:\s+have|\s+has|\s+informed)",
        description,
    )
    if explicit_match:
        return explicit_match.group(1).strip()

    fallback_match = re.search(r"\b([A-Z][A-Za-z&\-\s]+?)\s+Council\b", description)
    if not fallback_match:
        return ""

    candidate = fallback_match.group(1).strip()
    invalid_words = ("british", "trust", "partnership", "charity")
    if any(word in candidate.lower() for word in invalid_words):
        return ""
    return candidate


def _infer_region(display_address: str) -> str:
    address = display_address.lower()
    if "london" in address:
        return "London"
    if any(
        county in address
        for county in (
            "essex",
            "hertfordshire",
            "suffolk",
            "norfolk",
            "cambridgeshire",
        )
    ):
        return "East of England"
    if any(
        county in address
        for county in (
            "oxfordshire",
            "berkshire",
            "buckinghamshire",
            "kent",
            "surrey",
            "hampshire",
            "east sussex",
            "west sussex",
            "south east",
        )
    ):
        return "South East"
    return ""


def _timestamp(value: Any) -> str | None:
    text = _text(value)
    if not text:
        return None

    try:
        if len(text) == 8 and text.isdigit():
            parsed = datetime.strptime(text, "%Y%m%d").replace(tzinfo=UTC)
        else:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")
    except ValueError:
        return None


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _nested_value(value: Any, *keys: str) -> Any:
    current = value
    for key in keys:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def _first_value(*values: Any) -> Any:
    for value in values:
        if value is not None and value != "":
            return value
    return None


def _first_text(*values: Any) -> str:
    for value in values:
        text = _text(value)
        if text:
            return text
    return ""


def _join_text(values: list[Any]) -> str:
    return " ".join(text for value in values if (text := _text(value)))


def _contains_keyword(text: str, keyword: str) -> bool:
    """Match a word or phrase without matching inside a longer word."""
    pattern = rf"(?<!\w){re.escape(keyword)}(?!\w)"
    return re.search(pattern, text) is not None


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _nullable_text(value: Any) -> str | None:
    text = _text(value)
    return text or None


def _float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _positive_float(value: Any) -> float | None:
    number = _float(value)
    return number if number is not None and number > 0 else None


def _non_negative_float(value: Any) -> float | None:
    number = _float(value)
    return number if number is not None and number >= 0 else None
