"""Authoritative static registry of coded source implementations."""

from types import MappingProxyType
from typing import Final

from ppr_scraper.sources import allsop, lsh, rightmove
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

SOURCE_REGISTRY: Final = MappingProxyType(
    {
        RIGHTMOVE_SOURCE.slug: RIGHTMOVE_SOURCE,
        LSH_SOURCE.slug: LSH_SOURCE,
        ALLSOP_SOURCE.slug: ALLSOP_SOURCE,
    }
)
