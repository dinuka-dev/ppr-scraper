"""Asynchronous, paced network access for Vail Williams."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from scrapling.fetchers import AsyncFetcher

from ppr_scraper.sources.errors import SourceListingNotFoundError, SourceUpstreamError
from ppr_scraper.sources.vailwilliams import config
from ppr_scraper.sources.vailwilliams.models import (
    PostcodeGeography,
    PostcodeVerification,
    VailWilliamsCandidate,
    VailWilliamsDiscovery,
    VailWilliamsListing,
    VailWilliamsSearch,
    VailWilliamsSearchPage,
    WordPressProperty,
)
from ppr_scraper.sources.vailwilliams.parsing import (
    VailWilliamsPageParseError,
    normalize_listing_id,
    parse_detail_page,
    parse_postcode_bulk,
    parse_search_page,
    parse_wordpress_batch,
    parse_wordpress_property,
)

logger = logging.getLogger(__name__)

PageFetcher = Callable[..., Awaitable[Any]]
Sleeper = Callable[[float], Awaitable[Any]]
_MISSING_STATUSES = frozenset({404, 410})


class _TransientFailure(Exception):
    """A transport or response failure that another attempt may recover from."""


class VailWilliamsClient:
    """Resolve, download, and validate one Vail Williams property."""

    def __init__(
        self,
        fetch_page: PageFetcher | None = None,
        sleep: Sleeper | None = None,
        post_page: PageFetcher | None = None,
    ) -> None:
        self._fetch_page = fetch_page or AsyncFetcher.get
        self._post_page = post_page or fetch_page or AsyncFetcher.post
        self._sleep = sleep or asyncio.sleep
        self._request_start_lock = asyncio.Lock()

    async def discover_candidates(self) -> VailWilliamsDiscovery:
        """Search every location sequentially and keep first-seen identities.

        An isolated location or page failure keeps the candidates that
        successful work already found and reports incomplete discovery. Only a
        total discovery outage is an upstream failure, because an empty
        catalogue and an unreachable one must not look the same.
        """
        candidates_by_id: dict[str, VailWilliamsCandidate] = {}
        appearances = 0
        successful_locations = 0
        source_complete = True

        for search in config.SEARCHES:
            try:
                candidates, location_complete = await self._search_location(search)
            except SourceUpstreamError:
                logger.warning(
                    "Vail Williams location discovery failed [location=%s]",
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
                "Vail Williams discovery unavailable "
                "[locations=%d successful=0 appearances=0 candidates=0 complete=False]",
                len(config.SEARCHES),
            )
            raise SourceUpstreamError("Every configured Vail Williams location failed")

        return VailWilliamsDiscovery(
            candidates=list(candidates_by_id.values()),
            appearances=appearances,
            source_complete=source_complete,
        )

    async def fetch_listing(self, listing_id: str) -> VailWilliamsListing:
        """Resolve one numeric WordPress identity and fetch its public page."""
        try:
            requested_id = normalize_listing_id(listing_id)
        except ValueError as error:
            raise SourceListingNotFoundError(str(error)) from error

        wordpress_page = await self._download(
            config.wordpress_property_url(requested_id),
            missing_is_not_found=True,
        )
        try:
            metadata = parse_wordpress_property(wordpress_page, requested_id)
        except VailWilliamsPageParseError as error:
            raise SourceUpstreamError(
                "Vail Williams WordPress response could not be parsed"
            ) from error

        detail_page = await self._download(
            metadata.listing_url,
            missing_is_not_found=True,
        )
        try:
            detail = parse_detail_page(detail_page, requested_id)
        except Exception as error:
            raise SourceUpstreamError(
                "Vail Williams detail response could not be parsed"
            ) from error

        local_authority, region = await self._lookup_geography(detail.postcode)
        return VailWilliamsListing(metadata, detail, local_authority, region)

    async def fetch_candidate(
        self, candidate: VailWilliamsCandidate
    ) -> VailWilliamsListing:
        """Fetch and validate one detail found through full discovery."""
        detail_page = await self._download(
            candidate.listing_url,
            missing_is_not_found=True,
        )
        try:
            detail = parse_detail_page(detail_page, candidate.listing_id)
        except Exception as error:
            raise SourceUpstreamError(
                "Vail Williams detail response could not be parsed"
            ) from error
        metadata = WordPressProperty(
            listing_id=candidate.listing_id,
            listing_url=candidate.listing_url,
            listed_at=None,
            source_updated_at=None,
            property_types=(),
        )
        return VailWilliamsListing(metadata, detail, None, None)

    async def fetch_wordpress_metadata(
        self, listing_ids: list[str]
    ) -> dict[str, WordPressProperty]:
        """Fetch optional property metadata in supported WordPress batches."""
        metadata: dict[str, WordPressProperty] = {}
        for batch in _batches(listing_ids, config.WORDPRESS_BATCH_SIZE):
            response = await self._download(config.wordpress_batch_url(batch))
            try:
                metadata.update(parse_wordpress_batch(response, batch))
            except VailWilliamsPageParseError as error:
                raise SourceUpstreamError(
                    "Vail Williams WordPress batch could not be parsed"
                ) from error
        return metadata

    async def verify_postcodes(self, postcodes: list[str]) -> PostcodeVerification:
        """Verify distinct postcodes using supported bulk request sizes.

        One failed batch only withholds the postcodes it carried. The caller
        decides whether that is a partial snapshot or a total outage.
        """
        geography: dict[str, PostcodeGeography | None] = {}
        verified_batches = 0

        for batch in _batches(postcodes, config.POSTCODE_BATCH_SIZE):
            try:
                geography.update(await self._verify_postcode_batch(batch))
            except SourceUpstreamError:
                logger.warning(
                    "Vail Williams postcode verification batch failed [postcodes=%d]",
                    len(batch),
                )
                continue
            verified_batches += 1

        return PostcodeVerification(
            geography=geography,
            verified_batches=verified_batches,
        )

    async def _verify_postcode_batch(
        self, batch: list[str]
    ) -> dict[str, PostcodeGeography | None]:
        response = await self._download(
            config.POSTCODE_LOOKUP_URL,
            json_body={"postcodes": batch},
        )
        try:
            return parse_postcode_bulk(response, batch)
        except VailWilliamsPageParseError as error:
            raise SourceUpstreamError(
                "Vail Williams postcode batch could not be parsed"
            ) from error

    async def _search_location(
        self, search: VailWilliamsSearch
    ) -> tuple[list[VailWilliamsCandidate], bool]:
        """Page one location, keeping candidates found before any page failed."""
        candidates: list[VailWilliamsCandidate] = []
        first_page = await self._search_page(search, 1)
        candidates.extend(first_page.candidates)

        for page_number in range(2, first_page.last_page + 1):
            try:
                page = await self._search_page(search, page_number)
            except SourceUpstreamError:
                logger.warning(
                    "Vail Williams search page failed "
                    "[location=%s page=%d collected=%d]",
                    search.name,
                    page_number,
                    len(candidates),
                )
                return candidates, False
            if page.last_page != first_page.last_page:
                logger.warning(
                    "Vail Williams search paging changed during discovery "
                    "[location=%s page=%d]",
                    search.name,
                    page_number,
                )
                return candidates, False
            candidates.extend(page.candidates)
        return candidates, True

    async def _search_page(
        self, search: VailWilliamsSearch, page_number: int
    ) -> VailWilliamsSearchPage:
        response = await self._download(config.search_page_url(search, page_number))
        try:
            return parse_search_page(response, search, page_number)
        except VailWilliamsPageParseError as error:
            raise SourceUpstreamError(
                "Vail Williams search page could not be parsed"
            ) from error

    async def _lookup_geography(
        self, postcode: str | None
    ) -> tuple[str | None, str | None]:
        if postcode is None:
            return None, None
        try:
            response = await self._download(config.postcode_lookup_url(postcode))
            payload = _response_json(response)
            result = payload.get("result") if isinstance(payload, dict) else None
            if not isinstance(result, dict):
                return None, None
            return _nonempty_text(result.get("admin_district")), _nonempty_text(
                result.get("region")
            )
        except Exception:
            logger.debug(
                "Vail Williams postcode enrichment failed [postcode=%s]", postcode
            )
            return None, None

    async def _download(
        self,
        url: str,
        *,
        missing_is_not_found: bool = False,
        json_body: dict[str, Any] | None = None,
    ) -> Any:
        attempt = 1
        while True:
            await self._wait_before_attempt(attempt)
            try:
                return await self._request_once(
                    url,
                    missing_is_not_found=missing_is_not_found,
                    json_body=json_body,
                )
            except _TransientFailure as failure:
                if attempt >= config.MAX_REQUEST_ATTEMPTS:
                    logger.warning(
                        "Vail Williams request failed on every attempt "
                        "[url=%s attempts=%d]",
                        url,
                        attempt,
                    )
                    raise SourceUpstreamError(
                        "Vail Williams request failed after retries"
                    ) from failure
                logger.info(
                    "Vail Williams request will be retried [url=%s attempt=%d/%d]",
                    url,
                    attempt,
                    config.MAX_REQUEST_ATTEMPTS,
                )
                attempt += 1

    async def _wait_before_attempt(self, attempt: int) -> None:
        wait = (
            config.REQUEST_DELAY_SECONDS
            if attempt == 1
            else config.retry_backoff_seconds(attempt - 1)
        )
        async with self._request_start_lock:
            await self._sleep(wait)

    async def _request_once(
        self,
        url: str,
        *,
        missing_is_not_found: bool,
        json_body: dict[str, Any] | None,
    ) -> Any:
        try:
            request = self._post_page if json_body is not None else self._fetch_page
            options: dict[str, Any] = {
                "impersonate": "chrome",
                "stealthy_headers": True,
                "timeout": config.FETCH_TIMEOUT_SECONDS,
            }
            if json_body is not None:
                options["json"] = json_body
            response = await request(url, **options)
        except Exception as error:
            raise _TransientFailure("Vail Williams request failed") from error

        status = getattr(response, "status", None)
        if status in _MISSING_STATUSES:
            if missing_is_not_found:
                raise SourceListingNotFoundError("Vail Williams listing was not found")
            raise SourceUpstreamError("Vail Williams enrichment was not found")
        if status == 429 or (isinstance(status, int) and 500 <= status < 600):
            raise _TransientFailure("Vail Williams returned a temporary failure")
        if not isinstance(status, int) or not 200 <= status < 300:
            raise SourceUpstreamError("Vail Williams returned an unsuccessful response")
        return response


def _response_json(page: Any) -> Any:
    json_method = getattr(page, "json", None)
    if callable(json_method):
        return json_method()
    body = getattr(page, "body", None)
    if isinstance(body, bytes):
        return json.loads(body.decode("utf-8"))
    if isinstance(body, str):
        return json.loads(body)
    text = getattr(page, "text", "")
    if callable(text):
        text = text()
    return json.loads(text)


def _nonempty_text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _batches(values: list[str], size: int) -> list[list[str]]:
    return [values[index : index + size] for index in range(0, len(values), size)]
