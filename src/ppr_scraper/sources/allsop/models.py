"""Small internal data objects used by the Allsop integration."""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class PriceEvidence:
    """Parsed guide terms retained for filtering without leaking source fields."""

    lower: float | None
    upper: float | None
    qualifier: str | None
    verified: bool

    def is_within(self, minimum: float, maximum: float) -> bool:
        """Return whether every advertised bound is inside an inclusive range."""
        if not self.verified or self.lower is None:
            return False
        upper = self.upper if self.upper is not None else self.lower
        return minimum <= self.lower and upper <= maximum


@dataclass(frozen=True, slots=True)
class BuildingSizeEvidence:
    """A verified total plus any lower bound proved by partial source evidence."""

    square_feet: float | None
    minimum_square_feet: float | None

    def is_within(self, maximum: float) -> bool:
        """Return whether a complete, positive total is inside an inclusive limit."""
        return (
            self.square_feet is not None
            and 0 < self.square_feet <= maximum
            and not self.proves_over(maximum)
        )

    def proves_over(self, maximum: float) -> bool:
        """Return whether even incomplete evidence exceeds the limit."""
        return (
            self.minimum_square_feet is not None and self.minimum_square_feet > maximum
        )


@dataclass(frozen=True, slots=True)
class LotCandidate:
    """One discovered lot and the search scope that first found it."""

    listing_id: str
    scope: str


@dataclass(frozen=True, slots=True)
class AllsopLot:
    """The validated identity and source data for one Allsop lot."""

    listing_id: str
    lot_reference: str
    version: dict[str, Any]
