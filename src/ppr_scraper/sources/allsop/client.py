"""Asynchronous network access for Allsop lot details."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from scrapling.fetchers import AsyncFetcher

from ppr_scraper.sources.allsop import config
from ppr_scraper.sources.allsop.models import AllsopLot, LotCandidate
from ppr_scraper.sources.allsop.parsing import (
    normalize_listing_id,
    parse_lot_response,
    parse_search_response,
)
from ppr_scraper.sources.errors import SourceListingNotFoundError, SourceUpstreamError

logger = logging.getLogger(__name__)

PageFetcher = Callable[..., Awaitable[Any]]
Sleeper = Callable[[float], Awaitable[Any]]

# Allsop answers with these when a lot has been taken down.
_MISSING_LISTING_STATUSES = frozenset({404, 410})


class _TransientFailure(Exception):
    """An access failure that another attempt may recover from."""


class AllsopClient:
    """Download and validate Allsop lot detail responses.

    Requests are sent one at a time, each preceded by an asynchronous wait, so
    that pacing stays conservative toward the public site without blocking the
    application event loop.
    """

    def __init__(
        self,
        fetch_page: PageFetcher | None = None,
        sleep: Sleeper | None = None,
    ) -> None:
        self._fetch_page = fetch_page or AsyncFetcher.get
        self._sleep = sleep or asyncio.sleep

    async def search_candidates(self) -> tuple[list[LotCandidate], bool]:
        """Search every configured scope and keep each lot's first sighting.

        A failing scope is logged and does not discard lots found by the other
        scopes. The boolean reports whether every scope succeeded. If every
        scope fails, the source is inaccessible rather than empty.
        """
        candidates: dict[str, LotCandidate] = {}
        successful_scopes = 0

        for scope in config.SEARCH_SCOPES:
            scope_name = str(scope["name"])
            try:
                listing_ids, pages = await self._collect_scope_lot_ids(scope["region"])
            except SourceUpstreamError:
                logger.warning(
                    "Allsop search scope failed [scope=%s]", scope_name, exc_info=True
                )
                continue

            successful_scopes += 1
            for listing_id in listing_ids:
                candidates.setdefault(listing_id, LotCandidate(listing_id, scope_name))
            logger.info(
                "Allsop search scope completed [scope=%s pages=%d found=%d known=%d]",
                scope_name,
                pages,
                len(listing_ids),
                len(candidates),
            )

        if successful_scopes == 0:
            raise SourceUpstreamError("Every configured Allsop search scope failed")

        return list(candidates.values()), successful_scopes == len(config.SEARCH_SCOPES)

    async def _collect_scope_lot_ids(
        self,
        region: str | None,
    ) -> tuple[list[str], int]:
        """Page through one search scope until its advertised total is collected.

        Truncated pagination must stay visible, so a page that adds nothing new
        and an empty page arriving before the advertised total are both upstream
        failures rather than a short but seemingly complete result. Requiring
        every page to make progress also bounds the loop. Repeated lots are kept
        once, in the order they were first seen. The page count is returned so
        that discovery progress stays visible in the logs.
        """
        listing_ids: list[str] = []
        seen: set[str] = set()
        collected = 0
        page = 1

        while True:
            page_ids, total = await self._search_page(region, page)
            if page_ids and seen.issuperset(page_ids):
                raise SourceUpstreamError("Allsop search repeated a page of results")

            collected += len(page_ids)
            for listing_id in page_ids:
                if listing_id not in seen:
                    seen.add(listing_id)
                    listing_ids.append(listing_id)

            if collected >= total:
                return listing_ids, page
            if not page_ids:
                raise SourceUpstreamError(
                    "Allsop search ended before its advertised total"
                )
            page += 1

    async def _search_page(
        self,
        region: str | None,
        page: int,
    ) -> tuple[list[str], int]:
        """Download and validate one search page."""
        url = config.search_url(region, page)
        try:
            response = await self._download(url)
        except SourceListingNotFoundError as error:
            raise SourceUpstreamError("Allsop search page was not available") from error

        try:
            return parse_search_response(_response_json(response))
        except Exception as error:
            raise SourceUpstreamError(
                "Allsop search response could not be parsed"
            ) from error

    async def fetch_listing(self, listing_id: str) -> AllsopLot:
        """Fetch one lot directly through its stable UUID endpoint."""
        try:
            requested_id = normalize_listing_id(listing_id)
        except ValueError as error:
            raise SourceListingNotFoundError(str(error)) from error

        response = await self._download(config.lot_version_url(requested_id))
        try:
            payload = _response_json(response)
            return parse_lot_response(payload, requested_id)
        except Exception as error:
            raise SourceUpstreamError(
                "Allsop lot detail response could not be parsed"
            ) from error

    async def _download(self, url: str) -> Any:
        """Send one paced request, retrying brief upstream trouble."""
        attempt = 1
        while True:
            await self._wait_before_attempt(attempt)
            try:
                return await self._request_once(url)
            except _TransientFailure as failure:
                if attempt >= config.MAX_REQUEST_ATTEMPTS:
                    logger.warning(
                        "Allsop request failed on every attempt "
                        "[url=%s attempts=%d reason=%s]",
                        url,
                        attempt,
                        failure,
                    )
                    raise SourceUpstreamError(str(failure)) from failure
                logger.info(
                    "Allsop request will be retried [url=%s attempt=%d/%d reason=%s]",
                    url,
                    attempt,
                    config.MAX_REQUEST_ATTEMPTS,
                    failure,
                )
                attempt += 1

    async def _wait_before_attempt(self, attempt: int) -> None:
        """Pace the first attempt politely and back off before each retry."""
        if attempt == 1:
            await self._sleep(config.REQUEST_DELAY_SECONDS)
        else:
            await self._sleep(config.retry_backoff_seconds(attempt - 1))

    async def _request_once(self, url: str) -> Any:
        try:
            response = await self._fetch_page(
                url,
                impersonate="chrome",
                stealthy_headers=True,
                timeout=config.FETCH_TIMEOUT_SECONDS,
            )
        except Exception as error:
            # Timeouts and connection failures both arrive as transport errors.
            raise _TransientFailure("Allsop request failed") from error

        status = getattr(response, "status", None)
        if status in _MISSING_LISTING_STATUSES:
            raise SourceListingNotFoundError("Allsop listing was not found")
        if _is_retryable_status(status):
            raise _TransientFailure("Allsop returned an unsuccessful response")
        if not isinstance(status, int) or not 200 <= status < 300:
            raise SourceUpstreamError("Allsop returned an unsuccessful response")
        return response


def _is_retryable_status(status: Any) -> bool:
    """Return whether a rate limit or server fault may clear on another attempt."""
    if not isinstance(status, int):
        return False
    return status == 429 or 500 <= status < 600


def _response_json(response: Any) -> Any:
    json_method = getattr(response, "json", None)
    if callable(json_method):
        return json_method()

    body = getattr(response, "body", None)
    if isinstance(body, bytes):
        return json.loads(body.decode("utf-8"))
    if isinstance(body, str):
        return json.loads(body)
    raise ValueError("Allsop response carried no JSON body")
