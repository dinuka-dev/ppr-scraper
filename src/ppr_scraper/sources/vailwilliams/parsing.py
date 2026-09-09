"""Pure validation and parsing for Vail Williams responses."""

from __future__ import annotations

import html
import json
import math
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urljoin, urlsplit

from scrapling import Selector

from ppr_scraper.sources.vailwilliams import config
from ppr_scraper.sources.vailwilliams.models import (
    PostcodeGeography,
    VailWilliamsCandidate,
    VailWilliamsDetail,
    VailWilliamsSearch,
    VailWilliamsSearchPage,
    WordPressProperty,
)

_NUMERIC_LISTING_ID = re.compile(r"^\d+$")
_CARD_LISTING_ID = re.compile(r"(?:^|\s)post-(?P<listing_id>\d+)(?:\s|$)")
_POSTCODE = re.compile(
    r"\b(?:GIR\s?0AA|[A-PR-UWYZ][A-HK-Y]?\d[A-HJKPSTUW\d]?\s?\d[ABD-HJLNP-UW-Z]{2})\b",
    re.I,
)
_MONEY = re.compile(
    r"(?:£|GBP\s*)(?P<amount>\d[\d,]*(?:\.\d+)?)\s*"
    r"(?P<scale>m(?:illion)?|k)?\b",
    re.I,
)
_SQFT = re.compile(
    r"(?P<amount>\d[\d,]*(?:\.\d+)?)\s*"
    r"(?:sq(?:uare)?\.?\s*(?:ft|feet)|ft²|sqft)\b",
    re.I,
)
_ACRES = re.compile(
    r"(?P<amount>\d[\d,]*(?:\.\d+)?)\s*"
    r"(?P<unit>acres?|hectares?|ha)\b",
    re.I,
)
_PARKING = re.compile(
    r"\b(?:parking|car park|car spaces?|garage|garages|driveway|car port)\b",
    re.I,
)
_PARKING_COUNT = re.compile(
    r"\b(?:parking (?:for|of)\s+)?(?:up to\s+|approximately\s+|approx\.?\s+|c\.?\s*)?"
    r"(?P<count>\d{1,4})\s+(?:(?:allocated|marked)\s+)?"
    r"(?:car\s+)?(?:parking\s+)?(?:spaces?|cars?|vehicles?)\b",
    re.I,
)
_PLACEHOLDERS = frozenset(
    {"", "-", "–", "—", "n/a", "not available", "not disclosed"}  # noqa: RUF001
)
_MOJIBAKE_REPLACEMENTS = (
    ("Â£", "£"),
    ("â€“", "–"),  # noqa: RUF001
    ("â€”", "—"),
    ("â€™", "’"),  # noqa: RUF001
    ("â€˜", "‘"),  # noqa: RUF001
    ("â€œ", "“"),
    ("â€", "”"),
    ("Â", ""),
)


class VailWilliamsPageParseError(ValueError):
    """A response did not contain a trustworthy Vail Williams record."""


def normalize_listing_id(value: str) -> str:
    """Validate a stable numeric WordPress ID without accepting URL input."""
    if (
        not isinstance(value, str)
        or not value
        or not _NUMERIC_LISTING_ID.fullmatch(value)
    ):
        raise ValueError("Vail Williams listing ID must contain only digits")
    return value


def parse_wordpress_property(page: Any, requested_id: str) -> WordPressProperty:
    """Validate identity and public URL from the official WordPress endpoint."""
    payload = _response_json(page)
    if not isinstance(payload, dict):
        raise VailWilliamsPageParseError(
            "WordPress property response was not an object"
        )

    returned_id = payload.get("id")
    if isinstance(returned_id, bool) or not isinstance(returned_id, int):
        raise VailWilliamsPageParseError("WordPress property identity is missing")
    if str(returned_id) != requested_id:
        raise VailWilliamsPageParseError("WordPress returned a different property")

    listing_url = _trusted_property_url(payload.get("link"))
    if listing_url is None:
        raise VailWilliamsPageParseError("WordPress public property URL is missing")

    return WordPressProperty(
        listing_id=requested_id,
        listing_url=listing_url,
        listed_at=_wordpress_timestamp(payload, "date_gmt", "date"),
        source_updated_at=_wordpress_timestamp(payload, "modified_gmt", "modified"),
        property_types=_wordpress_property_types(payload),
    )


