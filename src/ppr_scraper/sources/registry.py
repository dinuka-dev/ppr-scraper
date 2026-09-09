"""Authoritative static registry of coded source implementations."""

from types import MappingProxyType
from typing import Final

from ppr_scraper.sources import allsop, lsh, rightmove, savills, vailwilliams
from ppr_scraper.sources.types import RegisteredSource

RIGHTMOVE_SOURCE: Final = RegisteredSource(
    slug="rightmove",
    scrape_all=rightmove.scrape_all,
    fetch_listing=rightmove.fetch_listing,
    name="Rightmove",
)

LSH_SOURCE: Final = RegisteredSource(
    slug="lsh",
    scrape_all=lsh.scrape_all,
    fetch_listing=lsh.fetch_listing,
    name="LSH",
)

ALLSOP_SOURCE: Final = RegisteredSource(
    slug="allsop",
    scrape_all=allsop.scrape_all,
    fetch_listing=allsop.fetch_listing,
    name="Allsop",
)

SAVILLS_SOURCE: Final = RegisteredSource(
    slug="savills",
    scrape_all=savills.scrape_all,
    fetch_listing=savills.fetch_listing,
    name="Savills",
)

VAIL_WILLIAMS_SOURCE: Final = RegisteredSource(
    slug="vailwilliams",
    scrape_all=vailwilliams.scrape_all,
    fetch_listing=vailwilliams.fetch_listing,
    name="Vail Williams",
)

SOURCE_REGISTRY: Final = MappingProxyType(
    {
        RIGHTMOVE_SOURCE.slug: RIGHTMOVE_SOURCE,
        LSH_SOURCE.slug: LSH_SOURCE,
        ALLSOP_SOURCE.slug: ALLSOP_SOURCE,
        SAVILLS_SOURCE.slug: SAVILLS_SOURCE,
        VAIL_WILLIAMS_SOURCE.slug: VAIL_WILLIAMS_SOURCE,
    }
)
