"""Extract review-ready evidence from one Allsop lot version."""

from __future__ import annotations

import html
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urljoin
from uuid import UUID

from ppr_scraper.sources.allsop import config

_MARKDOWN_LINK = re.compile(r"\[([^]]+)]\([^)]*\)")
_HTML_BREAK = re.compile(r"<br\s*/?>|</(?:p|div|li|h[1-6])>", re.IGNORECASE)
_HTML_TAG = re.compile(r"<[^>]+>")
_MARKDOWN_DECORATION = re.compile(r"(?<!\w)[*_~`]+|[*_~`]+(?!\w)")
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+|[\r\n]+")
_UUID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-"
    r"[0-9a-f]{12}$",
    re.IGNORECASE,
)
_POSTCODE = re.compile(
    r"^(?:GIR ?0AA|[A-Z]{1,2}\d[A-Z\d]? ?\d[A-Z]{2})$",
    re.IGNORECASE,
)
_SPECULATIVE_USE = re.compile(
    r"\b(?:planning|development potential|potential (?:for|as|to)|proposed|"
    r"proposal|subject to (?:planning|consents?)|suitable for|may suit|"
    r"possible (?:future )?(?:use|development)|could be|opportunity to "
    r"(?:convert|develop|redevelop|repurpose))\b",
    re.IGNORECASE,
)
_NEARBY_CONTEXT = re.compile(
    r"\b(?:nearby|neighbou?ring|occupiers? (?:close by|nearby|include)|"
    r"surrounding (?:area|occupiers?)|adjacent to|adjoining|opposite|"
    r"located (?:near|between|close to)|close to|in the vicinity|near|"
    r"town (?:is )?home to|within \d|"
    r"\d+(?:\.\d+)?\s*(?:m|metres?|miles?) (?:from|to))\b",
    re.IGNORECASE,
)
_PARKING = re.compile(
    r"\b(?:parking|car park|car spaces?|garage|garages|driveway|car port)\b",
    re.IGNORECASE,
)
_UNRELATED_PARKING = re.compile(
    r"\b(?:nearby|neighbou?ring|adjacent|adjoining|opposite|public|municipal|"
    r"station|supermarket|other occupiers?|nearby occupiers?)\b",
    re.IGNORECASE,
)
_PROPERTY_PARKING_CONTEXT = re.compile(
    r"\b(?:the property|the lot|the building|subject property)\s+"
    r"(?:benefits from|includes?|provides?|comprises?|has|contains?)\b|"
    r"\b(?:on[- ]site|allocated to (?:the )?property)\b",
    re.IGNORECASE,
)
_PARKING_COUNTS = (
    re.compile(
        r"\b(?:up to\s+|approximately\s+|approx\.?\s+|c\.?\s*)?"
        r"(\d{1,4})(?:\s*[-/]\s*\d{1,4})?\s+"
        r"(?:(?:allocated|marked|on-site|disabled)\s+)?"
        r"(?:car\s+)?(?:parking\s+)?spaces?\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bparking (?:for|of)\s+(?:up to\s+|approximately\s+)?"
        r"(\d{1,4})\s+(?:cars?|vehicles?)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:car park|parking)\s+(?:provides?|comprises?|with)\s+"
        r"(?:approximately\s+|c\.?\s*)?(\d{1,4})\s+(?:spaces?|cars?)\b",
        re.IGNORECASE,
    ),
)
_AUTHORITY_LABEL = re.compile(
    r"\b(?:local (?:planning )?authority|council)\s*[:\-]\s*"
    r"(?P<name>[^\n.;|]+)",
    re.IGNORECASE,
)
_NAMED_COUNCIL = re.compile(
    r"\b(?P<name>(?:London Borough of\s+)?"
    r"(?:[A-Z][A-Za-z'\u2019&.\-]*\s+){1,5}Council)\b"
)
_LONDON_AUTHORITY = re.compile(
    r"\b(?P<name>London Borough of\s+[A-Z][A-Za-z'\u2019&.\- ]{1,60})\b"
)