def parse_wordpress_batch(
    page: Any, requested_ids: list[str]
) -> dict[str, WordPressProperty]:
    """Parse the optional metadata records returned for one ID batch."""
    payload = _response_json(page)
    if not isinstance(payload, list):
        raise VailWilliamsPageParseError("WordPress property batch was not a list")

    requested = set(requested_ids)
    properties: dict[str, WordPressProperty] = {}
    for record in payload:
        if not isinstance(record, dict):
            raise VailWilliamsPageParseError("WordPress property batch is invalid")
        returned_id = record.get("id")
        if isinstance(returned_id, bool) or not isinstance(returned_id, int):
            raise VailWilliamsPageParseError("WordPress property identity is missing")
        listing_id = str(returned_id)
        if listing_id not in requested or listing_id in properties:
            raise VailWilliamsPageParseError(
                "WordPress property batch contains an unexpected identity"
            )
        properties[listing_id] = _wordpress_property_from_payload(record, listing_id)
    return properties


def parse_search_page(
    page: Any,
    search: VailWilliamsSearch,
    expected_page: int,
) -> VailWilliamsSearchPage:
    """Extract all property cards and trustworthy pagination from a search."""
    selector = Selector(_response_body(page))
    result_containers = selector.css("#properties_overview_list_view")
    if len(result_containers) != 1:
        raise VailWilliamsPageParseError("Property search results are missing")

    candidates: list[VailWilliamsCandidate] = []
    for card in result_containers[0].css(".property-card.map-marker"):
        classes = getattr(card, "attrib", {}).get("class", "")
        match = _CARD_LISTING_ID.search(classes)
        if match is None:
            raise VailWilliamsPageParseError("Property card identity is missing")
        listing_id = match.group("listing_id")
        links = card.css("article header .entry-title a[href]")
        if len(links) != 1:
            raise VailWilliamsPageParseError("Property card URL is missing")
        href = getattr(links[0], "attrib", {}).get("href")
        listing_url = _trusted_property_url(
            urljoin(f"{config.BASE_URL}/", href) if isinstance(href, str) else href
        )
        if listing_url is None:
            raise VailWilliamsPageParseError("Property card URL is invalid")
        candidates.append(VailWilliamsCandidate(listing_id, listing_url, search.name))

    current_page, last_page = _search_pagination(selector, expected_page)
    return VailWilliamsSearchPage(candidates, current_page, last_page)


def parse_postcode_bulk(
    page: Any, requested_postcodes: list[str]
) -> dict[str, PostcodeGeography | None]:
    """Validate a postcodes.io batch and retain administrative evidence."""
    payload = _response_json(page)
    results = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(results, list):
        raise VailWilliamsPageParseError("Postcode batch result is missing")

    requested = set(requested_postcodes)
    geography: dict[str, PostcodeGeography | None] = {}
    for item in results:
        if not isinstance(item, dict):
            raise VailWilliamsPageParseError("Postcode batch item is invalid")
        postcode = extract_postcode(item.get("query"))
        if postcode not in requested or postcode in geography:
            raise VailWilliamsPageParseError(
                "Postcode batch contains an unexpected query"
            )
        result = item.get("result")
        if result is None:
            geography[postcode] = None
            continue
        if not isinstance(result, dict):
            raise VailWilliamsPageParseError("Postcode batch geography is invalid")
        geography[postcode] = PostcodeGeography(
            local_authority=_nonempty_text(result.get("admin_district")),
            region=_nonempty_text(result.get("region")),
            county=_nonempty_text(result.get("admin_county")),
            police_force=_nonempty_text(result.get("pfa")),
        )

    if set(geography) != requested:
        raise VailWilliamsPageParseError("Postcode batch omitted a requested query")
    return geography


