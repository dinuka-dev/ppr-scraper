"""Asynchronous network access for LSH search, listing, and sitemap requests."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode

from scrapling.fetchers import AsyncFetcher

from ppr_scraper.sources.errors import SourceListingNotFoundError, SourceUpstreamError
from ppr_scraper.sources.lsh import config
from ppr_scraper.sources.lsh.models import FetchedListing, ListingCandidate
from ppr_scraper.sources.lsh.parsing import (
    LshListingUnusableError,
    LshPageParseError,
    listing_id_from_url,
    parse_detail_page,
    parse_search_results,
    parse_sitemap,
)

logger = logging.getLogger(__name__)

PageFetcher = Callable[..., Awaitable[Any]]
_NUMERIC_LISTING_ID = re.compile(r"^\d+$")
_SEARCH_BODY_TEMPLATE: str | None = None


class LshClient:
    """Download the pages needed by the LSH source integration."""

    def __init__(self, fetch_page: PageFetcher | None = None) -> None:
        self._fetch_page = fetch_page or _fetch_by_method
        self._local_authority_lookups: dict[str, asyncio.Task[str | None]] = {}

    async def search_candidates(self) -> tuple[list[ListingCandidate], bool]:
        """Search every configured location and keep each listing's first sighting.

        A failure in one location is logged and does not discard listings found
        under other locations. The boolean reports whether every configured
        location succeeded. If every location fails, the source is inaccessible.
        """
        candidates_by_id: dict[str, ListingCandidate] = {}
        successful_locations = 0

        for location in config.LOCATIONS:
            try:
                cards = await self._collect_location_cards(location)
            except SourceUpstreamError:
                logger.warning(
                    "LSH location search failed [location=%s]",
                    location["name"],
                    exc_info=True,
                )
                continue

            successful_locations += 1
            for card in cards:
                listing_id = card["listing_id"]
                if listing_id in candidates_by_id:
                    continue
                candidates_by_id[listing_id] = ListingCandidate(
                    listing_id=listing_id,
                    region=str(location["region"]),
                    source_location=str(location["name"]),
                    summary=card,
                )

        if successful_locations == 0:
            raise SourceUpstreamError("Every configured LSH location failed")

        source_complete = successful_locations == len(config.LOCATIONS)
        return list(candidates_by_id.values()), source_complete

    async def load_sitemap(self) -> dict[str, str | None]:
        """Return each indexed listing's last-modified value, keyed by listing ID."""
        sitemap_page = await self._download(config.SITEMAP_URL)
        try:
            entries = parse_sitemap(_response_body(sitemap_page))
        except LshPageParseError as error:
            raise SourceUpstreamError("LSH sitemap could not be parsed") from error

        updated_at_by_id: dict[str, str | None] = {}
        for url, lastmod in entries.items():
            listing_id = listing_id_from_url(url)
            if listing_id is not None and listing_id not in updated_at_by_id:
                updated_at_by_id[listing_id] = lastmod
        return updated_at_by_id

    async def fetch_candidate(
        self,
        candidate: ListingCandidate,
        source_updated_at: str | None = None,
    ) -> FetchedListing | None:
        """Fetch one discovered candidate's detail page.

        Returns ``None`` when the page is intact but describes nothing usable,
        which is a skip rather than the upstream failure a broken page is.
        """
        listing_url = candidate.summary.get("url")
        if not isinstance(listing_url, str) or not listing_url:
            raise SourceUpstreamError("LSH candidate carried no listing URL")

        if config.DETAIL_FETCH_DELAY_SECONDS:
            await asyncio.sleep(config.DETAIL_FETCH_DELAY_SECONDS)

        detail_page = await self._download(listing_url, headers=config.DETAIL_HEADERS)
        try:
            page_model = parse_detail_page(detail_page)
        except LshListingUnusableError:
            logger.info("LSH listing page was skipped [url=%s]", listing_url)
            return None
        except LshPageParseError as error:
            raise SourceUpstreamError("LSH listing page could not be parsed") from error

        return FetchedListing(
            listing_id=candidate.listing_id,
            listing_url=listing_url,
            page_model=page_model,
            page=detail_page,
            source_updated_at=source_updated_at,
            local_authority=await self._lookup_local_authority(
                page_model.get("postcode")
            ),
        )

    async def fetch_listing(self, listing_id: str) -> FetchedListing:
        """Resolve one numeric ID through the sitemap and fetch its detail page."""
        requested_id = listing_id.strip()
        if not _NUMERIC_LISTING_ID.fullmatch(requested_id):
            raise SourceListingNotFoundError("LSH listing ID must be numeric")

        sitemap_page = await self._download(config.SITEMAP_URL)
        try:
            sitemap_entries = parse_sitemap(_response_body(sitemap_page))
        except LshPageParseError as error:
            raise SourceUpstreamError("LSH sitemap could not be parsed") from error

        listing_url = None
        source_updated_at = None
        for url, lastmod in sitemap_entries.items():
            if listing_id_from_url(url) != requested_id:
                continue
            listing_url = url
            source_updated_at = lastmod
            break

        if listing_url is None:
            raise SourceListingNotFoundError("LSH listing was not found")

        detail_page = await self._download(listing_url, headers=config.DETAIL_HEADERS)
        try:
            page_model = parse_detail_page(detail_page)
        except LshPageParseError as error:
            raise SourceUpstreamError("LSH listing page could not be parsed") from error

        postcode = page_model.get("postcode")
        local_authority = await self._lookup_local_authority(postcode)
        return FetchedListing(
            listing_id=requested_id,
            listing_url=listing_url,
            page_model=page_model,
            page=detail_page,
            source_updated_at=source_updated_at,
            local_authority=local_authority,
        )

    async def _collect_location_cards(
        self,
        location: dict[str, Any],
    ) -> list[dict[str, Any]]:
        cards: list[dict[str, Any]] = []
        page_number = 1

        while True:
            response = await self._download(
                config.SEARCH_URL,
                headers=config.SEARCH_HEADERS,
                data=build_search_body(location, page_number),
            )
            try:
                page_cards, has_more = parse_search_results(_response_json(response))
            except (LshPageParseError, ValueError) as error:
                raise SourceUpstreamError(
                    "LSH search results could not be parsed"
                ) from error

            cards.extend(page_cards)
            # A page that reports more results while returning none would page
            # forever, so an empty page always ends the location.
            if not has_more or not page_cards:
                break

            page_number += 1
            if config.SEARCH_PAGE_DELAY_SECONDS:
                await asyncio.sleep(config.SEARCH_PAGE_DELAY_SECONDS)

        logger.info(
            "LSH location search completed [location=%s pages=%d cards=%d]",
            location["name"],
            page_number,
            len(cards),
        )
        return cards

    async def _lookup_local_authority(self, postcode: Any) -> str | None:
        """Look each distinct postcode up once, even under concurrent fetches."""
        if not isinstance(postcode, str) or not postcode:
            return None

        lookup = self._local_authority_lookups.get(postcode)
        if lookup is None:
            lookup = asyncio.ensure_future(self._download_local_authority(postcode))
            self._local_authority_lookups[postcode] = lookup
        return await asyncio.shield(lookup)

    async def _download_local_authority(self, postcode: str) -> str | None:
        url = f"{config.POSTCODE_LOOKUP_URL}/{quote(postcode, safe='')}"
        try:
            response = await self._download(url)
            payload = _response_json(response)
            raw_result = payload.get("result") if isinstance(payload, dict) else None
            if isinstance(raw_result, dict):
                value = raw_result.get("admin_district")
                if isinstance(value, str) and value.strip():
                    return value.strip()
        except Exception:
            logger.debug("LSH postcode lookup failed [postcode=%s]", postcode)
        return None

    async def _download(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        data: str | None = None,
    ) -> Any:
        try:
            page = await self._fetch_page(
                url,
                method="POST" if data is not None else "GET",
                data=data,
                headers=headers,
                impersonate="chrome",
                stealthy_headers=True,
                timeout=config.FETCH_TIMEOUT_SECONDS,
            )
        except Exception as error:
            raise SourceUpstreamError("LSH request failed") from error

        status = getattr(page, "status", None)
        if not isinstance(status, int) or status >= 400:
            raise SourceUpstreamError("LSH returned an unsuccessful response")
        return page


