from dataclasses import dataclass, field

import pytest

from ppr_scraper.app import ApplicationDependencies
from ppr_scraper.config import Settings
from ppr_scraper.contracts import CanonicalListing
from ppr_scraper.sources import (
    SOURCE_REGISTRY,
    RegisteredSource,
    SourceRunResult,
    allsop,
    lsh,
    rightmove,
    savills,
    vailwilliams,
)
from ppr_scraper.sources.errors import SourceListingNotFoundError


def fake_listing(source_listing_id: str) -> CanonicalListing:
    return CanonicalListing(
        source="fake-source",
        source_listing_id=source_listing_id,
        listing_url=f"https://example.invalid/listings/{source_listing_id}",
        observed_at="2026-08-10T09:30:00Z",
        status="unavailable",
        listed_at=None,
        source_updated_at=None,
        address=None,
        postcode=None,
        local_authority=None,
        region=None,
        latitude=None,
        longitude=None,
        sector=None,
        sub_sector=None,
        property_type=None,
        transaction_type="unknown",
        tenure="unknown",
        price=None,
        price_qualifier=None,
        property_size_sqft=None,
        site_area_acres=None,
        parking_spaces=None,
        parking_description=None,
        description=None,
        key_features=[],
        image_url=None,
    )


@dataclass
class FakeSource:
    fetched_ids: list[str] = field(default_factory=list)

    async def scrape_all(self) -> SourceRunResult:
        return SourceRunResult(
            listings=[fake_listing("first"), fake_listing("second")],
            source_complete=True,
        )

    async def fetch_listing(self, listing_id: str) -> CanonicalListing:
        self.fetched_ids.append(listing_id)
        return fake_listing(listing_id)


@pytest.mark.anyio
async def test_generic_fake_uses_the_registered_source_interface() -> None:
    implementation = FakeSource()
    source = RegisteredSource(
        slug="fake-source",
        scrape_all=implementation.scrape_all,
        fetch_listing=implementation.fetch_listing,
    )

    result = await source.scrape_all()
    fetched = await source.fetch_listing("requested-listing")

    assert [listing.source_listing_id for listing in result.listings] == [
        "first",
        "second",
    ]
    assert result.source_complete is True
    assert fetched.source_listing_id == "requested-listing"
    assert implementation.fetched_ids == ["requested-listing"]


def test_registry_contains_coded_integrations_in_order() -> None:
    assert list(SOURCE_REGISTRY) == [
        "rightmove",
        "lsh",
        "allsop",
        "savills",
        "vailwilliams",
    ]
    assert SOURCE_REGISTRY["rightmove"].scrape_all is rightmove.scrape_all
    assert SOURCE_REGISTRY["rightmove"].fetch_listing is rightmove.fetch_listing
    assert SOURCE_REGISTRY["rightmove"].name == "Rightmove"
    assert SOURCE_REGISTRY["lsh"].scrape_all is lsh.scrape_all
    assert SOURCE_REGISTRY["lsh"].fetch_listing is lsh.fetch_listing
    assert SOURCE_REGISTRY["lsh"].name == "LSH"
    assert SOURCE_REGISTRY["allsop"].scrape_all is allsop.scrape_all
    assert SOURCE_REGISTRY["allsop"].fetch_listing is allsop.fetch_listing
    assert SOURCE_REGISTRY["allsop"].name == "Allsop"
    assert SOURCE_REGISTRY["savills"].scrape_all is savills.scrape_all
    assert SOURCE_REGISTRY["savills"].fetch_listing is savills.fetch_listing
    assert SOURCE_REGISTRY["savills"].name == "Savills"
    assert SOURCE_REGISTRY["vailwilliams"].scrape_all is vailwilliams.scrape_all
    assert SOURCE_REGISTRY["vailwilliams"].fetch_listing is vailwilliams.fetch_listing
    assert SOURCE_REGISTRY["vailwilliams"].name == "Vail Williams"


def test_application_dependencies_allow_a_controlled_source_registry() -> None:
    implementation = FakeSource()
    source = RegisteredSource(
        slug="fake-source",
        scrape_all=implementation.scrape_all,
        fetch_listing=implementation.fetch_listing,
    )
    controlled_registry = {source.slug: source}

    dependencies = ApplicationDependencies(
        settings=Settings(
            database_url="postgresql://test:test@database.invalid:5432/ppr",
            scraper_api_token="inbound-test-token",
            ppr_ingestion_url="https://ppr.invalid/v1/property-batches",
            ppr_ingestion_token="outbound-test-token",
            _env_file=None,
        ),
        sources=controlled_registry,
    )

    assert dependencies.sources is controlled_registry


@pytest.mark.anyio
async def test_rightmove_rejects_a_non_numeric_listing_id_without_network() -> None:
    with pytest.raises(SourceListingNotFoundError, match="numeric"):
        await rightmove.fetch_listing("not-a-listing-id")
