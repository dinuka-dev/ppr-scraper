"""Fixed configuration for the Allsop source."""

from urllib.parse import urlencode

BASE_URL = "https://www.allsop.co.uk"
SEARCH_URL = f"{BASE_URL}/api/search"
FETCH_TIMEOUT_SECONDS = 30
REQUEST_DELAY_SECONDS = 0.8
MAX_REQUEST_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 2.0
PRICE_MIN = 1_000_000
PRICE_MAX = 7_000_000
MAX_SIZE_SQ_FT = 30_000

# Allsop's search filters on the advertised upper bound, so the wider ceiling
# keeps borderline ranges visible until the detail payload settles the price.
SEARCH_MAX_PRICE = 10_000_000
SEARCH_PAGE_SIZE = 20

# Full runs cover the commercial auction catalogue only.
COMMERCIAL_CATALOGUE = "commercial"

# Broader than the canonical taxonomy on purpose: pharmacies, cafes, education
# uses, and mixed-use lots hide inside these source categories and are narrowed
# to the canonical sectors once the detail payload has been read.
SEARCH_CATEGORIES = (
    "Industrial",
    "Leisure",
    "Medical",
    "Office",
    "Other",
    "Retail",
)

# The three unique scopes needed by the configured geography.  The national
# scope recovers target counties that carry missing or overlapping region tags.
SEARCH_SCOPES = (
    {"name": "Greater London", "region": "Greater London"},
    {"name": "National", "region": None},
    {"name": "South East", "region": "South East"},
)

LOCATIONS = (
    {"name": "London", "region": "London"},
    {"name": "Essex", "region": "East of England"},
    {"name": "Hertfordshire", "region": "East of England"},
    {"name": "Berkshire", "region": "South East"},
    {"name": "Buckinghamshire", "region": "South East"},
    {"name": "Kent", "region": "South East"},
    {"name": "Surrey", "region": "South East"},
    {"name": "South East", "region": "South East"},
)

SOUTH_EAST_COUNTIES = {
    "berkshire",
    "buckinghamshire",
    "east sussex",
    "hampshire",
    "isle of wight",
    "kent",
    "oxfordshire",
    "surrey",
    "west sussex",
}

SECTOR_TAXONOMY = (
    (
        "Healthcare",
        (
            ("care_home", ("care home", "nursing home", "residential care")),
            (
                "healthcare",
                (
                    "medical",
                    "clinic",
                    "surgery",
                    "hospital",
                    "dental",
                    "dentist",
                    "pharmacy",
                    "veterinary",
                    "health centre",
                ),
            ),
        ),
    ),
    (
        "Education",
        (
            (
                "education",
                (
                    "school",
                    "college",
                    "academy",
                    "nursery",
                    "training",
                    "university",
                    "campus",
                ),
            ),
        ),
    ),
    (
        "Offices",
        (
            (
                "office",
                (
                    "serviced office",
                    "workspace",
                    "co-working",
                    "coworking",
                    "offices",
                    "office",
                ),
            ),
        ),
    ),
    (
        "Leisure",
        (
            ("hotel", ("hotel", "guest house")),
            ("pub", ("public house", "pub", "bar")),
            ("restaurant", ("restaurant", "cafe", "café")),
            ("leisure", ("hospitality", "gym", "fitness", "spa", "cinema")),
        ),
    ),
    (
        "Small Industrial Sites",
        (
            (
                "light_industrial",
                (
                    "industrial unit",
                    "light industrial",
                    "warehouse",
                    "workshop",
                    "distribution",
                ),
            ),
        ),
    ),
)


def retry_backoff_seconds(failed_attempts: int) -> float:
    """Return the wait before the next attempt, doubling after each failure."""
    return RETRY_BACKOFF_SECONDS * 2 ** (failed_attempts - 1)


def search_url(region: str | None, page: int) -> str:
    """Return one page of the available-only commercial auction search."""
    query = [
        ("available_only", "true"),
        ("lot_type", COMMERCIAL_CATALOGUE),
        ("min_price", str(PRICE_MIN)),
        ("max_price", str(SEARCH_MAX_PRICE)),
        ("size", str(SEARCH_PAGE_SIZE)),
        ("page", str(page)),
    ]
    query += [("commercial_property[]", category) for category in SEARCH_CATEGORIES]
    if region is not None:
        query.append(("region", region))
    return f"{SEARCH_URL}?{urlencode(query)}"


def lot_version_url(listing_id: str) -> str:
    """Return the direct detail endpoint for one stable Allsop lot UUID."""
    return f"{BASE_URL}/api/lot/{listing_id}/version"


def public_lot_url(lot_reference: str) -> str:
    """Return Allsop's stable short public URL for one lot reference."""
    return f"{BASE_URL}/lot-overview/lot/{lot_reference}"


def file_url(file_id: str) -> str:
    """Return the public endpoint for an Allsop-managed file."""
    return f"{BASE_URL}/api/file/{file_id}"
