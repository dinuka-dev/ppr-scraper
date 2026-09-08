"""Fixed request, catalogue, and mapping configuration for Savills."""

from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from ppr_scraper.sources.savills.models import SavillsSearch

BASE_URL = "https://search.savills.com"

SEARCHES = (
    SavillsSearch(
        "London", "/list/commercial/property-for-sale/england/london", "London"
    ),
    SavillsSearch(
        "Essex",
        "/list/commercial/property-for-sale/england/essex",
        "East of England",
    ),
    SavillsSearch(
        "Hertfordshire",
        "/list/commercial/property-for-sale/england/hertfordshire",
        "East of England",
    ),
    SavillsSearch(
        "Berkshire",
        "/list/commercial/property-for-sale/england/berkshire",
        "South East",
    ),
    SavillsSearch(
        "Buckinghamshire",
        "/list/commercial/property-for-sale/england/buckinghamshire",
        "South East",
    ),
    SavillsSearch(
        "Kent", "/list/commercial/property-for-sale/england/kent", "South East"
    ),
    SavillsSearch(
        "Surrey", "/list/commercial/property-for-sale/england/surrey", "South East"
    ),
    SavillsSearch(
        "South East",
        "/list/commercial/property-for-sale/england/south-east",
        "South East",
    ),
)

MIN_PRICE = 1_000_000
MAX_PRICE = 7_000_000
MAX_PROPERTY_SIZE_SQFT = 30_000
ELIGIBLE_TRANSACTION_TYPE = "buy"
ELIGIBLE_STATUSES = frozenset({"available", "under_offer"})
ELIGIBLE_REGIONS = frozenset(search.region for search in SEARCHES)
SEARCH_TENURE = "GRS_T_B"
SEARCH_CURRENCY = "GBP"
SEARCH_SIZE_UNIT = "SquareFeet"

FETCH_TIMEOUT_SECONDS = 30
REQUEST_DELAY_SECONDS = 0.4
MAX_REQUEST_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 1.0
MAX_CONCURRENT_DETAIL_REQUESTS = 3


def detail_url(listing_id: str) -> str:
    """Return the fallback detail URL for one normalized stable ID."""
    return f"{BASE_URL}/property-detail/{listing_id}"


def absolute_url(value: str) -> str:
    """Resolve a trusted Savills-relative URL against the search host."""
    return urljoin(f"{BASE_URL}/", value)


def search_page_url(share_url: str, current_page: int) -> str:
    """Apply the fixed full-run limits to a generated Savills share URL."""
    parsed = urlsplit(absolute_url(share_url))
    if parsed.scheme != "https" or parsed.hostname != "search.savills.com":
        raise ValueError("Savills share URL is not trusted")
    if parsed.path.rstrip("/") != "/list" or parsed.fragment:
        raise ValueError("Savills share URL is invalid")

    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    if not query:
        raise ValueError("Savills share URL has no search parameters")
    query.update(
        {
            "Tenure": SEARCH_TENURE,
            "Currency": SEARCH_CURRENCY,
            "CommercialSizeUnit": SEARCH_SIZE_UNIT,
            "AvailableSizeUnit": SEARCH_SIZE_UNIT,
            "MinPrice": str(MIN_PRICE),
            "MaxPrice": str(MAX_PRICE),
            "MaxCommercialSize": str(MAX_PROPERTY_SIZE_SQFT),
            "MaxAvailableSize": str(MAX_PROPERTY_SIZE_SQFT),
            "CurrentPage": str(current_page),
        }
    )
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), ""))


def retry_backoff_seconds(failed_attempts: int) -> float:
    """Return the bounded exponential wait after a transient failure."""
    return RETRY_BACKOFF_SECONDS * 2 ** (failed_attempts - 1)


SECTOR_TAXONOMY = (
    (
        "Healthcare",
        (
            ("care_home", ("care home", "nursing home", "residential care")),
            (
                "healthcare",
                (
                    "healthcare",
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
                    "education",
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
        "Leisure",
        (
            ("hotel", ("hotel", "guest house")),
            ("pub", ("public house", "pub", "bar")),
            ("restaurant", ("restaurant", "cafe", "café")),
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
                    "flexspace",
                    "office",
                ),
            ),
        ),
    ),
    (
        "Small Industrial Sites",
        (
            (
                "light_industrial",
                (
                    "industrial",
                    "industrial unit",
                    "light industrial",
                    "warehouse",
                    "workshop",
                    "distribution",
                ),
            ),
        ),
    ),
    (
        "Leisure",
        (("leisure", ("leisure", "hospitality", "gym", "fitness", "spa", "cinema")),),
    ),
)
