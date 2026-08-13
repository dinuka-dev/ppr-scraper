"""Authoritative static registry of coded source implementations."""

from types import MappingProxyType
from typing import Final

from ppr_scraper.sources import rightmove
from ppr_scraper.sources.types import RegisteredSource

RIGHTMOVE_SOURCE: Final = RegisteredSource(
    slug="rightmove",
    scrape_all=rightmove.scrape_all,
    fetch_listing=rightmove.fetch_listing,
    name="Rightmove",
)

SOURCE_REGISTRY: Final = MappingProxyType({RIGHTMOVE_SOURCE.slug: RIGHTMOVE_SOURCE})
