"""Registered property-source integrations."""

from ppr_scraper.sources.registry import SOURCE_REGISTRY
from ppr_scraper.sources.types import RegisteredSource, SourceRunResult

__all__ = ["SOURCE_REGISTRY", "RegisteredSource", "SourceRunResult"]
