"""Explicitly invoked live smoke coverage for the Allsop integration."""

import os
from uuid import UUID

import pytest
from scrapling.fetchers import AsyncFetcher

from ppr_scraper.sources import allsop
from ppr_scraper.sources.allsop import config
from ppr_scraper.sources.allsop.client import AllsopClient

SHORT_URL_PREFIX = f"{config.BASE_URL}/lot-overview/lot/"


def live_listing_id() -> str:
    """Return the operator-supplied UUID, or skip this opt-in network test."""
    if os.getenv("RUN_ALLSOP_LIVE") != "1":
        pytest.skip("set RUN_ALLSOP_LIVE=1 to enable this network test")

    listing_id = os.getenv("ALLSOP_LIVE_LISTING_ID", "").strip()
    if not listing_id:
        pytest.skip("set ALLSOP_LIVE_LISTING_ID to a current Allsop lot UUID")
    return listing_id


@pytest.mark.live
@pytest.mark.anyio
async def test_allsop_live_fetch_only_listing_identity_and_public_url() -> None:
    listing_id = live_listing_id()

    listing = await allsop.fetch_listing(listing_id)

    assert listing.source == "allsop"
    assert listing.source_listing_id == str(UUID(listing_id))
    assert listing.listing_url.startswith(SHORT_URL_PREFIX)

    lot_reference = listing.listing_url.removeprefix(SHORT_URL_PREFIX)
    assert lot_reference
    # The short public page is the reviewer's evidence link, so confirm the
    # stable reference alone reaches a live Allsop page.
    page = await AsyncFetcher.get(
        listing.listing_url,
        impersonate="chrome",
        stealthy_headers=True,
        timeout=config.FETCH_TIMEOUT_SECONDS,
    )
    assert 200 <= page.status < 300


@pytest.mark.live
@pytest.mark.anyio
async def test_allsop_live_discovery_finds_catalogue_lots() -> None:
    live_listing_id()
    if os.getenv("RUN_ALLSOP_LIVE_DISCOVERY") != "1":
        pytest.skip("set RUN_ALLSOP_LIVE_DISCOVERY=1 to search the live catalogue")

    candidates, discovery_complete = await AllsopClient().search_candidates()

    assert candidates
    assert discovery_complete
