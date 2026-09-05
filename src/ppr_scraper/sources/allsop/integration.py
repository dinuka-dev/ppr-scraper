"""Public integration operations for the Allsop source."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from ppr_scraper.contracts import CanonicalListing
from ppr_scraper.sources.allsop.client import AllsopClient
from ppr_scraper.sources.allsop.mapping import map_catalogue_listing, map_listing
from ppr_scraper.sources.allsop.models import LotCandidate
from ppr_scraper.sources.errors import SourceListingNotFoundError, SourceUpstreamError
from ppr_scraper.sources.types import SourceRunResult

__all__ = ["fetch_listing", "scrape_all"]

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class _DetailOutcome:
    """What the attempted lot detail requests produced.

    ``filtered`` and ``removed`` are ordinary run events; only ``failed``
    counts as upstream trouble that the snapshot must disclose.
    """

    listings: list[CanonicalListing] = field(default_factory=list)
    filtered: int = 0
    removed: int = 0
    failed: int = 0


async def scrape_all(client: AllsopClient | None = None) -> SourceRunResult:
    """Return one complete configured Allsop scrape as canonical listings.

    Search scopes and lot details are requested one at a time. Isolated
    failures keep the rest of the run: a failed search scope or lot detail
    leaves the other results usable and makes the snapshot incomplete. Only
    genuine failures do that, so intentional filtering, ineligible lots, an
    empty catalogue, and lots removed between discovery and their detail
    request all leave the snapshot complete.

    Raises:
        SourceUpstreamError: Allsop cannot be accessed or interpreted.
    """
    allsop = client or AllsopClient()
    candidates, discovery_complete = await allsop.search_candidates()
    logger.info(
        "Allsop discovery completed [candidates=%d complete=%s]",
        len(candidates),
        discovery_complete,
    )

    outcome = await _fetch_eligible_listings(allsop, candidates)
    # Nothing was learned about any discovered lot, so the run is an outage
    # rather than an empty catalogue.
    if candidates and outcome.failed == len(candidates):
        raise SourceUpstreamError("Every Allsop lot detail request failed")

    listings = sorted(outcome.listings, key=lambda listing: listing.price or 0)

    logger.info(
        "Allsop scrape completed "
        "[candidates=%d usable=%d filtered=%d removed=%d failed=%d]",
        len(candidates),
        len(listings),
        outcome.filtered,
        outcome.removed,
        outcome.failed,
    )
    return SourceRunResult(
        listings=listings,
        source_complete=discovery_complete and outcome.failed == 0,
    )


async def fetch_listing(
    listing_id: str,
    client: AllsopClient | None = None,
) -> CanonicalListing:
    """Fetch one stable Allsop UUID without catalogue filtering or submission."""
    lot = await (client or AllsopClient()).fetch_listing(listing_id)
    return map_listing(lot)


async def _fetch_eligible_listings(
    client: AllsopClient,
    candidates: list[LotCandidate],
) -> _DetailOutcome:
    """Fetch every candidate and record what each attempt produced."""
    outcome = _DetailOutcome()

    for candidate in candidates:
        try:
            lot = await client.fetch_listing(candidate.listing_id)
        except SourceListingNotFoundError:
            logger.info(
                "Allsop lot was removed during the run [lot=%s]",
                candidate.listing_id,
            )
            outcome.removed += 1
            continue
        except SourceUpstreamError:
            logger.warning(
                "Allsop lot detail failed [lot=%s scope=%s]",
                candidate.listing_id,
                candidate.scope,
                exc_info=True,
            )
            outcome.failed += 1
            continue

        if (listing := map_catalogue_listing(lot)) is None:
            outcome.filtered += 1
        else:
            outcome.listings.append(listing)

    return outcome
