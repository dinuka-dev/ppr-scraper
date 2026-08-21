from __future__ import annotations

import asyncio
import json
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from ppr_scraper.sources.errors import SourceListingNotFoundError, SourceUpstreamError
from ppr_scraper.sources.rightmove import config, integration
from ppr_scraper.sources.rightmove.client import RightmoveClient
from ppr_scraper.sources.rightmove.mapping import map_listing
from ppr_scraper.sources.rightmove.models import FetchedListing, ListingCandidate
from ppr_scraper.sources.rightmove.parsing import (
    RightmovePageParseError,
    extract_listing_page_model,
)


class FakeSelectorResult:
    def __init__(self, values: list[str]) -> None:
        self.values = values

    def get(self) -> str | None:
        return self.values[0] if self.values else None

    def getall(self) -> list[str]:
        return self.values


class FakePage:
    def __init__(
        self,
        *,
        status: int = 200,
        next_data: dict[str, Any] | None = None,
        scripts: list[str] | None = None,
        body: bytes = b"",
        url: str = "",
    ) -> None:
        self.status = status
        self.url = url
        self.body = body
        self.encoding = "utf-8"
        self._next_data = next_data
        self._scripts = scripts or []

    def css(self, selector: str) -> FakeSelectorResult:
        if selector == "script#__NEXT_DATA__::text" and self._next_data is not None:
            return FakeSelectorResult([json.dumps(self._next_data)])
        if selector == "script::text":
            return FakeSelectorResult(self._scripts)
        return FakeSelectorResult([])


def property_model(
    *,
    listing_id: str = "123",
    size_sqft: float | None = 12_000,
    price: float = 2_500_000,
    property_sub_type: str = "Office",
) -> dict[str, Any]:
    sizings: list[dict[str, Any]] = []
    if size_sqft is not None:
        sizings.append(
            {
                "unit": "sqft",
                "minimumSize": size_sqft,
                "maximumSize": size_sqft,
            }
        )

    return {
        "propertyData": {
            "id": int(listing_id),
            "address": {
                "displayAddress": "1 Example Road, London, SW1A 1AA",
                "outcode": "SW1A",
                "incode": "1AA",
            },
            "text": {
                "description": (
                    f"Modern {property_sub_type.lower()} with "
                    "12 allocated car parking spaces."
                )
            },
            "keyFeatures": [
                f"Central London {property_sub_type.lower()}",
                "Passenger lift",
            ],
            "propertySubType": property_sub_type,
            "transactionType": "BUY",
            "tenure": {"tenureType": "Freehold"},
            "sizings": sizings,
            "status": {"archived": False, "published": True},
            "location": {"latitude": 51.5, "longitude": -0.12},
            "features": {"parking": []},
            "prices": {
                "primaryPrice": f"£{price:,.0f}",
                "displayPriceQualifier": "Offers Over",
            },
            "images": [{"url": "https://media.rightmove.co.uk/example.jpeg"}],
        },
        "analyticsInfo": {
            "analyticsProperty": {
                "added": "20260810",
                "price": price,
                "soldSTC": False,
            }
        },
    }


def browser_rendered_scripts(
    *,
    listing_id: str = "123",
    price: float = 2_500_000,
    size_sqft: float | None = 12_000,
) -> list[str]:
    """Return the scripts of a listing page that renders in the browser.

    Those pages carry page configuration first and the listing itself later.
    """
    building = {
        "id": listing_id,
        "description": (
            "<b>Modern office</b><br />with 12 allocated car parking spaces."
        ),
        "keyFeatures": ["Central London office", "Passenger lift"],
        "transactionType": "SALES",
        "tenureType": "FREEHOLD",
        "status": "AVAILABLE",
        "archived": False,
        "pricing": {"price": price, "displayQualifier": "GUIDE_PRICE"},
        "sizing": {"unit": "SQFT", "size": size_sqft, "minSize": None, "maxSize": None},
        "location": {
            "displayAddress": "1 Example Road, London, SW1A 1AA",
            "postcode": {"outcode": "SW1A", "incode": "1AA"},
            "latitude": 51.5,
            "longitude": -0.12,
        },
        "primaryPropertyClassification": {
            "propertyClassificationType": "OFFICES",
            "propertyClassificationSubType": "OFFICE",
        },
        "media": {"photos": [{"uri": "property-photo/example.jpeg"}]},
    }
    hydration_data = json.dumps(
        {"loaderData": {"0-0": {"propertyListing": {"building": building}}}}
    )

    return [
        'window.PAGE_MODEL = {"featureSwitches": {}, "deviceType": "desktop"};',
        f"window.__staticRouterHydrationData = "
        f"JSON.parse({json.dumps(hydration_data)});",
    ]