def parse_detail_page(page: Any, requested_id: str) -> VailWilliamsDetail:
    """Extract one property after validating its page container and identity."""
    selector = Selector(_response_body(page))
    containers = selector.css(f".single-property-page.post-{requested_id}")
    if len(containers) != 1:
        raise VailWilliamsPageParseError("Property page identity is missing or invalid")
    container = containers[0]
    if not _first_text(container, ".property-intro h1.main-heading-desktop"):
        raise VailWilliamsPageParseError("Property page heading is missing")

    status, transaction_type = _status_and_transaction(container)
    address = _nullable_text(_first_text(container, ".property-intro .address"))
    latitude, longitude = _coordinates(container)
    price, price_qualifier = parse_price(
        _first_text(container, ".property-intro .price")
    )
    size_sqft, site_area_acres = _structured_sizes(container)
    description = _description(container)
    key_features = _unique_texts(container.css(".property-intro .selling-points li"))
    evidence = [*key_features]
    if description:
        evidence.append(description)
    if size_sqft is None:
        size_sqft = _size_from_text(evidence)
    if site_area_acres is None:
        site_area_acres = _site_area_from_text(evidence)
    parking_spaces, parking_description = _parking(evidence)
    detail_listed_at, detail_updated_at = _page_timestamps(selector)

    return VailWilliamsDetail(
        status=status,
        address=address,
        postcode=extract_postcode(address),
        latitude=latitude,
        longitude=longitude,
        transaction_type=transaction_type,
        tenure=_tenure(evidence),
        price=price,
        price_qualifier=price_qualifier,
        property_size_sqft=size_sqft,
        site_area_acres=site_area_acres,
        parking_spaces=parking_spaces,
        parking_description=parking_description,
        description=description,
        key_features=tuple(key_features),
        image_url=_main_image_url(container),
        property_types=_detail_property_types(selector),
        listed_at=detail_listed_at,
        source_updated_at=detail_updated_at,
    )


def parse_price(value: str | None) -> tuple[float | None, str | None]:
    """Parse a sterling price and its supported source qualifier."""
    text = normalize_text(value or "")
    if not text:
        return None, None
    lowered = text.casefold()
    if re.search(r"\b(?:price|rent)\s+on\s+application\b|\bpoa\b", lowered):
        return None, "Price on application"

    match = _MONEY.search(text)
    if not match:
        return None, _price_qualifier(text)
    amount = _positive_number(match.group("amount"))
    if amount is None:
        return None, _price_qualifier(text)
    scale = (match.group("scale") or "").casefold()
    if scale.startswith("m"):
        amount *= 1_000_000
    elif scale == "k":
        amount *= 1_000
    return amount, _price_qualifier(text[: match.start()])


def extract_postcode(value: str | None) -> str | None:
    """Extract and format one UK postcode."""
    match = _POSTCODE.search(value or "")
    if not match:
        return None
    compact = re.sub(r"\s+", "", match.group(0).upper())
    return f"{compact[:-3]} {compact[-3:]}"


def normalize_text(value: Any) -> str:
    """Repair recurring source mojibake and normalize visible whitespace."""
    if not isinstance(value, str):
        return ""
    text = html.unescape(value)
    for broken, repaired in _MOJIBAKE_REPLACEMENTS:
        text = text.replace(broken, repaired)
    # A replacement character in Vail Williams price/dash contexts represents
    # a Windows-1252 byte decoded as UTF-8 by an upstream response wrapper.
    text = re.sub(r"�(?=\s?\d)", "£", text)
    text = re.sub(r"\s�\s", " – ", text)  # noqa: RUF001
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _response_body(page: Any) -> str:
    body = getattr(page, "body", None)
    if isinstance(body, bytes):
        try:
            return body.decode("utf-8")
        except UnicodeDecodeError:
            return body.decode("windows-1252", errors="replace")
    if isinstance(body, str):
        return body
    text = getattr(page, "text", "")
    if callable(text):
        text = text()
    if isinstance(text, bytes):
        try:
            return text.decode("utf-8")
        except UnicodeDecodeError:
            return text.decode("windows-1252", errors="replace")
    return text if isinstance(text, str) else str(page)


