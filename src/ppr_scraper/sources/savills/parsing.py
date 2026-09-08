"""Validation and response parsing for Savills search and detail pages."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlsplit

from ppr_scraper.sources.savills import config
from ppr_scraper.sources.savills.models import (
    SavillsCandidate,
    SavillsListing,
    SavillsSearch,
    SavillsSearchPage,
)

_LISTING_ID = re.compile(r"^[A-Za-z0-9-]+$")


class SavillsPageParseError(ValueError):
    """A Savills response does not contain the expected application state."""


class SavillsListingMissing(ValueError):
    """A valid Savills detail state says that the requested property is absent."""


def normalize_listing_id(value: str) -> str:
    """Validate and normalize a stable Savills ID without accepting path input."""
    if not isinstance(value, str) or not value or not _LISTING_ID.fullmatch(value):
        raise ValueError(
            "Savills listing ID must contain only ASCII letters, digits, and hyphens"
        )
    return value.lower()


def parse_search_share_url(page: Any) -> str:
    """Read the generated share URL from an unfiltered location page."""
    list_page = _list_page(page)
    current_page = _integer(list_page.get("currentPage"), "current page")
    if current_page < 1:
        raise SavillsPageParseError("Savills current page is invalid")
    page_entry = _page_entry(list_page, current_page)
    share_url = _search_results(page_entry).get("ShareUrl")
    if not isinstance(share_url, str) or not share_url.strip():
        raise SavillsPageParseError("Savills search share URL is missing")
    try:
        config.search_page_url(share_url, 1)
    except ValueError as error:
        raise SavillsPageParseError("Savills search share URL is invalid") from error
    return share_url


def parse_search_response(
    page: Any,
    search: SavillsSearch,
    expected_page: int,
) -> SavillsSearchPage:
    """Validate one filtered result page and return its listing appearances."""
    state = _redux_state(page)
    list_page = _list_page_from_state(state)
    current_page = _integer(list_page.get("currentPage"), "current page")
    if current_page != expected_page:
        raise SavillsPageParseError("Savills returned a different search page")
    _integer(list_page.get("totalItems"), "list page total")

    page_entry = _page_entry(list_page, expected_page)
    paging = page_entry.get("paging")
    if not isinstance(paging, dict):
        raise SavillsPageParseError("Savills search paging is missing")
    paging_current = _integer(paging.get("current"), "paging current page")
    first_page = _integer(paging.get("first"), "paging first page")
    last_page = _integer(paging.get("last"), "paging last page")
    total_pages = _integer(paging.get("total"), "paging total pages")
    advertised_total = _integer(paging.get("totalItems"), "paging total items")
    if (
        paging_current != expected_page
        or first_page < 1
        or not first_page <= paging_current <= last_page
        or total_pages != last_page
        or advertised_total < 0
    ):
        raise SavillsPageParseError("Savills search paging is invalid")

    results = _search_results(page_entry)
    property_ids = results.get("Properties")
    if not isinstance(property_ids, list):
        raise SavillsPageParseError("Savills search property IDs are invalid")

    properties = state.get("properties")
    if not isinstance(properties, dict):
        raise SavillsPageParseError("Savills property collection is missing")
    records_by_id = _property_records_by_id(properties)

    candidates: list[SavillsCandidate] = []
    for raw_id in property_ids:
        try:
            listing_id = normalize_listing_id(raw_id)
        except ValueError as error:
            raise SavillsPageParseError(
                "Savills search contains an invalid property identity"
            ) from error
        property_record = records_by_id.get(listing_id)
        if property_record is None:
            raise SavillsPageParseError(
                "Savills search property is missing from its collection"
            )
        candidates.append(
            SavillsCandidate(
                listing_id=listing_id,
                detail_slug=_detail_slug(property_record, listing_id),
                source_location=search.name,
                region=search.region,
            )
        )

    return SavillsSearchPage(
        candidates=candidates,
        current_page=current_page,
        last_page=last_page,
        advertised_total=advertised_total,
    )


def parse_detail_response(
    page: Any,
    requested_id: str,
    candidate: SavillsCandidate | None = None,
) -> SavillsListing:
    """Read and validate one property from a Savills ``__NEXT_DATA__`` page."""
    redux = _redux_state(page)
    detail = redux.get("propertyDetail")
    if not isinstance(detail, dict):
        raise SavillsPageParseError("Savills property detail state is missing")
    if "property" not in detail or detail["property"] is None:
        raise SavillsListingMissing("Savills listing was not found")

    property_record = detail["property"]
    if not isinstance(property_record, dict):
        raise SavillsPageParseError("Savills property record is invalid")
    try:
        returned_id = normalize_listing_id(property_record.get("ExternalPropertyID"))
    except ValueError as error:
        raise SavillsPageParseError("Savills property identity is missing") from error
    if returned_id != requested_id:
        raise SavillsPageParseError("Savills returned a different property identity")

    return SavillsListing(
        listing_id=returned_id,
        listing_url=_public_detail_url(property_record, returned_id),
        property=property_record,
        source_location=candidate.source_location if candidate else None,
        region=candidate.region if candidate else None,
    )


def _redux_state(page: Any) -> dict[str, Any]:
    raw_state = _next_data_text(page)
    try:
        state = json.loads(raw_state)
    except (TypeError, ValueError) as error:
        raise SavillsPageParseError(
            "Savills __NEXT_DATA__ is not valid JSON"
        ) from error

    if not isinstance(state, dict):
        raise SavillsPageParseError("Savills __NEXT_DATA__ is not an object")
    props = state.get("props")
    if not isinstance(props, dict):
        raise SavillsPageParseError("Savills page props are missing")
    redux = props.get("initialReduxState")
    if not isinstance(redux, dict):
        raise SavillsPageParseError("Savills Redux state is missing")
    return redux


def _list_page(page: Any) -> dict[str, Any]:
    return _list_page_from_state(_redux_state(page))


def _list_page_from_state(state: dict[str, Any]) -> dict[str, Any]:
    list_page = state.get("listPage")
    if not isinstance(list_page, dict):
        raise SavillsPageParseError("Savills list page state is missing")
    page_map = list_page.get("pageMap")
    if not isinstance(page_map, dict):
        raise SavillsPageParseError("Savills search page map is missing")
    return list_page


def _page_entry(list_page: dict[str, Any], page_number: int) -> dict[str, Any]:
    page_map = list_page["pageMap"]
    page_entry = page_map.get(str(page_number), page_map.get(page_number))
    if not isinstance(page_entry, dict):
        raise SavillsPageParseError("Savills search page map is invalid")
    return page_entry


def _search_results(page_entry: dict[str, Any]) -> dict[str, Any]:
    results = page_entry.get("results")
    if not isinstance(results, dict):
        raise SavillsPageParseError("Savills search results are missing")
    return results


def _property_records_by_id(
    properties: dict[Any, Any],
) -> dict[str, dict[str, Any]]:
    records: dict[str, dict[str, Any]] = {}
    for key, property_record in properties.items():
        if not isinstance(property_record, dict):
            raise SavillsPageParseError("Savills property collection is invalid")
        try:
            key_id = normalize_listing_id(key)
            record_id = normalize_listing_id(property_record.get("ExternalPropertyID"))
        except ValueError as error:
            raise SavillsPageParseError(
                "Savills property collection contains an invalid identity"
            ) from error
        if key_id != record_id:
            raise SavillsPageParseError(
                "Savills property collection identity does not match its key"
            )
        records[key_id] = property_record
    return records


def _detail_slug(property_record: dict[str, Any], listing_id: str) -> str:
    metadata = property_record.get("MetaInformation")
    canonical = metadata.get("CanonicalUrl") if isinstance(metadata, dict) else None
    if isinstance(canonical, str) and _is_trusted_detail_path(canonical, listing_id):
        return urlsplit(config.absolute_url(canonical)).path.lstrip("/")
    return f"property-detail/{listing_id}"


def _integer(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SavillsPageParseError(f"Savills {label} is invalid")
    return value


def _next_data_text(page: Any) -> str:
    try:
        raw_state = page.css("script#__NEXT_DATA__::text").get()
    except Exception as error:
        raise SavillsPageParseError("Savills page cannot be inspected") from error
    if not isinstance(raw_state, str) or not raw_state.strip():
        raise SavillsPageParseError("Savills page is missing __NEXT_DATA__")
    return raw_state


def _public_detail_url(property_record: dict[str, Any], listing_id: str) -> str:
    metadata = property_record.get("MetaInformation")
    canonical = metadata.get("CanonicalUrl") if isinstance(metadata, dict) else None
    if isinstance(canonical, str) and _is_trusted_detail_path(canonical, listing_id):
        return config.absolute_url(canonical)

    formatted_id = property_record.get("ExternalPropertyIDFormatted")
    try:
        formatted_id = normalize_listing_id(formatted_id)
    except ValueError:
        formatted_id = None
    if formatted_id == listing_id:
        return config.detail_url(formatted_id)
    return config.detail_url(listing_id)


def _is_trusted_detail_path(value: str, listing_id: str) -> bool:
    try:
        parsed = urlsplit(config.absolute_url(value))
    except ValueError:
        return False
    if parsed.scheme != "https" or parsed.hostname != "search.savills.com":
        return False
    if parsed.query or parsed.fragment:
        return False
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 2 or parts[-2] != "property-detail":
        return False
    try:
        return normalize_listing_id(parts[-1]) == listing_id
    except ValueError:
        return False
