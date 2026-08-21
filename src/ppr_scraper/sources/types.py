"""Small callable interface shared by all registered property sources."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from ppr_scraper.contracts import CanonicalListing


@dataclass(frozen=True, slots=True)
class SourceRunResult:
    """Canonical listings and snapshot completeness from one full-source run."""

    listings: list[CanonicalListing]
    source_complete: bool


ScrapeAllOperation = Callable[[], Awaitable[SourceRunResult]]
FetchListingOperation = Callable[[str], Awaitable[CanonicalListing]]


@dataclass(frozen=True, slots=True)
class RegisteredSource:
    """A coded source implementation available to shared orchestration.

    ``scrape_all`` owns source-specific configuration and complete discovery,
    preserves the first occurrence while deduplicating source listing IDs,
    tolerates individual listing failures when usable listings remain, and
    adapts all results into ``CanonicalListing`` values.

    It returns canonical listings and whether all membership-affecting work
    succeeded. Shared orchestration owns source status, batch references and
    envelopes, overall run outcomes, and PPR submission.
    ``fetch_listing`` is the fetch-only operation for one stable source ID.
    ``name`` is the service-owned human-readable label returned to clients.
    """

    slug: str
    scrape_all: ScrapeAllOperation
    fetch_listing: FetchListingOperation
    name: str | None = None