def candidate(
    listing_id: str = "123",
    *,
    price: float = 2_500_000,
    property_sub_type: str = "Office",
) -> ListingCandidate:
    return ListingCandidate(
        listing_id=listing_id,
        region="London",
        source_location="London",
        summary={
            "id": int(listing_id),
            "displayAddress": "1 Example Road, London, SW1A 1AA",
            "propertySubType": property_sub_type,
            "propertyTypeFullDescription": f"{property_sub_type} for sale",
            "heading": "Commercial property",
            "summary": "A useful commercial property",
            "displaySize": "12,000 sq. ft.",
            "price": {
                "amount": price,
                "displayPrices": [{"displayPriceQualifier": "Offers Over"}],
            },
            "firstVisibleDate": "2026-08-10T09:30:00Z",
            "updateDate": "2026-08-11T10:00:00Z",
            "displayStatus": "",
            "transactionType": "buy",
            "tenure": {"tenureType": "Freehold"},
        },
    )


def fetched_listing(
    *,
    listing_id: str = "123",
    size_sqft: float | None = 12_000,
    price: float = 2_500_000,
    property_sub_type: str = "Office",
) -> FetchedListing:
    return FetchedListing(
        listing_id=listing_id,
        listing_url=f"https://www.rightmove.co.uk/properties/{listing_id}",
        page_model=property_model(
            listing_id=listing_id,
            size_sqft=size_sqft,
            price=price,
            property_sub_type=property_sub_type,
        ),
        page=FakePage(),
    )


def search_page(
    *,
    location_identifier: str | None = None,
    properties: list[dict[str, Any]] | None = None,
    next_index: str | None = None,
) -> FakePage:
    search_results: dict[str, Any] = {
        "properties": properties or [],
        "pagination": {"next": next_index},
    }
    if location_identifier is not None:
        search_results["searchParameters"] = {"locationIdentifier": location_identifier}
    return FakePage(
        next_data={"props": {"pageProps": {"searchResults": search_results}}}
    )


def test_map_listing_builds_the_canonical_shape() -> None:
    listing = map_listing(
        fetched_listing(),
        candidate=candidate(),
        require_full_run_match=True,
    )

    assert listing is not None
    assert listing.source == "rightmove"
    assert listing.source_listing_id == "123"
    assert listing.status == "available"
    assert listing.listed_at == "2026-08-10T09:30:00Z"
    assert listing.source_updated_at == "2026-08-11T10:00:00Z"
    assert listing.address == "1 Example Road, London, SW1A 1AA"
    assert listing.postcode == "SW1A 1AA"
    assert listing.region == "London"
    assert listing.sector == "Offices"
    assert listing.sub_sector == "office"
    assert listing.transaction_type == "buy"
    assert listing.tenure == "freehold"
    assert listing.price == 2_500_000
    assert listing.property_size_sqft == 12_000
    assert listing.parking_spaces == 12
    assert listing.image_url == "https://media.rightmove.co.uk/example.jpeg"


def test_missing_size_is_skipped_in_full_run_but_inspectable_as_unknown() -> None:
    fetched = fetched_listing(size_sqft=None)
    full_run_candidate = candidate()
    full_run_candidate.summary["displaySize"] = ""

    full_run_result = map_listing(
        fetched,
        candidate=full_run_candidate,
        require_full_run_match=True,
    )
    inspected_result = map_listing(fetched, require_full_run_match=False)

    assert full_run_result is None
    assert inspected_result is not None
    assert inspected_result.status == "unknown"
    assert inspected_result.property_size_sqft is None


@pytest.mark.parametrize(
    ("price", "property_sub_type"),
    [
        (999_999, "Office"),
        (7_000_001, "Office"),
        (2_500_000, "Retail Shop"),
    ],
)
def test_full_run_rejects_out_of_scope_listings(
    price: float,
    property_sub_type: str,
) -> None:
    listing = map_listing(
        fetched_listing(price=price, property_sub_type=property_sub_type),
        candidate=candidate(price=price, property_sub_type=property_sub_type),
        require_full_run_match=True,
    )

    assert listing is None


def test_parser_supports_the_packed_page_model() -> None:
    packed_values = [{"propertyData": 1}, {"id": 2}, 123]
    wrapper = {"data": json.dumps(packed_values)}
    script = f"window.__PAGE_MODEL = {json.dumps(wrapper)};"

    page_model = extract_listing_page_model(FakePage(scripts=[script]))

    assert page_model == {"propertyData": {"id": 123}}


