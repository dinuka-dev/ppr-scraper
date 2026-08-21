"""Public integration operations for the Rightmove source."""

from __future__ import annotations

import asyncio
import logging

from ppr_scraper.contracts import CanonicalListing
from ppr_scraper.sources.errors import SourceUpstreamError
from ppr_scraper.sources.rightmove import config
from ppr_scraper.sources.rightmove.client import RightmoveClient
from ppr_scraper.sources.rightmove.mapping import is_sector_candidate, map_listing
from ppr_scraper.sources.rightmove.models import ListingCandidate
from ppr_scraper.sources.types import SourceRunResult

__all__ = ["fetch_listing", "scrape_all"]

logger = logging.getLogger(__name__)


async def scrape_all() -> SourceRunResult:
    """Run the complete configured Rightmove scrape.

    Discovery failures are handled per location by ``RightmoveClient``.  Detail
    pages are fetched with bounded concurrency, and one bad listing does not
    discard other usable listings.

    Raises:
        SourceUpstreamError: Rightmove cannot be accessed or interpreted.
    """
    client = RightmoveClient()
    discovered, discovery_complete = await client.discover_candidates()
    candidates = [
        candidate for candidate in discovered if is_sector_candidate(candidate.summary)
    ]

    logger.info(
        "Rightmove discovery completed [discovered=%d sector_candidates=%d]",
        len(discovered),
        len(candidates),
    )

    semaphore = asyncio.Semaphore(config.MAX_CONCURRENT_DETAIL_REQUESTS)
    tasks = [
        _scrape_candidate(client, candidate, semaphore) for candidate in candidates
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    listings: list[CanonicalListing] = []
    failures: list[Exception] = []
    successful_fetches = 0

    for result in results:
        if isinstance(result, asyncio.CancelledError):
            raise result
        if isinstance(result, Exception):
            failures.append(result)
            continue

        successful_fetches += 1
        if result is not None:
            listings.append(result)

    if failures:
        logger.warning(
            "Rightmove detail pages had individual failures [failed=%d attempted=%d]",
            len(failures),
            len(candidates),
        )
        for error in failures:
            logger.debug(
                "Individual Rightmove listing failed",
                exc_info=(type(error), error, error.__traceback__),
            )

    if candidates and successful_fetches == 0:
        raise SourceUpstreamError("Every Rightmove detail request failed")

    listings.sort(key=lambda listing: listing.price or 0)

    logger.info(
        "Rightmove scrape completed [usable=%d filtered_or_failed=%d]",
        len(listings),
        len(candidates) - len(listings),
    )
    return SourceRunResult(
        listings=listings,
        source_complete=discovery_complete and not failures,
    )


async def fetch_listing(listing_id: str) -> CanonicalListing:
    """Fetch one stable Rightmove listing ID without full-run filtering.

    An otherwise available listing that lacks an address or square-foot size is
    returned with ``status='unknown'`` so inspection remains useful while still
    satisfying the canonical contract.

    Raises:
        SourceListingNotFoundError: Rightmove has no listing with ``listing_id``.
        SourceUpstreamError: Rightmove cannot be accessed or interpreted.
    """
    client = RightmoveClient()
    fetched = await client.fetch_listing(listing_id)
    listing = map_listing(fetched, require_full_run_match=False)
    if listing is None:
        raise SourceUpstreamError("Rightmove listing could not be mapped")
    return listing


async def _scrape_candidate(
    client: RightmoveClient,
    candidate: ListingCandidate,
    semaphore: asyncio.Semaphore,
) -> CanonicalListing | None:
    """Fetch and map one candidate while holding one concurrency slot."""
    async with semaphore:
        fetched = await client.fetch_listing(candidate.listing_id)
        return map_listing(
            fetched,
            candidate=candidate,
            require_full_run_match=True,
        )
