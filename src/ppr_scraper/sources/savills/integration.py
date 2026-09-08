"""Public integration operations for Savills."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum, auto

from ppr_scraper.contracts import CanonicalListing
from ppr_scraper.sources.errors import SourceListingNotFoundError, SourceUpstreamError
from ppr_scraper.sources.savills import config
from ppr_scraper.sources.savills.client import SavillsClient
from ppr_scraper.sources.savills.mapping import map_catalogue_listing, map_listing
from ppr_scraper.sources.savills.models import SavillsCandidate, SavillsListing
from ppr_scraper.sources.types import SourceRunResult

__all__ = ["fetch_listing", "scrape_all"]

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class _DetailOutcome:
    """Aggregate catalogue outcomes; only failures affect completeness."""

    listings: list[CanonicalListing] = field(default_factory=list)
    filtered: int = 0
    removed: int = 0
    failed: int = 0


class _DetailState(Enum):
    """The four semantically distinct outcomes for a discovered candidate."""

    USABLE = auto()
    FILTERED = auto()
    REMOVED = auto()
    FAILED = auto()


@dataclass(frozen=True, slots=True)
class _CandidateOutcome:
    state: _DetailState
    listing: CanonicalListing | None = None


async def scrape_all(client: SavillsClient | None = None) -> SourceRunResult:
    """Return one complete configured Savills scrape as canonical listings.

    Discovery is sequential so configured location order decides which
    duplicate occurrence wins. Detail pages are fetched concurrently behind a
    fixed bound, then mapped from detail evidence using one observation time.

    Raises:
        SourceUpstreamError: Savills cannot be accessed or interpreted.
    """
    savills = client or SavillsClient()
    discovery = await savills.discover_candidates()
    logger.info(
        "Savills discovery completed [appearances=%d candidates=%d complete=%s]",
        discovery.appearances,
        len(discovery.candidates),
        discovery.source_complete,
    )

    observed_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    outcome = await _fetch_eligible_listings(
        savills,
        discovery.candidates,
        observed_at,
    )
    listings = sorted(
        outcome.listings,
        key=lambda listing: (listing.price or 0, listing.source_listing_id),
    )
    source_complete = discovery.source_complete and outcome.failed == 0
    logger.info(
        "Savills scrape completed "
        "[appearances=%d candidates=%d discovery_complete=%s usable=%d "
        "filtered=%d removed=%d failed=%d source_complete=%s]",
        discovery.appearances,
        len(discovery.candidates),
        discovery.source_complete,
        len(listings),
        outcome.filtered,
        outcome.removed,
        outcome.failed,
        source_complete,
    )
    if discovery.candidates and outcome.failed == len(discovery.candidates):
        raise SourceUpstreamError("Every Savills listing detail request failed")

    return SourceRunResult(
        listings=listings,
        source_complete=source_complete,
    )


async def fetch_listing(
    listing_id: str,
    client: SavillsClient | None = None,
) -> CanonicalListing:
    """Return one canonical listing for a stable Savills listing ID.

    This operation is fetch-only. Shared service code decides how failures map
    to HTTP and must not submit the returned listing to PPR.

    Raises:
        SourceListingNotFoundError: No Savills listing has ``listing_id``.
        SourceUpstreamError: Savills cannot be accessed or interpreted.
    """
    fetched = await (client or SavillsClient()).fetch_listing(listing_id)
    return map_listing(fetched)


async def _fetch_eligible_listings(
    client: SavillsClient,
    candidates: list[SavillsCandidate],
    observed_at: str,
) -> _DetailOutcome:
    if not candidates:
        return _DetailOutcome()

    semaphore = asyncio.Semaphore(config.MAX_CONCURRENT_DETAIL_REQUESTS)

    async def fetch(
        candidate: SavillsCandidate,
    ) -> SavillsListing | _CandidateOutcome:
        try:
            async with semaphore:
                return await client.fetch_candidate(candidate)
        except SourceListingNotFoundError:
            logger.info(
                "Savills listing was removed during the run [listing=%s]",
                candidate.listing_id,
            )
            return _CandidateOutcome(_DetailState.REMOVED)
        except SourceUpstreamError:
            logger.warning(
                "Savills listing detail failed [listing=%s location=%s]",
                candidate.listing_id,
                candidate.source_location,
            )
            return _CandidateOutcome(_DetailState.FAILED)

    async def fetch_and_map(candidate: SavillsCandidate) -> _CandidateOutcome:
        result = await fetch(candidate)
        if isinstance(result, _CandidateOutcome):
            return result
        try:
            listing = map_catalogue_listing(result, observed_at=observed_at)
        # Upstream field shapes are loose; one malformed record must not
        # discard its valid siblings. Cancellation remains outside Exception.
        except Exception:
            logger.warning(
                "Savills listing detail could not be mapped [listing=%s location=%s]",
                candidate.listing_id,
                candidate.source_location,
            )
            return _CandidateOutcome(_DetailState.FAILED)
        if listing is None:
            return _CandidateOutcome(_DetailState.FILTERED)
        return _CandidateOutcome(_DetailState.USABLE, listing)

    results = await asyncio.gather(
        *(fetch_and_map(candidate) for candidate in candidates)
    )
    outcome = _DetailOutcome()
    for result in results:
        if result.state is _DetailState.USABLE:
            if result.listing is None:  # pragma: no cover - internal invariant
                raise RuntimeError("Usable Savills detail has no canonical listing")
            outcome.listings.append(result.listing)
        elif result.state is _DetailState.FILTERED:
            outcome.filtered += 1
        elif result.state is _DetailState.REMOVED:
            outcome.removed += 1
        elif result.state is _DetailState.FAILED:
            outcome.failed += 1
    return outcome
