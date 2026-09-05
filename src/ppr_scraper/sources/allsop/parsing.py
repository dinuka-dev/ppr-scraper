"""Pure parsing helpers for Allsop detail responses."""

from __future__ import annotations

import json
import re
from typing import Any
from uuid import UUID

from ppr_scraper.sources.allsop.models import (
    AllsopLot,
    BuildingSizeEvidence,
    PriceEvidence,
)

_LOT_REFERENCE = re.compile(r"^[a-z]\d{4,6}-\d+[a-z]?$", re.IGNORECASE)
_REFERENCE_SEPARATOR = re.compile(r"[\s_-]+")
_NUMBER = r"\d+(?:,\d{3})*(?:\.\d+)?"
_MONEY = re.compile(
    rf"£?\s*(?P<number>{_NUMBER})\s*(?P<scale>m(?:illion)?|k)?",
    re.IGNORECASE,
)
_AREA = re.compile(
    rf"(?P<low>{_NUMBER})(?:\s*(?:-|\u2013|\u2014|to)\s*(?P<high>{_NUMBER}))?\s*"
    r"(?P<unit>sq\.?\s*(?:ft|feet|m(?:etres?)?)|sqft|sqm|"
    r"square\s+(?:feet|foot|metres?|meters?)|ft[²2]|m[²2])"
    r"(?=\s|[),.;:]|$)",
    re.IGNORECASE,
)
_LAND_AREA = re.compile(
    rf"(?P<low>{_NUMBER})(?:\s*(?:-|\u2013|\u2014|to)\s*(?P<high>{_NUMBER}))?\s*"
    r"(?P<unit>acres?|hectares?|ha|sq\.?\s*(?:ft|feet|m(?:etres?)?)|"
    r"sqft|sqm|square\s+(?:feet|foot|metres?|meters?)|ft[²2]|m[²2])"
    r"(?=\s|[),.;:]|$)",
    re.IGNORECASE,
)
_HEADER_AREA_UNIT = re.compile(
    r"sq\.?\s*(?:ft|feet|m(?:etres?)?)|sqft|sqm|"
    r"square\s+(?:feet|foot|metres?|meters?)|ft[²2]|m[²2]",
    re.IGNORECASE,
)
_TABLE_NUMBER = re.compile(rf"^\s*(?P<number>{_NUMBER})(?:\s*(?:\([^)]*\)|[*†‡]))*\s*$")
_UNVERIFIED_PRICE = re.compile(
    r"\b(?:poa|tba)\b|price\s+(?:on|upon)\s+application|"
    r"(?:on|upon)\s+application",
    re.IGNORECASE,
)
_PLUS_PRICE = re.compile(
    r"\+|\bplus\b|\bin excess of\b|\boffers? over\b", re.IGNORECASE
)
_RANGE_SEPARATOR = re.compile(r"\s(?:-|\u2013|\u2014|to)\s", re.IGNORECASE)
_RANGE_BETWEEN_PRICES = re.compile(
    r"^\s*(?:-|\u2013|\u2014|to)\s*£?\s*$", re.IGNORECASE
)
_WHOLE_PROPERTY = re.compile(
    r"\b(?:total|overall|whole property|entire property|"
    r"gross internal area|net internal area|gia|nia)\b|"
    r"\bproperty\s+(?:extends?|extending|provides?|comprises?)\b|"
    r"\baccommodation\s+(?:extends?|extending|of|totals?)\b|"
    r"\b(?:extends?|extending)\s+to\b",
    re.IGNORECASE,
)
_ROW_LABEL = re.compile(
    r"\b(?:basement|ground|lower ground|mezzanine|first|second|third|fourth|"
    r"fifth|upper|floor|unit|suite|shop|office|warehouse)\b",
    re.IGNORECASE,
)
_INCOMPLETE_AREA = re.compile(
    r"\b(?:tbc|tba|not measured|not inspected|unknown|approximate only)\b",
    re.IGNORECASE,
)
_SITE_SUBJECT = re.compile(r"\b(?:site|plot|land|grounds)\b", re.IGNORECASE)
_UNRELATED_SITE = re.compile(
    r"\b(?:nearby|neighbou?ring|adjacent|adjoining|opposite|surrounding|"
    r"public park|within \d)\b",
    re.IGNORECASE,
)

SQUARE_METRES_TO_SQUARE_FEET = 10.7639
SQUARE_FEET_PER_ACRE = 43_560
SQUARE_METRES_PER_ACRE = 4_046.8564224
HECTARES_TO_ACRES = 2.47105


