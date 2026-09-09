"""Small internal data objects for the Vail Williams adapter."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class VailWilliamsSearch:
    """One fixed Google-geocoder search rectangle."""

    name: str
    location: str
    latitude: str
    longitude: str
    viewport: str


@dataclass(frozen=True, slots=True)
class VailWilliamsCandidate:
    """The first configured-search appearance of one property."""

    listing_id: str
    listing_url: str
    source_location: str


@dataclass(frozen=True, slots=True)
class VailWilliamsSearchPage:
    """Membership and pagination evidence from one search page."""

    candidates: list[VailWilliamsCandidate]
    current_page: int
    last_page: int


@dataclass(frozen=True, slots=True)
class VailWilliamsDiscovery:
    """Ordered unique candidates discovered across every configured search."""

    candidates: list[VailWilliamsCandidate]
    appearances: int
    source_complete: bool


@dataclass(frozen=True, slots=True)
class WordPressProperty:
    """Identity, public URL, and best-effort metadata from WordPress."""

    listing_id: str
    listing_url: str
    listed_at: str | None
    source_updated_at: str | None
    property_types: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class VailWilliamsDetail:
    """Facts extracted from one validated public property page."""

    status: str
    address: str | None
    postcode: str | None
    latitude: float | None
    longitude: float | None
    transaction_type: str
    tenure: str
    price: float | None
    price_qualifier: str | None
    property_size_sqft: float | None
    site_area_acres: float | None
    parking_spaces: int | None
    parking_description: str | None
    description: str | None
    key_features: tuple[str, ...]
    image_url: str | None
    property_types: tuple[str, ...] = ()
    listed_at: str | None = None
    source_updated_at: str | None = None


@dataclass(frozen=True, slots=True)
class VailWilliamsListing:
    """One validated property ready for canonical mapping."""

    metadata: WordPressProperty
    detail: VailWilliamsDetail
    local_authority: str | None
    region: str | None


@dataclass(frozen=True, slots=True)
class PostcodeGeography:
    """Administrative evidence returned by postcodes.io."""

    local_authority: str | None
    region: str | None
    county: str | None
    police_force: str | None


@dataclass(frozen=True, slots=True)
class PostcodeVerification:
    """Bulk postcode evidence separated from the batches that failed.

    ``geography`` holds one entry for every postcode a successful batch
    answered, where ``None`` means postcodes.io does not know it. A postcode
    missing from it belongs to a failed batch, which is an upstream membership
    failure rather than a deterministic rejection.
    """

    geography: dict[str, PostcodeGeography | None]
    verified_batches: int
