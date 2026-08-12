"""Extract Rightmove's embedded JSON from downloaded pages."""

from __future__ import annotations

import json
import re
from typing import Any

_MEDIA_BASE_URL = "https://media.rightmove.co.uk"
_HYDRATION_MARKER = "window.__staticRouterHydrationData"
_HYDRATION_JSON_ARGUMENT = re.compile(r'JSON\.parse\(\s*("(?:[^"\\]|\\.)*")\s*\)')


class RightmovePageParseError(ValueError):
    """A Rightmove page did not contain the expected structured data."""


def extract_search_data(page: Any) -> dict[str, Any]:
    """Return the ``__NEXT_DATA__`` object from a search page."""
    raw_json = page.css("script#__NEXT_DATA__::text").get()
    if not raw_json:
        raise RightmovePageParseError("Search page is missing __NEXT_DATA__")

    try:
        parsed = json.loads(raw_json)
    except (TypeError, json.JSONDecodeError) as error:
        raise RightmovePageParseError("Search page contains invalid JSON") from error

    if not isinstance(parsed, dict):
        raise RightmovePageParseError("Search page JSON is not an object")
    return parsed


def extract_listing_page_model(page: Any) -> dict[str, Any]:
    """Return the structured property model from a listing page.

    Rightmove serves two listing templates.  Older pages assign the model to
    ``window.PAGE_MODEL`` or ``window.__PAGE_MODEL``.  Newer pages render in the
    browser and ship the same facts under different names inside
    ``window.__staticRouterHydrationData``; those are renamed here so that every
    template leaves this module in one shape.
    """
    for script in page.css("script::text").getall():
        if not script:
            continue
        if "window.PAGE_MODEL" in script:
            page_model = _extract_assigned_json(script, "window.PAGE_MODEL")
            if "propertyData" in page_model:
                return page_model
            # Newer pages reuse this name for page configuration alone, and
            # carry the listing itself in a later script.
            continue
        if "window.__PAGE_MODEL" in script:
            packed_model = _extract_assigned_json(script, "window.__PAGE_MODEL")
            encoded_data = packed_model.get("data")
            if not isinstance(encoded_data, str):
                raise RightmovePageParseError(
                    "Packed listing page model is missing its data"
                )
            return _unpack_page_model(encoded_data)
        if _HYDRATION_MARKER in script:
            return _extract_hydrated_page_model(script)

    raise RightmovePageParseError("Listing page is missing its page model")


def page_body_text(page: Any) -> str:
    """Return a response body as text for small fallback searches."""
    body = page.body
    if isinstance(body, bytes):
        return body.decode(getattr(page, "encoding", None) or "utf-8", errors="replace")
    return str(body)


def _extract_assigned_json(script: str, marker: str) -> dict[str, Any]:
    """Read one balanced JSON object assigned to a JavaScript variable."""
    marker_position = script.find(marker)
    equals_position = script.find("=", marker_position)
    object_start = script.find("{", equals_position)

    if marker_position < 0 or equals_position < 0 or object_start < 0:
        raise RightmovePageParseError(f"Could not find JSON assigned to {marker}")

    depth = 0
    inside_string = False
    escaped = False

    for position in range(object_start, len(script)):
        character = script[position]

        if inside_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                inside_string = False
            continue

        if character == '"':
            inside_string = True
        elif character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
            if depth == 0:
                raw_json = script[object_start : position + 1]
                try:
                    parsed = json.loads(raw_json)
                except json.JSONDecodeError as error:
                    raise RightmovePageParseError(
                        f"Page model assigned to {marker} contains invalid JSON"
                    ) from error
                if not isinstance(parsed, dict):
                    raise RightmovePageParseError(
                        f"Page model assigned to {marker} is not an object"
                    )
                return parsed

    raise RightmovePageParseError(f"Could not find the end of {marker}")


def _unpack_page_model(encoded_data: str) -> dict[str, Any]:
    """Expand Rightmove's index-referenced ``__PAGE_MODEL`` representation."""
    try:
        packed_values = json.loads(encoded_data)
    except json.JSONDecodeError as error:
        raise RightmovePageParseError(
            "Packed page model contains invalid JSON"
        ) from error

    if not isinstance(packed_values, list) or not packed_values:
        raise RightmovePageParseError("Packed page model is empty")

    unpacked_values: dict[int, Any] = {}

    def unpack(index: int) -> Any:
        value = packed_values[index]

        if isinstance(value, dict):
            if index in unpacked_values:
                return unpacked_values[index]
            unpacked_object: dict[str, Any] = {}
            unpacked_values[index] = unpacked_object
            for key, child in value.items():
                unpacked_object[key] = unpack_child(child)
            return unpacked_object

        if isinstance(value, list):
            if index in unpacked_values:
                return unpacked_values[index]
            unpacked_list: list[Any] = []
            unpacked_values[index] = unpacked_list
            for child in value:
                unpacked_list.append(unpack_child(child))
            return unpacked_list

        return value

    def unpack_child(value: Any) -> Any:
        if isinstance(value, int) and 0 <= value < len(packed_values):
            return unpack(value)
        return value

    root = unpack(0)
    if not isinstance(root, dict):
        raise RightmovePageParseError("Packed page model root is not an object")
    return root


