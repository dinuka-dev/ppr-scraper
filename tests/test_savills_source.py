import asyncio
import copy
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from ppr_scraper.sources import savills
from ppr_scraper.sources.errors import (
    SourceListingNotFoundError,
    SourceUpstreamError,
)
from ppr_scraper.sources.savills import config, integration
from ppr_scraper.sources.savills.client import SavillsClient
from ppr_scraper.sources.savills.mapping import (
    normalize_rich_text,
    normalize_timestamp,
)
from ppr_scraper.sources.savills.models import (
    SavillsCandidate,
    SavillsDiscovery,
    SavillsListing,
)

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "savills" / "detail_response.json"
SEARCH_FIXTURE_PATH = (
    Path(__file__).parent / "fixtures" / "savills" / "search_response.json"
)
LISTING_ID = "gb0123s456789"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class FakeSelector:
    def __init__(self, value: str | None) -> None:
        self._value = value

    def get(self) -> str | None:
        return self._value


class FakePage:
    def __init__(self, payload: Any, status: int = 200) -> None:
        self._payload = payload
        self.status = status

    def css(self, selector: str) -> FakeSelector:
        assert selector == "script#__NEXT_DATA__::text"
        if isinstance(self._payload, str):
            return FakeSelector(self._payload)
        return FakeSelector(json.dumps(self._payload))


class FakeSavills:
    def __init__(self, outcomes: list[Any]) -> None:
        self._outcomes = list(outcomes)
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.events: list[tuple[str, Any]] = []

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

    def client(self) -> SavillsClient:
        return SavillsClient(self.fetch_page, self.sleep)


def fixture_detail() -> dict[str, Any]:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def fixture_search() -> dict[str, Any]:
    return json.loads(SEARCH_FIXTURE_PATH.read_text(encoding="utf-8"))


def property_record(payload: dict[str, Any]) -> dict[str, Any]:
    return payload["props"]["initialReduxState"]["propertyDetail"]["property"]


def candidate(
    listing_id: str = LISTING_ID,
    *,
    location: str = "London",
    region: str = "London",
) -> SavillsCandidate:
    return SavillsCandidate(
        listing_id=listing_id,
        detail_slug=f"property-detail/{listing_id}",
        source_location=location,
        region=region,
    )


def fetched_listing(
    listing_candidate: SavillsCandidate,
    record: dict[str, Any] | None = None,
) -> SavillsListing:
    payload = fixture_detail()
    detail = record or property_record(payload)
    detail["ExternalPropertyID"] = listing_candidate.listing_id
    detail["ExternalPropertyIDFormatted"] = listing_candidate.listing_id
    detail["MetaInformation"]["CanonicalUrl"] = listing_candidate.detail_slug
    return SavillsListing(
        listing_id=listing_candidate.listing_id,
        listing_url=config.absolute_url(listing_candidate.detail_slug),
        property=detail,
        source_location=listing_candidate.source_location,
        region=listing_candidate.region,
    )


class FakeFullRunClient:
    def __init__(
        self,
        candidates: list[SavillsCandidate],
        records: dict[str, dict[str, Any]] | None = None,
        *,
        appearances: int | None = None,
    ) -> None:
        self._candidates = candidates
        self._records = records or {}
        self.appearances = appearances if appearances is not None else len(candidates)
        self.active = 0
        self.maximum_active = 0

    async def discover_candidates(self) -> SavillsDiscovery:
        return SavillsDiscovery(self._candidates, self.appearances, True)

    async def fetch_candidate(self, item: SavillsCandidate) -> SavillsListing:
        self.active += 1
        self.maximum_active = max(self.maximum_active, self.active)
        await asyncio.sleep(0)
        self.active -= 1
        record = copy.deepcopy(self._records.get(item.listing_id))
        return fetched_listing(item, record)


class FakePolicyClient:
    def __init__(
        self,
        candidates: list[SavillsCandidate],
        outcomes: dict[str, dict[str, Any] | BaseException],
        *,
        discovery_complete: bool = True,
        appearances: int | None = None,
    ) -> None:
        self._candidates = candidates
        self._outcomes = outcomes
        self._discovery_complete = discovery_complete
        self._appearances = appearances if appearances is not None else len(candidates)

    async def discover_candidates(self) -> SavillsDiscovery:
        return SavillsDiscovery(
            self._candidates,
            self._appearances,
            self._discovery_complete,
        )

    async def fetch_candidate(self, item: SavillsCandidate) -> SavillsListing:
        await asyncio.sleep(0)
        outcome = self._outcomes[item.listing_id]
        if isinstance(outcome, BaseException):
            raise outcome
        return fetched_listing(item, copy.deepcopy(outcome))


def classification_record(property_type: str) -> dict[str, Any]:
    """Build a detail record whose only taxonomy evidence is its property type."""
    record = copy.deepcopy(property_record(fixture_detail()))
    record["PropertyTypes"] = [{"Caption": property_type}]
    record["Description"] = ""
    record["LongDescription"] = []
    record["Location"] = []
    record["WebFeatureList"] = []
    return record


