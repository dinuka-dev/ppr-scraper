"""Map validated Savills property data to the canonical listing contract."""

from __future__ import annotations

import html
import math
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urljoin, urlsplit

from ppr_scraper.contracts import CanonicalListing
from ppr_scraper.sources.savills import config
from ppr_scraper.sources.savills.models import SavillsListing

_HTML_BREAK = re.compile(r"<br\s*/?>|</(?:p|div|li|h[1-6])>", re.IGNORECASE)
_HTML_TAG = re.compile(r"<[^>]+>")
_POSTCODE = re.compile(
    r"\b(?:GIR ?0AA|[A-Z]{1,2}\d[A-Z\d]? ?\d[A-Z]{2})\b", re.IGNORECASE
)
_SQFT = re.compile(r"(?P<amount>\d[\d,]*(?:\.\d+)?)\s*sq\.?\s*ft\b", re.I)
_LAND_AREA = re.compile(
    r"(?P<amount>\d[\d,]*(?:\.\d+)?)\s*"
    r"(?P<unit>acres?|hectares?|ha)\b",
    re.I,
)
_MONEY = re.compile(
    r"(?:£|GBP\s*)(?P<amount>\d[\d,]*(?:\.\d+)?)\s*"
    r"(?P<scale>m(?:illion)?|k)?\b",
    re.I,
)
_PARKING = re.compile(
    r"\b(?:parking|car park|car spaces?|garage|garages|driveway|car port)\b", re.I
)
_PARKING_COUNT = re.compile(
    r"\b(?:parking (?:for|of)\s+)?(?:up to\s+|approximately\s+|c\.?\s*)?"
    r"(?P<count>\d{1,4})\s+(?:(?:allocated|marked)\s+)?"
    r"(?:car\s+)?(?:parking\s+)?(?:spaces?|cars?|vehicles?)\b",
    re.I,
)
_AUTHORITY = re.compile(
    r"\b(?P<name>(?:London Borough of\s+)?"
    r"(?:[A-Z][A-Za-z'\u2019&.\-]*\s+){1,5}(?:Council|Local Authority))\b"
)
_PLACEHOLDERS = frozenset(
    {"", "-", "\u2013", "\u2014", "\u00a3", "n/a", "not available"}
)

_REGIONS = {
    "London": (
        "london",
        "greater london",
        "city of london",
    ),
    "East of England": (
        "bedfordshire",
        "cambridgeshire",
        "essex",
        "hertfordshire",
        "norfolk",
        "suffolk",
    ),
    "South East": (
        "berkshire",
        "buckinghamshire",
        "east sussex",
        "hampshire",
        "isle of wight",
        "kent",
        "oxfordshire",
        "surrey",
        "west sussex",
    ),
}


def map_listing(
    fetched: SavillsListing,
    *,
    observed_at: str | None = None,
) -> CanonicalListing:
    """Build a fetch-only canonical listing without catalogue filters."""
    property_record = fetched.property
    display_address = _address(property_record)
    building_size = _building_size_sqft(property_record)
    status = _status(property_record)
    if status == "available" and (display_address is None or building_size is None):
        status = "unknown"

    latitude, longitude = _coordinates(property_record)
    sector, sub_sector = _classification(property_record)
    parking_spaces, parking_description = _parking_evidence(property_record)

    return CanonicalListing(
        source="savills",
        source_listing_id=fetched.listing_id,
        listing_url=fetched.listing_url,
        observed_at=observed_at or _utc_now(),
        status=status,
        listed_at=normalize_timestamp(property_record.get("CreateDate")),
        source_updated_at=normalize_timestamp(property_record.get("ModifyDate")),
        address=display_address,
        postcode=_postcode(property_record, display_address),
        local_authority=_local_authority(property_record),
        region=fetched.region or _region(property_record, display_address),
        latitude=latitude,
        longitude=longitude,
        sector=sector,
        sub_sector=sub_sector,
        property_type=_property_type(property_record),
        transaction_type=_transaction_type(property_record),
        tenure=_tenure(property_record),
        price=_price(property_record),
        price_qualifier=_price_qualifier(property_record),
        property_size_sqft=building_size,
        site_area_acres=_site_area_acres(property_record),
        parking_spaces=parking_spaces,
        parking_description=parking_description,
        description=_description(property_record),
        key_features=_key_features(property_record),
        image_url=_primary_image_url(property_record),
    )