class AllsopResponseParseError(ValueError):
    """An Allsop response did not contain the expected detail structure."""


def normalize_listing_id(value: str) -> str:
    """Return a UUID in its stable, canonical string form."""
    try:
        return str(UUID(value.strip()))
    except (AttributeError, ValueError) as error:
        raise ValueError("Allsop listing ID must be a UUID") from error


def parse_lot_response(payload: Any, requested_id: str) -> AllsopLot:
    """Validate the detail envelope and extract the lot identity."""
    if not isinstance(payload, dict):
        raise AllsopResponseParseError("Allsop detail response was not an object")

    version = payload.get("version")
    if not isinstance(version, dict) or not version:
        raise AllsopResponseParseError("Allsop detail response carried no version")

    returned_id = version.get("allsop_lotid")
    if not isinstance(returned_id, str):
        raise AllsopResponseParseError("Allsop lot version carried no listing ID")

    try:
        normalized_returned_id = normalize_listing_id(returned_id)
    except ValueError as error:
        raise AllsopResponseParseError(
            "Allsop lot version carried an invalid listing ID"
        ) from error

    if normalized_returned_id != requested_id:
        raise AllsopResponseParseError("Allsop returned a different listing")

    lot_reference = _normalize_lot_reference(version.get("allsop_name"))
    return AllsopLot(
        listing_id=requested_id,
        lot_reference=lot_reference,
        version=version,
    )


def parse_search_response(payload: Any) -> tuple[list[str], int]:
    """Validate one search page and return its lot UUIDs and advertised total."""
    if not isinstance(payload, dict):
        raise AllsopResponseParseError("Allsop search response was not an object")

    data = payload.get("data")
    # Allsop uses an empty array, rather than the usual result envelope, when a
    # valid search has no matching lots.
    if isinstance(data, list) and not data:
        return [], 0
    if not isinstance(data, dict):
        raise AllsopResponseParseError("Allsop search response carried no data")

    results = data.get("results")
    if not isinstance(results, list):
        raise AllsopResponseParseError("Allsop search response carried no results")

    total = data.get("total")
    if isinstance(total, bool) or not isinstance(total, int) or total < 0:
        raise AllsopResponseParseError("Allsop search response carried no usable total")

    return [_search_card_listing_id(card) for card in results], total


def _search_card_listing_id(card: Any) -> str:
    """Return one search card's stable UUID, rejecting unusable cards."""
    if not isinstance(card, dict):
        raise AllsopResponseParseError("Allsop search card was not an object")
    try:
        return normalize_listing_id(card.get("allsop_lotid"))
    except ValueError as error:
        raise AllsopResponseParseError(
            "Allsop search card carried no valid lot ID"
        ) from error


def parse_price_evidence(version: dict[str, Any]) -> PriceEvidence:
    """Parse available-at and guide terms without trusting stale guide numbers."""
    lot = _mapping(version.get("lot"))
    if version.get("available_at_tick_to_check") is True:
        available_price = _first_present(
            version.get("allsop_available_price"),
            version.get("available_at_price"),
            lot.get("available_at_price"),
        )
        parsed_available_price = _money_value(available_price)
        if parsed_available_price is not None:
            return PriceEvidence(
                lower=parsed_available_price,
                upper=None,
                qualifier="Available at",
                verified=True,
            )

    price_text = _text(lot.get("guide_price_text"))
    unavailable_qualifier = _unavailable_price_qualifier(price_text)
    if unavailable_qualifier is not None:
        return PriceEvidence(None, None, unavailable_qualifier, False)

    text_prices = _money_values(price_text, require_currency_or_scale=True)
    if price_text and not text_prices:
        return PriceEvidence(None, None, "Unverified price", False)
    lower = (
        text_prices[0] if text_prices else _money_value(lot.get("guide_price_lower"))
    )
    upper = (
        text_prices[1]
        if len(text_prices) > 1
        else _money_value(lot.get("guide_price_upper"))
    )

    if lower is None:
        qualifier = "Unverified price" if price_text else None
        return PriceEvidence(None, None, qualifier, False)

    if upper is not None and upper < lower:
        lower, upper = upper, lower

    if upper is not None or (
        len(text_prices) > 1 and _RANGE_SEPARATOR.search(price_text)
    ):
        qualifier = "Guide price range"
    elif _PLUS_PRICE.search(price_text):
        qualifier = "Guide price plus"
    else:
        qualifier = "Guide price"
    return PriceEvidence(lower, upper, qualifier, True)


