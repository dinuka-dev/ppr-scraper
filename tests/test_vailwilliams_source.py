import asyncio
import copy
import json
import logging
import os
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from ppr_scraper.sources import vailwilliams
from ppr_scraper.sources.errors import (
    SourceListingNotFoundError,
    SourceUpstreamError,
)
from ppr_scraper.sources.vailwilliams import config, integration
from ppr_scraper.sources.vailwilliams.client import VailWilliamsClient
from ppr_scraper.sources.vailwilliams.mapping import (
    classify_listing,
    matched_geography,
)
from ppr_scraper.sources.vailwilliams.models import (
    PostcodeGeography,
    PostcodeVerification,
    VailWilliamsCandidate,
    VailWilliamsDetail,
    VailWilliamsDiscovery,
    VailWilliamsListing,
    WordPressProperty,
)
from ppr_scraper.sources.vailwilliams.parsing import (
    normalize_text,
    parse_detail_page,
    parse_price,
)

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "vailwilliams"
LISTING_ID = "105893"
DETAIL_URL = "https://www.vailwilliams.com/property/498-wallisdown-road-bournemouth/"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class FakePage:
    def __init__(self, payload: Any, status: int = 200) -> None:
        self.payload = payload
        self.status = status
        if isinstance(payload, bytes):
            self.body = payload
        elif isinstance(payload, str):
            self.body = payload.encode()
        else:
            self.body = json.dumps(payload).encode()

    def json(self) -> Any:
        return self.payload


class FakeVailWilliams:
    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.events: list[tuple[str, Any]] = []

    async def fetch_page(self, url: str, **kwargs: Any) -> Any:
        self.events.append(("request", url))
        self.calls.append((url, kwargs))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def sleep(self, seconds: float) -> None:
        self.events.append(("sleep", seconds))

    def client(self) -> VailWilliamsClient:
        return VailWilliamsClient(self.fetch_page, self.sleep)


def wordpress_fixture() -> dict[str, Any]:
    return json.loads(
        (FIXTURE_DIR / "wordpress_property.json").read_text(encoding="utf-8")
    )


def detail_fixture() -> str:
    return (FIXTURE_DIR / "detail_page.html").read_text(encoding="utf-8")


def postcode_fixture() -> dict[str, Any]:
    return json.loads(
        (FIXTURE_DIR / "postcode_response.json").read_text(encoding="utf-8")
    )


def successful_fake() -> FakeVailWilliams:
    return FakeVailWilliams(
        [
            FakePage(wordpress_fixture()),
            FakePage(detail_fixture()),
            FakePage(postcode_fixture()),
        ]
    )


@pytest.mark.anyio
async def test_fetch_listing_maps_saved_responses_to_the_canonical_contract() -> None:
    fake = successful_fake()

    listing = await integration.fetch_listing(LISTING_ID, client=fake.client())

    assert listing.source == "vailwilliams"
    assert listing.source_listing_id == LISTING_ID
    assert listing.listing_url == DETAIL_URL
    assert listing.status == "available"
    assert listing.listed_at == "2026-08-27T17:00:17Z"
    assert listing.source_updated_at == "2026-08-29T09:30:45Z"
    assert listing.address == "498 Wallisdown Road, Bournemouth, BH11 8PT"
    assert listing.postcode == "BH11 8PT"
    assert listing.local_authority == "Bournemouth, Christchurch and Poole"
    assert listing.region == "South West"
    assert listing.latitude == 50.7526736
    assert listing.longitude == -1.9258929
    assert listing.sector == "Small Industrial Sites"
    assert listing.sub_sector == "light_industrial"
    assert listing.property_type == "Industrial / Warehouse"
    assert listing.transaction_type == "buy"
    assert listing.tenure == "freehold"
    assert listing.price == 1_600_000
    assert listing.price_qualifier == "Guide price"
    assert listing.property_size_sqft == 13_579
    assert listing.site_area_acres == 0.72
    assert listing.parking_spaces == 11
    assert listing.parking_description == "11 parking spaces plus yard and loading area"
    assert listing.description == (
        "FOR SALE – DETACHED PREMISES\n\n"  # noqa: RUF001
        "A detached property with useful office accommodation."
    )
    assert (
        listing.key_features.count("11 parking spaces plus yard and loading area") == 1
    )
    assert listing.image_url == (
        "https://images.vailwilliams.com/example/main.JPEG?width=2000&func=crop"
    )
    assert listing.observed_at.endswith("Z")
    assert [url for url, _ in fake.calls] == [
        config.wordpress_property_url(LISTING_ID),
        DETAIL_URL,
        config.postcode_lookup_url("BH11 8PT"),
    ]
    assert all(kwargs["timeout"] == 30 for _, kwargs in fake.calls)
    assert all(kwargs["impersonate"] == "chrome" for _, kwargs in fake.calls)
    assert all(kwargs["stealthy_headers"] is True for _, kwargs in fake.calls)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "listing_id",
    ["", " ", " 105893", "105893 ", "abc", DETAIL_URL, "105/893", "105893?x=1"],
)
async def test_invalid_listing_ids_are_rejected_without_requests(
    listing_id: str,
) -> None:
    fake = FakeVailWilliams([])

    with pytest.raises(SourceListingNotFoundError, match="digits"):
        await integration.fetch_listing(listing_id, client=fake.client())

    assert fake.calls == []
    assert fake.events == []