def _response_json(page: Any) -> Any:
    json_method = getattr(page, "json", None)
    if callable(json_method):
        try:
            return json_method()
        except Exception as error:
            raise VailWilliamsPageParseError(
                "WordPress property response was not valid JSON"
            ) from error
    try:
        return json.loads(_response_body(page))
    except (TypeError, ValueError) as error:
        raise VailWilliamsPageParseError(
            "WordPress property response was not valid JSON"
        ) from error


def _wordpress_property_from_payload(
    payload: dict[str, Any], requested_id: str
) -> WordPressProperty:
    returned_id = payload.get("id")
    if (
        isinstance(returned_id, bool)
        or not isinstance(returned_id, int)
        or str(returned_id) != requested_id
    ):
        raise VailWilliamsPageParseError("WordPress returned a different property")
    listing_url = _trusted_property_url(payload.get("link"))
    if listing_url is None:
        raise VailWilliamsPageParseError("WordPress public property URL is missing")
    return WordPressProperty(
        listing_id=requested_id,
        listing_url=listing_url,
        listed_at=_wordpress_timestamp(payload, "date_gmt", "date"),
        source_updated_at=_wordpress_timestamp(payload, "modified_gmt", "modified"),
        property_types=_wordpress_property_types(payload),
    )


def _trusted_property_url(value: Any) -> str | None:
    if not isinstance(value, str) or value != value.strip():
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if parsed.scheme != "https" or parsed.hostname not in {
        "vailwilliams.com",
        "www.vailwilliams.com",
    }:
        return None
    if parsed.query or parsed.fragment or not parsed.path.startswith("/property/"):
        return None
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) != 2:
        return None
    return f"{config.BASE_URL}/{parts[0]}/{parts[1]}/"


def _search_pagination(selector: Any, expected_page: int) -> tuple[int, int]:
    pagination = selector.css(".pagination")
    if not pagination:
        if expected_page != 1:
            raise VailWilliamsPageParseError("Property search pagination is missing")
        return 1, 1
    if len(pagination) != 1:
        raise VailWilliamsPageParseError("Property search pagination is invalid")

    current = pagination[0].css(".page-numbers.current")
    page_numbers = pagination[0].css(".page-numbers")
    if not page_numbers and expected_page == 1:
        return 1, 1
    if len(current) != 1:
        raise VailWilliamsPageParseError("Property search current page is missing")
    try:
        current_page = int(_element_text(current[0]))
    except ValueError as error:
        raise VailWilliamsPageParseError(
            "Property search current page is invalid"
        ) from error
    if current_page != expected_page:
        raise VailWilliamsPageParseError("Property search returned a different page")

    advertised_pages = [current_page]
    for element in page_numbers:
        text = _element_text(element)
        if text.isdigit():
            advertised_pages.append(int(text))
    return current_page, max(advertised_pages)


def _wordpress_timestamp(
    payload: dict[str, Any], gmt_key: str, local_key: str
) -> str | None:
    for key, assume_utc in ((gmt_key, True), (local_key, False)):
        value = payload.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            continue
        if parsed.tzinfo is None:
            if not assume_utc:
                continue
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")
    return None


def _wordpress_property_types(payload: dict[str, Any]) -> tuple[str, ...]:
    labels: list[str] = []
    embedded = payload.get("_embedded")
    groups = embedded.get("wp:term") if isinstance(embedded, dict) else None
    if isinstance(groups, list):
        for group in groups:
            if not isinstance(group, list):
                continue
            for term in group:
                if (
                    not isinstance(term, dict)
                    or term.get("taxonomy") != "property_type"
                ):
                    continue
                _append_unique(labels, term.get("name"))

    class_list = payload.get("class_list")
    if not labels and isinstance(class_list, list):
        for class_name in class_list:
            if not isinstance(class_name, str):
                continue
            prefix = "property_type-"
            if class_name.startswith(prefix):
                _append_unique(
                    labels, class_name.removeprefix(prefix).replace("-", " ")
                )
    return tuple(labels)


