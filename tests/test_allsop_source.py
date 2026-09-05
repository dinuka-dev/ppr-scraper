import json
import logging
import os
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from ppr_scraper.sources import allsop
from ppr_scraper.sources.allsop import config, integration
from ppr_scraper.sources.allsop.client import AllsopClient
from ppr_scraper.sources.allsop.mapping import map_listing
from ppr_scraper.sources.allsop.models import AllsopLot
from ppr_scraper.sources.allsop.parsing import (
    normalize_status,
    normalize_tenure,
    parse_building_size,
    parse_price_evidence,
    parse_site_area_acres,
)
from ppr_scraper.sources.allsop.review_evidence import matched_locations
from ppr_scraper.sources.errors import (
    SourceListingNotFoundError,
    SourceUpstreamError,
)

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "allsop"
LISTING_ID = "161f0812-9afa-11f1-a66e-0242ac110002"
USE_FIXTURE = object()


class FakeResponse:
    def __init__(self, payload: Any, status: int = 200) -> None:
        self._payload = payload
        self.status = status

    def json(self) -> Any:
        return self._payload


def fixture_detail() -> dict[str, Any]:
    return json.loads(
        (FIXTURE_DIR / "detail_response.json").read_text(encoding="utf-8")
    )


class FakeAllsop:
    """Answer each request from a script and record how requests were paced."""

    def __init__(self, outcomes: list[Any]) -> None:
        self._outcomes = list(outcomes)
        self.events: list[tuple[str, Any]] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def fetch_page(self, url: str, **kwargs: Any) -> Any:
        self.events.append(("request", url))
        self.calls.append((url, kwargs))
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def sleep(self, seconds: float) -> None:
        self.events.append(("sleep", seconds))

    @property
    def sleeps(self) -> list[float]:
        return [value for kind, value in self.events if kind == "sleep"]

    def client(self) -> AllsopClient:
        return AllsopClient(self.fetch_page, self.sleep)


def fake_client(
    payload: Any = USE_FIXTURE,
    *,
    status: int = 200,
) -> tuple[AllsopClient, list[tuple[str, dict[str, Any]]]]:
    """Answer every attempt with the same response and never sleep for real."""
    response_payload = fixture_detail() if payload is USE_FIXTURE else payload
    fake = FakeAllsop(
        [FakeResponse(response_payload, status)] * config.MAX_REQUEST_ATTEMPTS
    )
    return fake.client(), fake.calls


@pytest.mark.anyio
async def test_public_fetch_listing_uses_the_direct_uuid_endpoint() -> None:
    client, calls = fake_client()

    listing = await integration.fetch_listing(LISTING_ID, client=client)

    assert listing.source == "allsop"
    assert listing.source_listing_id == LISTING_ID
    assert listing.listing_url == (
        "https://www.allsop.co.uk/lot-overview/lot/r260917-168"
    )
    assert listing.status == "available"
    assert listing.address == "Harold Road, London"
    assert listing.postcode == "NW10 7BG"
    assert listing.tenure == "freehold"
    assert listing.transaction_type == "buy"
    assert listing.price == 160_000
    assert listing.price_qualifier == "Guide price plus"
    assert listing.property_size_sqft == 973
    assert listing.region == "London"
    assert listing.sector is None
    assert [url for url, _ in calls] == [config.lot_version_url(LISTING_ID)]
    assert calls[0][1]["timeout"] == 30


@pytest.mark.anyio
async def test_invalid_uuid_is_not_requested() -> None:
    client, calls = fake_client()

    with pytest.raises(SourceListingNotFoundError, match="UUID"):
        await integration.fetch_listing("not-a-uuid", client=client)

    assert calls == []


@pytest.mark.anyio
@pytest.mark.parametrize("status", [404, 410])
async def test_missing_http_status_is_listing_not_found(status: int) -> None:
    client, calls = fake_client(status=status)

    with pytest.raises(SourceListingNotFoundError, match="not found"):
        await integration.fetch_listing(LISTING_ID, client=client)

    assert len(calls) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("status", [302, 400, 429, 500])
async def test_other_http_failures_are_upstream_failures(status: int) -> None:
    client, _ = fake_client(status=status)

    with pytest.raises(SourceUpstreamError, match="unsuccessful"):
        await integration.fetch_listing(LISTING_ID, client=client)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {},
        {"version": None},
        {"version": {}},
        {"version": {"allsop_lotid": "not-a-uuid", "allsop_name": "R260917 168"}},
        {
            "version": {
                "allsop_lotid": "117cd2ce-59d5-11f1-a476-0242ac110002",
                "allsop_name": "R260917 168",
            }
        },
        {"version": {"allsop_lotid": LISTING_ID}},
        {"version": {"allsop_lotid": LISTING_ID, "allsop_name": "bad ref"}},
    ],
)
async def test_malformed_detail_responses_are_upstream_failures(payload: Any) -> None:
    client, _ = fake_client(payload)

    with pytest.raises(SourceUpstreamError, match="could not be parsed"):
        await integration.fetch_listing(LISTING_ID, client=client)


def test_request_configuration_stays_conservative() -> None:
    assert config.REQUEST_DELAY_SECONDS == 0.8
    assert config.FETCH_TIMEOUT_SECONDS == 30
    assert config.MAX_REQUEST_ATTEMPTS == 3
    assert [config.retry_backoff_seconds(failed) for failed in (1, 2)] == [2.0, 4.0]


@pytest.mark.anyio
async def test_each_request_waits_before_it_is_sent() -> None:
    fake = FakeAllsop([FakeResponse(fixture_detail())])

    await integration.fetch_listing(LISTING_ID, client=fake.client())

    assert fake.events == [
        ("sleep", config.REQUEST_DELAY_SECONDS),
        ("request", config.lot_version_url(LISTING_ID)),
    ]


@pytest.mark.anyio
async def test_requests_are_paced_one_at_a_time() -> None:
    fake = FakeAllsop([FakeResponse(fixture_detail()) for _ in range(2)])
    client = fake.client()

    await integration.fetch_listing(LISTING_ID, client=client)
    await integration.fetch_listing(LISTING_ID, client=client)

    url = config.lot_version_url(LISTING_ID)
    assert fake.events == [
        ("sleep", config.REQUEST_DELAY_SECONDS),
        ("request", url),
        ("sleep", config.REQUEST_DELAY_SECONDS),
        ("request", url),
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "failure",
    [
        FakeResponse(None, 429),
        FakeResponse(None, 500),
        FakeResponse(None, 503),
        TimeoutError("timed out"),
        ConnectionError("connection reset"),
    ],
)
async def test_transient_failures_are_retried_until_one_succeeds(
    failure: Any,
) -> None:
    fake = FakeAllsop([failure, FakeResponse(fixture_detail())])

    listing = await integration.fetch_listing(LISTING_ID, client=fake.client())

    assert listing.source_listing_id == LISTING_ID
    assert fake.sleeps == [config.REQUEST_DELAY_SECONDS, 2.0]
    assert len(fake.calls) == 2


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("failure", "message"),
    [
        (FakeResponse(None, 429), "unsuccessful"),
        (FakeResponse(None, 500), "unsuccessful"),
        (TimeoutError("timed out"), "request failed"),
        (ConnectionError("connection reset"), "request failed"),
    ],
)
async def test_retries_stop_after_the_third_attempt(
    failure: Any,
    message: str,
) -> None:
    fake = FakeAllsop([failure] * config.MAX_REQUEST_ATTEMPTS)

    with pytest.raises(SourceUpstreamError, match=message):
        await integration.fetch_listing(LISTING_ID, client=fake.client())

    assert len(fake.calls) == config.MAX_REQUEST_ATTEMPTS
    assert fake.sleeps == [config.REQUEST_DELAY_SECONDS, 2.0, 4.0]