def parse_building_size(version: dict[str, Any]) -> BuildingSizeEvidence:
    """Return the largest supported whole-building total and partial lower bound."""
    supported_totals: list[float] = []
    lot = _mapping(version.get("lot"))
    for value in (lot.get("square_foot"), version.get("square_foot")):
        total = _positive_number(value)
        if total is not None:
            supported_totals.append(total)

    text_fields = _source_texts(version, "features", "description")
    for text in text_fields:
        if _is_whole_property_statement(text) and not _is_site_area(text):
            total = _area_in_square_feet(text)
            if total is not None:
                supported_totals.append(total)

    accommodation = _source_texts(version, "accommodation_bullets")
    table_total, partial_total, table_complete = _accommodation_total(accommodation)
    if table_complete and table_total is not None:
        supported_totals.append(table_total)

    structured_total, structured_partial = _tenancy_tables_total(
        lot.get("tenancy_table"), lot.get("tenancy_table_2")
    )
    if structured_total is not None:
        supported_totals.append(structured_total)

    verified_total = max(supported_totals, default=None)
    lower_bounds = [value for value in supported_totals if value > 0]
    if partial_total is not None:
        lower_bounds.append(partial_total)
    if structured_partial is not None:
        lower_bounds.append(structured_partial)
    minimum_total = max(lower_bounds, default=None)
    return BuildingSizeEvidence(verified_total, minimum_total)


def parse_site_area_acres(version: dict[str, Any]) -> float | None:
    """Extract subject-site acreage while ignoring nearby or unrelated land."""
    candidates: list[float] = []
    for text in _source_texts(
        version,
        "features",
        "description",
        "accommodation_bullets",
        "allsop_propertybyline",
    ):
        if not _SITE_SUBJECT.search(text) or _UNRELATED_SITE.search(text):
            continue
        candidates.extend(_land_areas_in_acres(text))
    return max(candidates, default=None)


def normalize_status(value: Any, *, show_on_website: Any = True) -> str:
    """Normalize Allsop availability and conservatively reject unknown states."""
    if show_on_website is False:
        return "unavailable"
    status = re.sub(r"[\s_-]+", " ", _text(value).lower()).strip()
    if status in {"available", "unsold", "for sale"}:
        return "available"
    if "under offer" in status or status == "underoffer":
        return "under_offer"
    return "unavailable"


def normalize_tenure(value: Any) -> str:
    """Normalize source tenure wording onto the canonical enum."""
    tenure = re.sub(r"[\s_-]+", " ", _text(value).lower()).strip()
    if "share of freehold" in tenure:
        return "share_of_freehold"
    if "virtual freehold" in tenure or "leasehold" in tenure:
        return "leasehold"
    if "freehold" in tenure:
        return "freehold"
    return "unknown"


def _normalize_lot_reference(value: Any) -> str:
    if not isinstance(value, str):
        raise AllsopResponseParseError("Allsop lot version carried no reference")

    reference = _REFERENCE_SEPARATOR.sub("-", value.strip()).lower()
    if not _LOT_REFERENCE.fullmatch(reference):
        raise AllsopResponseParseError(
            "Allsop lot version carried an invalid reference"
        )
    return reference


def _accommodation_total(texts: list[str]) -> tuple[float | None, float | None, bool]:
    whole_totals: list[float] = []
    rows: dict[str, float] = {}
    incomplete = False

    for index, text in enumerate(texts):
        if _is_site_area(text):
            continue
        area = _area_in_square_feet(text)
        if _is_whole_property_statement(text) and area is not None:
            whole_totals.append(area)
            continue
        if area is not None:
            key = _area_row_key(text) or f"row-{index}"
            rows[key] = max(rows.get(key, 0), area)
            continue
        if _INCOMPLETE_AREA.search(text) or _looks_like_missing_area_row(text):
            incomplete = True

    row_sum = sum(rows.values()) or None
    if whole_totals:
        total = max(whole_totals)
        return total, max(total, row_sum or 0), True
    return (row_sum if not incomplete else None), row_sum, bool(rows) and not incomplete


def _tenancy_tables_total(*sources: Any) -> tuple[float | None, float | None]:
    """Combine separate accommodation schedules without mixing area bases."""
    tables = [source for source in sources if source not in (None, "")]
    if not tables:
        return None, None

    evidence = [_tenancy_table_total(source) for source in tables]
    partial_total = sum(partial or 0 for _, partial in evidence) or None
    if any(total is None for total, _ in evidence):
        return None, partial_total
    return round(
        sum(total for total, _ in evidence if total is not None), 2
    ), partial_total


