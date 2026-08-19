"""Fixed configuration for the LSH source."""

from pathlib import Path

BASE_URL = "https://www.lsh.co.uk"
SEARCH_URL = f"{BASE_URL}/api/lsh/propertyclientsearch/results"
SITEMAP_URL = f"{BASE_URL}/sitemap.xml"
POSTCODE_LOOKUP_URL = "https://api.postcodes.io/postcodes"
SEARCH_BODY_TEMPLATE_PATH = Path(__file__).with_name("search_body_template.txt")

SEARCH_HEADERS = {
    "Content-Type": "application/x-www-form-urlencoded",
    "X-Requested-With": "XMLHttpRequest",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Referer": f"{BASE_URL}/find/properties?action=search",
}

DETAIL_HEADERS = {
    "User-Agent": SEARCH_HEADERS["User-Agent"],
}

LOCATIONS = (
    {
        "name": "London",
        "region": "London",
        "lat": 51.5072178,
        "lng": -0.1275862,
        "radius_km": 26.5,
    },
    {
        "name": "Essex",
        "region": "East of England",
        "lat": 51.7668369,
        "lng": 0.4757762,
        "radius_km": 67.0,
    },
    {
        "name": "Hertfordshire",
        "region": "East of England",
        "lat": 51.8097823,
        "lng": -0.2376744,
        "radius_km": 42.5,
    },
    {
        "name": "Berkshire",
        "region": "South East",
        "lat": 51.4669939,
        "lng": -1.1853677,
        "radius_km": 50.0,
    },
    {
        "name": "Buckinghamshire",
        "region": "South East",
        "lat": 51.8072204,
        "lng": -0.8127664,
        "radius_km": 49.0,
    },
    {
        "name": "Kent",
        "region": "South East",
        "lat": 51.0928319,
        "lng": 0.8392471,
        "radius_km": 60.5,
    },
    {
        "name": "Surrey",
        "region": "South East",
        "lat": 51.2622513,
        "lng": -0.4672517,
        "radius_km": 43.5,
    },
    {
        "name": "South East",
        "region": "South East",
        "lat": 51.1720766,
        "lng": -1.3156017,
        "radius_km": 200.5,
    },
)

PRICE_MIN = 1_000_000
PRICE_MAX = 7_000_000
MAX_SIZE_SQ_FT = 30_000

SEARCH_RESULTS_PER_PAGE = 100
SEARCH_PAGE_DELAY_SECONDS = 0.4
DETAIL_FETCH_CONCURRENCY = 3
DETAIL_FETCH_DELAY_SECONDS = 0.35
FETCH_TIMEOUT_SECONDS = 15

LSH_TYPE_LABEL_MAP = {
    "nursing and care homes": {
        "sector": "Healthcare",
        "sub_sector": "care_home",
    },
    "doctors/veterinary/dental surgery": {
        "sector": "Healthcare",
        "sub_sector": "healthcare",
    },
    "doctors/dental surgery (v)": {
        "sector": "Healthcare",
        "sub_sector": "healthcare",
    },
    "veterinary practice (v)": {
        "sector": "Healthcare",
        "sub_sector": "healthcare",
    },
    "education": {"sector": "Education", "sub_sector": "education"},
    "office": {"sector": "Offices", "sub_sector": "office"},
    "serviced office/co-working": {
        "sector": "Offices",
        "sub_sector": "office",
    },
    "hotel": {"sector": "Leisure", "sub_sector": "hotel"},
    "pub": {"sector": "Leisure", "sub_sector": "pub"},
    "restaurant": {"sector": "Leisure", "sub_sector": "restaurant"},
    "restaurants / cafes / takeaways": {
        "sector": "Leisure",
        "sub_sector": "restaurant",
    },
    "leisure licenced/restaurants": {
        "sector": "Leisure",
        "sub_sector": "restaurant",
    },
    "leisure gym": {"sector": "Leisure", "sub_sector": "leisure"},
    "theatre/cinema d2": {"sector": "Leisure", "sub_sector": "leisure"},
    "industrial general - 1000": {
        "sector": "Small Industrial Sites",
        "sub_sector": "light_industrial",
    },
    "industrial ware/distrib": {
        "sector": "Small Industrial Sites",
        "sub_sector": "light_industrial",
    },
    "trade counter/workshop": {
        "sector": "Small Industrial Sites",
        "sub_sector": "light_industrial",
    },
    "industrial/warehouse/logistics": {
        "sector": "Small Industrial Sites",
        "sub_sector": "light_industrial",
    },
    "light industrial": {
        "sector": "Small Industrial Sites",
        "sub_sector": "light_industrial",
    },
    "open storage": {
        "sector": "Small Industrial Sites",
        "sub_sector": "light_industrial",
    },
}

KEYWORD_TAXONOMY = [
    {
        "sector": "Healthcare",
        "sub_sectors": [
            {
                "sub_sector": "care_home",
                "keywords": ["care home", "nursing home", "residential care"],
            },
            {
                "sub_sector": "healthcare",
                "keywords": [
                    "medical",
                    "clinic",
                    "surgery",
                    "hospital",
                    "dental",
                    "pharmacy",
                    "health centre",
                ],
            },
        ],
    },
    {
        "sector": "Education",
        "sub_sectors": [
            {
                "sub_sector": "education",
                "keywords": [
                    "school",
                    "college",
                    "academy",
                    "nursery",
                    "training",
                    "university",
                    "campus",
                ],
            },
        ],
    },
    {
        "sector": "Offices",
        "sub_sectors": [
            {
                "sub_sector": "office",
                "keywords": [
                    "serviced office",
                    "workspace",
                    "co-working",
                    "coworking",
                    "office",
                ],
            },
        ],
    },
    {
        "sector": "Leisure",
        "sub_sectors": [
            {"sub_sector": "hotel", "keywords": ["hotel", "guest house"]},
            {"sub_sector": "pub", "keywords": ["pub", "bar"]},
            {
                "sub_sector": "restaurant",
                "keywords": ["restaurant", "cafe"],
            },
            {
                "sub_sector": "leisure",
                "keywords": ["hospitality", "gym", "fitness", "spa", "cinema"],
            },
        ],
    },
    {
        "sector": "Small Industrial Sites",
        "sub_sectors": [
            {
                "sub_sector": "light_industrial",
                "keywords": [
                    "industrial unit",
                    "light industrial",
                    "warehouse",
                    "workshop",
                    "distribution",
                ],
            },
        ],
    },
]