def _extract_hydrated_page_model(script: str) -> dict[str, Any]:
    """Read the listing that a browser-rendered page is hydrated with."""
    match = _HYDRATION_JSON_ARGUMENT.search(script, script.find(_HYDRATION_MARKER))
    if match is None:
        raise RightmovePageParseError("Hydration data is not a JSON.parse call")

    try:
        # The hydration data is JSON encoded twice: a JSON string that itself
        # holds the JSON document.
        hydration_data = json.loads(json.loads(match.group(1)))
    except json.JSONDecodeError as error:
        raise RightmovePageParseError("Hydration data contains invalid JSON") from error

    building = _hydrated_building(hydration_data)
    if building is None:
        raise RightmovePageParseError("Hydration data is missing its listing")
    return {
        "propertyData": _property_data_from_building(building),
        "analyticsInfo": {"analyticsProperty": _analytics_from_building(building)},
    }


def _hydrated_building(hydration_data: Any) -> dict[str, Any] | None:
    """Find the listing among the hydration data of each rendered route."""
    if not isinstance(hydration_data, dict):
        return None

    loader_data = hydration_data.get("loaderData")
    if not isinstance(loader_data, dict):
        return None

    for route_data in loader_data.values():
        listing = _object_value(route_data, "propertyListing")
        building = listing.get("building")
        if isinstance(building, dict):
            return building
    return None


def _property_data_from_building(building: dict[str, Any]) -> dict[str, Any]:
    """Rename a browser-rendered listing into the older ``propertyData`` shape.

    Both templates describe the same property, so renaming the newer one here
    leaves a single set of rules for turning a listing into a canonical record.
    """
    location = _object_value(building, "location")
    postcode = _object_value(location, "postcode")

    return {
        "id": building.get("id"),
        "propertySubType": _property_sub_type(building),
        "transactionType": building.get("transactionType"),
        "tenure": {"tenureType": building.get("tenureType")},
        "address": {
            "displayAddress": location.get("displayAddress"),
            "outcode": postcode.get("outcode"),
            "incode": postcode.get("incode"),
        },
        "location": {
            "latitude": location.get("latitude"),
            "longitude": location.get("longitude"),
        },
        "text": {"description": building.get("description")},
        "keyFeatures": building.get("keyFeatures"),
        "sizings": _sizings(_object_value(building, "sizing")),
        "status": {
            "archived": building.get("archived"),
            "published": building.get("status") == "AVAILABLE",
        },
        "images": _images(_object_value(building, "media")),
    }


def _analytics_from_building(building: dict[str, Any]) -> dict[str, Any]:
    """Collect the values that older pages kept beside their property data."""
    pricing = _object_value(building, "pricing")
    return {
        "price": pricing.get("price"),
        "priceQualifier": _readable_enumeration(pricing.get("displayQualifier")),
    }


def _property_sub_type(building: dict[str, Any]) -> str | None:
    """Describe a listing using its primary classification.

    The secondary classifications list every use a property could suit, which
    is far too broad to describe what the property actually is.
    """
    classification = _object_value(building, "primaryPropertyClassification")

    sub_type = _readable_enumeration(
        classification.get("propertyClassificationSubType")
    )
    if sub_type is not None and sub_type != "Other":
        return sub_type

    classification_type = _readable_enumeration(
        classification.get("propertyClassificationType")
    )
    return classification_type if classification_type != "Other" else None


def _sizings(sizing: dict[str, Any]) -> list[dict[str, Any]]:
    """Describe a size in the list of sizes that older pages carried."""
    if sizing.get("unit") != "SQFT":
        return []
    return [
        {
            "unit": "sqft",
            "minimumSize": sizing.get("minSize"),
            "maximumSize": sizing.get("size") or sizing.get("maxSize"),
        }
    ]


def _images(media: dict[str, Any]) -> list[dict[str, str]]:
    """Turn the photo paths of a listing into complete image URLs."""
    photos = media.get("photos")
    if not isinstance(photos, list):
        return []

    images: list[dict[str, str]] = []
    for photo in photos:
        if not isinstance(photo, dict):
            continue
        uri = photo.get("uri")
        if isinstance(uri, str) and uri:
            images.append({"url": f"{_MEDIA_BASE_URL}/{uri.lstrip('/')}"})
    return images


def _readable_enumeration(value: Any) -> str | None:
    """Turn an enumerated value such as ``GUIDE_PRICE`` into readable text."""
    if not isinstance(value, str) or not value:
        return None
    return value.replace("_", " ").title()


def _object_value(source: Any, key: str) -> dict[str, Any]:
    """Return a nested object, or an empty one when it is absent."""
    if not isinstance(source, dict):
        return {}
    value = source.get(key)
    return value if isinstance(value, dict) else {}