def search_payload(
    listing_ids: list[str],
    *,
    current_page: int = 1,
    last_page: int = 1,
    advertised_total: int | None = None,
) -> dict[str, Any]:
    payload = fixture_search()
    state = payload["props"]["initialReduxState"]
    share_url = state["listPage"]["pageMap"]["1"]["results"]["ShareUrl"]
    state["properties"] = {
        listing_id.upper(): {
            "ExternalPropertyID": listing_id.upper(),
            "ExternalPropertyIDFormatted": listing_id.lower(),
            "MetaInformation": {
                "CanonicalUrl": f"property-detail/{listing_id.lower()}"
            },
        }
        for listing_id in listing_ids
    }
    total = advertised_total if advertised_total is not None else len(listing_ids)
    state["listPage"] = {
        "totalItems": last_page,
        "currentPage": current_page,
        "pageMap": {
            str(current_page): {
                "paging": {
                    "current": current_page,
                    "total": last_page,
                    "first": 1,
                    "last": last_page,
                    "totalItems": total,
                },
                "results": {
                    "Properties": [value.upper() for value in listing_ids],
                    "ShareUrl": share_url,
                },
                "propertyIds": [value.upper() for value in listing_ids],
            }
        },
    }
    return payload


@pytest.mark.anyio
@pytest.mark.parametrize(
    "requested_id",
    ["GB0123S456789", "gb0123s456789"],
)
async def test_fetches_a_gb_id_and_maps_every_supported_field(
    requested_id: str,
) -> None:
    fake = FakeSavills([FakePage(fixture_detail())])

    listing = await integration.fetch_listing(requested_id, client=fake.client())

    assert listing.source == "savills"
    assert listing.source_listing_id == LISTING_ID
    assert listing.listing_url == f"{config.BASE_URL}/property-detail/{LISTING_ID}"
    assert datetime.fromisoformat(listing.observed_at.replace("Z", "+00:00"))
    assert listing.status == "under_offer"
    assert listing.listed_at == "2026-01-02T03:04:05Z"
    assert listing.source_updated_at == "2026-02-03T04:05:06+01:00"
    assert listing.address == "12 Example Street, London, SW1A 1AA"
    assert listing.postcode == "SW1A 1AA"
    assert listing.local_authority == "Westminster City Council"
    assert listing.region == "London"
    assert (listing.latitude, listing.longitude) == (51.501, -0.141)
    assert (listing.sector, listing.sub_sector) == ("Offices", "office")
    assert listing.property_type == "Offices"
    assert listing.transaction_type == "buy"
    assert listing.tenure == "leasehold"
    assert listing.price == 2_500_000
    assert listing.price_qualifier == "Offers in excess of"
    assert listing.property_size_sqft == 12_500
    assert listing.site_area_acres == 0.75
    assert listing.parking_spaces == 12
    assert listing.parking_description == "12 allocated car spaces"
    assert listing.description == (
        "A self-contained office building.\n\n"
        "Description\n\n"
        "The property provides modern offices.\nIt has secure parking.\n\n"
        "The property is close to Victoria station."
    )
    assert listing.key_features == ["12 allocated car spaces", "Passenger lift"]
    assert listing.image_url == (
        "https://assets.savills.com/properties/GB0123S456789/primary_l_gal.jpg"
    )
    assert listing.source_diagnostics is None
    assert fake.calls == [
        (
            config.detail_url(LISTING_ID),
            {
                "impersonate": "chrome",
                "stealthy_headers": True,
                "timeout": 30,
            },
        )
    ]


@pytest.mark.anyio
async def test_fetches_a_uuid_id_and_compares_identity_without_case() -> None:
    listing_id = "164829a5-635b-4440-9e69-2a6a1401337a"
    payload = fixture_detail()
    record = property_record(payload)
    record["ExternalPropertyID"] = listing_id.upper()
    record["ExternalPropertyIDFormatted"] = listing_id
    record["MetaInformation"]["CanonicalUrl"] = f"property-detail/{listing_id}"
    fake = FakeSavills([FakePage(payload)])

    listing = await integration.fetch_listing(listing_id.upper(), client=fake.client())

    assert listing.source_listing_id == listing_id
    assert listing.listing_url == config.detail_url(listing_id)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "listing_id",
    [
        "",
        " ",
        "GB 123",
        "GB/123",
        "GB\\123",
        "GB123?preview=true",
        "https://search.savills.com/property-detail/gb123",
        "GB123#fragment",
        "GB123_",
        "GB123é",
    ],
)
async def test_invalid_ids_are_rejected_without_a_request(listing_id: str) -> None:
    fake = FakeSavills([])

    with pytest.raises(SourceListingNotFoundError, match="ASCII"):
        await integration.fetch_listing(listing_id, client=fake.client())

    assert fake.calls == []
    assert fake.events == []


@pytest.mark.anyio
@pytest.mark.parametrize("status", [404, 410])
async def test_missing_http_status_is_not_found_without_retry(status: int) -> None:
    fake = FakeSavills([FakePage({}, status=status)])

    with pytest.raises(SourceListingNotFoundError, match="not found"):
        await integration.fetch_listing(LISTING_ID, client=fake.client())

    assert len(fake.calls) == 1