def normalize_rich_text(value: Any) -> str:
    """Return readable plain text from Allsop's small HTML/Markdown fragments."""
    if not isinstance(value, str) or not value:
        return ""
    text = html.unescape(value)
    text = _MARKDOWN_LINK.sub(r"\1", text)
    text = _HTML_BREAK.sub("\n", text)
    text = _HTML_TAG.sub(" ", text)
    text = _MARKDOWN_DECORATION.sub("", text)
    lines = [re.sub(r"\s+", " ", line).strip(" •\t") for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def description_text(version: dict[str, Any]) -> str | None:
    """Join the source description bullets without inventing missing prose."""
    paragraphs = _text_values(version.get("description"))
    return "\n\n".join(paragraphs) or None


def key_features(version: dict[str, Any]) -> list[str]:
    """Return cleaned feature bullets in their source order."""
    return _text_values(version.get("features"))


def property_type(version: dict[str, Any]) -> str | None:
    """Return the first explicit source property-type label."""
    lot = _mapping(version.get("lot"))
    allsop_property = _mapping(version.get("allsop_property"))
    direct_values = (
        version.get("allsop_propertytypetext"),
        version.get("allsop_propertytypedescription"),
        version.get("allsop_propertytype"),
        version.get("allsop_propertytypesub"),
        allsop_property.get("allsop_propertysubtype"),
        allsop_property.get("allsop_propertytype"),
        lot.get("primary_property_type"),
    )
    for value in direct_values:
        if text := _humanized_label(value):
            return text

    labels = _type_labels(version)
    return _humanized_label(labels[0]) if labels else None


def classify_property(version: dict[str, Any]) -> tuple[str | None, str | None]:
    """Classify actual property evidence in source-priority order."""
    primary = [
        normalize_rich_text(version.get("allsop_propertybyline")),
        *(_humanized_label(value) for value in _type_labels(version)),
        property_type(version) or "",
    ]
    evidence_groups = (
        primary,
        _text_values(version.get("accommodation_bullets")),
        _text_values(version.get("description")),
        _text_values(version.get("features")),
    )
    for group in evidence_groups:
        for text in group:
            for statement in _classification_statements(text):
                if match := _taxonomy_match(statement):
                    return match
    return None, None


def matched_locations(version: dict[str, Any]) -> list[str]:
    """Return configured location names supported by detail evidence."""
    allsop_property = _mapping(version.get("allsop_property"))
    county = _first_text(
        version.get("allsop_propertycounty"),
        allsop_property.get("allsop_county"),
    )
    town = _first_text(
        version.get("allsop_propertytown"),
        allsop_property.get("allsop_towncity"),
    )
    if county:
        county_matches = _county_matches(county)
        if county_matches:
            return county_matches
        return []

    if _is_london(town):
        return ["London"]

    region_text = " ".join(
        filter(
            None,
            (
                _first_text(version.get("allsop_propertyregion")),
                _first_text(allsop_property.get("allsop_regioncode")),
            ),
        )
    )
    return _region_tag_matches(region_text)


def canonical_region(version: dict[str, Any]) -> str | None:
    """Return the region belonging to the first configured location match."""
    matches = set(matched_locations(version))
    for location in config.LOCATIONS:
        if location["name"] in matches:
            return str(location["region"])
    return None


def parking_evidence(version: dict[str, Any]) -> tuple[int | None, str | None]:
    """Extract parking attached to the subject property, not nearby facilities."""
    counted: tuple[int, str] | None = None
    mentioned: str | None = None
    texts = [
        *_text_values(version.get("features")),
        *_text_values(version.get("description")),
        *_text_values(version.get("accommodation_bullets")),
    ]
    for text in texts:
        for statement in _sentences(text):
            if not _PARKING.search(statement) or _is_unrelated_parking(statement):
                continue
            if re.search(r"\bno (?:car )?parking\b", statement, re.IGNORECASE):
                return 0, statement
            count = _parking_count(statement)
            if count is not None and counted is None:
                counted = count, statement
            elif mentioned is None:
                mentioned = statement
    if counted is not None:
        return counted
    return None, mentioned


def local_authority(version: dict[str, Any]) -> str | None:
    """Return an explicitly named authority and never derive one from a URL."""
    for direct_key in ("allsop_localauthority", "local_authority"):
        if authority := _valid_authority_name(version.get(direct_key)):
            return authority

    texts = [
        *_text_values(version.get("lot_values")),
        *_text_values(version.get("description")),
        *_text_values(version.get("features")),
    ]
    for text in texts:
        match = _AUTHORITY_LABEL.search(text)
        if match and (authority := _valid_authority_name(match.group("name"))):
            return authority
        for pattern in (_NAMED_COUNCIL, _LONDON_AUTHORITY):
            match = pattern.search(text)
            if match and (authority := _valid_authority_name(match.group("name"))):
                return authority
    return None


def source_updated_at(version: dict[str, Any]) -> str | None:
    """Return the latest valid property, lot, version, or addendum update."""
    lot = _mapping(version.get("lot"))
    allsop_property = _mapping(version.get("allsop_property"))
    property_data = _mapping(version.get("property"))
    candidates = (
        version.get("updated_at"),
        version.get("live_addendum_updated_at"),
        allsop_property.get("updated_at"),
        property_data.get("updated_at"),
        lot.get("updated_at"),
        lot.get("live_addendum_updated_at"),
        lot.get("lot_status_updated_at"),
    )
    parsed = [timestamp for value in candidates if (timestamp := _timestamp(value))]
    for key in ("addendum", "live_addendum"):
        addendum = _mapping(version.get(key))
        if timestamp := _timestamp(addendum.get("updated_at")):
            parsed.append(timestamp)
    if not parsed:
        return None
    return max(parsed).isoformat().replace("+00:00", "Z")


def coordinates(version: dict[str, Any]) -> tuple[float | None, float | None]:
    """Return valid property coordinates from the most direct source object."""
    allsop_property = _mapping(version.get("allsop_property"))
    property_data = _mapping(version.get("property"))
    latitude = _coordinate(
        _first_present(
            version.get("allsop_latitude"),
            allsop_property.get("allsop_latitude"),
            property_data.get("google_streetview_latitude"),
        ),
        -90,
        90,
    )
    longitude = _coordinate(
        _first_present(
            version.get("allsop_longitude"),
            allsop_property.get("allsop_longitude"),
            property_data.get("google_streetview_longitude"),
        ),
        -180,
        180,
    )
    if latitude is None or longitude is None:
        return None, None
    return latitude, longitude


def primary_image_url(version: dict[str, Any]) -> str | None:
    """Return the first ordered, non-deleted featured image."""
    images = version.get("images")
    if not isinstance(images, list):
        return None
    featured = [
        image
        for image in images
        if isinstance(image, dict)
        and image.get("deleted") is not True
        and str(image.get("type", "")).strip().lower() == "featured"
    ]
    featured.sort(key=lambda image: _sort_order(image.get("sort_order")))
    for image in featured:
        for key in ("image_url", "url", "dataUrl"):
            if url := _absolute_url(image.get(key)):
                return url
        if file_id := _uuid_text(image.get("file_id")):
            return config.file_url(file_id)
    return None


def postcode(version: dict[str, Any]) -> str | None:
    """Return the source postcode in conventional uppercase spacing."""
    allsop_property = _mapping(version.get("allsop_property"))
    text = _first_text(
        version.get("allsop_propertypostcode"),
        allsop_property.get("allsop_postcode"),
    )
    if not text:
        return None
    compact = re.sub(r"\s+", "", text).upper()
    if not _POSTCODE.fullmatch(compact):
        return None
    return f"{compact[:-3]} {compact[-3:]}"


def address(version: dict[str, Any]) -> str | None:
    """Build the display address without leaking Allsop's internal property UUID."""
    allsop_property = _mapping(version.get("allsop_property"))
    building = _first_text(
        version.get("allsop_propertyname"),
        allsop_property.get("allsop_buildingname"),
    )
    number = _first_text(allsop_property.get("allsop_housenoname"))
    direct_number = _first_text(version.get("allsop_propertyno"))
    if number is None and direct_number and not _UUID.fullmatch(direct_number):
        number = direct_number

    street = _first_text(
        version.get("allsop_propertyaddress1"),
        allsop_property.get("allsop_streetname"),
    )
    first_line_parts: list[str] = []
    for part in (building, number, street):
        if not part:
            continue
        existing = " ".join(first_line_parts).casefold()
        if part.casefold() not in existing:
            first_line_parts.append(part)
    first_line = " ".join(first_line_parts)
    has_property_address = bool(first_line or version.get("allsop_propertyaddress2"))
    if not has_property_address:
        return None

    parts = (
        first_line,
        _first_text(version.get("allsop_propertyaddress2")),
        _first_text(
            version.get("allsop_propertyaddress3"),
            allsop_property.get("allsop_address3"),
        ),
        _first_text(
            version.get("allsop_propertytown"),
            allsop_property.get("allsop_towncity"),
        ),
        _first_text(
            version.get("allsop_propertycounty"),
            allsop_property.get("allsop_county"),
        ),
    )
    values: list[str] = []
    for part in parts:
        if part and part.casefold() not in {value.casefold() for value in values}:
            values.append(part)
    return ", ".join(values) or None


def _classification_statements(text: str) -> list[str]:
    statements: list[str] = []
    for statement in _sentences(text):
        if speculative := _SPECULATIVE_USE.search(statement):
            statement = statement[: speculative.start()].strip(" ,;:-")
        if nearby := _NEARBY_CONTEXT.search(statement):
            statement = statement[: nearby.start()].strip(" ,;:-")
        if not statement:
            continue
        statements.append(statement)
    return statements


def _taxonomy_match(text: str) -> tuple[str, str] | None:
    lowered = text.casefold()
    for sector, subsectors in config.SECTOR_TAXONOMY:
        for sub_sector, keywords in subsectors:
            if any(
                _contains_keyword(lowered, keyword.casefold()) for keyword in keywords
            ):
                return sector, sub_sector
    return None


def _contains_keyword(text: str, keyword: str) -> bool:
    return re.search(rf"(?<!\w){re.escape(keyword)}(?!\w)", text) is not None


def _type_labels(version: dict[str, Any]) -> list[str]:
    labels: list[str] = []
    lot_values = version.get("lot_values")
    if not isinstance(lot_values, list):
        return labels
    commercial: list[str] = []
    other: list[str] = []
    for item in lot_values:
        if not isinstance(item, dict) or str(item.get("type", "")).lower() != "type":
            continue
        value = normalize_rich_text(item.get("value"))
        if not value:
            continue
        target = (
            commercial if str(item.get("key", "")).lower() == "commercial" else other
        )
        target.append(value)
    return [*commercial, *other]


def _county_matches(value: str) -> list[str]:
    county = _normalized_place(value)
    if _is_london(county):
        return ["London"]
    matches = [
        str(location["name"])
        for location in config.LOCATIONS[:-1]
        if _normalized_place(str(location["name"])) == county
    ]
    if county in config.SOUTH_EAST_COUNTIES:
        matches.append("South East")
    return matches


def _region_tag_matches(value: str) -> list[str]:
    normalized = _normalized_place(value)
    if not normalized:
        return []
    matches: list[str] = []
    if _is_london(normalized):
        matches.append("London")
    names = (
        "Essex",
        "Hertfordshire",
        "Berkshire",
        "Buckinghamshire",
        "Kent",
        "Surrey",
    )
    for name in names:
        if re.search(rf"\b{re.escape(name.casefold())}\b", normalized):
            matches.append(name)
    if "south east" in normalized:
        matches.append("South East")
    return matches


def _normalized_place(value: str) -> str:
    text = re.sub(r"[,;]+", " ", value.casefold())
    text = re.sub(r"\b(?:ceremonial )?county\b", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _is_london(value: str | None) -> bool:
    normalized = _normalized_place(value or "")
    return normalized in {"london", "greater london", "city of london"}


def _is_unrelated_parking(statement: str) -> bool:
    if not _UNRELATED_PARKING.search(statement):
        return False
    return not _PROPERTY_PARKING_CONTEXT.search(statement)


def _parking_count(statement: str) -> int | None:
    for pattern in _PARKING_COUNTS:
        if match := pattern.search(statement):
            return int(match.group(1))
    return None


def _valid_authority_name(value: Any) -> str | None:
    text = normalize_rich_text(value).strip(" :-")
    text = re.split(
        r"\b(?:website|email|tel(?:ephone)?)\s*:",
        text,
        maxsplit=1,
        flags=re.I,
    )[0]
    text = text.strip(" ,;:-")
    if not text or "http://" in text.lower() or "https://" in text.lower():
        return None
    if re.fullmatch(r"(?:www\.)?[\w.-]+\.[a-z]{2,}(?:/\S*)?", text, re.I):
        return None
    if not re.search(r"[A-Za-z]", text):
        return None
    return text


def _text_values(value: Any) -> list[str]:
    if isinstance(value, str):
        text = normalize_rich_text(value)
        return [text] if text else []
    if not isinstance(value, list):
        return []
    values: list[str] = []
    for item in value:
        source = item.get("value") if isinstance(item, dict) else item
        if text := normalize_rich_text(source):
            values.append(text)
    return values


def _sentences(value: str) -> list[str]:
    return [part.strip() for part in _SENTENCE_BREAK.split(value) if part.strip()]


def _humanized_label(value: Any) -> str:
    text = normalize_rich_text(value)
    if _UUID.fullmatch(text):
        return ""
    text = re.sub(r"[_/]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _timestamp(value: Any) -> datetime | None:
    text = _first_text(value)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _coordinate(value: Any, minimum: float, maximum: float) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        coordinate = float(value)
    except (TypeError, ValueError):
        return None
    return coordinate if minimum <= coordinate <= maximum else None


def _absolute_url(value: Any) -> str | None:
    text = _first_text(value)
    if not text:
        return None
    if text.startswith(("http://", "https://")):
        return text
    if text.startswith("/"):
        return urljoin(config.BASE_URL, text)
    return None


def _uuid_text(value: Any) -> str | None:
    text = _first_text(value)
    if not text:
        return None
    try:
        return str(UUID(text))
    except ValueError:
        return None


def _sort_order(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return float("inf")


def _first_text(*values: Any) -> str | None:
    for value in values:
        text = normalize_rich_text(value)
        if text and text.casefold() not in {"-", "n/a", "na", "null", "none"}:
            return text
    return None


def _first_present(*values: Any) -> Any:
    return next((value for value in values if value not in (None, "")), None)


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}
