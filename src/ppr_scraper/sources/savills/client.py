"""Asynchronous, paced network access for Savills search and detail pages."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from scrapling.fetchers import AsyncFetcher

from ppr_scraper.sources.errors import SourceListingNotFoundError, SourceUpstreamError
from ppr_scraper.sources.savills import config
from ppr_scraper.sources.savills.models import (
    SavillsCandidate,
    SavillsDiscovery,
    SavillsListing,
    SavillsSearch,
    SavillsSearchPage,
)
from ppr_scraper.sources.savills.parsing import (
    SavillsListingMissing,
    SavillsPageParseError,
    normalize_listing_id,
    parse_detail_response,
    parse_search_response,
    parse_search_share_url,
)

logger = logging.getLogger(__name__)

PageFetcher = Callable[..., Awaitable[Any]]
Sleeper = Callable[[float], Awaitable[Any]]
_MISSING_STATUSES = frozenset({404, 410})


class _TransientFailure(Exception):
    """A request failure that another attempt may recover from."""


class SavillsClient:
    """Download and validate Savills search and property detail pages."""

    def __init__(
        self,
        fetch_page: PageFetcher | None = None,
        sleep: Sleeper | None = None,
    ) -> None:
        self._fetch_page = fetch_page or AsyncFetcher.get
        self._sleep = sleep or asyncio.sleep
        self._request_start_lock = asyncio.Lock()

    async def discover_candidates(self) -> SavillsDiscovery:
        """Discover unique candidates in fixed order across every search."""
        candidates_by_id: dict[str, SavillsCandidate] = {}
        appearances = 0
        successful_locations = 0
        source_complete = True

        for search in config.SEARCHES:
            try:
                candidates, location_complete = await self._search_location(search)
            except SourceUpstreamError:
                logger.warning(
                    "Savills location discovery failed [location=%s]",
                    search.name,
                )
                source_complete = False
                continue

            successful_locations += 1
            appearances += len(candidates)
            source_complete = source_complete and location_complete
            for candidate in candidates:
                candidates_by_id.setdefault(candidate.listing_id, candidate)

        if successful_locations == 0:
            logger.warning(
                "Savills discovery unavailable "
                "[locations=%d successful=0 appearances=0 candidates=0 complete=False]",
                len(config.SEARCHES),
            )
            raise SourceUpstreamError("Every configured Savills location failed")

        return SavillsDiscovery(
            candidates=list(candidates_by_id.values()),
            appearances=appearances,
            source_complete=source_complete,
        )

    async def fetch_listing(self, listing_id: str) -> SavillsListing:
        """Fetch one property by its stable Savills identity."""
        try:
            requested_id = normalize_listing_id(listing_id)
        except ValueError as error:
            raise SourceListingNotFoundError(str(error)) from error

        return await self._fetch_validated_listing(
            requested_id,
            config.detail_url(requested_id),
        )

    async def fetch_candidate(self, candidate: SavillsCandidate) -> SavillsListing:
        """Fetch a discovered listing while retaining its first search context."""
        return await self._fetch_validated_listing(
            candidate.listing_id,
            config.absolute_url(candidate.detail_slug),
            candidate,
        )

    async def _fetch_validated_listing(
        self,
        requested_id: str,
        url: str,
        candidate: SavillsCandidate | None = None,
    ) -> SavillsListing:
        response = await self._download(url, missing_is_not_found=True)
        try:
            return parse_detail_response(response, requested_id, candidate)
        except SavillsListingMissing as error:
            raise SourceListingNotFoundError(str(error)) from error
        except Exception as error:
            raise SourceUpstreamError(
                "Savills detail response could not be parsed"
            ) from error

    async def _search_location(
        self, search: SavillsSearch
    ) -> tuple[list[SavillsCandidate], bool]:
        landing_page = await self._download(config.absolute_url(search.path))
        try:
            share_url = parse_search_share_url(landing_page)
            first_url = config.search_page_url(share_url, 1)
        except (SavillsPageParseError, ValueError) as error:
            raise SourceUpstreamError(
                "Savills search page could not be parsed"
            ) from error

        candidates: list[SavillsCandidate] = []
        first_page = await self._search_page(first_url, search, 1)
        candidates.extend(first_page.candidates)

        for page_number in range(2, first_page.last_page + 1):
            page_url = config.search_page_url(share_url, page_number)
            result_page = await self._search_page(page_url, search, page_number)
            if (
                result_page.last_page != first_page.last_page
                or result_page.advertised_total != first_page.advertised_total
            ):
                raise SourceUpstreamError(
                    "Savills search paging changed during discovery"
                )
            candidates.extend(result_page.candidates)

        location_complete = len(candidates) == first_page.advertised_total
        if not location_complete:
            logger.warning(
                "Savills discovery total did not match collected appearances "
                "[location=%s advertised=%d collected=%d]",
                search.name,
                first_page.advertised_total,
                len(candidates),
            )
        return candidates, location_complete

    async def _search_page(
        self,
        url: str,
        search: SavillsSearch,
        expected_page: int,
    ) -> SavillsSearchPage:
        response = await self._download(url)
        try:
            return parse_search_response(response, search, expected_page)
        except SavillsPageParseError as error:
            raise SourceUpstreamError(
                "Savills search response could not be parsed"
            ) from error

    async def _download(self, url: str, *, missing_is_not_found: bool = False) -> Any:
        attempt = 1
        while True:
            await self._wait_before_attempt(attempt)
            try:
                return await self._request_once(
                    url,
                    missing_is_not_found=missing_is_not_found,
                )
            except _TransientFailure as failure:
                if attempt >= config.MAX_REQUEST_ATTEMPTS:
                    logger.warning(
                        "Savills request failed on every attempt "
                        "[url=%s attempts=%d reason=%s]",
                        url,
                        attempt,
                        failure,
                    )
                    raise SourceUpstreamError(str(failure)) from failure
                logger.info(
                    "Savills request will be retried [url=%s attempt=%d/%d reason=%s]",
                    url,
                    attempt,
                    config.MAX_REQUEST_ATTEMPTS,
                    failure,
                )
                attempt += 1

    async def _wait_before_attempt(self, attempt: int) -> None:
        wait = (
            config.REQUEST_DELAY_SECONDS
            if attempt == 1
            else config.retry_backoff_seconds(attempt - 1)
        )
        # One client owns one gate, so future concurrent detail tasks cannot
        # begin requests without passing through the same pacing point.
        async with self._request_start_lock:
            await self._sleep(wait)

    async def _request_once(self, url: str, *, missing_is_not_found: bool) -> Any:
        try:
            response = await self._fetch_page(
                url,
                impersonate="chrome",
                stealthy_headers=True,
                timeout=config.FETCH_TIMEOUT_SECONDS,
            )
        except Exception as error:
            raise _TransientFailure("Savills request failed") from error

        status = getattr(response, "status", None)
        if status in _MISSING_STATUSES:
            if missing_is_not_found:
                raise SourceListingNotFoundError("Savills listing was not found")
            raise SourceUpstreamError("Savills search page was not found")
        if status == 429 or (isinstance(status, int) and 500 <= status < 600):
            raise _TransientFailure("Savills returned an unsuccessful response")
        if not isinstance(status, int) or not 200 <= status < 300:
            raise SourceUpstreamError("Savills returned an unsuccessful response")
        return response