@pytest.mark.anyio
async def test_valid_detail_state_without_a_property_is_not_found() -> None:
    payload = fixture_detail()
    payload["props"]["initialReduxState"]["propertyDetail"]["property"] = None
    fake = FakeSavills([FakePage(payload)])

    with pytest.raises(SourceListingNotFoundError, match="not found"):
        await integration.fetch_listing(LISTING_ID, client=fake.client())


@pytest.mark.anyio
@pytest.mark.parametrize("status", [302, 400, 403])
async def test_permanent_http_failure_is_not_retried(status: int) -> None:
    fake = FakeSavills([FakePage({}, status=status)])

    with pytest.raises(SourceUpstreamError, match="unsuccessful"):
        await integration.fetch_listing(LISTING_ID, client=fake.client())

    assert len(fake.calls) == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    "failure",
    [
        FakePage({}, status=429),
        FakePage({}, status=500),
        TimeoutError("timed out"),
        ConnectionError("connection reset"),
    ],
)
async def test_transient_failure_is_retried(failure: Any) -> None:
    fake = FakeSavills([failure, FakePage(fixture_detail())])

    listing = await integration.fetch_listing(LISTING_ID, client=fake.client())

    assert listing.source_listing_id == LISTING_ID
    assert len(fake.calls) == 2
    assert fake.sleeps == [config.REQUEST_DELAY_SECONDS, 1.0]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "failure",
    [FakePage({}, status=429), FakePage({}, status=503), TimeoutError("timed out")],
)
async def test_transient_retries_stop_after_three_attempts(failure: Any) -> None:
    fake = FakeSavills([failure] * config.MAX_REQUEST_ATTEMPTS)

    with pytest.raises(SourceUpstreamError):
        await integration.fetch_listing(LISTING_ID, client=fake.client())

    assert len(fake.calls) == 3
    assert fake.sleeps == [config.REQUEST_DELAY_SECONDS, 1.0, 2.0]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "payload",
    [
        "not json",
        [],
        {},
        {"props": None},
        {"props": {"initialReduxState": None}},
        {"props": {"initialReduxState": {"propertyDetail": None}}},
    ],
)
async def test_malformed_application_state_is_an_upstream_failure(payload: Any) -> None:
    fake = FakeSavills([FakePage(payload)])

    with pytest.raises(SourceUpstreamError, match="could not be parsed"):
        await integration.fetch_listing(LISTING_ID, client=fake.client())


@pytest.mark.anyio
async def test_missing_or_mismatched_identity_is_an_upstream_failure() -> None:
    for identity in (None, "GB9999S999999"):
        payload = fixture_detail()
        property_record(payload)["ExternalPropertyID"] = identity
        fake = FakeSavills([FakePage(payload)])

        with pytest.raises(SourceUpstreamError, match="could not be parsed"):
            await integration.fetch_listing(LISTING_ID, client=fake.client())


@pytest.mark.anyio
async def test_direct_fetch_does_not_apply_catalogue_filters() -> None:
    payload = fixture_detail()
    record = property_record(payload)
    record.update(
        {
            "BuyOrRent": 1,
            "Price": 25_000_000,
            "PropertyStatusFlagTranslation": "Sold",
            "PropertyTypes": [{"Caption": "Retail"}],
            "AddressLine2": "Sheffield, S1 2HH",
            "Size": {"SqFt": 80_000},
            "SizeMaximum": {"SqFt": 0},
            "Description": "A high-street shop.",
            "WebFeatureList": ["Prominent retail frontage"],
        }
    )
    fake = FakeSavills([FakePage(payload)])

    listing = await integration.fetch_listing(LISTING_ID, client=fake.client())

    assert listing.status == "unavailable"
    assert listing.transaction_type == "lease"
    assert listing.price == 25_000_000
    assert listing.property_size_sqft == 80_000
    assert listing.region is None
    assert listing.sector is None


@pytest.mark.anyio
async def test_available_listing_without_address_or_size_is_downgraded() -> None:
    payload = fixture_detail()
    record = property_record(payload)
    record["PropertyStatusFlagTranslation"] = "Available"
    record["AddressLine1"] = ""
    record["AddressLine2"] = None
    record["Size"] = {"SqFt": 0}
    record["SizeMaximum"] = {"SqFt": 0}
    record["WebFeatureList"] = []
    fake = FakeSavills([FakePage(payload)])

    listing = await integration.fetch_listing(LISTING_ID, client=fake.client())

    assert listing.status == "unknown"
    assert listing.address is None
    assert listing.property_size_sqft is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("latitude", "longitude"),
    [(None, -0.1), (51.5, None), (91, -0.1), (51.5, -181), ("bad", -0.1)],
)
async def test_coordinates_are_returned_only_as_a_valid_pair(
    latitude: Any, longitude: Any
) -> None:
    payload = fixture_detail()
    record = property_record(payload)
    record["Latitude"] = latitude
    record["Longitude"] = longitude
    fake = FakeSavills([FakePage(payload)])

    listing = await integration.fetch_listing(LISTING_ID, client=fake.client())

    assert (listing.latitude, listing.longitude) == (None, None)