@pytest.mark.anyio
@pytest.mark.parametrize("status", [404, 410])
@pytest.mark.parametrize("missing_stage", ["wordpress", "detail"])
async def test_wordpress_and_detail_not_found_map_to_listing_not_found(
    status: int,
    missing_stage: str,
) -> None:
    outcomes = [FakePage({}, status=status)]
    if missing_stage == "detail":
        outcomes.insert(0, FakePage(wordpress_fixture()))
    fake = FakeVailWilliams(outcomes)

    with pytest.raises(SourceListingNotFoundError, match="not found"):
        await integration.fetch_listing(LISTING_ID, client=fake.client())

    assert len(fake.calls) == (1 if missing_stage == "wordpress" else 2)


@pytest.mark.anyio
async def test_permanent_client_error_is_not_retried() -> None:
    fake = FakeVailWilliams([FakePage({}, status=403)])

    with pytest.raises(SourceUpstreamError, match="unsuccessful"):
        await integration.fetch_listing(LISTING_ID, client=fake.client())

    assert len(fake.calls) == 1
    assert fake.events == [
        ("sleep", config.REQUEST_DELAY_SECONDS),
        ("request", config.wordpress_property_url(LISTING_ID)),
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "transient", [TimeoutError(), OSError(), FakePage({}, 429), FakePage({}, 503)]
)
async def test_transient_failures_stop_after_three_total_attempts(
    transient: Any,
) -> None:
    fake = FakeVailWilliams([transient, transient, transient])

    with pytest.raises(SourceUpstreamError, match="retries"):
        await integration.fetch_listing(LISTING_ID, client=fake.client())

    assert len(fake.calls) == 3
    assert [value for kind, value in fake.events if kind == "sleep"] == [
        config.REQUEST_DELAY_SECONDS,
        config.retry_backoff_seconds(1),
        config.retry_backoff_seconds(2),
    ]


@pytest.mark.anyio
async def test_transient_failure_recovers_and_all_attempts_use_the_pacing_gate() -> (
    None
):
    fake = FakeVailWilliams(
        [
            TimeoutError(),
            FakePage(wordpress_fixture()),
            FakePage(detail_fixture()),
            FakePage(postcode_fixture()),
        ]
    )

    listing = await integration.fetch_listing(LISTING_ID, client=fake.client())

    assert listing.source_listing_id == LISTING_ID
    assert [value for kind, value in fake.events if kind == "sleep"] == [
        config.REQUEST_DELAY_SECONDS,
        config.retry_backoff_seconds(1),
        config.REQUEST_DELAY_SECONDS,
        config.REQUEST_DELAY_SECONDS,
    ]


@pytest.mark.anyio
async def test_postcode_failure_is_best_effort_after_bounded_retries() -> None:
    fake = FakeVailWilliams(
        [
            FakePage(wordpress_fixture()),
            FakePage(detail_fixture()),
            FakePage({}, 503),
            FakePage({}, 503),
            FakePage({}, 503),
        ]
    )

    listing = await integration.fetch_listing(LISTING_ID, client=fake.client())

    assert listing.local_authority is None
    assert listing.region is None
    assert listing.address is not None
    assert listing.postcode == "BH11 8PT"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "malformation",
    ["not_object", "bad_identity", "different_identity", "missing_url", "external_url"],
)
async def test_malformed_wordpress_metadata_is_an_upstream_failure(
    malformation: str,
) -> None:
    payload: Any = copy.deepcopy(wordpress_fixture())
    if malformation == "not_object":
        payload = []
    elif malformation == "bad_identity":
        payload["id"] = "105893"
    elif malformation == "different_identity":
        payload["id"] = 105894
    elif malformation == "missing_url":
        payload.pop("link")
    else:
        payload["link"] = "https://example.com/property/stolen/"
    fake = FakeVailWilliams([FakePage(payload)])

    with pytest.raises(SourceUpstreamError, match="WordPress"):
        await integration.fetch_listing(LISTING_ID, client=fake.client())


@pytest.mark.anyio
@pytest.mark.parametrize(
    "malformation", ["missing_container", "wrong_identity", "missing_heading"]
)
async def test_uninterpretable_detail_page_is_an_upstream_failure(
    malformation: str,
) -> None:
    detail = detail_fixture()
    if malformation == "missing_container":
        detail = detail.replace("single-property-page", "ordinary-page")
    elif malformation == "wrong_identity":
        detail = detail.replace("post-105893", "post-999999")
    else:
        detail = detail.replace("main-heading-desktop", "other-heading")
    fake = FakeVailWilliams([FakePage(wordpress_fixture()), FakePage(detail)])

    with pytest.raises(SourceUpstreamError, match="detail"):
        await integration.fetch_listing(LISTING_ID, client=fake.client())


@pytest.mark.anyio
@pytest.mark.parametrize("missing", ["address", "size"])
async def test_available_listing_missing_contract_facts_is_downgraded_to_unknown(
    missing: str,
) -> None:
    detail = detail_fixture()
    if missing == "address":
        detail = detail.replace("498 Wallisdown Road, Bournemouth, BH11 8PT", "")
    else:
        detail = detail.replace("9,500 - 13,579", "")
    fake = FakeVailWilliams(
        [FakePage(wordpress_fixture()), FakePage(detail), FakePage(postcode_fixture())]
        if missing == "size"
        else [FakePage(wordpress_fixture()), FakePage(detail)]
    )

    listing = await integration.fetch_listing(LISTING_ID, client=fake.client())

    assert listing.status == "unknown"