@pytest.mark.anyio
@pytest.mark.parametrize("status", [302, 400, 403])
async def test_permanent_client_statuses_are_not_retried(status: int) -> None:
    fake = FakeAllsop([FakeResponse(None, status)])

    with pytest.raises(SourceUpstreamError, match="unsuccessful"):
        await integration.fetch_listing(LISTING_ID, client=fake.client())

    assert len(fake.calls) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("status", [404, 410])
async def test_missing_listing_statuses_are_not_retried(status: int) -> None:
    fake = FakeAllsop([FakeResponse(None, status)])

    with pytest.raises(SourceListingNotFoundError, match="not found"):
        await integration.fetch_listing(LISTING_ID, client=fake.client())

    assert len(fake.calls) == 1


def test_public_package_exports_allsops_own_operations() -> None:
    assert allsop.fetch_listing is integration.fetch_listing
    assert allsop.scrape_all is integration.scrape_all


def test_saved_fixture_keeps_the_real_allsop_detail_shape() -> None:
    payload = fixture_detail()

    assert payload["version"]["allsop_lotid"] == LISTING_ID
    assert payload["version"]["allsop_name"] == "R260917 168"
    assert "lot" in payload["version"]


def price_version(
    text: str | None,
    *,
    lower: object = None,
    upper: object = None,
    available: object = None,
    available_tick: object = None,
) -> dict[str, Any]:
    return {
        "allsop_available_price": available,
        "available_at_tick_to_check": available_tick,
        "lot": {
            "guide_price_text": text,
            "guide_price_lower": lower,
            "guide_price_upper": upper,
        },
    }


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        (price_version("Guide Price £1,000,000"), (1_000_000, None, "Guide price")),
        (price_version("£1.25M+"), (1_250_000, None, "Guide price plus")),
        (
            price_version("£1,000,000 - £1,500,000"),
            (1_000_000, 1_500_000, "Guide price range"),
        ),
        (
            price_version("£1,000,000 - 1,500,000"),
            (1_000_000, 1_500_000, "Guide price range"),
        ),
        (
            price_version("£1m to £1.2m"),
            (1_000_000, 1_200_000, "Guide price range"),
        ),
        (
            price_version("£2m+", available="£1.8m", available_tick=True),
            (1_800_000, None, "Available at"),
        ),
    ],
)
def test_verified_price_terms_are_kept_as_explicit_evidence(
    version: dict[str, Any], expected: tuple[float, float | None, str]
) -> None:
    evidence = parse_price_evidence(version)

    assert evidence.verified is True
    assert (evidence.lower, evidence.upper, evidence.qualifier) == expected


def test_dormant_available_at_price_does_not_override_the_guide() -> None:
    evidence = parse_price_evidence(
        price_version("£2m+", available="£1.8m", available_tick=False)
    )

    assert evidence.verified is True
    assert (evidence.lower, evidence.upper, evidence.qualifier) == (
        2_000_000,
        None,
        "Guide price plus",
    )


@pytest.mark.parametrize(
    ("text", "qualifier"),
    [
        ("POA", "POA"),
        ("TBA", "TBA"),
        ("Price on application", "Price on application"),
        ("Refer to auctioneer", "Unverified price"),
        (None, "Guide price"),
    ],
)
def test_unverified_price_text_overrides_stale_numeric_values(
    text: str | None, qualifier: str | None
) -> None:
    evidence = parse_price_evidence(price_version(text, lower=2_000_000))

    assert evidence.verified is (text is None)
    if text is None:
        assert evidence.lower == 2_000_000
    else:
        assert evidence.lower is None
    assert evidence.upper is None
    assert evidence.qualifier == qualifier


def test_missing_price_has_no_evidence() -> None:
    evidence = parse_price_evidence(price_version(None))

    assert evidence.verified is False
    assert evidence.lower is None
    assert evidence.qualifier is None


def test_price_limit_checks_both_range_bounds_inclusively() -> None:
    accepted = parse_price_evidence(price_version("£1m - £7m"))
    low = parse_price_evidence(price_version("£999,999 - £2m"))
    high = parse_price_evidence(price_version("£2m - £7,000,001"))

    assert accepted.is_within(config.PRICE_MIN, config.PRICE_MAX)
    assert not low.is_within(config.PRICE_MIN, config.PRICE_MAX)
    assert not high.is_within(config.PRICE_MIN, config.PRICE_MAX)


def area_version(
    accommodation: list[str] | None = None,
    *,
    square_foot: object = None,
    features: list[str] | None = None,
    description: list[str] | None = None,
    tenancy_table: object = None,
    tenancy_table_2: object = None,
) -> dict[str, Any]:
    def bullets(values: list[str] | None) -> list[dict[str, str]]:
        return [{"value": value} for value in values or []]

    return {
        "lot": {
            "square_foot": square_foot,
            "tenancy_table": tenancy_table,
            "tenancy_table_2": tenancy_table_2,
        },
        "accommodation_bullets": bullets(accommodation),
        "features": bullets(features),
        "description": bullets(description),
    }


def accommodation_table(
    rows: list[dict[str, object]],
    *area_headers: dict[str, object],
) -> str:
    return json.dumps(
        {
            "rows": rows,
            "headers": [
                {"label": "Accommodation", "key": "accom", "multiple": True},
                *area_headers,
            ],
        }
    )


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        (area_version(square_foot=30_000), 30_000),
        (area_version(features=["Total accommodation is 100 sq m"]), 1_076.39),
        (
            area_version(features=["GIA approximately 100 sq m (1,076 sq ft)"]),
            1_076,
        ),
        (
            area_version(["Ground Floor: 1,000 sq ft", "First Floor: 500 sq ft"]),
            1_500,
        ),
        (
            area_version(
                ["Ground Floor NIA: 900 sq ft", "Ground Floor GIA: 1,000 sq ft"]
            ),
            1_000,
        ),
        (area_version(["Ground Floor: 1,000-1,200 sq ft"]), 1_200),
    ],
)
def test_supported_building_measurements_establish_a_total(
    version: dict[str, Any], expected: float
) -> None:
    evidence = parse_building_size(version)

    assert evidence.square_feet == expected
    assert evidence.minimum_square_feet == expected