@pytest.mark.anyio
async def test_unknown_transaction_tenure_and_placeholders_are_contract_safe() -> None:
    payload = fixture_detail()
    record = property_record(payload)
    record.update(
        {
            "BuyOrRent": "other",
            "TenureType": None,
            "OwnershipTypeDescription": "N/A",
            "GuidePriceText": "-",
            "InvariantFullPriceText": None,
            "LocalAuthorityName": "—",
        }
    )
    fake = FakeSavills([FakePage(payload)])

    listing = await integration.fetch_listing(LISTING_ID, client=fake.client())

    assert listing.transaction_type == "unknown"
    assert listing.tenure == "unknown"
    assert listing.price_qualifier is None
    assert listing.local_authority is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-01-02T03:04:05", "2026-01-02T03:04:05Z"),
        ("2026-01-02T03:04:05Z", "2026-01-02T03:04:05Z"),
        ("2026-01-02T03:04:05+05:30", "2026-01-02T03:04:05+05:30"),
        ("0001-01-01T00:00:00", None),
        ("not-a-date", None),
        (None, None),
    ],
)
def test_timestamp_normalization(value: Any, expected: str | None) -> None:
    assert normalize_timestamp(value) == expected


def test_request_configuration_is_fixed_and_conservative() -> None:
    assert config.FETCH_TIMEOUT_SECONDS == 30
    assert config.REQUEST_DELAY_SECONDS >= 0.4
    assert config.MAX_REQUEST_ATTEMPTS == 3
    assert config.MAX_CONCURRENT_DETAIL_REQUESTS == 3


def test_full_run_configuration_is_fixed_in_preferred_search_order() -> None:
    assert [(search.name, search.region) for search in config.SEARCHES] == [
        ("London", "London"),
        ("Essex", "East of England"),
        ("Hertfordshire", "East of England"),
        ("Berkshire", "South East"),
        ("Buckinghamshire", "South East"),
        ("Kent", "South East"),
        ("Surrey", "South East"),
        ("South East", "South East"),
    ]
    assert all(
        search.path.startswith("/list/commercial/property-for-sale/england/")
        for search in config.SEARCHES
    )
    assert (config.MIN_PRICE, config.MAX_PRICE) == (1_000_000, 7_000_000)
    assert config.MAX_PROPERTY_SIZE_SQFT == 30_000
    assert config.ELIGIBLE_TRANSACTION_TYPE == "buy"
    assert config.SEARCH_TENURE == "GRS_T_B"
    assert config.SEARCH_SIZE_UNIT == "SquareFeet"


def test_generated_share_url_keeps_required_query_and_replaces_limits() -> None:
    share_url = fixture_search()["props"]["initialReduxState"]["listPage"]["pageMap"][
        "1"
    ]["results"]["ShareUrl"]

    generated = config.search_page_url(share_url, 2)
    query = parse_qs(urlsplit(generated).query)

    assert generated.startswith(f"{config.BASE_URL}/list?")
    assert query["SearchList"] == ["Id_46000 Category_RegionCountyCountry"]
    assert query["Tenure"] == ["GRS_T_B"]
    assert query["Currency"] == ["GBP"]
    assert query["MinPrice"] == ["1000000"]
    assert query["MaxPrice"] == ["7000000"]
    assert query["MaxCommercialSize"] == ["30000"]
    assert query["MaxAvailableSize"] == ["30000"]
    assert query["CurrentPage"] == ["2"]


@pytest.mark.anyio
async def test_discovers_every_location_and_keeps_the_first_duplicate() -> None:
    outcomes: list[FakePage] = []
    for _ in config.SEARCHES:
        outcomes.extend([FakePage(fixture_search()), FakePage(fixture_search())])
    fake = FakeSavills(outcomes)

    discovery = await fake.client().discover_candidates()

    assert discovery.appearances == len(config.SEARCHES)
    assert discovery.source_complete is True
    assert discovery.candidates == [candidate()]
    landing_urls = [url for url, _ in fake.calls[::2]]
    assert landing_urls == [
        config.absolute_url(search.path) for search in config.SEARCHES
    ]
    assert all(
        parse_qs(urlsplit(url).query)["CurrentPage"] == ["1"]
        for url, _ in fake.calls[1::2]
    )


@pytest.mark.anyio
async def test_discovers_every_advertised_page(monkeypatch: pytest.MonkeyPatch) -> None:
    first_search = config.SEARCHES[0]
    monkeypatch.setattr(config, "SEARCHES", (first_search,))
    second_id = "gb0123s456790"
    fake = FakeSavills(
        [
            FakePage(fixture_search()),
            FakePage(search_payload([LISTING_ID], last_page=2, advertised_total=2)),
            FakePage(
                search_payload(
                    [second_id],
                    current_page=2,
                    last_page=2,
                    advertised_total=2,
                )
            ),
        ]
    )

    discovery = await fake.client().discover_candidates()

    assert [item.listing_id for item in discovery.candidates] == [
        LISTING_ID,
        second_id,
    ]
    assert discovery.appearances == 2
    assert discovery.source_complete is True
    assert [
        parse_qs(urlsplit(url).query)["CurrentPage"][0] for url, _ in fake.calls[1:]
    ] == ["1", "2"]