def test_mixed_utf8_windows_1252_and_mojibake_text_is_repaired() -> None:
    page = FakePage(detail_fixture().encode("windows-1252"))

    detail = parse_detail_page(page, LISTING_ID)

    assert detail.price == 1_600_000
    assert detail.description is not None
    assert "FOR SALE – DETACHED" in detail.description  # noqa: RUF001
    assert normalize_text("Guide Â£2,000,000 â€“ ownerâ€™s instruction") == (
        "Guide £2,000,000 – owner’s instruction"  # noqa: RUF001
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("£2,500,000", (2_500_000, None)),
        ("Offers in excess of £2.5m", (2_500_000, "Offers in excess of")),
        ("From £1,000,000", (1_000_000, "From")),
        ("Price on application", (None, "Price on application")),
        ("POA", (None, "Price on application")),
        ("", (None, None)),
    ],
)
def test_price_parser_handles_numeric_qualifiers_and_poa(
    value: str,
    expected: tuple[float | None, str | None],
) -> None:
    assert parse_price(value) == expected


def test_industrial_direct_type_wins_over_incidental_office_wording() -> None:
    assert classify_listing(
        ("Industrial / Warehouse",),
        "The property includes two office rooms.",
        (),
    ) == ("Small Industrial Sites", "light_industrial")


def test_public_package_exports_its_own_operations() -> None:
    assert vailwilliams.__all__ == ["fetch_listing", "scrape_all"]
    assert vailwilliams.fetch_listing is integration.fetch_listing
    assert vailwilliams.scrape_all is integration.scrape_all


@pytest.mark.anyio
async def test_fetch_writes_no_runtime_files(tmp_path: Path) -> None:
    fake = successful_fake()
    working_directory = Path.cwd()
    os.chdir(tmp_path)
    try:
        await integration.fetch_listing(LISTING_ID, client=fake.client())
    finally:
        os.chdir(working_directory)

    assert list(tmp_path.iterdir()) == []


def test_saved_fixtures_retain_the_real_upstream_shapes() -> None:
    wordpress = wordpress_fixture()
    detail = detail_fixture()
    postcode = postcode_fixture()

    assert wordpress["id"] == 105893
    assert wordpress["_embedded"]["wp:term"][0][0]["taxonomy"] == "property_type"
    assert 'class="single-property-page post-105893"' in detail
    assert 'class="specs"' in detail
    assert 'id="property-map"' in detail
    assert postcode["result"]["admin_district"]


def search_page(
    candidates: list[tuple[str, str]],
    *,
    current_page: int = 1,
    last_page: int = 1,
) -> str:
    cards = "".join(
        f"""
        <div class="property-card map-marker post-{listing_id}">
          <article><header><h2 class="entry-title">
            <a href="{url}">Property {listing_id}</a>
          </h2></header></article>
        </div>
        """
        for listing_id, url in candidates
    )
    pagination = ""
    if last_page > 1:
        links = "".join(
            f'<a class="page-numbers" href="/page/{page}/">{page}</a>'
            for page in range(1, last_page + 1)
            if page != current_page
        )
        pagination = (
            '<div class="pagination">'
            f'<span class="page-numbers current">{current_page}</span>'
            f"{links}</div>"
        )
    return (
        '<section id="properties_overview_list_view">'
        f'{cards}<div class="property-card property-cta-block"></div></section>'
        f"{pagination}"
    )


@pytest.mark.anyio
async def test_discovery_pages_locations_sequentially_and_keeps_first_sighting() -> (
    None
):
    first_url = "https://www.vailwilliams.com/property/first/"
    overlap_url = "https://www.vailwilliams.com/property/overlap-first/"
    later_overlap_url = "https://www.vailwilliams.com/property/overlap-later/"
    outcomes = [
        FakePage(
            search_page(
                [("101", first_url), ("102", overlap_url)],
                current_page=1,
                last_page=2,
            )
        ),
        FakePage(
            search_page(
                [("103", "https://www.vailwilliams.com/property/third/")],
                current_page=2,
                last_page=2,
            )
        ),
        FakePage(
            search_page(
                [
                    ("102", later_overlap_url),
                    ("104", "https://www.vailwilliams.com/property/fourth/"),
                ]
            )
        ),
        *(FakePage(search_page([])) for _ in range(6)),
    ]
    fake = FakeVailWilliams(outcomes)

    discovery = await fake.client().discover_candidates()

    assert discovery.appearances == 5
    assert discovery.source_complete is True
    assert [candidate.listing_id for candidate in discovery.candidates] == [
        "101",
        "102",
        "103",
        "104",
    ]
    assert discovery.candidates[1].listing_url == overlap_url
    assert discovery.candidates[1].source_location == "London"
    assert [url for url, _ in fake.calls[:3]] == [
        config.search_page_url(config.SEARCHES[0], 1),
        config.search_page_url(config.SEARCHES[0], 2),
        config.search_page_url(config.SEARCHES[1], 1),
    ]
    assert len(fake.calls) == 9