def build_search_body(location: dict[str, Any], page_number: int) -> str:
    """Fill the saved search form body in for one location and page."""
    overrides = {
        "Latitude": str(location["lat"]),
        "Longitude": str(location["lng"]),
        "Radius": str(location["radius_km"]),
        "PriceStart": str(config.PRICE_MIN),
        "PriceEnd": str(config.PRICE_MAX),
        "ForSale": "true",
        "ForRent": "false",
        "PropertyPage": str(page_number),
        "PropertyResultsPerPage": str(config.SEARCH_RESULTS_PER_PAGE),
    }

    overridden: set[str] = set()
    pairs: list[tuple[str, str]] = []
    for name, value in parse_qsl(_search_body_template(), keep_blank_values=True):
        if name not in overrides:
            pairs.append((name, value))
        elif name not in overridden:
            pairs.append((name, overrides[name]))
            overridden.add(name)

    return urlencode(pairs)


def _search_body_template() -> str:
    global _SEARCH_BODY_TEMPLATE
    if _SEARCH_BODY_TEMPLATE is None:
        _SEARCH_BODY_TEMPLATE = config.SEARCH_BODY_TEMPLATE_PATH.read_text(
            encoding="utf-8"
        ).strip()
    return _SEARCH_BODY_TEMPLATE


async def _fetch_by_method(
    url: str,
    *,
    method: str = "GET",
    data: str | None = None,
    **kwargs: Any,
) -> Any:
    """Send one request through the fetcher that carries its method."""
    if method.upper() == "POST":
        return await AsyncFetcher.post(url, data=data, **kwargs)
    return await AsyncFetcher.get(url, **kwargs)


def _response_body(page: Any) -> str | bytes:
    body = getattr(page, "body", None)
    if isinstance(body, (str, bytes)):
        return body
    text = getattr(page, "text", "")
    if callable(text):
        text = text()
    return text if isinstance(text, str) else str(page)


def _response_json(page: Any) -> Any:
    json_method = getattr(page, "json", None)
    if callable(json_method):
        return json_method()
    body = _response_body(page)
    return json.loads(body.decode("utf-8") if isinstance(body, bytes) else body)
