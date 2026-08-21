"""Public integration operations for the LSH source."""

from __future__ import annotations

import asyncio
import logging

from ppr_scraper.contracts import CanonicalListing
from ppr_scraper.sources.errors import SourceUpstreamError
from ppr_scraper.sources.lsh import config
from ppr_scraper.sources.lsh.client import LshClient
from ppr_scraper.sources.lsh.mapping import map_listing
from ppr_scraper.sources.lsh.models import ListingCandidate
from ppr_scraper.sources.types import SourceRunResult

__all__ = ["fetch_listing", "scrape_all"]

logger = logging.getLogger(__name__)


async def scrape_all(client: LshClient | None = None) -> SourceRunResult:
    """Return one complete configured LSH scrape as canonical listings.

    Discovery failures are handled per location.  Detail pages are fetched with
    bounded concurrency, and one bad listing does not discard the rest of the
    run.  Sitemap enrichment is best effort: without it listings simply carry no
    source-updated timestamp.

    Raises:
        SourceUpstreamError: LSH cannot be accessed or interpreted.
    """
    lsh = client or LshClient()
    candidates, discovery_complete = await lsh.search_candidates()
    updated_at_by_id = await _load_sitemap_timestamps(lsh)

    logger.info(
        "LSH discovery completed [candidates=%d sitemap_entries=%d]",
        len(candidates),
        len(updated_at_by_id),
    )

    semaphore = asyncio.Semaphore(config.DETAIL_FETCH_CONCURRENCY)
    results = await asyncio.gather(
        *(
            _scrape_candidate(
                lsh,
                candidate,
                updated_at_by_id.get(candidate.listing_id),
                semaphore,
            )
            for candidate in candidates
        ),
        return_exceptions=True,
    )

    listings: list[CanonicalListing] = []
    failures: list[Exception] = []
    successful_fetches = 0

    for result in results:
        if isinstance(result, BaseException):
            # Cancellation is not a listing failing; it ends the run.
            if not isinstance(result, Exception):
                raise result
            failures.append(result)
            continue

        successful_fetches += 1
        if result is not None:
            listings.append(result)

    if failures:
        logger.warning(
            "LSH detail pages had individual failures [failed=%d attempted=%d]",
            len(failures),
            len(candidates),
        )
        for error in failures:
            logger.debug(
                "Individual LSH listing failed",
                exc_info=(type(error), error, error.__traceback__),
            )

    if candidates and successful_fetches == 0:
        raise SourceUpstreamError("Every LSH detail request failed")

    listings.sort(key=lambda listing: listing.price or 0)

    logger.info(
        "LSH scrape completed [usable=%d filtered_or_failed=%d]",
        len(listings),
        len(candidates) - len(listings),
    )
    return SourceRunResult(
        listings=listings,
        source_complete=discovery_complete and not failures,
    )


async def fetch_listing(
    listing_id: str,
    client: LshClient | None = None,
) -> CanonicalListing:
    """Return one canonical listing for a stable LSH listing ID.

    This operation is fetch-only. Shared service code decides how failures map
    to HTTP and must not submit the returned listing to PPR.

    Raises:
        SourceListingNotFoundError: No LSH listing has ``listing_id``.
        SourceUpstreamError: LSH cannot be accessed or interpreted.
    """
    fetched = await (client or LshClient()).fetch_listing(listing_id)
    listing = map_listing(fetched)
    if listing is None:
        raise SourceUpstreamError("LSH listing could not be mapped")
    return listing


async def _load_sitemap_timestamps(client: LshClient) -> dict[str, str | None]:
    """Load the sitemap once, tolerating a failure as missing timestamps."""
    try:
        return await client.load_sitemap()
    except SourceUpstreamError:
        logger.warning("LSH sitemap was unavailable for this run", exc_info=True)
        return {}


async def _scrape_candidate(
    client: LshClient,
    candidate: ListingCandidate,
    source_updated_at: str | None,
    semaphore: asyncio.Semaphore,
) -> CanonicalListing | None:
    """Fetch and map one candidate while holding one concurrency slot."""
    async with semaphore:
        fetched = await client.fetch_candidate(candidate, source_updated_at)
        if fetched is None:
            return None
        return map_listing(
            fetched,
            candidate=candidate,
            require_full_run_match=True,
        )
