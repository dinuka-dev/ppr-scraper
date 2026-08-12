"""Small internal data objects used by the Rightmove integration."""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class ListingCandidate:
    """One unique listing discovered on a Rightmove search page."""

    listing_id: str
    region: str
    source_location: str
    summary: dict[str, Any]


@dataclass(frozen=True, slots=True)
class FetchedListing:
    """The parsed model and original response for one listing page."""

    listing_id: str
    listing_url: str
    page_model: dict[str, Any]
    page: Any
