"""Asynchronous network access for Rightmove search and listing pages."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlencode

from scrapling.fetchers import AsyncFetcher

from ppr_scraper.sources.errors import (
    SourceListingNotFoundError,
    SourceUpstreamError,
)
from ppr_scraper.sources.rightmove import config
from ppr_scraper.sources.rightmove.models import FetchedListing, ListingCandidate
from ppr_scraper.sources.rightmove.parsing import (
    RightmovePageParseError,
    extract_listing_page_model,
    extract_search_data,
)

logger = logging.getLogger(__name__)

PageFetcher = Callable[..., Awaitable[Any]]
_NUMERIC_LISTING_ID = re.compile(r"^\d+$")
_LISTING_URL_ID = re.compile(r"/properties/(\d+)")

# Rightmove answers with these when a listing has been taken down.
_MISSING_LISTING_STATUSES = frozenset({404, 410})


class RightmoveClient:
    """Download the pages needed by the Rightmove source integration."""

    def __init__(self, fetch_page: PageFetcher | None = None) -> None:
        self._fetch_page = fetch_page or AsyncFetcher.get

    async def discover_candidates(self) -> tuple[list[ListingCandidate], bool]:
        """Discover unique listings across every configured location.

        A failure in one location is logged and does not discard listings from
        other locations. The boolean reports whether every configured location
        succeeded. If every location fails, the source is considered inaccessible.
        """
        candidates_by_id: dict[str, ListingCandidate] = {}
        successful_locations = 0

        for location_slug, region in config.LOCATION_REGIONS:
            try:
                location_identifier = await self._resolve_location(location_slug)
                summaries = await self._collect_location_summaries(location_identifier)
            except SourceUpstreamError:
                logger.warning(
                    "Rightmove location discovery failed [location=%s]",
                    location_slug,
                    exc_info=True,
                )
                continue

            successful_locations += 1
            for summary in summaries:
                listing_id = _summary_listing_id(summary)
                if listing_id is None or listing_id in candidates_by_id:
                    continue
                candidates_by_id[listing_id] = ListingCandidate(
                    listing_id=listing_id,
                    region=region,
                    source_location=location_slug,
                    summary=summary,
                )

        if successful_locations == 0:
            raise SourceUpstreamError("Every configured Rightmove location failed")

        source_complete = successful_locations == len(config.LOCATION_REGIONS)
        return list(candidates_by_id.values()), source_complete

    async def fetch_listing(
        self,
        listing_id: str,
    ) -> FetchedListing:
        """Download and parse one listing identified by its numeric ID.

        Rightmove is renumbering its listings, so an older ID redirects to the
        same property under a newer one.  The listing is then reported under the
        newer ID, which is the one later runs will also see.
        """
        requested_id = listing_id.strip()
        if not _NUMERIC_LISTING_ID.fullmatch(requested_id):
            raise SourceListingNotFoundError("Rightmove listing ID must be numeric")

        page = await self._download(
            f"{config.BASE_URL}/properties/{requested_id}",
            missing_is_not_found=True,
        )

        try:
            page_model = extract_listing_page_model(page)
        except RightmovePageParseError as error:
            raise SourceUpstreamError(
                "Rightmove listing page could not be parsed"
            ) from error

        property_data = page_model.get("propertyData")
        if not isinstance(property_data, dict) or not property_data:
            # The page answered, so the listing exists; only its shape is
            # unfamiliar.  Reporting that as a missing listing would hide the
            # next change Rightmove makes to its pages.
            raise SourceUpstreamError("Rightmove listing page carried no property")

        # A redirect changes which listing was served, so the address the page
        # finally came from decides which listing this is.
        served_id = _served_listing_id(page, requested_id)

        returned_id = property_data.get("id")
        if returned_id is not None and str(returned_id) != served_id:
            # No redirect explains a page describing some other listing.
            raise SourceUpstreamError("Rightmove returned a different listing")

        if served_id != requested_id:
            logger.info(
                "Rightmove listing has been renumbered [requested=%s served=%s]",
                requested_id,
                served_id,
            )

        return FetchedListing(
            listing_id=served_id,
            listing_url=f"{config.BASE_URL}/properties/{served_id}",
            page_model=page_model,
            page=page,
        )

    async def _resolve_location(self, location_slug: str) -> str:
        location_url = (
            f"{config.BASE_URL}/commercial-property-for-sale/{location_slug}.html"
        )
        page = await self._download(location_url)
        search_results = _search_results_from_page(page)

        try:
            location_identifier = search_results["searchParameters"][
                "locationIdentifier"
            ]
        except (KeyError, TypeError) as error:
            raise SourceUpstreamError(
                "Rightmove location page is missing its identifier"
            ) from error

        if not isinstance(location_identifier, str) or not location_identifier:
            raise SourceUpstreamError("Rightmove location identifier is invalid")
        return location_identifier

    async def _collect_location_summaries(
        self,
        location_identifier: str,
    ) -> list[dict[str, Any]]:
        summaries: list[dict[str, Any]] = []
        seen_indexes: set[int] = set()
        page_index = 0

        while page_index not in seen_indexes:
            seen_indexes.add(page_index)
            search_url = _build_search_url(location_identifier, page_index)
            page = await self._download(search_url)
            search_results = _search_results_from_page(page)

            properties = search_results.get("properties")
            if not isinstance(properties, list):
                raise SourceUpstreamError(
                    "Rightmove search results contain invalid properties"
                )
            if not properties:
                break

            for property_summary in properties:
                if isinstance(property_summary, dict):
                    summaries.append(property_summary)

            next_index = _next_page_index(search_results)
            if next_index is None:
                break
            page_index = next_index

        return summaries

    async def _download(self, url: str, *, missing_is_not_found: bool = False) -> Any:
        try:
            page = await self._fetch_page(
                url,
                impersonate="chrome",
                stealthy_headers=True,
                timeout=config.REQUEST_TIMEOUT_MILLISECONDS,
            )
        except Exception as error:
            raise SourceUpstreamError("Rightmove request failed") from error

        if config.REQUEST_DELAY_SECONDS:
            await asyncio.sleep(config.REQUEST_DELAY_SECONDS)

        status = getattr(page, "status", None)
        if status in _MISSING_LISTING_STATUSES and missing_is_not_found:
            raise SourceListingNotFoundError("Rightmove listing was not found")
        if not isinstance(status, int) or status >= 400:
            raise SourceUpstreamError("Rightmove returned an unsuccessful response")
        return page


def _served_listing_id(page: Any, requested_id: str) -> str:
    """Return the listing ID in the address a response finally came from.

    Redirects are followed before a response is returned, so this is the
    requested ID unless Rightmove sent the request somewhere else.
    """
    match = _LISTING_URL_ID.search(str(getattr(page, "url", "")))
    return match.group(1) if match else requested_id


def _search_results_from_page(page: Any) -> dict[str, Any]:
    try:
        page_data = extract_search_data(page)
        search_results = page_data["props"]["pageProps"]["searchResults"]
    except (KeyError, TypeError, RightmovePageParseError) as error:
        raise SourceUpstreamError(
            "Rightmove search page could not be parsed"
        ) from error

    if not isinstance(search_results, dict):
        raise SourceUpstreamError("Rightmove search results are not an object")
    return search_results


def _build_search_url(location_identifier: str, page_index: int) -> str:
    parameters = {
        "locationIdentifier": location_identifier,
        "minPrice": config.MIN_PRICE,
        "maxPrice": config.SEARCH_MAX_PRICE,
        "maxSize": config.SEARCH_MAX_PROPERTY_SIZE_SQFT,
        "areaSizeUnit": "sqft",
        "index": page_index,
        "sortType": 13,
        "channel": "COMMERCIAL_BUY",
    }
    return f"{config.SEARCH_URL}?{urlencode(parameters)}"


def _next_page_index(search_results: dict[str, Any]) -> int | None:
    pagination = search_results.get("pagination")
    if not isinstance(pagination, dict):
        return None

    raw_next_index = pagination.get("next")
    if raw_next_index in (None, ""):
        return None

    try:
        return int(str(raw_next_index))
    except (TypeError, ValueError):
        return None


def _summary_listing_id(summary: dict[str, Any]) -> str | None:
    raw_listing_id = summary.get("id")
    if raw_listing_id is None:
        return None

    listing_id = str(raw_listing_id)
    if not _NUMERIC_LISTING_ID.fullmatch(listing_id):
        return None
    return listing_id