@pytest.mark.anyio
async def test_public_scrape_all_uses_saved_detail_and_wordpress_shapes() -> None:
    listing_search = search_page([(LISTING_ID, DETAIL_URL)])
    bulk_postcode = {
        "status": 200,
        "result": [
            {
                "query": "BH11 8PT",
                "result": {
                    "admin_district": "Reading",
                    "admin_county": None,
                    "region": "South East",
                    "pfa": "Thames Valley",
                },
            }
        ],
    }
    fake = FakeVailWilliams(
        [
            FakePage(listing_search),
            *(FakePage(search_page([])) for _ in range(7)),
            FakePage(detail_fixture()),
            FakePage([wordpress_fixture()]),
            FakePage(bulk_postcode),
        ]
    )

    result = await integration.scrape_all(client=fake.client())

    assert result.source_complete is True
    assert [listing.source_listing_id for listing in result.listings] == [LISTING_ID]
    assert result.listings[0].local_authority == "Reading"
    assert result.listings[0].region == "South East"
    assert [url for url, _ in fake.calls[8:]] == [
        DETAIL_URL,
        config.wordpress_batch_url([LISTING_ID]),
        config.POSTCODE_LOOKUP_URL,
    ]
    assert fake.calls[-1][1]["json"] == {"postcodes": ["BH11 8PT"]}


def test_fixed_searches_and_filters_cover_the_agreed_scope() -> None:
    assert [search.name for search in config.SEARCHES] == [
        "London",
        "Essex",
        "Hertfordshire",
        "Berkshire",
        "Buckinghamshire",
        "Kent",
        "Surrey",
        "South East",
    ]
    for search in config.SEARCHES:
        query = parse_qs(
            urlsplit(config.search_page_url(search, 1)).query,
            keep_blank_values=True,
        )
        assert query["property_for_filter[]"] == ["for_sale"]
        assert query["property_type_filter[]"] == [
            str(value) for value in config.SEARCH_PROPERTY_TYPE_IDS
        ]
        assert query["floor_size_max"] == ["30000"]
        assert query["location"] == [search.location]
        assert query["lat"] == [search.latitude]
        assert query["lng"] == [search.longitude]
        assert query["viewport"] == [search.viewport]


def snapshot_listing(
    listing_id: str,
    *,
    price: float,
    property_type: str,
    postcode: str,
    status: str = "available",
    size: float = 10_000,
) -> VailWilliamsListing:
    metadata = WordPressProperty(
        listing_id,
        f"https://www.vailwilliams.com/property/property-{listing_id}/",
        None,
        None,
        (),
    )
    detail = VailWilliamsDetail(
        status=status,
        address=f"Property {listing_id}, {postcode}",
        postcode=postcode,
        latitude=51.5,
        longitude=-0.1,
        transaction_type="buy",
        tenure="freehold",
        price=price,
        price_qualifier="Guide price",
        property_size_sqft=size,
        site_area_acres=None,
        parking_spaces=None,
        parking_description=None,
        description=None,
        key_features=(),
        image_url=None,
        property_types=(property_type,),
    )
    return VailWilliamsListing(metadata, detail, None, None)


KNOWN_POSTCODES = {
    "E1 1AA": PostcodeGeography("Tower Hamlets", "London", None, "Metropolitan Police"),
    "RG1 1AA": PostcodeGeography("Reading", "South East", None, "Thames Valley"),
    "CM1 1AA": PostcodeGeography("Chelmsford", "East of England", "Essex", "Essex"),
    "ME1 1AA": PostcodeGeography("Medway", "South East", None, "Kent"),
    "GU1 1AA": PostcodeGeography("Guildford", "South East", "Surrey", "Surrey"),
    "B1 1AA": PostcodeGeography("Birmingham", "West Midlands", None, "West Midlands"),
}


class CompleteSnapshotClient:
    def __init__(self, listings: list[VailWilliamsListing]) -> None:
        self.listings = {listing.metadata.listing_id: listing for listing in listings}
        self.active_details = 0
        self.maximum_active_details = 0
        self.postcode_requests: list[list[str]] = []

    async def discover_candidates(self) -> VailWilliamsDiscovery:
        candidates = [
            VailWilliamsCandidate(
                listing_id,
                listing.metadata.listing_url,
                "London",
            )
            for listing_id, listing in self.listings.items()
        ]
        return VailWilliamsDiscovery(candidates, len(candidates), True)

    async def fetch_candidate(
        self, candidate: VailWilliamsCandidate
    ) -> VailWilliamsListing:
        self.active_details += 1
        self.maximum_active_details = max(
            self.maximum_active_details, self.active_details
        )
        await asyncio.sleep(0)
        listing = self.listings[candidate.listing_id]
        self.active_details -= 1
        return listing

    async def fetch_wordpress_metadata(
        self, listing_ids: list[str]
    ) -> dict[str, WordPressProperty]:
        return {
            listing_id: replace(
                self.listings[listing_id].metadata,
                listed_at="2026-08-01T00:00:00Z",
                source_updated_at="2026-08-02T00:00:00Z",
            )
            for listing_id in reversed(listing_ids)
        }

    async def verify_postcodes(self, postcodes: list[str]) -> PostcodeVerification:
        self.postcode_requests.append(postcodes)
        return PostcodeVerification(
            geography={
                postcode: KNOWN_POSTCODES.get(postcode) for postcode in postcodes
            },
            verified_batches=1,
        )