@pytest.mark.anyio
async def test_advertised_total_mismatch_preserves_candidates_as_incomplete(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(config, "SEARCHES", (config.SEARCHES[0],))
    fake = FakeSavills(
        [
            FakePage(fixture_search()),
            FakePage(search_payload([LISTING_ID], advertised_total=2)),
            FakePage(fixture_detail()),
        ]
    )

    result = await integration.scrape_all(client=fake.client())

    assert [item.source_listing_id for item in result.listings] == [LISTING_ID]
    assert result.source_complete is False
    assert "advertised=2 collected=1" in caplog.text


@pytest.mark.anyio
async def test_failed_location_preserves_a_successful_locations_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "SEARCHES", config.SEARCHES[:2])
    fake = FakeSavills(
        [
            FakePage({}, status=403),
            FakePage(fixture_search()),
            FakePage(search_payload([LISTING_ID])),
            FakePage(fixture_detail()),
        ]
    )

    result = await integration.scrape_all(client=fake.client())

    assert [item.source_listing_id for item in result.listings] == [LISTING_ID]
    assert result.source_complete is False


@pytest.mark.anyio
async def test_failed_pagination_marks_discovery_incomplete_and_keeps_other_locations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "SEARCHES", config.SEARCHES[:2])
    fake = FakeSavills(
        [
            FakePage(fixture_search()),
            FakePage(search_payload([LISTING_ID], last_page=2, advertised_total=2)),
            FakePage({}, status=403),
            FakePage(fixture_search()),
            FakePage(search_payload([LISTING_ID])),
            FakePage(fixture_detail()),
        ]
    )

    result = await integration.scrape_all(client=fake.client())

    assert [item.source_listing_id for item in result.listings] == [LISTING_ID]
    assert result.source_complete is False


@pytest.mark.anyio
async def test_every_location_failing_raises_instead_of_returning_an_empty_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "SEARCHES", config.SEARCHES[:2])
    fake = FakeSavills([FakePage({}, status=403), FakePage({}, status=403)])

    with pytest.raises(SourceUpstreamError, match="Every configured"):
        await integration.scrape_all(client=fake.client())


@pytest.mark.anyio
@pytest.mark.parametrize(
    "malformation",
    [
        "list_page",
        "page_map",
        "paging",
        "property_ids",
        "properties",
        "identity",
    ],
)
async def test_malformed_membership_state_is_an_upstream_failure(
    malformation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "SEARCHES", (config.SEARCHES[0],))
    payload = fixture_search()
    state = payload["props"]["initialReduxState"]
    page = state["listPage"]["pageMap"]["1"]
    if malformation == "list_page":
        state["listPage"] = None
    elif malformation == "page_map":
        state["listPage"]["pageMap"] = None
    elif malformation == "paging":
        page["paging"]["last"] = "1"
    elif malformation == "property_ids":
        page["results"]["Properties"] = None
    elif malformation == "properties":
        state["properties"] = None
    else:
        state["properties"]["GB0123S456789"]["ExternalPropertyID"] = "bad/id"
    fake = FakeSavills([FakePage(fixture_search()), FakePage(payload)])

    with pytest.raises(SourceUpstreamError, match="Every configured"):
        await fake.client().discover_candidates()


@pytest.mark.anyio
async def test_complete_empty_discovery_returns_a_complete_empty_result() -> None:
    outcomes: list[FakePage] = []
    empty_page = search_payload([], advertised_total=0)
    for _ in config.SEARCHES:
        outcomes.extend([FakePage(fixture_search()), FakePage(empty_page)])
    fake = FakeSavills(outcomes)

    result = await integration.scrape_all(client=fake.client())

    assert result.listings == []
    assert result.source_complete is True


@pytest.mark.anyio
async def test_full_run_bounds_concurrency_observes_once_and_sorts_stably() -> None:
    ids_and_prices = [
        ("gb0123s456793", 2_000_000),
        ("gb0123s456791", 1_000_000),
        ("gb0123s456792", 2_000_000),
        ("gb0123s456794", 7_000_000),
    ]
    candidates = [candidate(listing_id) for listing_id, _ in ids_and_prices]
    records: dict[str, dict[str, Any]] = {}
    for listing_id, price in ids_and_prices:
        record = copy.deepcopy(property_record(fixture_detail()))
        record["Price"] = price
        records[listing_id] = record
    client = FakeFullRunClient(candidates, records)

    result = await integration.scrape_all(client=client)  # type: ignore[arg-type]

    assert [listing.source_listing_id for listing in result.listings] == [
        "gb0123s456791",
        "gb0123s456792",
        "gb0123s456793",
        "gb0123s456794",
    ]
    assert {listing.observed_at for listing in result.listings}.__len__() == 1
    assert client.maximum_active == config.MAX_CONCURRENT_DETAIL_REQUESTS
    assert result.source_complete is True


