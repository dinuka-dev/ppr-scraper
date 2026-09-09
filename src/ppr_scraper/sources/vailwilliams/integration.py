"""Public integration operations for Vail Williams."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import Enum, auto

from ppr_scraper.contracts import CanonicalListing
from ppr_scraper.sources.errors import SourceListingNotFoundError, SourceUpstreamError
from ppr_scraper.sources.types import SourceRunResult
from ppr_scraper.sources.vailwilliams import config
from ppr_scraper.sources.vailwilliams.client import VailWilliamsClient
from ppr_scraper.sources.vailwilliams.mapping import (
    is_catalogue_candidate,
    map_catalogue_listing,
    map_listing,
    matched_geography,
)
from ppr_scraper.sources.vailwilliams.models import (
    VailWilliamsCandidate,
    VailWilliamsListing,
)

__all__ = ["fetch_listing", "scrape_all"]

logger = logging.getLogger(__name__)


class _DetailState(Enum):
    """The three semantically distinct outcomes of one detail request."""

    FETCHED = auto()
    REMOVED = auto()
    FAILED = auto()


@dataclass(frozen=True, slots=True)
class _DetailResult:
    state: _DetailState
    listing: VailWilliamsListing | None = None


@dataclass(slots=True)
class _DetailOutcome:
    """Detail results, where only genuine failures affect completeness."""

    listings: list[VailWilliamsListing] = field(default_factory=list)
    removed: int = 0
    failed: int = 0


@dataclass(slots=True)
class _GeographyOutcome:
    """Verified listings, intentional rejections, and membership failures."""

    listings: list[CanonicalListing] = field(default_factory=list)
    filtered: int = 0
    unverified: int = 0
    failed: int = 0


async def scrape_all(client: VailWilliamsClient | None = None) -> SourceRunResult:
    """Return one complete configured Vail Williams scrape as canonical listings.

    Configured searches run in order, detail work is bounded, and postcode
    evidence decides geographic membership rather than the broad map rectangle.

    Isolated discovery, detail, and postcode failures keep the listings that
    succeeded and report ``source_complete=False``. Intentional market filters
    and candidates removed mid-run are ordinary catalogue outcomes and leave an
    otherwise complete snapshot complete.

    Raises:
        SourceUpstreamError: Vail Williams cannot be accessed or interpreted.
    """
    vail_williams = client or VailWilliamsClient()
    discovery = await vail_williams.discover_candidates()
    logger.info(
        "Vail Williams discovery completed [appearances=%d candidates=%d complete=%s]",
        discovery.appearances,
        len(discovery.candidates),
        discovery.source_complete,
    )

    details = await _fetch_details(vail_williams, discovery.candidates)
    enriched = await _enrich_wordpress(vail_williams, details.listings)

    observed_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    eligible, filtered, mapping_failures = _select_catalogue_candidates(
        enriched,
        observed_at,
    )
    failed = details.failed + mapping_failures
    if discovery.candidates and failed == len(discovery.candidates):
        raise SourceUpstreamError("Every Vail Williams listing detail request failed")

    geography = await _verify_geography(vail_williams, eligible, observed_at)
    listings = geography.listings
    listings.sort(
        key=lambda listing: (listing.price or 0, int(listing.source_listing_id))
    )

    failed += geography.failed
    source_complete = (
        discovery.source_complete and failed == 0 and geography.unverified == 0
    )
    logger.info(
        "Vail Williams scrape completed "
        "[appearances=%d candidates=%d discovery_complete=%s fetched=%d "
        "removed=%d failed=%d filtered=%d unverified=%d usable=%d "
        "source_complete=%s]",
        discovery.appearances,
        len(discovery.candidates),
        discovery.source_complete,
        len(details.listings),
        details.removed,
        failed,
        filtered + geography.filtered,
        geography.unverified,
        len(listings),
        source_complete,
    )
    return SourceRunResult(listings, source_complete)


async def fetch_listing(
    listing_id: str,
    client: VailWilliamsClient | None = None,
) -> CanonicalListing:
    """Return one canonical listing for a stable Vail Williams listing ID.

    This operation is fetch-only. Shared service code decides how failures map
    to HTTP and must not submit the returned listing to PPR.

    Raises:
        SourceListingNotFoundError: No Vail Williams listing has ``listing_id``.
        SourceUpstreamError: Vail Williams cannot be accessed or interpreted.
    """
    fetched = await (client or VailWilliamsClient()).fetch_listing(listing_id)
    return map_listing(fetched)


async def _fetch_details(
    client: VailWilliamsClient,
    candidates: list[VailWilliamsCandidate],
) -> _DetailOutcome:
    if not candidates:
        return _DetailOutcome()

    semaphore = asyncio.Semaphore(config.MAX_CONCURRENT_DETAIL_REQUESTS)

    async def fetch(candidate: VailWilliamsCandidate) -> _DetailResult:
        try:
            async with semaphore:
                listing = await client.fetch_candidate(candidate)
        except SourceListingNotFoundError:
            logger.info(
                "Vail Williams listing was removed during the run [listing=%s]",
                candidate.listing_id,
            )
            return _DetailResult(_DetailState.REMOVED)
        except SourceUpstreamError:
            logger.warning(
                "Vail Williams listing detail failed [listing=%s location=%s]",
                candidate.listing_id,
                candidate.source_location,
            )
            return _DetailResult(_DetailState.FAILED)
        return _DetailResult(_DetailState.FETCHED, listing)

    results = await asyncio.gather(*(fetch(candidate) for candidate in candidates))
    outcome = _DetailOutcome()
    for result in results:
        if result.state is _DetailState.REMOVED:
            outcome.removed += 1
        elif result.state is _DetailState.FAILED:
            outcome.failed += 1
        elif result.listing is not None:
            outcome.listings.append(result.listing)
    return outcome


def _select_catalogue_candidates(
    fetched_listings: list[VailWilliamsListing],
    observed_at: str,
) -> tuple[list[VailWilliamsListing], int, int]:
    """Split fetched listings into eligible, intentionally filtered, and failed."""
    eligible: list[VailWilliamsListing] = []
    filtered = 0
    mapping_failures = 0
    for fetched in fetched_listings:
        try:
            candidate = map_listing(fetched, observed_at=observed_at)
        # Upstream field shapes are loose; one malformed record must not discard
        # its valid siblings. Cancellation stays outside Exception.
        except Exception:
            mapping_failures += 1
            logger.warning(
                "Vail Williams listing could not be mapped [listing=%s]",
                fetched.metadata.listing_id,
            )
            continue
        if is_catalogue_candidate(candidate):
            eligible.append(fetched)
        else:
            filtered += 1
    return eligible, filtered, mapping_failures


async def _verify_geography(
    client: VailWilliamsClient,
    eligible: list[VailWilliamsListing],
    observed_at: str,
) -> _GeographyOutcome:
    outcome = _GeographyOutcome()
    postcodes = list(
        dict.fromkeys(
            fetched.detail.postcode
            for fetched in eligible
            if fetched.detail.postcode is not None
        )
    )
    if not postcodes:
        return outcome

    verification = await client.verify_postcodes(postcodes)
    # Properties needing verification exist, so an unverified empty result would
    # look like an honestly empty catalogue. Fail the run instead.
    if verification.verified_batches == 0:
        raise SourceUpstreamError("Vail Williams postcode verification was unavailable")

    for fetched in eligible:
        postcode = fetched.detail.postcode
        # Only a successful batch answers a postcode, so an absent one is an
        # upstream membership failure rather than a deterministic rejection.
        if postcode not in verification.geography:
            outcome.unverified += 1
            logger.warning(
                "Vail Williams listing geography could not be verified [listing=%s]",
                fetched.metadata.listing_id,
            )
            continue
        matched = matched_geography(verification.geography.get(postcode))
        if matched is None:
            outcome.filtered += 1
            continue
        local_authority, region = matched
        with_geography = replace(
            fetched,
            local_authority=local_authority,
            region=region,
        )
        try:
            listing = map_catalogue_listing(with_geography, observed_at=observed_at)
        # Verified geography is the only new input here, so a failure is a
        # genuine mapping fault rather than an intentional market rejection.
        except Exception:
            outcome.failed += 1
            logger.warning(
                "Vail Williams verified listing could not be mapped [listing=%s]",
                fetched.metadata.listing_id,
            )
            continue
        if listing is None:  # pragma: no cover - guarded by pre-filtering
            outcome.filtered += 1
        else:
            outcome.listings.append(listing)
    return outcome


async def _enrich_wordpress(
    client: VailWilliamsClient,
    listings: list[VailWilliamsListing],
) -> list[VailWilliamsListing]:
    """Add optional publication metadata without risking usable listings."""
    if not listings:
        return []
    listing_ids = [listing.metadata.listing_id for listing in listings]
    try:
        metadata_by_id = await client.fetch_wordpress_metadata(listing_ids)
    except SourceUpstreamError:
        logger.warning(
            "Vail Williams WordPress enrichment failed [listings=%d]",
            len(listings),
        )
        return listings

    enriched: list[VailWilliamsListing] = []
    for listing in listings:
        optional = metadata_by_id.get(listing.metadata.listing_id)
        if optional is None:
            enriched.append(listing)
            continue
        metadata = replace(
            listing.metadata,
            listed_at=optional.listed_at,
            source_updated_at=optional.source_updated_at,
            property_types=optional.property_types,
        )
        enriched.append(replace(listing, metadata=metadata))
    return enriched
