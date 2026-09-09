"""Explicitly invoked live smoke coverage for the Vail Williams integration."""

import os
from urllib.parse import urlsplit

import pytest
from scrapling.fetchers import AsyncFetcher

from ppr_scraper.contracts import CanonicalListing
from ppr_scraper.sources import vailwilliams
from ppr_scraper.sources.vailwilliams import config
from ppr_scraper.sources.vailwilliams.parsing import normalize_listing_id


def live_listing_id() -> str:
    """Return the supplied stable ID, or skip this opt-in network test."""
    if os.getenv("RUN_VAILWILLIAMS_LIVE") != "1":
        pytest.skip("set RUN_VAILWILLIAMS_LIVE=1 to enable this network test")

    listing_id = os.getenv("VAILWILLIAMS_LIVE_LISTING_ID", "").strip()
    if not listing_id:
        pytest.skip(
            "set VAILWILLIAMS_LIVE_LISTING_ID to a current Vail Williams listing ID"
        )
    return listing_id


@pytest.mark.live
@pytest.mark.anyio
async def test_vailwilliams_live_fetch_only_listing_and_public_url() -> None:
    listing_id = live_listing_id()

    # This public source operation only retrieves and maps one listing. It has
    # no ingestion or persisted-status dependency.
    listing = await vailwilliams.fetch_listing(listing_id)

    assert listing.source == "vailwilliams"
    assert listing.source_listing_id == normalize_listing_id(listing_id)
    assert (
        CanonicalListing.model_validate(listing.model_dump(mode="python"), strict=True)
        == listing
    )

    parsed_url = urlsplit(listing.listing_url)
    assert parsed_url.scheme == "https"
    assert parsed_url.hostname in {"vailwilliams.com", "www.vailwilliams.com"}
    assert parsed_url.path.startswith("/property/")

    page = await AsyncFetcher.get(
        listing.listing_url,
        impersonate="chrome",
        stealthy_headers=True,
        timeout=config.FETCH_TIMEOUT_SECONDS,
    )
    assert 200 <= page.status < 300


@pytest.mark.live
@pytest.mark.anyio
async def test_vailwilliams_live_discovery_maps_an_eligible_snapshot() -> None:
    live_listing_id()
    if os.getenv("RUN_VAILWILLIAMS_LIVE_DISCOVERY") != "1":
        pytest.skip(
            "set RUN_VAILWILLIAMS_LIVE_DISCOVERY=1 to search the live catalogue"
        )

    result = await vailwilliams.scrape_all()

    assert result.source_complete
    if not result.listings:
        pytest.skip("Vail Williams currently has no listing in the configured scope")
    assert all(listing.source == "vailwilliams" for listing in result.listings)
    assert all(
        CanonicalListing.model_validate(listing.model_dump(mode="python"), strict=True)
        == listing
        for listing in result.listings
    )