def test_parser_reads_a_browser_rendered_listing_page() -> None:
    page_model = extract_listing_page_model(
        FakePage(scripts=browser_rendered_scripts())
    )

    property_data = page_model["propertyData"]
    assert property_data["id"] == "123"
    assert property_data["propertySubType"] == "Office"
    assert property_data["address"] == {
        "displayAddress": "1 Example Road, London, SW1A 1AA",
        "outcode": "SW1A",
        "incode": "1AA",
    }
    assert property_data["sizings"] == [
        {"unit": "sqft", "minimumSize": None, "maximumSize": 12_000}
    ]
    assert property_data["status"] == {"archived": False, "published": True}
    assert property_data["images"] == [
        {"url": "https://media.rightmove.co.uk/property-photo/example.jpeg"}
    ]
    assert page_model["analyticsInfo"]["analyticsProperty"] == {
        "price": 2_500_000,
        "priceQualifier": "Guide Price",
    }


def test_parser_rejects_page_configuration_that_carries_no_listing() -> None:
    configuration_only = ['window.PAGE_MODEL = {"featureSwitches": {}};']

    with pytest.raises(RightmovePageParseError):
        extract_listing_page_model(FakePage(scripts=configuration_only))


def test_browser_rendered_listing_maps_to_the_canonical_shape() -> None:
    page = FakePage(scripts=browser_rendered_scripts())
    fetched = FetchedListing(
        listing_id="123",
        listing_url="https://www.rightmove.co.uk/properties/123",
        page_model=extract_listing_page_model(page),
        page=page,
    )

    listing = map_listing(fetched, require_full_run_match=False)

    assert listing is not None
    assert listing.status == "available"
    assert listing.address == "1 Example Road, London, SW1A 1AA"
    assert listing.postcode == "SW1A 1AA"
    assert listing.latitude == 51.5
    assert listing.property_type == "Office"
    assert listing.sector == "Offices"
    assert listing.transaction_type == "buy"
    assert listing.tenure == "freehold"
    assert listing.price == 2_500_000
    assert listing.price_qualifier == "Guide Price"
    assert listing.property_size_sqft == 12_000
    assert listing.parking_spaces == 12
    assert listing.description == "Modern office with 12 allocated car parking spaces."
    assert listing.image_url == (
        "https://media.rightmove.co.uk/property-photo/example.jpeg"
    )


@pytest.mark.anyio
async def test_client_discovers_first_occurrence_across_locations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        config,
        "LOCATION_REGIONS",
        (("First", "First Region"), ("Second", "Second Region")),
    )
    monkeypatch.setattr(config, "REQUEST_DELAY_SECONDS", 0)
    calls: list[tuple[str, dict[str, Any]]] = []

    async def fetch_page(url: str, **kwargs: Any) -> FakePage:
        calls.append((url, kwargs))
        if url.endswith("/First.html"):
            return search_page(location_identifier="REGION^1")
        if url.endswith("/Second.html"):
            return search_page(location_identifier="REGION^2")

        query = parse_qs(urlsplit(url).query)
        location_identifier = query["locationIdentifier"][0]
        if location_identifier == "REGION^1":
            return search_page(properties=[{"id": 1}, {"id": 2}])
        return search_page(properties=[{"id": 2}, {"id": 3}])

    candidates, source_complete = await RightmoveClient(
        fetch_page
    ).discover_candidates()

    assert [item.listing_id for item in candidates] == ["1", "2", "3"]
    assert candidates[1].region == "First Region"
    assert source_complete is True
    assert all(kwargs["impersonate"] == "chrome" for _, kwargs in calls)
    assert all(kwargs["stealthy_headers"] is True for _, kwargs in calls)


@pytest.mark.anyio
async def test_client_reports_partial_location_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        config,
        "LOCATION_REGIONS",
        (("Failed", "First Region"), ("Successful", "Second Region")),
    )
    monkeypatch.setattr(config, "REQUEST_DELAY_SECONDS", 0)

    async def fetch_page(url: str, **_: Any) -> FakePage:
        if url.endswith("/Failed.html"):
            return FakePage(status=503)
        if url.endswith("/Successful.html"):
            return search_page(location_identifier="REGION^2")
        return search_page(properties=[])

    candidates, source_complete = await RightmoveClient(
        fetch_page
    ).discover_candidates()

    assert candidates == []
    assert source_complete is False


@pytest.mark.anyio
async def test_client_distinguishes_missing_and_invalid_listing_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "REQUEST_DELAY_SECONDS", 0)
    calls = 0

    async def fetch_page(_: str, **__: Any) -> FakePage:
        nonlocal calls
        calls += 1
        return FakePage(status=404)

    client = RightmoveClient(fetch_page)

    with pytest.raises(SourceListingNotFoundError):
        await client.fetch_listing("not-numeric")
    assert calls == 0

    with pytest.raises(SourceListingNotFoundError):
        await client.fetch_listing("123")
    assert calls == 1


@pytest.mark.anyio
async def test_client_treats_a_withdrawn_listing_as_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "REQUEST_DELAY_SECONDS", 0)

    async def fetch_page(_: str, **__: Any) -> FakePage:
        return FakePage(status=410)

    with pytest.raises(SourceListingNotFoundError):
        await RightmoveClient(fetch_page).fetch_listing("123")