@pytest.mark.anyio
async def test_scrape_all_returns_a_complete_verified_deterministic_snapshot() -> None:
    client = CompleteSnapshotClient(
        [
            snapshot_listing(
                "10", price=2_000_000, property_type="Office", postcode="CM1 1AA"
            ),
            snapshot_listing(
                "2", price=2_000_000, property_type="Leisure", postcode="ME1 1AA"
            ),
            snapshot_listing(
                "1", price=1_000_000, property_type="Education", postcode="RG1 1AA"
            ),
            snapshot_listing(
                "20",
                price=7_000_000,
                property_type="Healthcare",
                postcode="E1 1AA",
                status="under_offer",
                size=30_000,
            ),
            snapshot_listing(
                "3",
                price=2_000_000,
                property_type="Industrial / Warehouse",
                postcode="GU1 1AA",
            ),
        ]
    )

    result = await integration.scrape_all(client=client)  # type: ignore[arg-type]

    assert result.source_complete is True
    assert [listing.source_listing_id for listing in result.listings] == [
        "1",
        "2",
        "3",
        "10",
        "20",
    ]
    assert {listing.sector for listing in result.listings} == {
        "Healthcare",
        "Education",
        "Offices",
        "Leisure",
        "Small Industrial Sites",
    }
    assert result.listings[-1].status == "under_offer"
    assert result.listings[-1].property_size_sqft == 30_000
    assert all(
        listing.listed_at == "2026-08-01T00:00:00Z" for listing in result.listings
    )
    assert client.maximum_active_details == 3
    assert client.postcode_requests == [
        [
            "CM1 1AA",
            "ME1 1AA",
            "RG1 1AA",
            "E1 1AA",
            "GU1 1AA",
        ]
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "detail_changes",
    [
        {"price": None, "price_qualifier": None},
        {"price": None, "price_qualifier": "Price on application"},
        {"price": 999_999},
        {"price": 7_000_001},
        {"property_size_sqft": None},
        {"property_size_sqft": 30_001},
        {"transaction_type": "lease"},
        {"status": "unavailable"},
        {"property_types": ("Retail",)},
        {"postcode": None},
        {"postcode": "ZZ1 1ZZ"},
        {"postcode": "B1 1AA"},
    ],
)
async def test_intentional_catalogue_rejections_keep_snapshot_complete(
    detail_changes: dict[str, Any],
) -> None:
    base = snapshot_listing(
        "100",
        price=2_000_000,
        property_type="Office",
        postcode="E1 1AA",
    )
    listing = replace(base, detail=replace(base.detail, **detail_changes))

    result = await integration.scrape_all(  # type: ignore[arg-type]
        client=CompleteSnapshotClient([listing])
    )

    assert result.listings == []
    assert result.source_complete is True


class FailedWordPressClient(CompleteSnapshotClient):
    async def fetch_wordpress_metadata(
        self, listing_ids: list[str]
    ) -> dict[str, WordPressProperty]:
        raise SourceUpstreamError("optional WordPress outage")


@pytest.mark.anyio
async def test_wordpress_enrichment_failure_retains_usable_complete_snapshot() -> None:
    listing = snapshot_listing(
        "100",
        price=2_000_000,
        property_type="Office",
        postcode="E1 1AA",
    )

    result = await integration.scrape_all(  # type: ignore[arg-type]
        client=FailedWordPressClient([listing])
    )

    assert [item.source_listing_id for item in result.listings] == ["100"]
    assert result.listings[0].listed_at is None
    assert result.source_complete is True


@pytest.mark.parametrize(
    ("evidence", "expected_region"),
    [
        (PostcodeGeography("Camden", "London", None, None), "London"),
        (
            PostcodeGeography("Southend-on-Sea", "East of England", None, None),
            "East of England",
        ),
        (
            PostcodeGeography("Watford", "East of England", None, "Hertfordshire"),
            "East of England",
        ),
        (PostcodeGeography("Bracknell Forest", "South East", None, None), "South East"),
        (PostcodeGeography("Milton Keynes", "South East", None, None), "South East"),
        (PostcodeGeography("Medway", "South East", None, None), "South East"),
        (PostcodeGeography("Guildford", "South East", "Surrey", None), "South East"),
        (
            PostcodeGeography("Brighton and Hove", "South East", None, None),
            "South East",
        ),
    ],
)
def test_verified_postcode_evidence_maps_to_canonical_regions(
    evidence: PostcodeGeography,
    expected_region: str,
) -> None:
    assert matched_geography(evidence) == (evidence.local_authority, expected_region)


def test_postcode_outside_every_configured_location_is_not_matched() -> None:
    evidence = PostcodeGeography("Birmingham", "West Midlands", None, "West Midlands")

    assert matched_geography(evidence) is None


class RoutedVailWilliams:
    """Answer requests by URL so failure scripts stay readable.

    A route value may be a list, which is consumed one response per request, or
    a single response reused for every request to that URL.
    """

    def __init__(self, routes: dict[str, Any], default: Any = None) -> None:
        self.routes = dict(routes)
        self.default = default
        self.requested: list[str] = []

    async def fetch_page(self, url: str, **kwargs: Any) -> Any:
        self.requested.append(url)
        outcome = self.routes.get(url, self.default)
        if isinstance(outcome, list):
            outcome = outcome.pop(0)
        if outcome is None:
            outcome = FakePage(search_page([]))
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    async def sleep(self, seconds: float) -> None:
        return None

    def client(self) -> VailWilliamsClient:
        return VailWilliamsClient(self.fetch_page, self.sleep)


def bulk_postcode_page(
    postcodes: list[str],
    *,
    district: str = "Reading",
    region: str = "South East",
) -> dict[str, Any]:
    return {
        "status": 200,
        "result": [
            {
                "query": postcode,
                "result": {
                    "admin_district": district,
                    "admin_county": None,
                    "region": region,
                    "pfa": "Thames Valley",
                },
            }
            for postcode in postcodes
        ],
    }


