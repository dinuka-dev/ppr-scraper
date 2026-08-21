"""Rightmove integration seam for the user's existing scraper.

Only connect the existing scraper inside ``scrape_all`` and ``fetch_listing``.
This module deliberately contains no Rightmove request or parsing behaviour.
Source-specific clients, parsers, configuration, and models can live beside
this module as the integration grows.
"""

from ppr_scraper.contracts import CanonicalListing
from ppr_scraper.sources.errors import SourceNotIntegratedError
from ppr_scraper.sources.types import SourceRunResult

__all__ = ["fetch_listing", "scrape_all"]


async def scrape_all() -> SourceRunResult:
    """Return one complete configured Rightmove scrape as canonical listings.

    The connected implementation owns Rightmove configuration, discovery,
    pagination and retrieval; first-occurrence source-listing-ID deduplication;
    individual-listing best effort; and canonical adaptation. It must return
    listings and snapshot completeness. Shared orchestration constructs and
    submits the versioned batch and owns status and overall failure handling.

    Raises:
        SourceUpstreamError: Rightmove cannot be accessed or interpreted.
        SourceNotIntegratedError: The existing scraper is not connected yet.
    """
    raise SourceNotIntegratedError("The Rightmove scraper is not integrated")


async def fetch_listing(listing_id: str) -> CanonicalListing:
    """Return one canonical listing for a stable Rightmove listing ID.

    This operation is fetch-only. Shared service code decides how failures map
    to HTTP and must not submit the returned listing to PPR.

    Raises:
        SourceListingNotFoundError: No Rightmove listing has ``listing_id``.
        SourceUpstreamError: Rightmove cannot be accessed or interpreted.
        SourceNotIntegratedError: The existing scraper is not connected yet.
    """
    raise SourceNotIntegratedError("The Rightmove scraper is not integrated")
