"""Fixed request settings and endpoints for Vail Williams."""

from urllib.parse import quote, urlencode

from ppr_scraper.sources.vailwilliams.models import VailWilliamsSearch

BASE_URL = "https://www.vailwilliams.com"
WORDPRESS_PROPERTY_URL = f"{BASE_URL}/wp-json/wp/v2/property"
POSTCODE_LOOKUP_URL = "https://api.postcodes.io/postcodes"

FETCH_TIMEOUT_SECONDS = 30
REQUEST_DELAY_SECONDS = 0.4
MAX_REQUEST_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 1.0
MAX_CONCURRENT_DETAIL_REQUESTS = 3
WORDPRESS_BATCH_SIZE = 100
POSTCODE_BATCH_SIZE = 100

MIN_PRICE = 1_000_000
MAX_PRICE = 7_000_000
MAX_PROPERTY_SIZE_SQFT = 30_000
ELIGIBLE_TRANSACTION_TYPE = "buy"
ELIGIBLE_STATUSES = frozenset({"available", "under_offer"})

# The search deliberately includes weak and mixed types. Detail evidence makes
# the final sector decision, so investment and "other" listings cannot be lost
# before their property page is inspected.
SEARCH_PROPERTY_TYPE_IDS = (
    160,  # Bar / Club
    167,  # Cafe
    9,  # D1 (Non Residential Institutions)
    241,  # Education
    13,  # Healthcare
    8,  # Hi Tech / Lab
    2,  # Industrial / Warehouse
    4,  # Industrial / Logistics
    11,  # Investment
    161,  # Land / New Build
    12,  # Leisure
    3,  # Office
    159,  # Open Storage
    10,  # Other
    158,  # Restaurant
    14,  # Serviced Office
    5,  # Trade Counter
    6,  # Trade Counter / Showroom
    7,  # Warehouse
)

# Values are the fixed Google Places selections used by the source search. The
# viewport order is south-west latitude/longitude then north-east.
SEARCHES = (
    VailWilliamsSearch(
        "London",
        "London, UK",
        "51.5073509",
        "-0.1277583",
        "51.38494012429096,-0.3514683384218145,51.67234324898703,0.1482710335611201",
    ),
    VailWilliamsSearch(
        "Essex",
        "Essex, UK",
        "51.76683689999999",
        "0.4757762",
        "51.5078262237296,-0.01976953536024561,52.09266242081953,1.296592183602246",
    ),
    VailWilliamsSearch(
        "Hertfordshire",
        "Hertfordshire, UK",
        "51.80978229999999",
        "-0.2376744",
        "51.59958836125071,-0.7458745683980853,52.08043013835594,0.1955867423498085",
    ),
    VailWilliamsSearch(
        "Berkshire",
        "Berkshire, UK",
        "51.4669939",
        "-1.1853677",
        "51.32896298918714,-1.588101250613889,51.57782537278973,-0.4900443263688001",
    ),
    VailWilliamsSearch(
        "Buckinghamshire",
        "Buckinghamshire, UK",
        "51.8072204",
        "-0.8127664",
        "51.48546896977492,-1.140774068177835,52.08152176792241,-0.476615455449384",
    ),
    VailWilliamsSearch(
        "Kent",
        "Kent, UK",
        "51.0928319",
        "0.8392470999999999",
        "50.91095137285198,0.03351987965254134,51.48047203591474,1.449651874398618",
    ),
    VailWilliamsSearch(
        "Surrey",
        "Surrey, UK",
        "51.2622513",
        "-0.4672517",
        "51.07149644470977,-0.8489465068336525,51.47156417818793,0.05821626141880546",
    ),
    VailWilliamsSearch(
        "South East",
        "South East, UK",
        "51.17812",
        "-0.5595644000000001",
        "50.57460640500295,-1.957296051366475,52.19628503855765,1.451818385094053",
    ),
)


def wordpress_property_url(listing_id: str) -> str:
    """Return the official endpoint for one property with taxonomy embedded."""
    return f"{WORDPRESS_PROPERTY_URL}/{listing_id}?_embed=wp:term"


def postcode_lookup_url(postcode: str) -> str:
    """Return the postcodes.io endpoint for one normalized postcode."""
    return f"{POSTCODE_LOOKUP_URL}/{quote(postcode, safe='')}"


def search_page_url(search: VailWilliamsSearch, page_number: int) -> str:
    """Return one page of a fixed, filtered map search."""
    if page_number < 1:
        raise ValueError("Vail Williams search page must be positive")
    path = "/properties/" if page_number == 1 else f"/properties/page/{page_number}/"
    query: list[tuple[str, str]] = [("property_for_filter[]", "for_sale")]
    query.extend(
        ("property_type_filter[]", str(property_type))
        for property_type in SEARCH_PROPERTY_TYPE_IDS
    )
    query.extend(
        (
            ("location", search.location),
            ("property_search_query", ""),
            ("floor_size_min", ""),
            ("floor_size_max", str(MAX_PROPERTY_SIZE_SQFT)),
            ("lat", search.latitude),
            ("lng", search.longitude),
            ("viewport", search.viewport),
        )
    )
    return f"{BASE_URL}{path}?{urlencode(query)}"


def wordpress_batch_url(listing_ids: list[str]) -> str:
    """Return one supported WordPress property metadata batch URL."""
    query = urlencode(
        {
            "include": ",".join(listing_ids),
            "per_page": len(listing_ids),
            "_embed": "wp:term",
        }
    )
    return f"{WORDPRESS_PROPERTY_URL}?{query}"


def retry_backoff_seconds(failed_attempts: int) -> float:
    """Return the bounded exponential delay after a transient failure."""
    return RETRY_BACKOFF_SECONDS * 2 ** (failed_attempts - 1)