def snapshot_routes(**overrides: Any) -> dict[str, Any]:
    """Routes for a run that discovers and keeps the saved fixture listing."""
    routes: dict[str, Any] = {
        config.search_page_url(config.SEARCHES[0], 1): FakePage(
            search_page([(LISTING_ID, DETAIL_URL)])
        ),
        DETAIL_URL: FakePage(detail_fixture()),
        config.wordpress_batch_url([LISTING_ID]): FakePage([wordpress_fixture()]),
        config.POSTCODE_LOOKUP_URL: FakePage(bulk_postcode_page(["BH11 8PT"])),
    }
    routes.update(overrides)
    return routes


UNREACHABLE = FakePage("", status=400)


@pytest.mark.anyio
async def test_one_failed_location_keeps_candidates_found_elsewhere() -> None:
    fake = RoutedVailWilliams(
        snapshot_routes(**{config.search_page_url(config.SEARCHES[1], 1): UNREACHABLE})
    )

    result = await integration.scrape_all(client=fake.client())

    assert [listing.source_listing_id for listing in result.listings] == [LISTING_ID]
    assert result.source_complete is False


@pytest.mark.anyio
async def test_a_later_failed_search_page_keeps_earlier_page_candidates() -> None:
    first_page = search_page([(LISTING_ID, DETAIL_URL)], current_page=1, last_page=2)
    fake = RoutedVailWilliams(
        snapshot_routes(
            **{
                config.search_page_url(config.SEARCHES[0], 1): FakePage(first_page),
                config.search_page_url(config.SEARCHES[0], 2): UNREACHABLE,
            }
        )
    )

    result = await integration.scrape_all(client=fake.client())

    assert config.search_page_url(config.SEARCHES[0], 2) in fake.requested
    assert [listing.source_listing_id for listing in result.listings] == [LISTING_ID]
    assert result.source_complete is False


@pytest.mark.anyio
async def test_every_configured_location_failing_is_an_upstream_failure() -> None:
    fake = RoutedVailWilliams({}, default=UNREACHABLE)

    with pytest.raises(SourceUpstreamError):
        await integration.scrape_all(client=fake.client())

    assert len(fake.requested) == len(config.SEARCHES)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("body", "expected_complete"),
    [
        ("<html><body>service unavailable</body></html>", False),
        (None, True),
    ],
    ids=["uninterpretable", "honestly-empty"],
)
async def test_uninterpretable_search_page_is_not_an_honestly_empty_page(
    body: str | None,
    expected_complete: bool,
) -> None:
    page = FakePage(body) if body is not None else FakePage(search_page([]))
    fake = RoutedVailWilliams(
        snapshot_routes(**{config.search_page_url(config.SEARCHES[1], 1): page})
    )

    result = await integration.scrape_all(client=fake.client())

    assert [listing.source_listing_id for listing in result.listings] == [LISTING_ID]
    assert result.source_complete is expected_complete


class ScriptedDetailClient(CompleteSnapshotClient):
    """Give named candidates a scripted detail outcome instead of a page."""

    def __init__(
        self,
        listings: list[VailWilliamsListing],
        outcomes: dict[str, BaseException],
    ) -> None:
        super().__init__(listings)
        self.outcomes = outcomes

    async def fetch_candidate(
        self, candidate: VailWilliamsCandidate
    ) -> VailWilliamsListing:
        outcome = self.outcomes.get(candidate.listing_id)
        if outcome is not None:
            raise outcome
        return await super().fetch_candidate(candidate)


def eligible_listing(listing_id: str, **changes: Any) -> VailWilliamsListing:
    listing = snapshot_listing(
        listing_id,
        price=2_000_000,
        property_type="Office",
        postcode="E1 1AA",
    )
    if not changes:
        return listing
    return replace(listing, detail=replace(listing.detail, **changes))


@pytest.mark.anyio
async def test_one_failed_detail_keeps_siblings_and_marks_the_run_partial() -> None:
    client = ScriptedDetailClient(
        [eligible_listing("1"), eligible_listing("2")],
        {"2": SourceUpstreamError("detail outage")},
    )

    result = await integration.scrape_all(client=client)  # type: ignore[arg-type]

    assert [listing.source_listing_id for listing in result.listings] == ["1"]
    assert result.source_complete is False


@pytest.mark.anyio
async def test_every_detail_failing_is_an_upstream_failure() -> None:
    client = ScriptedDetailClient(
        [eligible_listing("1"), eligible_listing("2")],
        {
            "1": SourceUpstreamError("detail outage"),
            "2": SourceUpstreamError("detail outage"),
        },
    )

    with pytest.raises(SourceUpstreamError):
        await integration.scrape_all(client=client)  # type: ignore[arg-type]


@pytest.mark.anyio
async def test_a_removed_listing_keeps_an_otherwise_complete_snapshot() -> None:
    client = ScriptedDetailClient(
        [eligible_listing("1"), eligible_listing("2")],
        {"2": SourceListingNotFoundError("removed during the run")},
    )

    result = await integration.scrape_all(client=client)  # type: ignore[arg-type]

    assert [listing.source_listing_id for listing in result.listings] == ["1"]
    assert result.source_complete is True