@pytest.mark.anyio
async def test_client_follows_a_renumbered_listing_to_its_new_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "REQUEST_DELAY_SECONDS", 0)
    new_id = "760579516703745"

    async def fetch_page(_: str, **__: Any) -> FakePage:
        # Requesting the old ID lands on the same property renumbered.
        return FakePage(
            url=f"https://www.rightmove.co.uk/properties/{new_id}",
            scripts=browser_rendered_scripts(listing_id=new_id),
        )

    fetched = await RightmoveClient(fetch_page).fetch_listing("88115928")

    assert fetched.listing_id == new_id
    assert fetched.listing_url == f"https://www.rightmove.co.uk/properties/{new_id}"


@pytest.mark.anyio
async def test_client_rejects_a_different_listing_without_a_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "REQUEST_DELAY_SECONDS", 0)

    async def fetch_page(_: str, **__: Any) -> FakePage:
        return FakePage(
            url="https://www.rightmove.co.uk/properties/123",
            scripts=browser_rendered_scripts(listing_id="456"),
        )

    with pytest.raises(SourceUpstreamError):
        await RightmoveClient(fetch_page).fetch_listing("123")


@pytest.mark.anyio
async def test_client_reports_an_unreadable_listing_page_as_an_upstream_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "REQUEST_DELAY_SECONDS", 0)
    packed_values = [{"metadata": 1}, {"id": 2}, 123]
    wrapper = {"data": json.dumps(packed_values)}

    async def fetch_page(_: str, **__: Any) -> FakePage:
        return FakePage(scripts=[f"window.__PAGE_MODEL = {json.dumps(wrapper)};"])

    with pytest.raises(SourceUpstreamError):
        await RightmoveClient(fetch_page).fetch_listing("123")


@pytest.mark.anyio
async def test_scrape_all_uses_adjustable_bounded_concurrency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidates = [candidate(str(index)) for index in range(1, 7)]

    class FakeClient:
        current_requests = 0
        maximum_requests = 0

        async def discover_candidates(
            self,
        ) -> tuple[list[ListingCandidate], bool]:
            return candidates, True

        async def fetch_listing(self, listing_id: str) -> FetchedListing:
            self.current_requests += 1
            self.maximum_requests = max(
                self.maximum_requests,
                self.current_requests,
            )
            await asyncio.sleep(0.01)
            self.current_requests -= 1
            return fetched_listing(listing_id=listing_id)

    fake_client = FakeClient()
    monkeypatch.setattr(integration, "RightmoveClient", lambda: fake_client)
    monkeypatch.setattr(config, "MAX_CONCURRENT_DETAIL_REQUESTS", 2)

    result = await integration.scrape_all()

    assert len(result.listings) == 6
    assert result.source_complete is True
    assert fake_client.maximum_requests == 2


@pytest.mark.anyio
async def test_scrape_all_keeps_usable_listings_after_one_detail_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeClient:
        async def discover_candidates(
            self,
        ) -> tuple[list[ListingCandidate], bool]:
            return [candidate("1"), candidate("2")], True

        async def fetch_listing(self, listing_id: str) -> FetchedListing:
            if listing_id == "1":
                raise SourceUpstreamError("temporary failure")
            return fetched_listing(listing_id=listing_id)

    monkeypatch.setattr(integration, "RightmoveClient", FakeClient)

    result = await integration.scrape_all()

    assert [listing.source_listing_id for listing in result.listings] == ["2"]
    assert result.source_complete is False


@pytest.mark.anyio
async def test_scrape_all_reports_partial_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeClient:
        async def discover_candidates(
            self,
        ) -> tuple[list[ListingCandidate], bool]:
            return [candidate("1")], False

        async def fetch_listing(self, listing_id: str) -> FetchedListing:
            return fetched_listing(listing_id=listing_id)

    monkeypatch.setattr(integration, "RightmoveClient", FakeClient)

    result = await integration.scrape_all()

    assert [listing.source_listing_id for listing in result.listings] == ["1"]
    assert result.source_complete is False


@pytest.mark.anyio
async def test_scrape_all_reports_filtered_and_empty_runs_as_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeClient:
        async def discover_candidates(
            self,
        ) -> tuple[list[ListingCandidate], bool]:
            return [candidate("1", property_sub_type="Retail Shop")], True

        async def fetch_listing(self, listing_id: str) -> FetchedListing:
            raise AssertionError(f"filtered candidate was fetched: {listing_id}")

    monkeypatch.setattr(integration, "RightmoveClient", FakeClient)

    result = await integration.scrape_all()

    assert result.listings == []
    assert result.source_complete is True