@pytest.mark.anyio
async def test_one_failed_detail_preserves_usable_listings_as_incomplete() -> None:
    usable = candidate("gb0123s456780")
    failed = candidate("gb0123s456781")
    client = FakePolicyClient(
        [usable, failed],
        {
            usable.listing_id: property_record(fixture_detail()),
            failed.listing_id: SourceUpstreamError("safe upstream failure"),
        },
    )

    result = await integration.scrape_all(client=client)  # type: ignore[arg-type]

    assert [item.source_listing_id for item in result.listings] == [usable.listing_id]
    assert result.source_complete is False


@pytest.mark.anyio
async def test_every_detail_failure_raises_instead_of_returning_empty() -> None:
    candidates = [candidate("gb0123s456780"), candidate("gb0123s456781")]
    client = FakePolicyClient(
        candidates,
        {
            item.listing_id: SourceUpstreamError("safe upstream failure")
            for item in candidates
        },
    )

    with pytest.raises(SourceUpstreamError, match="Every Savills listing detail"):
        await integration.scrape_all(client=client)  # type: ignore[arg-type]


@pytest.mark.anyio
async def test_removed_detail_does_not_make_the_snapshot_incomplete() -> None:
    usable = candidate("gb0123s456780")
    removed = candidate("gb0123s456781")
    client = FakePolicyClient(
        [usable, removed],
        {
            usable.listing_id: property_record(fixture_detail()),
            removed.listing_id: SourceListingNotFoundError("removed"),
        },
    )

    result = await integration.scrape_all(client=client)  # type: ignore[arg-type]

    assert [item.source_listing_id for item in result.listings] == [usable.listing_id]
    assert result.source_complete is True


@pytest.mark.anyio
async def test_every_detail_removed_returns_a_complete_empty_snapshot() -> None:
    candidates = [candidate("gb0123s456780"), candidate("gb0123s456781")]
    client = FakePolicyClient(
        candidates,
        {item.listing_id: SourceListingNotFoundError("removed") for item in candidates},
    )

    result = await integration.scrape_all(client=client)  # type: ignore[arg-type]

    assert result.listings == []
    assert result.source_complete is True


@pytest.mark.anyio
async def test_every_detail_removed_retains_incomplete_discovery() -> None:
    item = candidate()
    client = FakePolicyClient(
        [item],
        {item.listing_id: SourceListingNotFoundError("removed")},
        discovery_complete=False,
    )

    result = await integration.scrape_all(client=client)  # type: ignore[arg-type]

    assert result.listings == []
    assert result.source_complete is False


@pytest.mark.anyio
async def test_mixed_detail_outcomes_only_count_real_failures_as_incomplete(
    caplog: pytest.LogCaptureFixture,
) -> None:
    usable = candidate("gb0123s456780")
    filtered = candidate("gb0123s456781")
    removed = candidate("gb0123s456782")
    failed = candidate("gb0123s456783")
    filtered_record = property_record(fixture_detail())
    filtered_record["Price"] = config.MIN_PRICE - 1
    client = FakePolicyClient(
        [usable, filtered, removed, failed],
        {
            usable.listing_id: property_record(fixture_detail()),
            filtered.listing_id: filtered_record,
            removed.listing_id: SourceListingNotFoundError("removed"),
            failed.listing_id: SourceUpstreamError("SECRET RAW RESPONSE"),
        },
        appearances=7,
    )

    with caplog.at_level("INFO"):
        result = await integration.scrape_all(client=client)  # type: ignore[arg-type]

    assert [item.source_listing_id for item in result.listings] == [usable.listing_id]
    assert result.source_complete is False
    assert "appearances=7 candidates=4 discovery_complete=True" in caplog.text
    assert "usable=1 filtered=1 removed=1 failed=1 source_complete=False" in caplog.text
    assert "SECRET RAW RESPONSE" not in caplog.text


@pytest.mark.anyio
async def test_invalid_detail_mapping_is_an_isolated_failure() -> None:
    usable = candidate("gb0123s456780")
    invalid = candidate("gb0123s456781")
    invalid_record = property_record(fixture_detail())
    invalid_record["PropertyCardImagesGallery"] = [
        {"DisplayOrder": 1, "ImageUrl_L": "https://example.com/raw image.jpg"}
    ]
    client = FakePolicyClient(
        [usable, invalid],
        {
            usable.listing_id: property_record(fixture_detail()),
            invalid.listing_id: invalid_record,
        },
    )

    result = await integration.scrape_all(client=client)  # type: ignore[arg-type]

    assert [item.source_listing_id for item in result.listings] == [usable.listing_id]
    assert result.source_complete is False