def test_real_metric_tenancy_table_establishes_a_building_total() -> None:
    table = accommodation_table(
        [{"accom": ["Ground Floor", "First Floor"], "nia": ["100", "50"]}],
        {
            "label": "Approx NIA",
            "key": "nia",
            "dimensions": "sq m/sq ft",
            "multiple": True,
        },
    )

    evidence = parse_building_size(area_version(tenancy_table=table))

    assert evidence.square_feet == 1_614.58
    assert evidence.minimum_square_feet == 1_614.58


def test_imperial_tenancy_table_values_are_not_converted_as_metric() -> None:
    table = accommodation_table(
        [
            {"accom": "Ground Floor", "gia": "1,000"},
            {"accom": "First Floor", "gia": "500 (1)"},
        ],
        {"label": "Approx GIA", "key": "gia", "dimensions": "sq ft/sq m"},
    )

    evidence = parse_building_size(area_version(tenancy_table=table))

    assert evidence.square_feet == 1_500


def test_nia_and_gia_columns_are_not_added_together() -> None:
    table = accommodation_table(
        [
            {"accom": "Ground Floor", "nia": "900", "gia": "1,000"},
            {"accom": "First Floor", "nia": "500", "gia": "600"},
        ],
        {"label": "Approx NIA", "key": "nia", "dimensions": "sq ft"},
        {"label": "Approx GIA", "key": "gia", "dimensions": "sq ft"},
    )

    evidence = parse_building_size(area_version(tenancy_table=table))

    assert evidence.square_feet == 1_600
    assert evidence.minimum_square_feet == 1_600


def test_two_tenancy_schedules_are_combined() -> None:
    first = accommodation_table(
        [{"accom": "Commercial", "nia": "1,000"}],
        {"label": "Approx NIA", "key": "nia", "dimensions": "sq ft"},
    )
    second = accommodation_table(
        [{"accom": "Residential", "gia": "500"}],
        {"label": "Approx GIA", "key": "gia", "dimensions": "sq ft"},
    )

    evidence = parse_building_size(
        area_version(tenancy_table=first, tenancy_table_2=second)
    )

    assert evidence.square_feet == 1_500


def test_incomplete_tenancy_table_is_only_lower_bound_evidence() -> None:
    table = accommodation_table(
        [
            {"accom": "Ground Floor", "nia": "20,000"},
            {"accom": "First Floor", "nia": "TBC"},
        ],
        {"label": "Approx NIA", "key": "nia", "dimensions": "sq ft"},
    )

    evidence = parse_building_size(area_version(tenancy_table=table))

    assert evidence.square_feet is None
    assert evidence.minimum_square_feet == 20_000
    assert not evidence.is_within(config.MAX_SIZE_SQ_FT)


def test_partial_table_over_the_limit_overrides_a_smaller_explicit_total() -> None:
    table = accommodation_table(
        [
            {"accom": "Ground Floor", "nia": "30,001"},
            {"accom": "First Floor", "nia": None},
        ],
        {"label": "Approx NIA", "key": "nia", "dimensions": "sq ft"},
    )

    evidence = parse_building_size(
        area_version(square_foot=25_000, tenancy_table=table)
    )

    assert evidence.square_feet == 25_000
    assert evidence.minimum_square_feet == 30_001
    assert not evidence.is_within(config.MAX_SIZE_SQ_FT)


def test_site_area_is_not_added_to_building_accommodation() -> None:
    evidence = parse_building_size(
        area_version(
            ["Ground Floor: 2,000 sq ft", "Site Area: 1 acre"],
        )
    )

    assert evidence.square_feet == 2_000


def test_incomplete_table_is_only_lower_bound_evidence() -> None:
    evidence = parse_building_size(
        area_version(
            ["Ground Floor: 20,000 sq ft", "First Floor: TBC"],
        )
    )

    assert evidence.square_feet is None
    assert evidence.minimum_square_feet == 20_000
    assert not evidence.is_within(config.MAX_SIZE_SQ_FT)


def test_partial_table_can_still_prove_the_size_limit_is_exceeded() -> None:
    evidence = parse_building_size(
        area_version(
            ["Ground Floor: 30,001 sq ft", "First Floor: not measured"],
        )
    )

    assert evidence.square_feet is None
    assert evidence.proves_over(config.MAX_SIZE_SQ_FT)


def test_separate_whole_property_total_rescues_an_incomplete_table() -> None:
    evidence = parse_building_size(
        area_version(
            ["Ground Floor: 1,000 sq ft", "First Floor: TBC"],
            features=["Total accommodation extends to 2,500 sq ft"],
        )
    )

    assert evidence.square_feet == 2_500


def test_largest_supported_whole_property_total_wins() -> None:
    evidence = parse_building_size(
        area_version(
            ["Total GIA: 8,673 sq ft"],
            square_foot=3_730,
            features=["Total accommodation is 8,500 sq ft"],
        )
    )

    assert evidence.square_feet == 8_673


def test_size_boundary_is_inclusive() -> None:
    at_limit = parse_building_size(area_version(square_foot=30_000))
    over_limit = parse_building_size(area_version(square_foot=30_001))

    assert at_limit.is_within(config.MAX_SIZE_SQ_FT)
    assert not over_limit.is_within(config.MAX_SIZE_SQ_FT)
    assert over_limit.proves_over(config.MAX_SIZE_SQ_FT)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("The property occupies a site of 1.25 acres", 1.25),
        ("Site area approximately 0.5 hectares", 1.2355),
        ("The lot comprises a site of 4,046.8564 sq m", 1.0),
    ],
)
def test_subject_site_area_is_mapped_separately(text: str, expected: float) -> None:
    assert parse_site_area_acres(area_version(features=[text])) == expected


def test_nearby_land_is_not_attributed_to_the_property() -> None:
    version = area_version(
        features=["A nearby 10 acre public park lies opposite the property"]
    )

    assert parse_site_area_acres(version) is None


def test_building_and_site_areas_in_one_statement_remain_separate() -> None:
    version = area_version(
        features=[
            "The property comprises a 50,000 sq ft warehouse on a site of "
            "4,046.8564 sq m"
        ]
    )

    assert parse_building_size(version).square_feet == 50_000
    assert parse_site_area_acres(version) == 1.0


@pytest.mark.parametrize(
    ("source_status", "expected"),
    [
        ("Available", "available"),
        ("Unsold", "available"),
        ("For Sale", "available"),
        ("Under Offer", "under_offer"),
        ("under-offer prior", "under_offer"),
        ("Sold", "unavailable"),
        ("Withdrawn", "unavailable"),
        ("Removed", "unavailable"),
        ("something new", "unavailable"),
    ],
)
def test_status_normalization(source_status: str, expected: str) -> None:
    assert normalize_status(source_status) == expected


def test_hidden_lot_is_unavailable() -> None:
    assert normalize_status("Available", show_on_website=False) == "unavailable"


