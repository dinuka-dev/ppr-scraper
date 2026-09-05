from __future__ import annotations

import asyncio
import json
import re
import urllib.parse
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from ppr_scraper.sources.errors import (
    SourceListingNotFoundError,
    SourceUpstreamError,
)
from ppr_scraper.sources.lsh import config, integration
from ppr_scraper.sources.lsh.client import LshClient
from ppr_scraper.sources.lsh.mapping import (
    classify_listing,
    parse_price,
    parse_size_field,
)
from ppr_scraper.sources.lsh.parsing import parse_search_results
from ppr_scraper.sources.rightmove.config import SECTOR_KEYWORDS

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "lsh"
DETAIL_URL = "https://www.lsh.co.uk/find/properties/essex/witham/2051805"
# The two-segment URL form, which is absent from the saved sitemap.
SHORT_DETAIL_URL = "https://www.lsh.co.uk/find/properties/se18/2049672"


class FakeResponse:
    def __init__(
        self,
        body: str | bytes | None = None,
        *,
        status: int = 200,
        json_payload: Any = None,
    ) -> None:
        self.status = status
        self.body = (
            json.dumps(json_payload).encode("utf-8")
            if json_payload is not None
            else body
        )
        self.encoding = "utf-8"

    def json(self) -> Any:
        if isinstance(self.body, bytes):
            return json.loads(self.body.decode("utf-8"))
        return json.loads(self.body or "")


def fixture_detail(*, full_postcode: bool = False) -> str:
    detail = (FIXTURE_DIR / "detail_page.html").read_text(encoding="utf-8")
    if full_postcode:
        detail = detail.replace(
            "East Of England, CM8",
            "East Of England, CM8 3DG",
        )
    return detail


def fake_fetcher(
    *,
    detail: str | None = None,
    postcode_result: str | None = None,
    postcode_status: int = 200,
    sitemap_status: int = 200,
):
    calls: list[tuple[str, dict[str, Any]]] = []
    sitemap = (FIXTURE_DIR / "sitemap.xml").read_bytes()

    async def fetch_page(url: str, **kwargs: Any) -> FakeResponse:
        calls.append((url, kwargs))
        if url == config.SITEMAP_URL:
            return FakeResponse(sitemap, status=sitemap_status)
        if url == DETAIL_URL:
            return FakeResponse(detail or fixture_detail())
        if url.startswith(config.POSTCODE_LOOKUP_URL):
            return FakeResponse(
                status=postcode_status,
                json_payload={
                    "result": (
                        {"admin_district": postcode_result}
                        if postcode_result is not None
                        else None
                    )
                },
            )
        raise AssertionError(f"unexpected URL: {url}")

    return fetch_page, calls


def detail_variant(
    *,
    price: str | None = "£2,500,000",
    tenure: str | None = None,
    size: str | None = None,
    types: str | None = None,
    caption: str | None = None,
    address: str | None = None,
    classifiable: bool = True,
) -> str:
    """Vary the saved detail page in the ways a full run has to react to."""
    detail = fixture_detail()
    if price is not None:
        detail = detail.replace(
            '<ul class="base overview__details mega">',
            '<ul class="base overview__details mega">'
            f"<li><span>Price:</span><span>{price}</span></li>",
        )
    if tenure is not None:
        detail = detail.replace("<span>Leasehold</span>", f"<span>{tenure}</span>")
    if size is not None:
        detail = detail.replace("5,300 sq ft", size)
    if types is not None:
        detail = detail.replace(
            "Industrial/Warehouse/Logistics, Trade Counter/Workshop", types
        )
    if caption is not None:
        detail = detail.replace(
            '<p class="tera bold caps">For Sale or For Rent</p>',
            f'<p class="tera bold caps">{caption}</p>',
        )
    if address is not None:
        detail = detail.replace(
            "Unit 5 Freebournes Park, Freebournes Road, Witham, East Of England, CM8",
            address,
        )
    if not classifiable:
        # Drop the descriptive text the wider keyword scan would classify on.
        detail = detail.replace('class="ws-pl"', 'class="ws-removed"')
        detail = detail.replace('class="base line-height--default "', 'class="base"')
    return detail