def _status_and_transaction(container: Any) -> tuple[str, str]:
    status_evidence: list[str] = []
    transaction_evidence: list[str] = []
    for spec in container.css(".property-gallery-and-intro .specs .spec"):
        label = _first_text(spec, ".spec-label")
        values = _unique_texts(spec.css(".spec-content"))
        if "square foot" in label.casefold() or "acre" in label.casefold():
            continue
        status_evidence.append(label)
        transaction_evidence.extend(values)

    status_text = " ".join(status_evidence).casefold()
    if re.search(r"\b(?:under offer|under contract|reserved)\b", status_text):
        status = "under_offer"
    elif re.search(
        r"\b(?:sold|let agreed|withdrawn|unavailable|removed)\b", status_text
    ):
        status = "unavailable"
    elif re.search(r"\b(?:available|coming soon)\b", status_text):
        status = "available"
    else:
        status = "unknown"

    transaction_text = " ".join(transaction_evidence).casefold()
    if re.search(r"\b(?:for sale|to buy)\b", transaction_text):
        transaction_type = "buy"
    elif re.search(r"\b(?:to let|for rent|lease)\b", transaction_text):
        transaction_type = "lease"
    else:
        transaction_type = "unknown"
    return status, transaction_type


def _structured_sizes(container: Any) -> tuple[float | None, float | None]:
    sqft: list[float] = []
    acres: list[float] = []
    for spec in container.css(".property-gallery-and-intro .specs .spec"):
        label = _first_text(spec, ".spec-label").casefold()
        values = _unique_texts(spec.css(".spec-content"))
        if "square foot" in label or "sq ft" in label or "sqft" in label:
            for value in values:
                sqft.extend(_numbers(value))
        if "acre" in label or "site area" in label or "land area" in label:
            for value in values:
                matches = list(_ACRES.finditer(value))
                if matches:
                    acres.extend(_acre_values(matches))
                else:
                    acres.extend(_numbers(value))
    return max(sqft, default=None), max(acres, default=None)


def _size_from_text(evidence: list[str]) -> float | None:
    values: list[float] = []
    for text in evidence:
        for match in _SQFT.finditer(text):
            before = text[max(0, match.start() - 50) : match.start()]
            if re.search(r"\b(?:site|land|plot)\b", before, re.I):
                continue
            if number := _positive_number(match.group("amount")):
                values.append(number)
    return max(values, default=None)


def _site_area_from_text(evidence: list[str]) -> float | None:
    values: list[float] = []
    for text in evidence:
        values.extend(_acre_values(_ACRES.finditer(text)))
    return max(values, default=None)


def _acre_values(matches: Any) -> list[float]:
    values: list[float] = []
    for match in matches:
        number = _positive_number(match.group("amount"))
        if number is None:
            continue
        if match.group("unit").casefold() in {"hectare", "hectares", "ha"}:
            number *= 2.47105
        values.append(round(number, 4))
    return values


def _coordinates(container: Any) -> tuple[float | None, float | None]:
    markers = container.css("#property-map .marker[data-lat][data-lng]")
    if not markers:
        return None, None
    attributes = getattr(markers[0], "attrib", {})
    latitude = _bounded_float(attributes.get("data-lat"), -90, 90)
    longitude = _bounded_float(attributes.get("data-lng"), -180, 180)
    if latitude is None or longitude is None:
        return None, None
    return latitude, longitude


def _tenure(evidence: list[str]) -> str:
    text = " ".join(evidence).casefold()
    if "share of freehold" in text:
        return "share_of_freehold"
    if re.search(r"\bfreehold\b", text):
        return "freehold"
    if re.search(r"\b(?:leasehold|long leasehold)\b", text):
        return "leasehold"
    return "unknown"