@pytest.mark.parametrize(
    ("source_tenure", "expected"),
    [
        ("Freehold", "freehold"),
        ("Long Leasehold", "leasehold"),
        ("Virtual Freehold", "leasehold"),
        ("Share of Freehold", "share_of_freehold"),
        ("Tenancy details unavailable", "unknown"),
    ],
)
def test_tenure_normalization(source_tenure: str, expected: str) -> None:
    assert normalize_tenure(source_tenure) == expected


def test_available_listing_without_verified_size_is_downgraded_to_unknown() -> None:
    version = fixture_detail()["version"]
    version["lot"].pop("square_foot")

    listing = map_listing(AllsopLot(LISTING_ID, "r260917-168", version))

    assert listing.status == "unknown"
    assert listing.property_size_sqft is None


def test_available_listing_without_address_is_downgraded_to_unknown() -> None:
    version = fixture_detail()["version"]
    for key in (
        "allsop_propertyaddress1",
        "allsop_propertyaddress2",
        "allsop_propertyaddress3",
        "allsop_propertytown",
        "allsop_propertycounty",
    ):
        version.pop(key, None)

    listing = map_listing(AllsopLot(LISTING_ID, "r260917-168", version))

    assert listing.status == "unknown"
    assert listing.address is None


def test_town_alone_is_not_treated_as_a_property_address() -> None:
    version = fixture_detail()["version"]
    for key in (
        "allsop_propertyaddress1",
        "allsop_propertyaddress2",
        "allsop_propertyaddress3",
        "allsop_propertyname",
        "allsop_propertyno",
    ):
        version.pop(key, None)

    listing = map_listing(AllsopLot(LISTING_ID, "r260917-168", version))

    assert version["allsop_propertytown"] == "London"
    assert listing.status == "unknown"
    assert listing.address is None


def test_internal_price_bounds_and_source_text_do_not_leak() -> None:
    version = fixture_detail()["version"]
    version["lot"].update(
        {
            "guide_price_text": "£1m - £1.5m",
            "guide_price_lower": 1_000_000,
            "guide_price_upper": 1_500_000,
        }
    )

    listing = map_listing(AllsopLot(LISTING_ID, "r260917-168", version))
    dumped = listing.model_dump()

    assert listing.price == 1_000_000
    assert "price_upper" not in dumped
    assert "source_price_text" not in dumped
    assert listing.source_diagnostics is None


def source_bullets(*values: str) -> list[dict[str, str]]:
    return [{"value": value} for value in values]


def mapped_review_version(**updates: Any) -> Any:
    version = fixture_detail()["version"]
    version.update(updates)
    return map_listing(AllsopLot(LISTING_ID, "r260917-168", version))


def test_review_fields_are_mapped_from_real_detail_shapes() -> None:
    deleted_image = "114433b6-8e78-11f0-9e25-0242ac110002"
    primary_image = "32eb8876-9227-11f0-9e25-0242ac110002"
    listing = mapped_review_version(
        allsop_propertyno="eb0cc970-9af9-11f1-b1d2-0242ac110002",
        allsop_propertyaddress3="Willesden",
        allsop_propertybyline="Freehold Mixed-Use Office Investment",
        allsop_property={
            "allsop_housenoname": "59",
            "allsop_latitude": "51.531044675277",
            "allsop_longitude": "-0.26285352202288",
            "allsop_regioncode": "Greater London,",
            "updated_at": "2026-09-02T08:46:10Z",
        },
        property={"updated_at": "2026-09-02T09:00:00+00:00"},
        description=source_bullets(
            "<p>The property is <strong>self-contained</strong> &amp; secure.</p>",
            "The car park has 12 allocated spaces.",
        ),
        features=source_bullets(
            "**Office accommodation** over two floors",
            "~~Six Week Completion Available~~",
        ),
        lot_values=source_bullets(
            "Local Authority: London Borough of Brent",
        ),
        images=[
            {
                "type": "featured",
                "sort_order": -1,
                "deleted": True,
                "file_id": deleted_image,
            },
            {
                "type": "floorplan",
                "sort_order": 0,
                "deleted": False,
                "file_id": deleted_image,
            },
            {
                "type": "featured",
                "sort_order": 1,
                "deleted": False,
                "file_id": primary_image,
            },
        ],
        updated_at="2026-09-02T08:30:00Z",
    )

    assert listing.address == "59 Harold Road, Willesden, London"
    assert listing.latitude == 51.531044675277
    assert listing.longitude == -0.26285352202288
    assert listing.property_type is None
    assert listing.description == (
        "The property is self-contained & secure.\n\n"
        "The car park has 12 allocated spaces."
    )
    assert listing.key_features == [
        "Office accommodation over two floors",
        "Six Week Completion Available",
    ]
    assert listing.parking_spaces == 12
    assert listing.parking_description == "The car park has 12 allocated spaces."
    assert listing.local_authority == "London Borough of Brent"
    assert listing.image_url == f"https://www.allsop.co.uk/api/file/{primary_image}"
    assert listing.source_updated_at == "2026-09-02T09:00:00Z"
    assert listing.listed_at is None


@pytest.mark.parametrize(
    ("county", "region_tag", "expected_matches", "expected_region"),
    [
        ("Greater London", "South East", ["London"], "London"),
        ("Essex", "South East", ["Essex"], "East of England"),
        (
            "Hertfordshire",
            "South East",
            ["Hertfordshire"],
            "East of England",
        ),
        ("Berkshire", None, ["Berkshire", "South East"], "South East"),
        ("East Sussex", None, ["South East"], "South East"),
        ("Nottinghamshire", "South East", [], None),
    ],
)
def test_county_detail_controls_location_before_broad_region_tags(
    county: str,
    region_tag: str | None,
    expected_matches: list[str],
    expected_region: str | None,
) -> None:
    version = fixture_detail()["version"]
    version["allsop_propertycounty"] = county
    version["allsop_propertyregion"] = region_tag

    listing = map_listing(AllsopLot(LISTING_ID, "r260917-168", version))

    assert matched_locations(version) == expected_matches
    assert listing.region == expected_region


def test_specific_region_tag_wins_over_broad_south_east_fallback() -> None:
    version = fixture_detail()["version"]
    version.pop("allsop_propertycounty", None)
    version["allsop_propertytown"] = "Chelmsford"
    version["allsop_propertyregion"] = "South East, Essex"

    listing = map_listing(AllsopLot(LISTING_ID, "r260917-168", version))

    assert matched_locations(version) == ["Essex", "South East"]
    assert listing.region == "East of England"


def test_primary_subject_evidence_precedes_wider_narrative_classification() -> None:
    listing = mapped_review_version(
        allsop_propertybyline="Freehold Office Investment",
        description=source_bullets("The property includes a ground floor hotel"),
        features=source_bullets("Former care home accommodation"),
    )

    assert (listing.sector, listing.sub_sector) == ("Offices", "office")


def test_accommodation_precedes_description_and_features() -> None:
    listing = mapped_review_version(
        allsop_propertybyline="Freehold Mixed-Use Investment",
        accommodation_bullets=source_bullets("First Floor: Office accommodation"),
        description=source_bullets("The property comprises a hotel"),
        features=source_bullets("Ground floor pharmacy"),
    )

    assert (listing.sector, listing.sub_sector) == ("Offices", "office")