def search_card(listing_url: str) -> str:
    """Return one real search result card pointed at ``listing_url``."""
    results_html = json.loads(
        (FIXTURE_DIR / "search_response.json").read_text(encoding="utf-8")
    )["ResultsHtml"]
    card = (
        '<div class="slice desktop:1of2 row">'
        + results_html.split('<div class="slice desktop:1of2 row">')[1]
    )
    return re.sub(
        r'href="[^"]*"',
        f'href="{urlsplit(listing_url).path}"',
        card,
        count=1,
    )


def search_payload(cards: list[str], *, has_more: bool) -> dict[str, Any]:
    payload = json.loads(
        (FIXTURE_DIR / "search_response.json").read_text(encoding="utf-8")
    )
    payload["ResultsHtml"] = "\n".join(cards)
    payload["HasMoreResults"] = has_more
    payload["TotalResults"] = len(cards)
    return payload


def location_of(body: dict[str, str]) -> str:
    for location in config.LOCATIONS:
        if body.get("Latitude") == str(location["lat"]):
            return str(location["name"])
    raise AssertionError(f"unexpected search coordinates: {body.get('Latitude')}")


def run_fetcher(
    *,
    pages_by_location: dict[str, list[list[str]]] | None = None,
    detail_pages: dict[str, str] | None = None,
    detail_statuses: dict[str, int] | None = None,
    failing_locations: frozenset[str] = frozenset(),
    sitemap_status: int = 200,
    postcode_result: str | None = None,
):
    """Serve search, sitemap, detail, and postcode responses from one seam."""
    calls: list[tuple[str, dict[str, Any]]] = []
    concurrency = {"current": 0, "peak": 0}
    sitemap = (FIXTURE_DIR / "sitemap.xml").read_bytes()
    pages_by_location = pages_by_location or {}
    detail_pages = detail_pages or {}
    detail_statuses = detail_statuses or {}

    async def fetch_page(url: str, **kwargs: Any) -> FakeResponse:
        calls.append((url, kwargs))

        if url == config.SEARCH_URL:
            body = dict(urllib.parse.parse_qsl(kwargs.get("data") or ""))
            location = location_of(body)
            if location in failing_locations:
                return FakeResponse("", status=503)
            pages = pages_by_location.get(location, [])
            index = int(body["PropertyPage"]) - 1
            cards = pages[index] if index < len(pages) else []
            return FakeResponse(
                json_payload=search_payload(cards, has_more=index + 1 < len(pages))
            )

        if url == config.SITEMAP_URL:
            return FakeResponse(sitemap, status=sitemap_status)

        if url.startswith(config.POSTCODE_LOOKUP_URL):
            await asyncio.sleep(0.01)
            return FakeResponse(
                status=200,
                json_payload={
                    "result": (
                        {"admin_district": postcode_result}
                        if postcode_result is not None
                        else None
                    )
                },
            )

        if url in detail_pages or url in detail_statuses:
            concurrency["current"] += 1
            concurrency["peak"] = max(concurrency["peak"], concurrency["current"])
            try:
                await asyncio.sleep(0.01)
                return FakeResponse(
                    detail_pages.get(url, ""),
                    status=detail_statuses.get(url, 200),
                )
            finally:
                concurrency["current"] -= 1

        raise AssertionError(f"unexpected URL: {url}")

    return fetch_page, calls, concurrency