def map_catalogue_listing(
    fetched: SavillsListing,
    *,
    observed_at: str,
) -> CanonicalListing | None:
    """Map one detail record and enforce every configured full-run gate."""
    listing = map_listing(fetched, observed_at=observed_at)
    if listing.transaction_type != config.ELIGIBLE_TRANSACTION_TYPE:
        return None
    if (
        listing.price is None
        or not config.MIN_PRICE <= listing.price <= config.MAX_PRICE
    ):
        return None
    if listing.property_size_sqft is None:
        return None
    if listing.property_size_sqft > config.MAX_PROPERTY_SIZE_SQFT:
        return None
    if listing.sector is None:
        return None
    if listing.region not in config.ELIGIBLE_REGIONS:
        return None
    if listing.status not in config.ELIGIBLE_STATUSES:
        return None
    return listing


def normalize_timestamp(value: Any) -> str | None:
    """Normalize a source timestamp, treating a missing offset as UTC."""
    text = _text(value)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.year <= 1900:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.isoformat().replace("+00:00", "Z")


def normalize_rich_text(value: Any) -> str:
    """Turn Savills HTML fragments into readable plain text."""
    if not isinstance(value, str) or not value:
        return ""
    # Savills sometimes serves a mis-decoded pound sign; keep it as currency evidence.
    text = html.unescape(value).replace("�", "£")
    text = _HTML_BREAK.sub("\n", text)
    text = _HTML_TAG.sub(" ", text)
    lines = [re.sub(r"\s+", " ", line).strip(" •\t") for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def _status(property_record: dict[str, Any]) -> str:
    if any(property_record.get(key) is True for key in ("IsSold", "IsLet", "IsHidden")):
        return "unavailable"
    status_text = " ".join(
        _text(value)
        for value in (
            property_record.get("PropertyStatusFlagTranslation"),
            property_record.get("FlagLabel"),
            property_record.get("Status"),
            _mapping(property_record.get("Tracking")).get("propertySoldState"),
        )
        if _text(value)
    ).casefold()
    if re.search(r"\b(?:under offer|under contract|reserved)\b", status_text):
        return "under_offer"
    if re.search(
        r"\b(?:sold|let|withdrawn|unavailable|removed|archived)\b", status_text
    ):
        return "unavailable"
    if re.search(r"\b(?:available|new|for sale|active)\b", status_text):
        return "available"
    if not status_text and all(
        property_record.get(key) is False for key in ("IsSold", "IsLet", "IsHidden")
    ):
        return "available"
    return "unknown"


def _address(property_record: dict[str, Any]) -> str | None:
    parts: list[str] = []
    for key in ("AddressLine1", "AddressLine2", "AddressLine3", "AddressLine4"):
        part = _nullable_text(property_record.get(key))
        if part and part.casefold() not in {value.casefold() for value in parts}:
            parts.append(part)
    return ", ".join(parts) or None


def _postcode(property_record: dict[str, Any], address: str | None) -> str | None:
    for key in ("PostCode", "Postcode", "PostalCode"):
        if postcode := _formatted_postcode(_text(property_record.get(key))):
            return postcode
    match = _POSTCODE.search(address or "")
    return _formatted_postcode(match.group(0)) if match else None


def _formatted_postcode(value: str) -> str | None:
    compact = re.sub(r"\s+", "", value.upper())
    if not _POSTCODE.fullmatch(compact):
        return None
    return f"{compact[:-3]} {compact[-3:]}"


def _local_authority(property_record: dict[str, Any]) -> str | None:
    for key in (
        "LocalAuthority",
        "LocalAuthorityName",
        "LocalPlanningAuthority",
        "District",
    ):
        if value := _nullable_text(property_record.get(key)):
            return value
    match = _AUTHORITY.search("\n".join(_all_evidence(property_record)))
    return _nullable_text(match.group("name")) if match else None


def _region(property_record: dict[str, Any], address: str | None) -> str | None:
    evidence = [
        _text(property_record.get(key))
        for key in ("Region", "RegionName", "County", "CountyName")
    ]
    evidence.append(address or "")
    joined = " ".join(evidence).casefold()
    for region, place_names in _REGIONS.items():
        if any(
            re.search(rf"(?<!\w){re.escape(place)}(?!\w)", joined)
            for place in place_names
        ):
            return region
    return None


def _coordinates(property_record: dict[str, Any]) -> tuple[float | None, float | None]:
    latitude = _coordinate(property_record.get("Latitude"), -90, 90)
    longitude = _coordinate(property_record.get("Longitude"), -180, 180)
    if latitude is None or longitude is None:
        return None, None
    return latitude, longitude


def _coordinate(value: Any, minimum: float, maximum: float) -> float | None:
    number = _number(value)
    return number if number is not None and minimum <= number <= maximum else None


def _property_type(property_record: dict[str, Any]) -> str | None:
    for value in _property_type_labels(property_record):
        if text := _nullable_text(value):
            return text
    return None


def _property_type_labels(property_record: dict[str, Any]) -> list[Any]:
    labels: list[Any] = [property_record.get("PropertyType")]
    raw_types = property_record.get("PropertyTypes")
    if isinstance(raw_types, list):
        for item in raw_types:
            labels.append(item.get("Caption") if isinstance(item, dict) else item)
    return labels


def _classification(property_record: dict[str, Any]) -> tuple[str | None, str | None]:
    primary = " ".join(
        filter(None, (_text(value) for value in _property_type_labels(property_record)))
    )
    if match := _taxonomy_match(primary):
        return match

    for text in [
        *_key_features(property_record),
        _text(property_record.get("Description")),
    ]:
        if match := _taxonomy_match(text):
            return match
    return None, None


def _taxonomy_match(value: str) -> tuple[str, str] | None:
    lowered = value.casefold()
    for sector, sub_sectors in config.SECTOR_TAXONOMY:
        for sub_sector, keywords in sub_sectors:
            if any(_contains_keyword(lowered, keyword) for keyword in keywords):
                return sector, sub_sector
    return None


def _contains_keyword(text: str, keyword: str) -> bool:
    """Match a whole word or phrase, accepting a simple plural label."""
    pattern = rf"(?<!\w){re.escape(keyword.casefold())}s?(?!\w)"
    return re.search(pattern, text) is not None


def _transaction_type(property_record: dict[str, Any]) -> str:
    value = property_record.get("BuyOrRent")
    if value == 0 or _text(value).casefold() in {"buy", "sale", "for sale"}:
        return "buy"
    if value == 1 or _text(value).casefold() in {"rent", "lease", "to let"}:
        return "lease"
    tenure_code = _text(property_record.get("TenureType")).upper()
    if tenure_code == "GRS_T_B":
        return "buy"
    if tenure_code == "GRS_T_R":
        return "lease"
    return "unknown"


def _tenure(property_record: dict[str, Any]) -> str:
    value = " ".join(
        filter(
            None,
            (
                _text(property_record.get("OwnershipTypeDescription")),
                _text(property_record.get("TenureLeaseTypeDescription")),
            ),
        )
    ).casefold()
    if "share of freehold" in value:
        return "share_of_freehold"
    if "freehold" in value:
        return "freehold"
    if "leasehold" in value or "lease" in value:
        return "leasehold"
    return "unknown"


def _price(property_record: dict[str, Any]) -> float | None:
    for key in ("Price", "PriceValue", "MinimumPrice"):
        if price := _positive_number(property_record.get(key)):
            return price
    for key in ("InvariantFullPriceText", "DisplayPriceText", "OriginalPriceText"):
        if match := _MONEY.search(_text(property_record.get(key))):
            amount = _positive_number(match.group("amount"))
            if amount is None:
                continue
            scale = (match.group("scale") or "").casefold()
            if scale.startswith("m"):
                amount *= 1_000_000
            elif scale == "k":
                amount *= 1_000
            return amount
    return None


def _price_qualifier(property_record: dict[str, Any]) -> str | None:
    if qualifier := _nullable_text(property_record.get("GuidePriceText")):
        return qualifier
    full_price = _nullable_text(property_record.get("InvariantFullPriceText"))
    if not full_price:
        return None
    if "price on application" in full_price.casefold():
        return "Price on application"
    prefix = re.split(r"(?:£|GBP\s*|\d)", full_price, maxsplit=1)[0].strip(" :-")
    return _nullable_text(prefix)


def _building_size_sqft(property_record: dict[str, Any]) -> float | None:
    candidates: list[float] = []
    for key in ("SizeSqFt", "SizeMaximumSqFt", "SaleableAreaSqFt"):
        if value := _positive_number(property_record.get(key)):
            candidates.append(value)
    for key in ("Size", "SizeMaximum", "AvailableSize", "AvailableSizeMaximum"):
        if value := _positive_number(_mapping(property_record.get(key)).get("SqFt")):
            candidates.append(value)
    if candidates:
        return max(candidates)

    for text in _all_evidence(property_record):
        for match in _SQFT.finditer(text):
            before = text[max(0, match.start() - 45) : match.start()]
            if re.search(r"\b(?:site|land|plot)\b", before, re.I):
                continue
            if value := _positive_number(match.group("amount")):
                candidates.append(value)
    return max(candidates, default=None)


def _site_area_acres(property_record: dict[str, Any]) -> float | None:
    candidates: list[float] = []
    for key in ("LandAreaAcres", "SizeAcres", "SaleableAreaAcres"):
        if value := _positive_number(property_record.get(key)):
            candidates.append(value)
    for key in ("LandArea", "Size", "SizeMaximum", "SaleableArea"):
        if value := _positive_number(_mapping(property_record.get(key)).get("Acres")):
            candidates.append(value)
    for text in _all_evidence(property_record):
        for match in _LAND_AREA.finditer(text):
            if value := _positive_number(match.group("amount")):
                if match.group("unit").casefold() in {"hectare", "hectares", "ha"}:
                    value *= 2.47105
                candidates.append(round(value, 4))
    return max(candidates, default=None)


def _parking_evidence(property_record: dict[str, Any]) -> tuple[int | None, str | None]:
    structured_count = _positive_integer(property_record.get("CarSpaces"))
    for statement in _evidence_statements(property_record):
        if not _PARKING.search(statement):
            continue
        count_match = _PARKING_COUNT.search(statement)
        count = int(count_match.group("count")) if count_match else structured_count
        if re.search(r"\bno (?:car )?parking\b", statement, re.I):
            count = 0
        return count, statement[:250]
    return structured_count, None


def _description(property_record: dict[str, Any]) -> str | None:
    paragraphs: list[str] = []
    _append_unique(paragraphs, property_record.get("Description"))
    long_description = property_record.get("LongDescription")
    if isinstance(long_description, list):
        for section in long_description:
            if not isinstance(section, dict):
                continue
            _append_unique(paragraphs, section.get("Head"))
            _append_unique(paragraphs, section.get("Body"))
    for key in ("AdditionalInformation", "Location"):
        for value in _list_values(property_record.get(key)):
            _append_unique(paragraphs, value)
    return "\n\n".join(paragraphs) or None


def _key_features(property_record: dict[str, Any]) -> list[str]:
    features: list[str] = []
    for key in ("WebFeatureList", "Features"):
        for value in _list_values(property_record.get(key)):
            text = normalize_rich_text(value)
            if text and text.casefold() not in {item.casefold() for item in features}:
                features.append(text)
    return features


def _primary_image_url(property_record: dict[str, Any]) -> str | None:
    for gallery_name in ("PropertyCardImagesGallery", "ImagesGallery"):
        gallery = property_record.get(gallery_name)
        if not isinstance(gallery, list):
            continue
        images = sorted(
            (item for item in gallery if isinstance(item, dict)),
            key=lambda item: _sort_order(item.get("DisplayOrder")),
        )
        for image in images:
            for key in ("ImageUrl_L", "ImageUrl_M", "ImageUrl_S", "ImageUrl"):
                if url := _absolute_url(image.get(key), property_record):
                    return url
    return None


def _absolute_url(value: Any, property_record: dict[str, Any]) -> str | None:
    text = _text(value)
    if not text:
        return None
    if text.startswith("/"):
        text = urljoin(config.BASE_URL, text)
    elif not text.startswith(("http://", "https://")):
        asset_base = _text(property_record.get("AssetBaseUrl"))
        if not asset_base:
            return None
        text = urljoin(asset_base, text)
    try:
        parsed = urlsplit(text)
    except ValueError:
        return None
    return text if parsed.scheme in {"http", "https"} and parsed.hostname else None


def _all_evidence(property_record: dict[str, Any]) -> list[str]:
    evidence = [*_key_features(property_record)]
    if description := _description(property_record):
        evidence.append(description)
    for key in ("SizeDescription", "FooterSizeFormatted", "LandAreaFormatted"):
        if text := normalize_rich_text(property_record.get(key)):
            evidence.append(text)
    return evidence


def _evidence_statements(property_record: dict[str, Any]) -> list[str]:
    statements: list[str] = []
    for text in _all_evidence(property_record):
        statements.extend(
            part.strip()
            for part in re.split(r"(?<=[.!?])\s+|[\r\n]+", text)
            if part.strip()
        )
    return statements


def _append_unique(values: list[str], value: Any) -> None:
    text = normalize_rich_text(value)
    if text and text.casefold() not in {item.casefold() for item in values}:
        values.append(text)


def _list_values(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        return [value]
    return []


def _positive_number(value: Any) -> float | None:
    number = _number(value)
    return number if number is not None and number > 0 else None


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _positive_integer(value: Any) -> int | None:
    number = _positive_number(value)
    return int(number) if number is not None and number.is_integer() else None


def _nullable_text(value: Any) -> str | None:
    text = normalize_rich_text(value)
    return text if text.casefold() not in _PLACEHOLDERS else None


def _text(value: Any) -> str:
    return normalize_rich_text(value)


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _sort_order(value: Any) -> float:
    number = _number(value)
    return number if number is not None else float("inf")


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")