def _tenancy_table_total(source: Any) -> tuple[float | None, float | None]:
    """Return one schedule's complete total and its strongest partial bound."""
    table = _decode_tenancy_table(source)
    if table is None:
        return None, None

    headers = table.get("headers")
    rows = table.get("rows")
    if not isinstance(headers, list) or not isinstance(rows, list) or not rows:
        return None, None

    area_columns: list[tuple[str, str]] = []
    for header in headers:
        if not isinstance(header, dict):
            continue
        key = header.get("key")
        unit = _table_header_unit(header)
        if isinstance(key, str) and key and unit is not None:
            area_columns.append((key, unit))

    column_evidence = [
        _tenancy_column_total(rows, key, unit) for key, unit in area_columns
    ]
    complete_totals = [
        total for total, complete in column_evidence if complete and total is not None
    ]
    partial_totals = [total for total, _ in column_evidence if total is not None]

    # NIA and GIA columns describe the same accommodation on different bases.
    # The larger complete basis is conservative without double-counting it.
    complete_total = max(complete_totals, default=None)
    partial_total = max(partial_totals, default=None)
    return complete_total, partial_total


def _decode_tenancy_table(source: Any) -> dict[str, Any] | None:
    if isinstance(source, dict):
        return source
    if not isinstance(source, str) or not source.strip():
        return None
    try:
        table = json.loads(source)
    except (TypeError, ValueError):
        return None
    return table if isinstance(table, dict) else None


def _table_header_unit(header: dict[str, Any]) -> str | None:
    for source in (header.get("dimensions"), header.get("label")):
        if not isinstance(source, str):
            continue
        if match := _HEADER_AREA_UNIT.search(source):
            return _normalized_unit(match.group(0))
    return None


def _tenancy_column_total(
    rows: list[Any], key: str, unit: str
) -> tuple[float | None, bool]:
    values: list[float] = []
    complete = True
    for row in rows:
        if not isinstance(row, dict):
            complete = False
            continue
        row_values, row_complete = _table_area_values(row.get(key), unit)
        values.extend(row_values)
        complete = complete and row_complete

    total = round(sum(values), 2) if values else None
    return total, complete and total is not None


def _table_area_values(value: Any, default_unit: str) -> tuple[list[float], bool]:
    if isinstance(value, list):
        if not value:
            return [], False
        values: list[float] = []
        complete = True
        for item in value:
            item_values, item_complete = _table_area_values(item, default_unit)
            values.extend(item_values)
            complete = complete and item_complete
        return values, complete and bool(values)

    if isinstance(value, bool):
        return [], False
    if isinstance(value, int | float):
        if value <= 0:
            return [], False
        return [_area_number_in_square_feet(float(value), default_unit)], True
    if not isinstance(value, str) or not value.strip():
        return [], False

    text = value.strip()
    if _INCOMPLETE_AREA.search(text):
        return [], False
    if area := _area_in_square_feet(text):
        return [area], True
    if match := _TABLE_NUMBER.fullmatch(text):
        number = _number(match.group("number"))
        if number is not None and number > 0:
            return [_area_number_in_square_feet(number, default_unit)], True
    return [], False


def _area_number_in_square_feet(number: float, unit: str) -> float:
    if unit == "sqft":
        return number
    return round(number * SQUARE_METRES_TO_SQUARE_FEET, 2)


def _area_in_square_feet(text: str) -> float | None:
    imperial: list[float] = []
    metric: list[float] = []
    for match in _AREA.finditer(text):
        amount = _number(match.group("high") or match.group("low"))
        if amount is None or amount <= 0:
            continue
        unit = _normalized_unit(match.group("unit"))
        if unit == "sqft":
            imperial.append(amount)
        elif unit == "sqm":
            metric.append(round(amount * SQUARE_METRES_TO_SQUARE_FEET, 2))
    if imperial:
        return max(imperial)
    return max(metric, default=None)


def _land_areas_in_acres(text: str) -> list[float]:
    matches = list(_LAND_AREA.finditer(text))
    named_land_matches = [
        match
        for match in matches
        if _normalized_unit(match.group("unit")) in {"acres", "hectares"}
    ]
    if named_land_matches:
        matches = named_land_matches

    acres: list[float] = []
    for match in matches:
        amount = _number(match.group("high") or match.group("low"))
        if amount is None or amount <= 0:
            continue
        unit = _normalized_unit(match.group("unit"))
        if unit == "acres":
            acres.append(amount)
        elif unit == "hectares":
            acres.append(round(amount * HECTARES_TO_ACRES, 4))
        elif unit == "sqm" and _square_area_describes_site(text, match):
            acres.append(round(amount / SQUARE_METRES_PER_ACRE, 4))
        elif unit == "sqft" and _square_area_describes_site(text, match):
            acres.append(round(amount / SQUARE_FEET_PER_ACRE, 4))
    return acres