@pytest.mark.anyio
async def test_cancellation_ends_the_full_run() -> None:
    item = candidate()
    client = FakePolicyClient(
        [item],
        {item.listing_id: asyncio.CancelledError()},
    )

    with pytest.raises(asyncio.CancelledError):
        await integration.scrape_all(client=client)  # type: ignore[arg-type]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "rejection",
    [
        "missing_price",
        "price_below",
        "price_above",
        "missing_size",
        "size_above",
        "lease",
        "non_target_sector",
        "outside_region",
        "unavailable",
        "unknown_status",
    ],
)
async def test_every_intentional_filter_can_produce_a_complete_empty_result(
    rejection: str,
) -> None:
    item = candidate(region="North West" if rejection == "outside_region" else "London")
    record = copy.deepcopy(property_record(fixture_detail()))
    if rejection == "missing_price":
        record.update(
            {
                "Price": 0,
                "PriceValue": 0,
                "MinimumPrice": 0,
                "InvariantFullPriceText": "Price on application",
                "DisplayPriceText": "",
                "OriginalPriceText": "",
            }
        )
    elif rejection == "price_below":
        record["Price"] = config.MIN_PRICE - 1
    elif rejection == "price_above":
        record["Price"] = config.MAX_PRICE + 1
    elif rejection == "missing_size":
        record["Size"] = {"SqFt": 0}
        record["SizeMaximum"] = {"SqFt": 0}
    elif rejection == "size_above":
        record["SizeMaximum"] = {"SqFt": config.MAX_PROPERTY_SIZE_SQFT + 1}
    elif rejection == "lease":
        record["BuyOrRent"] = 1
    elif rejection == "non_target_sector":
        record["PropertyTypes"] = [{"Caption": "Retail"}]
        record["Description"] = "A high-street shop."
        record["WebFeatureList"] = ["Prominent frontage"]
    elif rejection == "unavailable":
        record["PropertyStatusFlagTranslation"] = "Sold"
    elif rejection == "unknown_status":
        record["PropertyStatusFlagTranslation"] = "Unrecognized state"

    client = FakeFullRunClient([item], {item.listing_id: record})
    result = await integration.scrape_all(client=client)  # type: ignore[arg-type]

    assert result.listings == []
    assert result.source_complete is True


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("property_type", "expected"),
    [
        ("Care home", ("Healthcare", "care_home")),
        ("Care homes", ("Healthcare", "care_home")),
        ("Medical clinic", ("Healthcare", "healthcare")),
        ("School", ("Education", "education")),
        ("Hotel", ("Leisure", "hotel")),
        ("Public house", ("Leisure", "pub")),
        ("Restaurant", ("Leisure", "restaurant")),
        ("Office", ("Offices", "office")),
        ("Offices", ("Offices", "office")),
        ("Co-working", ("Offices", "office")),
        ("Coworking", ("Offices", "office")),
        ("Flexspace", ("Offices", "office")),
        ("Light industrial unit", ("Small Industrial Sites", "light_industrial")),
        ("Warehouses", ("Small Industrial Sites", "light_industrial")),
        ("Leisure facility", ("Leisure", "leisure")),
        ("Cinema", ("Leisure", "leisure")),
    ],
)
async def test_every_target_taxonomy_is_eligible(
    property_type: str,
    expected: tuple[str, str],
) -> None:
    item = candidate()
    record = classification_record(property_type)
    client = FakeFullRunClient([item], {item.listing_id: record})

    result = await integration.scrape_all(client=client)  # type: ignore[arg-type]

    assert len(result.listings) == 1
    assert (result.listings[0].sector, result.listings[0].sub_sector) == expected


@pytest.mark.anyio
async def test_isolated_taxonomy_evidence_comes_only_from_the_property_type() -> None:
    """Guard the cases above: no other field may supply a taxonomy keyword."""
    item = candidate()
    client = FakeFullRunClient(
        [item], {item.listing_id: classification_record("Retail")}
    )

    result = await integration.scrape_all(client=client)  # type: ignore[arg-type]

    assert result.listings == []
    assert result.source_complete is True


@pytest.mark.anyio
async def test_price_and_size_boundaries_are_inclusive() -> None:
    low = candidate("gb0123s456780")
    high = candidate("gb0123s456781")
    low_record = copy.deepcopy(property_record(fixture_detail()))
    low_record["Price"] = config.MIN_PRICE
    low_record["SizeMaximum"] = {"SqFt": config.MAX_PROPERTY_SIZE_SQFT}
    low_record["PropertyStatusFlagTranslation"] = "Available"
    high_record = copy.deepcopy(property_record(fixture_detail()))
    high_record["Price"] = config.MAX_PRICE
    high_record["SizeMaximum"] = {"SqFt": config.MAX_PROPERTY_SIZE_SQFT}
    client = FakeFullRunClient(
        [high, low],
        {low.listing_id: low_record, high.listing_id: high_record},
    )

    result = await integration.scrape_all(client=client)  # type: ignore[arg-type]

    assert [listing.price for listing in result.listings] == [
        config.MIN_PRICE,
        config.MAX_PRICE,
    ]


