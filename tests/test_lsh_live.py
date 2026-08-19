"""Explicitly invoked live smoke coverage for the LSH integration."""

import os

import pytest

from ppr_scraper.sources import lsh
from ppr_scraper.sources.lsh.client import LshClient


@pytest.mark.live
@pytest.mark.anyio
async def test_lsh_live_search_detail_and_sitemap() -> None:
    if os.getenv("RUN_LSH_LIVE") != "1":
        pytest.skip("set RUN_LSH_LIVE=1 to enable this network test")

    listing_id = os.getenv("LSH_LIVE_LISTING_ID", "").strip()
    if not listing_id:
        pytest.skip("set LSH_LIVE_LISTING_ID to a current numeric listing ID")

    candidates = await LshClient().search_candidates()
    assert candidates
    candidate = candidates[0]

    listing = await lsh.fetch_listing(candidate.listing_id)

    assert listing.source == "lsh"
    assert listing.source_listing_id == candidate.listing_id
    assert listing.listing_url.rstrip("/").endswith(f"/{candidate.listing_id}")

    if candidate.listing_id == listing_id:
        resolved_listing = listing
    else:
        resolved_listing = await lsh.fetch_listing(listing_id)

    assert resolved_listing.source == "lsh"
    assert resolved_listing.source_listing_id == listing_id
    assert resolved_listing.listing_url.rstrip("/").endswith(f"/{listing_id}")