@pytest.fixture
def undelayed_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop the polite request delays so run tests stay fast."""
    monkeypatch.setattr(config, "SEARCH_PAGE_DELAY_SECONDS", 0)
    monkeypatch.setattr(config, "DETAIL_FETCH_DELAY_SECONDS", 0)


def test_lsh_package_exports_its_own_operations() -> None:
    from ppr_scraper.sources import lsh

    assert lsh.fetch_listing is integration.fetch_listing
    assert lsh.scrape_all is integration.scrape_all


@pytest.mark.anyio
@pytest.mark.usefixtures("undelayed_run")
async def test_scrape_all_searches_every_location_and_keeps_first_sightings() -> None:
    fetch_page, calls, _ = run_fetcher(
        pages_by_location={
            "London": [[search_card(DETAIL_URL)]],
            # Paging: the duplicate arrives on a second page of a later location.
            "Essex": [[search_card(SHORT_DETAIL_URL)], [search_card(DETAIL_URL)]],
        },
        detail_pages={
            DETAIL_URL: detail_variant(address="1 Some Street, Nowhere"),
            SHORT_DETAIL_URL: detail_variant(address="9 High Street, Kent, ME1 1AA"),
        },
    )

    result = await integration.scrape_all(LshClient(fetch_page))
    listings = result.listings

    by_id = {listing.source_listing_id: listing for listing in listings}
    assert sorted(by_id) == ["2049672", "2051805"]

    searched_locations = [
        location_of(dict(urllib.parse.parse_qsl(kwargs["data"])))
        for url, kwargs in calls
        if url == config.SEARCH_URL
    ]
    assert searched_locations == [
        "London",
        "Essex",
        "Essex",
        "Hertfordshire",
        "Berkshire",
        "Buckinghamshire",
        "Kent",
        "Surrey",
        "South East",
    ]

    # Found under London first, so a duplicate under Essex keeps London's region.
    assert by_id["2051805"].listing_url == DETAIL_URL
    assert by_id["2051805"].region == "London"
    assert by_id["2051805"].source_updated_at == "2026-08-19T04:23:47Z"
    assert by_id["2051805"].source == "lsh"
    assert by_id["2051805"].price == 2_500_000
    assert by_id["2051805"].transaction_type == "buy"

    # The address wins over the region of the location it was found under.
    assert by_id["2049672"].listing_url == SHORT_DETAIL_URL
    assert by_id["2049672"].region == "South East"
    assert by_id["2049672"].source_updated_at is None

    # The duplicate sighting costs no second detail request.
    detail_requests = [url for url, _ in calls if url in {DETAIL_URL, SHORT_DETAIL_URL}]
    assert sorted(detail_requests) == sorted({DETAIL_URL, SHORT_DETAIL_URL})
    assert result.source_complete is True


@pytest.mark.anyio
@pytest.mark.usefixtures("undelayed_run")
async def test_scrape_all_posts_the_configured_search_form_per_location() -> None:
    fetch_page, calls, _ = run_fetcher()

    result = await integration.scrape_all(LshClient(fetch_page))

    searches = [kwargs for url, kwargs in calls if url == config.SEARCH_URL]
    assert len(searches) == len(config.LOCATIONS)
    assert all(search["method"] == "POST" for search in searches)
    assert all(search["headers"] == config.SEARCH_HEADERS for search in searches)

    london = dict(urllib.parse.parse_qsl(searches[0]["data"]))
    assert london["Latitude"] == str(config.LOCATIONS[0]["lat"])
    assert london["Longitude"] == str(config.LOCATIONS[0]["lng"])
    assert london["Radius"] == str(config.LOCATIONS[0]["radius_km"])
    assert london["PriceStart"] == str(config.PRICE_MIN)
    assert london["PriceEnd"] == str(config.PRICE_MAX)
    assert london["ForSale"] == "true"
    assert london["ForRent"] == "false"
    assert london["PropertyPage"] == "1"
    assert london["PropertyResultsPerPage"] == str(config.SEARCH_RESULTS_PER_PAGE)
    assert "AllPropertyGroups[]" in london
    assert result.listings == []
    assert result.source_complete is True


@pytest.mark.anyio
@pytest.mark.usefixtures("undelayed_run")
@pytest.mark.parametrize(
    ("reason", "detail"),
    [
        ("to let", detail_variant(tenure="To Let")),
        ("no price", detail_variant(price=None)),
        ("price under the floor", detail_variant(price="£500,000")),
        ("price over the ceiling", detail_variant(price="£8,000,000")),
        ("no size", detail_variant(size="")),
        ("size over the limit", detail_variant(size="45,000 sq ft")),
        ("no sector", detail_variant(types="Land", classifiable=False)),
    ],
    ids=[
        "to-let",
        "no-price",
        "price-under-floor",
        "price-over-ceiling",
        "no-size",
        "size-over-limit",
        "no-sector",
    ],
)
async def test_scrape_all_rejects_out_of_scope_listings(
    reason: str,
    detail: str,
) -> None:
    fetch_page, _, _ = run_fetcher(
        pages_by_location={"London": [[search_card(DETAIL_URL)]]},
        detail_pages={DETAIL_URL: detail},
    )

    result = await integration.scrape_all(LshClient(fetch_page))

    assert result.listings == []
    assert result.source_complete is True


@pytest.mark.anyio
@pytest.mark.usefixtures("undelayed_run")
async def test_scrape_all_rejects_to_let_overview_labels() -> None:
    detail = detail_variant().replace(
        "<span>Tenure:</span>",
        "<span>To Let:</span>",
    )
    fetch_page, _, _ = run_fetcher(
        pages_by_location={"London": [[search_card(DETAIL_URL)]]},
        detail_pages={DETAIL_URL: detail},
    )

    result = await integration.scrape_all(LshClient(fetch_page))

    assert result.listings == []
    assert result.source_complete is True


@pytest.mark.anyio
@pytest.mark.usefixtures("undelayed_run")
async def test_scrape_all_skips_an_unrecognised_availability_caption() -> None:
    fetch_page, _, _ = run_fetcher(
        pages_by_location={
            "London": [[search_card(DETAIL_URL), search_card(SHORT_DETAIL_URL)]]
        },
        detail_pages={
            DETAIL_URL: detail_variant(caption="Coming Soon"),
            SHORT_DETAIL_URL: detail_variant(),
        },
    )

    result = await integration.scrape_all(LshClient(fetch_page))

    assert [listing.source_listing_id for listing in result.listings] == ["2049672"]
    assert result.source_complete is True


@pytest.mark.anyio
@pytest.mark.usefixtures("undelayed_run")
async def test_one_failing_location_keeps_the_listings_of_the_others() -> None:
    fetch_page, _, _ = run_fetcher(
        pages_by_location={
            "London": [[search_card(DETAIL_URL)]],
            "Essex": [[search_card(SHORT_DETAIL_URL)]],
        },
        detail_pages={SHORT_DETAIL_URL: detail_variant()},
        failing_locations=frozenset({"London"}),
    )

    result = await integration.scrape_all(LshClient(fetch_page))

    assert [listing.source_listing_id for listing in result.listings] == ["2049672"]
    assert result.source_complete is False


@pytest.mark.anyio
@pytest.mark.usefixtures("undelayed_run")
async def test_every_location_failing_is_an_upstream_failure() -> None:
    fetch_page, _, _ = run_fetcher(
        pages_by_location={"London": [[search_card(DETAIL_URL)]]},
        failing_locations=frozenset(
            str(location["name"]) for location in config.LOCATIONS
        ),
    )

    with pytest.raises(SourceUpstreamError, match="location"):
        await integration.scrape_all(LshClient(fetch_page))


@pytest.mark.anyio
@pytest.mark.usefixtures("undelayed_run")
async def test_one_failing_detail_page_keeps_the_rest_of_the_run() -> None:
    fetch_page, _, _ = run_fetcher(
        pages_by_location={
            "London": [[search_card(DETAIL_URL), search_card(SHORT_DETAIL_URL)]]
        },
        detail_pages={SHORT_DETAIL_URL: detail_variant()},
        detail_statuses={DETAIL_URL: 503},
    )

    result = await integration.scrape_all(LshClient(fetch_page))

    assert [listing.source_listing_id for listing in result.listings] == ["2049672"]
    assert result.source_complete is False


@pytest.mark.anyio
@pytest.mark.usefixtures("undelayed_run")
async def test_every_detail_page_failing_is_an_upstream_failure() -> None:
    fetch_page, _, _ = run_fetcher(
        pages_by_location={
            "London": [[search_card(DETAIL_URL), search_card(SHORT_DETAIL_URL)]]
        },
        detail_statuses={DETAIL_URL: 503, SHORT_DETAIL_URL: 503},
    )

    with pytest.raises(SourceUpstreamError, match="detail"):
        await integration.scrape_all(LshClient(fetch_page))


@pytest.mark.anyio
@pytest.mark.usefixtures("undelayed_run")
async def test_detail_requests_stay_within_the_configured_concurrency() -> None:
    listing_urls = [
        f"https://www.lsh.co.uk/find/properties/essex/witham/205180{index}"
        for index in range(8)
    ]
    fetch_page, _, concurrency = run_fetcher(
        pages_by_location={"London": [[search_card(url) for url in listing_urls]]},
        detail_pages={url: detail_variant() for url in listing_urls},
    )

    result = await integration.scrape_all(LshClient(fetch_page))

    assert len(result.listings) == len(listing_urls)
    assert result.source_complete is True
    assert concurrency["peak"] == config.DETAIL_FETCH_CONCURRENCY


@pytest.mark.anyio
@pytest.mark.usefixtures("undelayed_run")
async def test_a_repeated_postcode_is_looked_up_once_while_fetching() -> None:
    listing_urls = [
        f"https://www.lsh.co.uk/find/properties/essex/witham/205180{index}"
        for index in range(6)
    ]
    fetch_page, calls, _ = run_fetcher(
        pages_by_location={"London": [[search_card(url) for url in listing_urls]]},
        detail_pages={
            url: detail_variant(address="9 High Street, Witham, CM8 3DG")
            for url in listing_urls
        },
        postcode_result="Braintree",
    )

    result = await integration.scrape_all(LshClient(fetch_page))

    assert {listing.local_authority for listing in result.listings} == {"Braintree"}
    assert result.source_complete is True
    postcode_calls = [
        url for url, _ in calls if url.startswith(config.POSTCODE_LOOKUP_URL)
    ]
    assert postcode_calls == [f"{config.POSTCODE_LOOKUP_URL}/CM8%203DG"]


@pytest.mark.anyio
@pytest.mark.usefixtures("undelayed_run")
async def test_a_sitemap_failure_leaves_the_timestamp_empty_without_failing() -> None:
    fetch_page, calls, _ = run_fetcher(
        pages_by_location={"London": [[search_card(DETAIL_URL)]]},
        detail_pages={DETAIL_URL: detail_variant()},
        sitemap_status=503,
    )

    result = await integration.scrape_all(LshClient(fetch_page))

    assert [listing.source_updated_at for listing in result.listings] == [None]
    assert result.source_complete is True
    assert [url for url, _ in calls].count(config.SITEMAP_URL) == 1


@pytest.mark.anyio
async def test_fetch_listing_maps_the_saved_detail_page() -> None:
    fetch_page, calls = fake_fetcher()

    listing = await integration.fetch_listing(
        "2051805",
        client=LshClient(fetch_page),
    )

    assert listing.source == "lsh"
    assert listing.source_listing_id == "2051805"
    assert listing.listing_url == DETAIL_URL
    assert listing.status == "available"
    assert listing.source_updated_at == "2026-08-19T04:23:47Z"
    assert listing.address == (
        "Unit 5 Freebournes Park, Freebournes Road, Witham, East Of England, CM8"
    )
    assert listing.postcode is None
    assert listing.local_authority is None
    assert listing.region == "East of England"
    assert listing.latitude == 51.799465179
    assert listing.longitude == 0.6503542065
    assert listing.sector == "Small Industrial Sites"
    assert listing.sub_sector == "light_industrial"
    assert listing.property_type == "Industrial/Warehouse/Logistics"
    assert listing.transaction_type == "buy"
    assert listing.tenure == "leasehold"
    assert listing.price is None
    assert listing.price_qualifier is None
    assert listing.property_size_sqft == 5300
    assert listing.parking_spaces is None
    assert listing.parking_description == "Allocated parking and yard area"
    assert listing.description is not None
    assert listing.key_features[0] == "8.4 m clear internal eaves height"
    assert listing.image_url == (
        "https://hive.agencypilot.com/crm/store/property/"
        "7e9a0edd-b8e4-4a4c-b8e6-66cd68f14b8f_web.jpg"
    )
    assert [url for url, _ in calls] == [config.SITEMAP_URL, DETAIL_URL]


@pytest.mark.anyio
async def test_fetch_listing_looks_up_local_authority_once_and_tolerates_failure() -> (
    None
):
    fetch_page, calls = fake_fetcher(
        detail=fixture_detail(full_postcode=True),
        postcode_result="Braintree",
    )

    listing = await integration.fetch_listing(
        "2051805",
        client=LshClient(fetch_page),
    )

    assert listing.postcode == "CM8 3DG"
    assert listing.local_authority == "Braintree"
    postcode_calls = [
        url for url, _ in calls if url.startswith(config.POSTCODE_LOOKUP_URL)
    ]
    assert postcode_calls == [f"{config.POSTCODE_LOOKUP_URL}/CM8%203DG"]

    failed_fetcher, _ = fake_fetcher(
        detail=fixture_detail(full_postcode=True),
        postcode_status=503,
    )
    failed_listing = await integration.fetch_listing(
        "2051805",
        client=LshClient(failed_fetcher),
    )
    assert failed_listing.local_authority is None


@pytest.mark.anyio
async def test_fetch_listing_reports_an_unknown_id_without_fetching_detail() -> None:
    fetch_page, calls = fake_fetcher()

    with pytest.raises(SourceListingNotFoundError, match="not found"):
        await integration.fetch_listing("9999999", client=LshClient(fetch_page))

    assert [url for url, _ in calls] == [config.SITEMAP_URL]


@pytest.mark.anyio
async def test_sitemap_timestamps_ignore_non_listing_urls() -> None:
    fetch_page, calls, _ = run_fetcher()

    timestamps = await LshClient(fetch_page).load_sitemap()

    assert timestamps["2051805"] == "2026-08-19T04:23:47+00:00"
    assert "9999999" not in timestamps
    assert [url for url, _ in calls] == [config.SITEMAP_URL]


def test_search_cards_keep_short_and_long_listing_url_forms() -> None:
    cards, has_more = parse_search_results(
        {
            "HasMoreResults": False,
            "ResultsHtml": "\n".join(
                [search_card(SHORT_DETAIL_URL), search_card(DETAIL_URL)]
            ),
        }
    )

    assert has_more is False
    assert [card["listing_id"] for card in cards] == ["2049672", "2051805"]


@pytest.mark.anyio
async def test_fetch_listing_reports_sitemap_failure_as_upstream_error() -> None:
    fetch_page, calls = fake_fetcher(sitemap_status=503)

    with pytest.raises(SourceUpstreamError, match="LSH"):
        await integration.fetch_listing("2051805", client=LshClient(fetch_page))

    assert [url for url, _ in calls] == [config.SITEMAP_URL]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("caption", "expected_status"),
    [
        ("For Sale or For Rent", "available"),
        ("Under Offer", "under_offer"),
        ("Withdrawn", "unavailable"),
    ],
)
async def test_fetch_listing_maps_availability_captions(
    caption: str,
    expected_status: str,
) -> None:
    detail = fixture_detail().replace(
        '<p class="tera bold caps">For Sale or For Rent</p>',
        f'<p class="tera bold caps">{caption}</p>',
    )
    fetch_page, _ = fake_fetcher(detail=detail)

    listing = await integration.fetch_listing(
        "2051805",
        client=LshClient(fetch_page),
    )

    assert listing.status == expected_status


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("missing_field", "replacement"),
    [
        (
            "address",
            "",
        ),
        ("size", ""),
    ],
)
async def test_incomplete_available_listing_is_returned_as_unknown(
    missing_field: str,
    replacement: str,
) -> None:
    detail = fixture_detail()
    if missing_field == "address":
        detail = detail.replace(
            "Unit 5 Freebournes Park, Freebournes Road, Witham, East Of England, CM8",
            "",
        )
        detail = detail.replace(
            "Unit 5 Freebournes Park<br />Freebournes Road<br />Witham<br />"
            "East Of England<br />CM8<br />",
            replacement,
        )
    else:
        detail = detail.replace("5,300 sq ft", replacement)
    fetch_page, _ = fake_fetcher(detail=detail)

    listing = await integration.fetch_listing(
        "2051805",
        client=LshClient(fetch_page),
    )

    assert listing.status == "unknown"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("5,300 sq ft", (5300, None)),
        ("100 sq m", (1076, None)),
        ("2 acres", (None, 2.0)),
        ("3 hectares", (None, 7.41)),
    ],
)
def test_size_parser_covers_lsh_units(
    value: str,
    expected: tuple[float | None, float | None],
) -> None:
    assert parse_size_field(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("£2,500,000", (2_500_000, None)),
        ("Offers Over £2,500,000", (2_500_000, "Offers Over")),
        ("POA", (None, "POA")),
    ],
)
def test_price_parser_covers_plain_qualified_and_poa_values(
    value: str,
    expected: tuple[float | None, str | None],
) -> None:
    assert parse_price(value) == expected


def test_classification_runs_direct_label_then_type_then_full_text() -> None:
    assert classify_listing(
        type_labels=["Nursing and Care Homes"],
        description="",
        key_features=[],
    ) == ("Healthcare", "care_home")
    assert classify_listing(
        type_labels=["Medical Centre"],
        description="",
        key_features=[],
    ) == ("Healthcare", "healthcare")
    assert classify_listing(
        type_labels=["Other"],
        description="A school building",
        key_features=[],
    ) == ("Education", "education")


def test_lsh_modules_do_not_refer_to_another_source() -> None:
    source_dir = Path(integration.__file__).parent

    for module_path in source_dir.glob("*.py"):
        assert "rightmove" not in module_path.read_text(encoding="utf-8").lower()


def test_lsh_scope_contains_the_eight_fixed_locations() -> None:
    assert [location["name"] for location in config.LOCATIONS] == [
        "London",
        "Essex",
        "Hertfordshire",
        "Berkshire",
        "Buckinghamshire",
        "Kent",
        "Surrey",
        "South East",
    ]
    assert all(
        {"lat", "lng", "radius_km", "region"} <= location.keys()
        for location in config.LOCATIONS
    )


def test_lsh_scope_contains_the_fixed_limits_and_request_settings() -> None:
    assert config.PRICE_MIN == 1_000_000
    assert config.PRICE_MAX == 7_000_000
    assert config.MAX_SIZE_SQ_FT == 30_000
    assert config.SEARCH_PAGE_DELAY_SECONDS == 0.4
    assert config.DETAIL_FETCH_DELAY_SECONDS == 0.35
    assert config.DETAIL_FETCH_CONCURRENCY == 3
    assert config.FETCH_TIMEOUT_SECONDS == 15


def test_lsh_subsectors_use_the_shared_tokens() -> None:
    shared_tokens = {
        sub_sector
        for subsectors in SECTOR_KEYWORDS.values()
        for sub_sector in subsectors
    }
    configured_tokens = {
        value["sub_sector"] for value in config.LSH_TYPE_LABEL_MAP.values()
    }
    configured_tokens.update(
        sub_sector["sub_sector"]
        for sector in config.KEYWORD_TAXONOMY
        for sub_sector in sector["sub_sectors"]
    )

    assert configured_tokens <= shared_tokens
    assert all(" " not in token for token in configured_tokens)


def test_search_body_template_is_next_to_the_module_and_loadable() -> None:
    template_path = Path(config.__file__).with_name("search_body_template.txt")

    assert template_path == config.SEARCH_BODY_TEMPLATE_PATH
    assert template_path.is_file()
    template = template_path.read_text(encoding="utf-8").strip()
    assert "AllPropertyGroups%5B%5D" in template
    assert "AllPropertyTypes%5B%5D" in template


def test_saved_lsh_fixtures_contain_real_response_shapes() -> None:
    search_response = json.loads(
        (FIXTURE_DIR / "search_response.json").read_text(encoding="utf-8")
    )
    detail_page = (FIXTURE_DIR / "detail_page.html").read_text(encoding="utf-8")
    sitemap = (FIXTURE_DIR / "sitemap.xml").read_text(encoding="utf-8")

    assert search_response["TotalResults"] > 0
    assert "data-property-ref" in search_response["ResultsHtml"]
    assert '<h1 class="mega normal lwc hero-details__title">' in detail_page
    assert sitemap.count("<url>") >= 5
    assert "2051805" in sitemap