def _description(container: Any) -> str | None:
    paragraphs: list[str] = []
    for css_selector in (
        ".map-and-description .introduction p",
        ".map-and-description .description p",
    ):
        for element in container.css(css_selector):
            _append_unique(paragraphs, _element_text(element))
    return "\n\n".join(paragraphs) or None


def _parking(evidence: list[str]) -> tuple[int | None, str | None]:
    statements: list[str] = []
    counts: list[int] = []
    for text in evidence:
        for statement in re.split(r"(?<=[.!?])\s+|[\r\n]+", text):
            statement = normalize_text(statement)
            if not statement or not _PARKING.search(statement):
                continue
            _append_unique(statements, statement)
            counts.extend(
                int(match.group("count"))
                for match in _PARKING_COUNT.finditer(statement)
            )
            if re.search(r"\bno (?:car )?parking\b", statement, re.I):
                counts.append(0)
    description = "; ".join(statements)
    return max(counts, default=None), description[:500] or None


def _main_image_url(container: Any) -> str | None:
    images = container.css(
        ".property-gallery-and-intro .property-image-and-info "
        ".image-gallery.main-carousel img"
    )
    for image in images:
        attributes = getattr(image, "attrib", {})
        for name in ("data-mfp-src", "data-flickity-lazyload", "src"):
            value = attributes.get(name)
            if url := _absolute_url(value):
                return url
    return None


def _detail_property_types(selector: Any) -> tuple[str, ...]:
    labels: list[str] = []
    for element in selector.css(
        '.breadcrumbs a.taxonomy.property_type [property="name"]'
    ):
        _append_unique(labels, _element_text(element))
    return tuple(labels)


def _page_timestamps(selector: Any) -> tuple[str | None, str | None]:
    listed = _meta_timestamp(selector, "article:published_time")
    updated = _meta_timestamp(selector, "article:modified_time")
    return listed, updated


def _meta_timestamp(selector: Any, property_name: str) -> str | None:
    elements = selector.css(f'meta[property="{property_name}"]')
    value = getattr(elements[0], "attrib", {}).get("content") if elements else None
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _price_qualifier(value: str) -> str | None:
    text = normalize_text(value).strip(" :-–—")  # noqa: RUF001
    if not text:
        return None
    match = re.search(
        r"\b(?:guide price|asking price|offers? (?:over|above|invited|in excess of)|"
        r"offers? in the region of|from)\b",
        text,
        re.I,
    )
    return normalize_text(match.group(0)) if match else None


def _first_text(selector: Any, css_selector: str) -> str:
    elements = selector.css(css_selector)
    return normalize_text(_element_text(elements[0])) if elements else ""


def _unique_texts(elements: Any) -> list[str]:
    values: list[str] = []
    for element in elements:
        _append_unique(values, _element_text(element))
    return values


def _element_text(element: Any) -> str:
    text = getattr(element, "text", "")
    if callable(text):
        text = text()
    return text if isinstance(text, str) else ""


def _append_unique(values: list[str], value: Any) -> None:
    text = normalize_text(value)
    if text and text.casefold() not in {item.casefold() for item in values}:
        values.append(text)


def _nullable_text(value: Any) -> str | None:
    text = normalize_text(value)
    return text if text.casefold() not in _PLACEHOLDERS else None


def _nonempty_text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _absolute_url(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    url = urljoin(f"{config.BASE_URL}/", html.unescape(value.strip()))
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    if re.search(r"[\x00-\x20\x7f]", url):
        return None
    return url


def _numbers(value: str) -> list[float]:
    numbers: list[float] = []
    for raw in re.findall(r"\d[\d,]*(?:\.\d+)?", value):
        if number := _positive_number(raw):
            numbers.append(number)
    return numbers


def _positive_number(value: Any) -> float | None:
    try:
        number = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _bounded_float(value: Any, minimum: float, maximum: float) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and minimum <= number <= maximum else None
