"""Explicitly invoked live smoke coverage for the Rightmove integration."""

import os

import pytest

from ppr_scraper.sources import rightmove


@pytest.mark.live
@pytest.mark.anyio
async def test_fetch_one_live_rightmove_listing() -> None:
    if os.getenv("RUN_RIGHTMOVE_LIVE") != "1":
        pytest.skip("set RUN_RIGHTMOVE_LIVE=1 to enable this network test")

    listing_id = os.getenv("RIGHTMOVE_LIVE_LISTING_ID")
    if not listing_id:
        pytest.skip("set RIGHTMOVE_LIVE_LISTING_ID to a current numeric listing ID")

    listing = await rightmove.fetch_listing(listing_id)

    assert listing.source == "rightmove"
    assert listing.source_listing_id == listing_id
    assert listing.listing_url == (
        f"https://www.rightmove.co.uk/properties/{listing_id}"
    )