def test_commercial_type_values_use_canonical_sub_sector_vocabulary() -> None:
    listing = mapped_review_version(
        allsop_propertybyline="Freehold Investment",
        lot_values=[
            {"type": "type", "key": "Residential", "value": "Development"},
            {
                "type": "type",
                "key": "Commercial",
                "value": "Industrial_Light Industrial",
            },
        ],
    )

    assert listing.property_type == "Industrial Light Industrial"
    assert (listing.sector, listing.sub_sector) == (
        "Small Industrial Sites",
        "light_industrial",
    )


@pytest.mark.parametrize(
    "text",
    [
        "Nearby occupiers include a pharmacy, nursery and offices",
        "The property is located between a university campus and a hospital",
        "Potential for future care home or hotel use, subject to planning",
        "May be suitable for use as a restaurant",
    ],
)
def test_nearby_and_speculative_uses_do_not_classify_the_property(text: str) -> None:
    listing = mapped_review_version(
        allsop_propertybyline="Freehold Investment",
        description=source_bullets(text),
        features=[],
    )

    assert listing.sector is None
    assert listing.sub_sector is None


def test_actual_mixed_use_component_can_classify_the_property() -> None:
    listing = mapped_review_version(
        allsop_propertybyline="Freehold Mixed-Use Investment",
        features=source_bullets(
            "The property comprises four shops, a pharmacy, offices and two flats"
        ),
    )

    assert (listing.sector, listing.sub_sector) == ("Healthcare", "healthcare")


def test_actual_component_before_speculative_clause_still_classifies() -> None:
    listing = mapped_review_version(
        allsop_propertybyline="Freehold Mixed-Use Investment",
        features=source_bullets(
            "The property comprises offices with potential for residential conversion"
        ),
    )

    assert (listing.sector, listing.sub_sector) == ("Offices", "office")


def test_nearby_public_parking_is_ignored_in_favour_of_subject_parking() -> None:
    listing = mapped_review_version(
        features=source_bullets(
            "The property is adjacent to a supermarket with a public car park",
            "The property benefits from parking for 9 cars",
        )
    )

    assert listing.parking_spaces == 9
    assert listing.parking_description == (
        "The property benefits from parking for 9 cars"
    )


def test_council_url_alone_does_not_guess_a_local_authority() -> None:
    listing = mapped_review_version(
        lot_values=source_bullets(
            "Local Authority: https://www.hounslow.gov.uk/planning"
        )
    )

    assert listing.local_authority is None


def test_named_council_is_extracted_from_source_text() -> None:
    listing = mapped_review_version(
        lot_values=source_bullets(
            "All enquiries should be made with Nottingham City Council "
            "(www.nottinghamcity.gov.uk/planning)"
        )
    )

    assert listing.local_authority == "Nottingham City Council"


def test_latest_valid_source_update_includes_addendum_changes() -> None:
    version = fixture_detail()["version"]
    version["updated_at"] = "2025-09-20T08:00:00+01:00"
    version["allsop_property"] = {"updated_at": "not-a-date"}
    version["property"] = {"updated_at": "2025-09-19T12:00:00Z"}
    version["lot"].update(
        {
            "updated_at": "2025-09-20T08:30:00Z",
            "live_addendum_updated_at": "2025-09-22 20:39:43",
        }
    )

    listing = map_listing(AllsopLot(LISTING_ID, "r260917-168", version))

    assert listing.source_updated_at == "2025-09-22T20:39:43Z"
    assert listing.listed_at is None


def test_missing_review_evidence_stays_empty_or_null() -> None:
    listing = mapped_review_version()

    assert listing.latitude is None
    assert listing.longitude is None
    assert listing.property_type is None
    assert listing.description is None
    assert listing.key_features == []
    assert listing.parking_spaces is None
    assert listing.parking_description is None
    assert listing.image_url is None
    assert listing.source_updated_at is None


CATALOGUE_LOT_ID = "d6020ffe-7137-11f1-b818-0242ac110002"
SECOND_LOT_ID = "f2b7b3c4-7b91-11f1-aff8-0242ac110002"


def fixture_catalogue_detail() -> dict[str, Any]:
    return json.loads(
        (FIXTURE_DIR / "catalogue_detail_response.json").read_text(encoding="utf-8")
    )


def fixture_search_page() -> dict[str, Any]:
    return json.loads(
        (FIXTURE_DIR / "search_response.json").read_text(encoding="utf-8")
    )


def search_page(listing_ids: list[str], total: int | None = None) -> dict[str, Any]:
    """Build one search page from the saved card shape."""
    card = fixture_search_page()["data"]["results"][0]
    results = [{**card, "allsop_lotid": listing_id} for listing_id in listing_ids]
    return {
        "data": {
            "results": results,
            "total": len(listing_ids) if total is None else total,
        },
        "search-uuid": "6b2f0f4a-a878-11f1-9c76-0242ac110002",
    }


def catalogue_detail(listing_id: str, **version_changes: Any) -> dict[str, Any]:
    """Build one eligible detail payload, overridden with the given changes."""
    payload = fixture_catalogue_detail()
    version = payload["version"]
    version["allsop_lotid"] = listing_id
    lot_changes = version_changes.pop("lot", {})
    version.update(version_changes)
    version["lot"].update(lot_changes)
    return payload


class FakeAllsopSite:
    """Answer search and detail requests from saved payloads, keyed by URL."""

    def __init__(
        self,
        pages: dict[str | None, list[dict[str, Any]]],
        details: dict[str, Any] | None = None,
    ) -> None:
        self._pages = pages
        self._details = details or {}
        self.requests: list[str] = []

    async def fetch_page(self, url: str, **_: Any) -> Any:
        self.requests.append(url)
        for scope, pages in self._pages.items():
            for page, payload in enumerate(pages, start=1):
                if url == config.search_url(scope, page):
                    return FakeResponse(payload)
        for listing_id, outcome in self._details.items():
            if url == config.lot_version_url(listing_id):
                if isinstance(outcome, Exception):
                    raise outcome
                if isinstance(outcome, FakeResponse):
                    return outcome
                return FakeResponse(outcome)
        raise AssertionError(f"unexpected Allsop request: {url}")

    async def sleep(self, seconds: float) -> None:
        return None

    def client(self) -> AllsopClient:
        return AllsopClient(self.fetch_page, self.sleep)

    @property
    def detail_requests(self) -> list[str]:
        return [url for url in self.requests if url.endswith("/version")]


def empty_scope_pages() -> dict[str | None, list[dict[str, Any]]]:
    # This is Allsop's real response shape for a valid search with no matches.
    return {scope["region"]: [{"data": []}] for scope in config.SEARCH_SCOPES}