def _square_area_describes_site(text: str, match: re.Match[str]) -> bool:
    before = text[max(0, match.start() - 50) : match.start()]
    after = text[match.end() : match.end() + 20]
    site_before_area = re.search(
        r"\b(?:site|plot|land|grounds)\b[^0-9]{0,35}$", before, re.IGNORECASE
    )
    area_before_site = re.match(
        r"^\s*(?:site|plot|land|grounds)\b", after, re.IGNORECASE
    )
    return site_before_area is not None or area_before_site is not None


def _area_row_key(text: str) -> str:
    label = _AREA.sub(" ", text.lower())
    label = re.sub(r"\b(?:gia|nia|gross internal area|net internal area)\b", " ", label)
    return re.sub(r"[^a-z0-9]+", " ", label).strip()


def _looks_like_missing_area_row(text: str) -> bool:
    if not _ROW_LABEL.search(text):
        return False
    if re.search(r"\b(?:area|accommodation)\s+of\s+the\s+property\b", text, re.I):
        return False
    normalized = re.sub(r"[^a-z]+", " ", text.lower()).strip()
    if normalized in {"floor", "floor area", "unit", "unit area", "accommodation"}:
        return False
    return bool(re.search(r"[:|\-\u2013\u2014]", text))


def _is_whole_property_statement(text: str) -> bool:
    if not _WHOLE_PROPERTY.search(text):
        return False
    if re.search(
        r"\bproperty\s+(?:extends?|extending|provides?|comprises?)\b",
        text,
        re.IGNORECASE,
    ):
        return True
    return not (
        _ROW_LABEL.search(text) and not re.search(r"\b(?:total|overall)\b", text, re.I)
    )


def _is_site_area(text: str) -> bool:
    if not _SITE_SUBJECT.search(text) or not _LAND_AREA.search(text):
        return False
    if len(list(_AREA.finditer(text))) > 1:
        return False
    has_land_unit = bool(re.search(r"\b(?:acres?|hectares?|ha)\b", text, re.I))
    return not (has_land_unit and _AREA.search(text))


def _source_texts(version: dict[str, Any], *keys: str) -> list[str]:
    texts: list[str] = []
    for key in keys:
        value = version.get(key)
        if isinstance(value, str):
            if text := _text(value):
                texts.append(text)
            continue
        if not isinstance(value, list):
            continue
        for item in value:
            source_value = item.get("value") if isinstance(item, dict) else item
            if text := _text(source_value):
                texts.append(text)
    return texts


def _unavailable_price_qualifier(text: str) -> str | None:
    match = _UNVERIFIED_PRICE.search(text)
    if match is None:
        return None
    lowered = match.group(0).lower()
    if lowered == "poa":
        return "POA"
    if lowered == "tba":
        return "TBA"
    return "Price on application"


def _money_values(value: Any, *, require_currency_or_scale: bool) -> list[float]:
    text = _text(value)
    values: list[float] = []
    previous_match: re.Match[str] | None = None
    for match in _MONEY.finditer(text):
        token = match.group(0)
        if require_currency_or_scale and "£" not in token and not match.group("scale"):
            follows_price_range = previous_match is not None and bool(
                _RANGE_BETWEEN_PRICES.fullmatch(
                    text[previous_match.end() : match.start()]
                )
            )
            if not follows_price_range:
                continue
        amount = _number(match.group("number"))
        if amount is None:
            continue
        scale = (match.group("scale") or "").lower()
        if scale.startswith("m"):
            amount *= 1_000_000
        elif scale == "k":
            amount *= 1_000
        if amount > 0:
            values.append(amount)
            previous_match = match
    return values


def _money_value(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value) if value > 0 else None
    values = _money_values(value, require_currency_or_scale=False)
    return values[0] if values else None


def _positive_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _number(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        return float(value.replace(",", ""))
    except ValueError:
        return None


def _normalized_unit(value: str) -> str:
    unit = value.lower().replace(".", "").replace(" ", "")
    if "acre" in unit:
        return "acres"
    if unit in {"ha", "hectare", "hectares"}:
        return "hectares"
    if "ft" in unit or "feet" in unit or "foot" in unit:
        return "sqft"
    return "sqm"


def _first_present(*values: Any) -> Any:
    return next((value for value in values if value is not None), None)


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str:
    return re.sub(r"\s+", " ", value).strip() if isinstance(value, str) else ""
