"""Fixed configuration for the Rightmove source.

These values are intentionally kept in code.  A future change to the scrape
scope should therefore be reviewed and deployed like any other code change.
"""

BASE_URL = "https://www.rightmove.co.uk"
SEARCH_URL = f"{BASE_URL}/commercial-property-for-sale/find.html"

LOCATION_REGIONS = (
    ("London", "London"),
    ("Essex", "East of England"),
    ("Hertfordshire", "East of England"),
    ("Berkshire", "South East"),
    ("Buckinghamshire", "South East"),
    ("Kent", "South East"),
    ("Surrey", "South East"),
    ("South-East", "South East"),
)

MIN_PRICE = 1_000_000
MAX_PRICE = 7_000_000
MAX_PROPERTY_SIZE_SQFT = 30_000

# Rightmove's search form does not offer the exact final limits above.  Search
# with the next supported values, then enforce the exact limits after each
# property page has been read.
SEARCH_MAX_PRICE = 7_500_000
SEARCH_MAX_PROPERTY_SIZE_SQFT = 50_000

REQUEST_TIMEOUT_MILLISECONDS = 30_000
REQUEST_DELAY_SECONDS = 0.15

# Change this one value to tune detail-page concurrency.
MAX_CONCURRENT_DETAIL_REQUESTS = 3

SECTOR_KEYWORDS = {
    "Healthcare": {
        "care_home": ("care home", "nursing home", "residential care"),
        "healthcare": (
            "healthcare",
            "medical",
            "clinic",
            "surgery",
            "hospital",
            "dental",
            "pharmacy",
            "health centre",
        ),
    },
    "Education": {
        "education": (
            "education",
            "school",
            "college",
            "academy",
            "nursery",
            "training",
            "university",
            "campus",
        ),
    },
    "Offices": {
        "office": (
            "office",
            "serviced office",
            "workspace",
            "co-working",
            "coworking",
        ),
    },
    "Leisure": {
        "hotel": ("hotel", "guest house"),
        "pub": ("pub", "bar"),
        "restaurant": ("restaurant", "cafe"),
        "leisure": (
            "leisure",
            "hospitality",
            "gym",
            "fitness",
            "spa",
            "cinema",
        ),
    },
    "Small Industrial Sites": {
        "light_industrial": (
            "industrial",
            "industrial unit",
            "light industrial",
            "warehouse",
            "workshop",
            "distribution",
            "small industrial",
        ),
    },
}