@pytest.mark.anyio
async def test_text_size_uses_range_maximum_and_keeps_site_area_separate() -> None:
    item = candidate()
    record = copy.deepcopy(property_record(fixture_detail()))
    record["Size"] = {"SqFt": 0, "Acres": 0}
    record["SizeMaximum"] = {"SqFt": 0, "Acres": 0}
    record["LandArea"] = {"Acres": 0}
    record["Description"] = (
        "Office accommodation ranges from 10,000 sq ft to 30,000 sq ft. "
        "The site extends to 2 acres and 87,120 sq ft of land."
    )
    client = FakeFullRunClient([item], {item.listing_id: record})

    result = await integration.scrape_all(client=client)  # type: ignore[arg-type]

    assert len(result.listings) == 1
    assert result.listings[0].property_size_sqft == 30_000
    assert result.listings[0].site_area_acres == 2


@pytest.mark.anyio
async def test_site_square_feet_never_counts_as_building_accommodation() -> None:
    item = candidate()
    record = copy.deepcopy(property_record(fixture_detail()))
    record["Size"] = {"SqFt": 0, "Acres": 0}
    record["SizeMaximum"] = {"SqFt": 0, "Acres": 0}
    record["Description"] = "The site extends to 20,000 sq ft of land."
    client = FakeFullRunClient([item], {item.listing_id: record})

    result = await integration.scrape_all(client=client)  # type: ignore[arg-type]

    assert result.listings == []
    assert result.source_complete is True


@pytest.mark.anyio
async def test_saleable_area_square_feet_is_trustworthy_building_size() -> None:
    item = candidate()
    record = copy.deepcopy(property_record(fixture_detail()))
    record["Size"] = {"SqFt": 0, "Acres": 0}
    record["SizeMaximum"] = {"SqFt": 0, "Acres": 0}
    record["SaleableAreaSqFt"] = 9_500
    client = FakeFullRunClient([item], {item.listing_id: record})

    result = await integration.scrape_all(client=client)  # type: ignore[arg-type]

    assert len(result.listings) == 1
    assert result.listings[0].property_size_sqft == 9_500


@pytest.mark.anyio
async def test_saleable_area_square_feet_joins_the_range_maximum() -> None:
    item = candidate()
    record = copy.deepcopy(property_record(fixture_detail()))
    record["Size"] = {"SqFt": 9_000, "Acres": 0}
    record["SizeMaximum"] = {"SqFt": 0, "Acres": 0}
    record["SaleableAreaSqFt"] = config.MAX_PROPERTY_SIZE_SQFT + 1
    client = FakeFullRunClient([item], {item.listing_id: record})

    result = await integration.scrape_all(client=client)  # type: ignore[arg-type]

    assert result.listings == []
    assert result.source_complete is True


def test_misdecoded_pound_sign_is_kept_as_currency_evidence() -> None:
    assert normalize_rich_text("Guide price �2,500,000") == "Guide price £2,500,000"


@pytest.mark.anyio
async def test_a_lone_pound_sign_is_not_treated_as_optional_text() -> None:
    payload = fixture_detail()
    record = property_record(payload)
    record["GuidePriceText"] = "�"
    record["InvariantFullPriceText"] = ""
    record["LocalAuthorityName"] = "�"
    fake = FakeSavills([FakePage(payload)])

    listing = await integration.fetch_listing(LISTING_ID, client=fake.client())

    assert listing.price_qualifier is None
    assert listing.local_authority is None


@pytest.mark.anyio
async def test_text_only_price_with_a_misdecoded_pound_sign_stays_eligible() -> None:
    item = candidate()
    record = copy.deepcopy(property_record(fixture_detail()))
    record.update(
        {
            "Price": 0,
            "PriceValue": 0,
            "MinimumPrice": 0,
            "GuidePriceText": "",
            "InvariantFullPriceText": "Offers in excess of �2,500,000",
            "Description": "Guide price �2,500,000 for the office building.",
        }
    )
    client = FakeFullRunClient([item], {item.listing_id: record})

    result = await integration.scrape_all(client=client)  # type: ignore[arg-type]

    assert len(result.listings) == 1
    listing = result.listings[0]
    assert listing.price == 2_500_000
    assert listing.price_qualifier == "Offers in excess of"
    assert listing.description is not None
    assert "£2,500,000" in listing.description


def test_public_package_exports_savills_operations() -> None:
    assert savills.__all__ == ["fetch_listing", "scrape_all"]
    assert savills.fetch_listing is integration.fetch_listing
    assert savills.scrape_all is integration.scrape_all


@pytest.mark.anyio
async def test_fetch_writes_no_runtime_files(tmp_path: Path) -> None:
    fake = FakeSavills([FakePage(fixture_detail())])
    working_directory = Path.cwd()
    os.chdir(tmp_path)
    try:
        await integration.fetch_listing(LISTING_ID, client=fake.client())
    finally:
        os.chdir(working_directory)

    assert list(tmp_path.iterdir()) == []


def test_saved_fixture_retains_the_real_savills_detail_shape() -> None:
    payload = copy.deepcopy(fixture_detail())
    record = property_record(payload)

    assert record["ExternalPropertyID"] == "GB0123S456789"
    assert "MetaInformation" in record
    assert "PropertyCardImagesGallery" in record
    assert "LongDescription" in record