def one_lot_site(
    detail: dict[str, Any] | None = None,
    listing_id: str = CATALOGUE_LOT_ID,
) -> FakeAllsopSite:
    """Discover one lot in the London scope and answer its detail request."""
    pages = empty_scope_pages()
    pages["Greater London"] = [search_page([listing_id])]
    return FakeAllsopSite(
        pages=pages,
        details={listing_id: detail or catalogue_detail(listing_id)},
    )


@pytest.mark.anyio
async def test_discovery_searches_every_configured_scope_once() -> None:
    site = FakeAllsopSite(pages=empty_scope_pages())

    result = await integration.scrape_all(client=site.client())

    assert result.listings == []
    assert result.source_complete is True
    assert site.requests == [
        config.search_url("Greater London", 1),
        config.search_url(None, 1),
        config.search_url("South East", 1),
    ]


def test_search_requests_carry_the_fixed_acquisition_settings() -> None:
    query = parse_qs(urlsplit(config.search_url("Greater London", 3)).query)

    assert query["available_only"] == ["true"]
    assert query["lot_type"] == ["commercial"]
    assert query["min_price"] == ["1000000"]
    assert query["max_price"] == ["10000000"]
    assert query["size"] == ["20"]
    assert query["page"] == ["3"]
    assert query["region"] == ["Greater London"]
    assert query["commercial_property[]"] == [
        "Industrial",
        "Leisure",
        "Medical",
        "Office",
        "Other",
        "Retail",
    ]


def test_search_configuration_matches_the_agreed_scope() -> None:
    assert config.PRICE_MIN == 1_000_000
    assert config.PRICE_MAX == 7_000_000
    assert config.MAX_SIZE_SQ_FT == 30_000
    assert config.SEARCH_MAX_PRICE == 10_000_000
    assert config.SEARCH_PAGE_SIZE == 20
    assert [scope["region"] for scope in config.SEARCH_SCOPES] == [
        "Greater London",
        None,
        "South East",
    ]
    assert "region" not in parse_qs(urlsplit(config.search_url(None, 1)).query)


@pytest.mark.anyio
async def test_eligible_lot_is_returned_as_a_canonical_listing() -> None:
    site = one_lot_site()

    result = await integration.scrape_all(client=site.client())

    assert result.source_complete is True
    assert site.detail_requests == [config.lot_version_url(CATALOGUE_LOT_ID)]
    (listing,) = result.listings
    assert listing.source == "allsop"
    assert listing.source_listing_id == CATALOGUE_LOT_ID
    assert listing.listing_url == (
        "https://www.allsop.co.uk/lot-overview/lot/c261001-041"
    )
    assert listing.status == "available"
    assert listing.transaction_type == "buy"
    assert listing.tenure == "freehold"
    assert listing.address == "High Street, Guildford, Surrey"
    assert listing.postcode == "GU1 3EL"
    assert listing.region == "South East"
    assert (listing.sector, listing.sub_sector) == ("Offices", "office")
    assert listing.price == 1_900_000
    assert listing.price_qualifier == "Guide price plus"
    assert listing.property_size_sqft == 4838


@pytest.mark.anyio
async def test_complete_tenancy_table_can_supply_a_missing_building_size() -> None:
    table = accommodation_table(
        [{"accom": "Ground and First Floors", "nia": "450"}],
        {
            "label": "Approx NIA",
            "key": "nia",
            "dimensions": "sq m/sq ft",
        },
    )
    detail = catalogue_detail(
        CATALOGUE_LOT_ID,
        lot={"square_foot": None, "tenancy_table": table},
    )
    site = one_lot_site(detail)

    result = await integration.scrape_all(client=site.client())

    (listing,) = result.listings
    assert listing.property_size_sqft == 4_843.76


@pytest.mark.anyio
async def test_returned_listings_keep_the_clean_canonical_shape() -> None:
    site = one_lot_site()

    result = await integration.scrape_all(client=site.client())

    (listing,) = result.listings
    assert listing.source_diagnostics is None
    fields = listing.model_dump()
    for standalone_only in ("matched_locations", "price_upper", "source_price_text"):
        assert standalone_only not in fields


@pytest.mark.anyio
async def test_results_are_sorted_by_numeric_price() -> None:
    listing_ids = [CATALOGUE_LOT_ID, SECOND_LOT_ID, LISTING_ID]
    prices = (2_500_000, 1_100_000, 6_000_000)
    pages = empty_scope_pages()
    pages["Greater London"] = [search_page(listing_ids)]
    site = FakeAllsopSite(
        pages=pages,
        details={
            listing_id: catalogue_detail(
                listing_id,
                lot={
                    "guide_price_lower": price,
                    "guide_price_text": f"£{price:,}",
                },
            )
            for listing_id, price in zip(listing_ids, prices, strict=True)
        },
    )

    result = await integration.scrape_all(client=site.client())

    assert [listing.price for listing in result.listings] == [
        1_100_000,
        2_500_000,
        6_000_000,
    ]


@pytest.mark.anyio
async def test_a_lot_found_by_several_scopes_is_fetched_once() -> None:
    site = FakeAllsopSite(
        pages={
            scope["region"]: [search_page([CATALOGUE_LOT_ID])]
            for scope in config.SEARCH_SCOPES
        },
        details={CATALOGUE_LOT_ID: catalogue_detail(CATALOGUE_LOT_ID)},
    )

    result = await integration.scrape_all(client=site.client())

    assert len(result.listings) == 1
    assert site.detail_requests == [config.lot_version_url(CATALOGUE_LOT_ID)]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("reason", "changes"),
    [
        ("sale type", {"allsop_auctionid": None}),
        ("catalogue type", {"lot_type": "residential"}),
        ("sold status", {"allsop_lotstatus": "Sold"}),
        ("withdrawn status", {"allsop_lotstatus": "Withdrawn"}),
        ("unknown status", {"allsop_lotstatus": "Postponed"}),
        ("hidden lot", {"lot": {"show_on_website": False}}),
        (
            "price below the minimum",
            {"lot": {"guide_price_lower": 900_000, "guide_price_text": "£900,000"}},
        ),
        (
            "price above the maximum",
            {"lot": {"guide_price_lower": 7_500_000, "guide_price_text": "£7.5M"}},
        ),
        (
            "price range partly out of scope",
            {
                "lot": {
                    "guide_price_lower": 6_500_000,
                    "guide_price_upper": 7_500_000,
                    "guide_price_text": "£6,500,000 - £7,500,000",
                }
            },
        ),
        ("unverified price", {"lot": {"guide_price_text": "POA"}}),
        (
            "missing price",
            {"lot": {"guide_price_text": None, "guide_price_lower": None}},
        ),
        ("missing size", {"lot": {"square_foot": None}}),
        ("oversized building", {"lot": {"square_foot": 30_001}}),
        ("location", {"allsop_propertycounty": "South Yorkshire"}),
        (
            "sector",
            {
                "allsop_propertybyline": "Freehold Ground Rent Investment",
                "features": [{"type": "feature", "key": "1", "value": "Vacant land"}],
            },
        ),
    ],
)
async def test_out_of_scope_lots_are_filtered_from_a_full_run(
    reason: str,
    changes: dict[str, Any],
) -> None:
    site = one_lot_site(catalogue_detail(CATALOGUE_LOT_ID, **changes))

    result = await integration.scrape_all(client=site.client())

    assert result.listings == [], f"expected the {reason} gate to reject the lot"
    assert result.source_complete is True