@pytest.mark.anyio
async def test_every_candidate_removed_returns_an_empty_complete_snapshot() -> None:
    client = ScriptedDetailClient(
        [eligible_listing("1"), eligible_listing("2")],
        {
            "1": SourceListingNotFoundError("removed during the run"),
            "2": SourceListingNotFoundError("removed during the run"),
        },
    )

    result = await integration.scrape_all(client=client)  # type: ignore[arg-type]

    assert result.listings == []
    assert result.source_complete is True


@pytest.mark.anyio
async def test_every_candidate_removed_or_filtered_stays_complete() -> None:
    client = ScriptedDetailClient(
        [eligible_listing("1"), eligible_listing("2", price=999_999)],
        {"1": SourceListingNotFoundError("removed during the run")},
    )

    result = await integration.scrape_all(client=client)  # type: ignore[arg-type]

    assert result.listings == []
    assert result.source_complete is True


@pytest.mark.anyio
async def test_removals_do_not_satisfy_the_every_detail_failed_rule() -> None:
    client = ScriptedDetailClient(
        [eligible_listing("1"), eligible_listing("2")],
        {
            "1": SourceListingNotFoundError("removed during the run"),
            "2": SourceUpstreamError("detail outage"),
        },
    )

    result = await integration.scrape_all(client=client)  # type: ignore[arg-type]

    assert result.listings == []
    assert result.source_complete is False


@pytest.mark.anyio
async def test_mixed_removal_and_failure_preserves_usable_listings() -> None:
    client = ScriptedDetailClient(
        [eligible_listing("1"), eligible_listing("2"), eligible_listing("3")],
        {
            "2": SourceListingNotFoundError("removed during the run"),
            "3": SourceUpstreamError("detail outage"),
        },
    )

    result = await integration.scrape_all(client=client)  # type: ignore[arg-type]

    assert [listing.source_listing_id for listing in result.listings] == ["1"]
    assert result.source_complete is False


@pytest.mark.anyio
async def test_one_unmappable_listing_keeps_siblings_and_marks_the_run_partial() -> (
    None
):
    client = CompleteSnapshotClient(
        [eligible_listing("1"), eligible_listing("2", latitude=999.0)]
    )

    result = await integration.scrape_all(client=client)  # type: ignore[arg-type]

    assert [listing.source_listing_id for listing in result.listings] == ["1"]
    assert result.source_complete is False


@pytest.mark.anyio
async def test_cancellation_propagates_instead_of_becoming_a_source_failure() -> None:
    client = ScriptedDetailClient(
        [eligible_listing("1"), eligible_listing("2")],
        {"2": asyncio.CancelledError()},
    )

    with pytest.raises(asyncio.CancelledError):
        await integration.scrape_all(client=client)  # type: ignore[arg-type]


class PartialGeographyClient(CompleteSnapshotClient):
    """Verify only the first requested postcode and fail the rest."""

    async def verify_postcodes(self, postcodes: list[str]) -> PostcodeVerification:
        self.postcode_requests.append(postcodes)
        verified = postcodes[:1]
        return PostcodeVerification(
            geography={
                postcode: KNOWN_POSTCODES.get(postcode) for postcode in verified
            },
            verified_batches=1,
        )


@pytest.mark.anyio
async def test_partial_postcode_failure_keeps_verified_siblings_only() -> None:
    client = PartialGeographyClient(
        [
            eligible_listing("1"),
            eligible_listing("2", postcode="RG1 1AA", address="Property 2, RG1 1AA"),
        ]
    )

    result = await integration.scrape_all(client=client)  # type: ignore[arg-type]

    assert [listing.source_listing_id for listing in result.listings] == ["1"]
    assert result.listings[0].local_authority == "Tower Hamlets"
    assert result.source_complete is False


class UnavailableGeographyClient(CompleteSnapshotClient):
    """Fail every postcode batch, as a postcodes.io outage would."""

    async def verify_postcodes(self, postcodes: list[str]) -> PostcodeVerification:
        self.postcode_requests.append(postcodes)
        return PostcodeVerification(geography={}, verified_batches=0)


@pytest.mark.anyio
async def test_total_postcode_outage_fails_a_run_that_needed_verification() -> None:
    client = UnavailableGeographyClient([eligible_listing("1")])

    with pytest.raises(SourceUpstreamError):
        await integration.scrape_all(client=client)  # type: ignore[arg-type]


@pytest.mark.anyio
async def test_total_postcode_outage_is_ignored_when_nothing_needs_verifying() -> None:
    client = UnavailableGeographyClient([eligible_listing("1", price=999_999)])

    result = await integration.scrape_all(client=client)  # type: ignore[arg-type]

    assert result.listings == []
    assert result.source_complete is True
    assert client.postcode_requests == []


@pytest.mark.anyio
async def test_a_postcode_request_outage_fails_the_public_run() -> None:
    fake = RoutedVailWilliams(
        snapshot_routes(**{config.POSTCODE_LOOKUP_URL: UNREACHABLE})
    )

    with pytest.raises(SourceUpstreamError):
        await integration.scrape_all(client=fake.client())


@pytest.mark.anyio
async def test_every_verified_postcode_outside_scope_returns_empty_and_complete() -> (
    None
):
    fake = RoutedVailWilliams(
        snapshot_routes(
            **{
                config.POSTCODE_LOOKUP_URL: FakePage(
                    bulk_postcode_page(
                        ["BH11 8PT"],
                        district="Birmingham",
                        region="West Midlands",
                    )
                )
            }
        )
    )

    result = await integration.scrape_all(client=fake.client())

    assert result.listings == []
    assert result.source_complete is True


