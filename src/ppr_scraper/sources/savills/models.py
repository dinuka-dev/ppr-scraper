"""Small internal data objects for the Savills adapter."""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class SavillsSearch:
    """One fixed Savills discovery location and its canonical region."""

    name: str
    path: str
    region: str


@dataclass(frozen=True, slots=True)
class SavillsCandidate:
    """One listing appearance retained from configured discovery."""

    listing_id: str
    detail_slug: str
    source_location: str
    region: str


@dataclass(frozen=True, slots=True)
class SavillsListing:
    """A validated Savills identity, public URL, and property record."""

    listing_id: str
    listing_url: str
    property: dict[str, Any]
    source_location: str | None = None
    region: str | None = None


@dataclass(frozen=True, slots=True)
class SavillsSearchPage:
    """Validated membership data from one filtered Savills result page."""

    candidates: list[SavillsCandidate]
    current_page: int
    last_page: int
    advertised_total: int


@dataclass(frozen=True, slots=True)
class SavillsDiscovery:
    """Unique candidates and completeness evidence from all searches."""

    candidates: list[SavillsCandidate]
    appearances: int
    source_complete: bool