@pytest.mark.anyio
@pytest.mark.parametrize("status", ["Unsold", "For Sale", "Under Offer"])
async def test_available_and_under_offer_states_stay_eligible(status: str) -> None:
    site = one_lot_site(catalogue_detail(CATALOGUE_LOT_ID, allsop_lotstatus=status))

    result = await integration.scrape_all(client=site.client())

    (listing,) = result.listings
    assert listing.status == ("under_offer" if status == "Under Offer" else "available")


@pytest.mark.anyio
async def test_inclusive_price_and_size_limits_stay_eligible() -> None:
    site = one_lot_site(
        catalogue_detail(
            CATALOGUE_LOT_ID,
            lot={
                "guide_price_lower": 1_000_000,
                "guide_price_upper": 7_000_000,
                "guide_price_text": "£1,000,000 - £7,000,000",
                "square_foot": 30_000,
            },
        )
    )

    result = await integration.scrape_all(client=site.client())

    (listing,) = result.listings
    assert listing.price == 1_000_000
    assert listing.property_size_sqft == 30_000


@pytest.mark.anyio
async def test_a_run_writes_no_source_owned_output_file(tmp_path: Path) -> None:
    site = one_lot_site()
    working_directory = Path.cwd()
    os.chdir(tmp_path)
    try:
        result = await integration.scrape_all(client=site.client())
    finally:
        os.chdir(working_directory)

    assert len(result.listings) == 1
    assert list(tmp_path.iterdir()) == []


def test_saved_search_fixture_keeps_the_real_allsop_search_shape() -> None:
    payload = fixture_search_page()
    card = payload["data"]["results"][0]

    assert payload["data"]["total"] == 1
    assert card["allsop_lotid"] == CATALOGUE_LOT_ID
    assert card["lot_type"] == "commercial"


def lot_id(index: int) -> str:
    """Build a distinct, valid Allsop lot UUID for discovery tests."""
    return f"6b2f0f4a-a878-11f1-9c76-{index:012d}"


def discovery_site(
    scope_pages: dict[str | None, list[dict[str, Any]]],
    listing_ids: list[str],
) -> FakeAllsopSite:
    """Answer the given search pages and an eligible detail for each lot."""
    pages = empty_scope_pages()
    pages.update(scope_pages)
    return FakeAllsopSite(
        pages=pages,
        details={
            listing_id: catalogue_detail(listing_id) for listing_id in listing_ids
        },
    )


@pytest.mark.anyio
async def test_discovery_pages_until_the_advertised_total_is_collected() -> None:
    listing_ids = [lot_id(index) for index in range(22)]
    site = discovery_site(
        {
            "Greater London": [
                search_page(listing_ids[:20], total=22),
                search_page(listing_ids[20:], total=22),
            ]
        },
        listing_ids,
    )

    result = await integration.scrape_all(client=site.client())

    assert result.source_complete is True
    assert site.detail_requests == [
        config.lot_version_url(listing_id) for listing_id in listing_ids
    ]
    assert site.requests[:2] == [
        config.search_url("Greater London", 1),
        config.search_url("Greater London", 2),
    ]


@pytest.mark.anyio
async def test_a_repeated_search_page_fails_its_scope() -> None:
    listing_ids = [lot_id(1), lot_id(2)]
    site = discovery_site(
        {
            "Greater London": [
                search_page(listing_ids, total=4),
                search_page(listing_ids, total=4),
            ]
        },
        listing_ids,
    )

    result = await integration.scrape_all(client=site.client())

    assert result.listings == []
    assert result.source_complete is False
    assert site.detail_requests == []


@pytest.mark.anyio
async def test_an_empty_page_before_the_advertised_total_fails_its_scope() -> None:
    site = discovery_site(
        {
            "Greater London": [
                search_page([lot_id(1)], total=5),
                search_page([], total=5),
            ]
        },
        [lot_id(1)],
    )

    result = await integration.scrape_all(client=site.client())

    assert result.listings == []
    assert result.source_complete is False
    assert site.detail_requests == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("reason", "payload"),
    [
        ("not an object", []),
        ("no data", {"data": None}),
        ("results are not a list", {"data": {"results": {}, "total": 1}}),
        ("no total", {"data": {"results": [], "total": None}}),
        ("negative total", {"data": {"results": [], "total": -1}}),
        ("card is not an object", {"data": {"results": ["lot"], "total": 1}}),
        ("card has no lot ID", {"data": {"results": [{}], "total": 1}}),
        (
            "card lot ID is not a UUID",
            {"data": {"results": [{"allsop_lotid": "C261001 041"}], "total": 1}},
        ),
    ],
)
async def test_malformed_search_pages_fail_their_scope(
    reason: str,
    payload: dict[str, Any],
) -> None:
    site = discovery_site({"Greater London": [payload]}, [])

    result = await integration.scrape_all(client=site.client())

    assert result.listings == [], f"expected the {reason} page to fail its scope"
    assert result.source_complete is False
    assert site.detail_requests == []


@pytest.mark.anyio
async def test_the_first_sighting_of_each_lot_is_the_one_that_is_fetched() -> None:
    first, second, third, fourth = (lot_id(index) for index in range(1, 5))
    site = discovery_site(
        {
            "Greater London": [
                search_page([first, second], total=4),
                search_page([second, third], total=4),
            ],
            None: [search_page([third, fourth], total=2)],
            "South East": [search_page([fourth, first], total=2)],
        },
        [first, second, third, fourth],
    )

    result = await integration.scrape_all(client=site.client())

    assert result.source_complete is True
    assert site.detail_requests == [
        config.lot_version_url(listing_id)
        for listing_id in (first, second, third, fourth)
    ]
    # Every lot shares the fixture price, so the order is discovery order.
    assert [listing.source_listing_id for listing in result.listings] == [
        first,
        second,
        third,
        fourth,
    ]


@pytest.mark.anyio
async def test_the_national_scope_recovers_lots_the_region_tags_miss() -> None:
    recovered, out_of_scope = lot_id(1), lot_id(2)
    pages = empty_scope_pages()
    pages[None] = [search_page([recovered, out_of_scope], total=2)]
    site = FakeAllsopSite(
        pages=pages,
        details={
            recovered: catalogue_detail(
                recovered,
                allsop_propertycounty="Essex",
                allsop_propertyregion=None,
            ),
            out_of_scope: catalogue_detail(
                out_of_scope,
                allsop_propertycounty="South Yorkshire",
                allsop_propertyregion="South East",
            ),
        },
    )

    result = await integration.scrape_all(client=site.client())

    assert result.source_complete is True
    (listing,) = result.listings
    assert listing.source_listing_id == recovered
    assert listing.region == "East of England"