@pytest.mark.anyio
async def test_an_unknown_postcode_is_a_deterministic_rejection() -> None:
    unknown = {"status": 200, "result": [{"query": "BH11 8PT", "result": None}]}
    fake = RoutedVailWilliams(
        snapshot_routes(**{config.POSTCODE_LOOKUP_URL: FakePage(unknown)})
    )

    result = await integration.scrape_all(client=fake.client())

    assert result.listings == []
    assert result.source_complete is True


@pytest.mark.anyio
async def test_one_failed_postcode_batch_withholds_only_its_own_postcodes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "POSTCODE_BATCH_SIZE", 1)
    fake = RoutedVailWilliams(
        {
            config.POSTCODE_LOOKUP_URL: [
                FakePage(bulk_postcode_page(["E1 1AA"])),
                UNREACHABLE,
            ]
        }
    )

    verification = await fake.client().verify_postcodes(["E1 1AA", "RG1 1AA"])

    assert verification.verified_batches == 1
    assert set(verification.geography) == {"E1 1AA"}


@pytest.mark.anyio
async def test_source_failures_stay_safe_and_out_of_returned_listings() -> None:
    client = ScriptedDetailClient(
        [eligible_listing("1"), eligible_listing("2")],
        {"2": SourceUpstreamError("upstream trace and private headers")},
    )

    result = await integration.scrape_all(client=client)  # type: ignore[arg-type]

    assert result.source_complete is False
    assert result.listings[0].source_diagnostics is None
    assert "private" not in result.listings[0].model_dump_json()

    with pytest.raises(SourceUpstreamError) as failure:
        await integration.scrape_all(  # type: ignore[arg-type]
            client=UnavailableGeographyClient([eligible_listing("1")])
        )

    assert str(failure.value) == "Vail Williams postcode verification was unavailable"


class MixedOutcomeClient(ScriptedDetailClient):
    """Leave one named postcode unverified while the rest succeed."""

    def __init__(
        self,
        listings: list[VailWilliamsListing],
        outcomes: dict[str, BaseException],
        unverified: str,
    ) -> None:
        super().__init__(listings, outcomes)
        self.unverified = unverified

    async def verify_postcodes(self, postcodes: list[str]) -> PostcodeVerification:
        self.postcode_requests.append(postcodes)
        return PostcodeVerification(
            geography={
                postcode: KNOWN_POSTCODES.get(postcode)
                for postcode in postcodes
                if postcode != self.unverified
            },
            verified_batches=1,
        )


@pytest.mark.anyio
async def test_run_logging_separates_every_candidate_outcome(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = MixedOutcomeClient(
        [
            eligible_listing("1"),
            eligible_listing("2", price=999_999),
            eligible_listing("3"),
            eligible_listing("4"),
            eligible_listing("5", postcode="RG1 1AA", address="Property 5, RG1 1AA"),
        ],
        {
            "3": SourceListingNotFoundError("removed during the run"),
            "4": SourceUpstreamError("detail outage"),
        },
        unverified="RG1 1AA",
    )

    with caplog.at_level(logging.INFO, logger="ppr_scraper.sources.vailwilliams"):
        result = await integration.scrape_all(client=client)  # type: ignore[arg-type]

    assert [listing.source_listing_id for listing in result.listings] == ["1"]
    assert result.source_complete is False
    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "Vail Williams listing was removed during the run" in message
        and "listing=3" in message
        for message in messages
    )
    assert any(
        "Vail Williams listing detail failed" in message and "listing=4" in message
        for message in messages
    )
    assert any(
        "Vail Williams listing geography could not be verified" in message
        and "listing=5" in message
        for message in messages
    )
    assert any(
        "Vail Williams scrape completed" in message
        and "candidates=5" in message
        and "discovery_complete=True" in message
        and "fetched=3" in message
        and "removed=1" in message
        and "failed=1" in message
        and "filtered=1" in message
        and "unverified=1" in message
        and "usable=1" in message
        and "source_complete=False" in message
        for message in messages
    )
    for message in messages:
        assert "E1 1AA" not in message
        assert "detail outage" not in message


@pytest.mark.anyio
async def test_discovery_failure_logging_names_the_affected_location(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = RoutedVailWilliams(
        snapshot_routes(**{config.search_page_url(config.SEARCHES[1], 1): UNREACHABLE})
    )

    with caplog.at_level(logging.INFO, logger="ppr_scraper.sources.vailwilliams"):
        result = await integration.scrape_all(client=fake.client())

    assert result.source_complete is False
    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "Vail Williams location discovery failed" in message
        and "location=Essex" in message
        for message in messages
    )
    assert any(
        "Vail Williams discovery completed" in message and "complete=False" in message
        for message in messages
    )


@pytest.mark.anyio
async def test_total_discovery_outage_logging_stays_source_safe(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = RoutedVailWilliams({}, default=UNREACHABLE)

    with (
        caplog.at_level(logging.INFO, logger="ppr_scraper.sources.vailwilliams"),
        pytest.raises(SourceUpstreamError) as failure,
    ):
        await integration.scrape_all(client=fake.client())

    assert str(failure.value) == "Every configured Vail Williams location failed"
    assert any(
        "Vail Williams discovery unavailable" in record.getMessage()
        and "successful=0" in record.getMessage()
        for record in caplog.records
    )