@pytest.mark.anyio
async def test_distinct_lots_at_one_address_stay_separate_listings() -> None:
    ground_floor, first_floor = lot_id(1), lot_id(2)
    prices = {ground_floor: 1_400_000, first_floor: 1_200_000}
    pages = empty_scope_pages()
    pages["Greater London"] = [search_page([ground_floor, first_floor], total=2)]
    site = FakeAllsopSite(
        pages=pages,
        details={
            listing_id: catalogue_detail(
                listing_id,
                lot={"guide_price_lower": price, "guide_price_text": f"£{price:,}"},
            )
            for listing_id, price in prices.items()
        },
    )

    result = await integration.scrape_all(client=site.client())

    addresses = {listing.address for listing in result.listings}
    assert addresses == {"High Street, Guildford, Surrey"}
    assert [listing.source_listing_id for listing in result.listings] == [
        first_floor,
        ground_floor,
    ]


UNPARSABLE_SEARCH_PAGE: dict[str, Any] = {"data": None}
UNPARSABLE_DETAIL: dict[str, Any] = {"version": None}


def removed_detail() -> FakeResponse:
    """Answer a detail request the way Allsop answers a taken-down lot."""
    return FakeResponse({}, status=410)


def out_of_scope_detail(listing_id: str) -> dict[str, Any]:
    """Build an intact detail payload that the location gate rejects."""
    return catalogue_detail(listing_id, allsop_propertycounty="South Yorkshire")


@pytest.mark.anyio
async def test_a_failed_scope_keeps_the_results_of_the_others() -> None:
    kept = lot_id(1)
    pages = empty_scope_pages()
    pages["Greater London"] = [UNPARSABLE_SEARCH_PAGE]
    pages[None] = [search_page([kept])]
    site = FakeAllsopSite(pages=pages, details={kept: catalogue_detail(kept)})

    result = await integration.scrape_all(client=site.client())

    assert [listing.source_listing_id for listing in result.listings] == [kept]
    assert result.source_complete is False


@pytest.mark.anyio
async def test_every_scope_failing_fails_the_run() -> None:
    site = FakeAllsopSite(
        pages={
            scope["region"]: [UNPARSABLE_SEARCH_PAGE] for scope in config.SEARCH_SCOPES
        }
    )

    with pytest.raises(SourceUpstreamError):
        await integration.scrape_all(client=site.client())

    assert site.detail_requests == []


@pytest.mark.anyio
async def test_a_failed_detail_keeps_the_other_lots() -> None:
    kept, filtered, failed = (lot_id(index) for index in range(1, 4))
    pages = empty_scope_pages()
    pages["Greater London"] = [search_page([kept, filtered, failed])]
    site = FakeAllsopSite(
        pages=pages,
        details={
            kept: catalogue_detail(kept),
            filtered: out_of_scope_detail(filtered),
            failed: UNPARSABLE_DETAIL,
        },
    )

    result = await integration.scrape_all(client=site.client())

    assert [listing.source_listing_id for listing in result.listings] == [kept]
    assert result.source_complete is False


@pytest.mark.anyio
async def test_every_detail_failing_fails_the_run() -> None:
    listing_ids = [lot_id(1), lot_id(2)]
    pages = empty_scope_pages()
    pages["Greater London"] = [search_page(listing_ids)]
    site = FakeAllsopSite(
        pages=pages,
        details={listing_id: UNPARSABLE_DETAIL for listing_id in listing_ids},
    )

    with pytest.raises(SourceUpstreamError):
        await integration.scrape_all(client=site.client())


@pytest.mark.anyio
@pytest.mark.parametrize("status", [404, 410])
async def test_a_lot_removed_during_the_run_is_ordinary_churn(status: int) -> None:
    kept, removed = lot_id(1), lot_id(2)
    pages = empty_scope_pages()
    pages["Greater London"] = [search_page([kept, removed])]
    site = FakeAllsopSite(
        pages=pages,
        details={
            kept: catalogue_detail(kept),
            removed: FakeResponse({}, status=status),
        },
    )

    result = await integration.scrape_all(client=site.client())

    assert [listing.source_listing_id for listing in result.listings] == [kept]
    assert result.source_complete is True


@pytest.mark.anyio
async def test_a_run_of_removed_lots_stays_a_complete_empty_snapshot() -> None:
    listing_ids = [lot_id(1), lot_id(2)]
    pages = empty_scope_pages()
    pages["Greater London"] = [search_page(listing_ids)]
    site = FakeAllsopSite(
        pages=pages,
        details={listing_id: removed_detail() for listing_id in listing_ids},
    )

    result = await integration.scrape_all(client=site.client())

    assert result.listings == []
    assert result.source_complete is True


@pytest.mark.anyio
async def test_a_removed_lot_is_not_counted_as_a_detail_failure() -> None:
    removed, failed = lot_id(1), lot_id(2)
    pages = empty_scope_pages()
    pages["Greater London"] = [search_page([removed, failed])]
    site = FakeAllsopSite(
        pages=pages,
        details={removed: removed_detail(), failed: UNPARSABLE_DETAIL},
    )

    result = await integration.scrape_all(client=site.client())

    # One lot was genuinely fetched, so the run is incomplete rather than an outage.
    assert result.listings == []
    assert result.source_complete is False


@pytest.mark.anyio
async def test_a_run_of_filtered_lots_stays_a_complete_snapshot() -> None:
    listing_ids = [lot_id(1), lot_id(2)]
    pages = empty_scope_pages()
    pages["Greater London"] = [search_page(listing_ids)]
    site = FakeAllsopSite(
        pages=pages,
        details={
            listing_id: out_of_scope_detail(listing_id) for listing_id in listing_ids
        },
    )

    result = await integration.scrape_all(client=site.client())

    assert result.listings == []
    assert result.source_complete is True


@pytest.mark.anyio
async def test_run_logging_reports_counts_without_source_payloads(
    caplog: pytest.LogCaptureFixture,
) -> None:
    usable, filtered, removed, failed = (lot_id(index) for index in range(1, 5))
    pages = empty_scope_pages()
    pages["Greater London"] = [search_page([usable, filtered, removed, failed])]
    site = FakeAllsopSite(
        pages=pages,
        details={
            usable: catalogue_detail(usable),
            filtered: out_of_scope_detail(filtered),
            removed: removed_detail(),
            failed: UNPARSABLE_DETAIL,
        },
    )

    with caplog.at_level(logging.INFO, logger="ppr_scraper.sources.allsop"):
        result = await integration.scrape_all(client=site.client())

    assert len(result.listings) == 1
    assert result.source_complete is False
    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "Allsop search scope completed" in message
        and "scope=Greater London" in message
        and "pages=1" in message
        for message in messages
    )
    assert any(
        "Allsop scrape completed" in message
        and "candidates=4" in message
        and "usable=1" in message
        and "filtered=1" in message
        and "removed=1" in message
        and "failed=1" in message
        for message in messages
    )
    for message in messages:
        assert "allsop_lotid" not in message
        assert "High Street" not in message
