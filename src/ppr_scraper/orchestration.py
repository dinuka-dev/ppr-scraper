"""Shared full-source run orchestration."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Protocol

from ppr_scraper.contracts import INGESTION_CONTRACT_VERSION, IngestionBatchV1
from ppr_scraper.ingestion import (
    InvalidPprIngestionResponseError,
    PprIngestionClient,
)
from ppr_scraper.sources import RegisteredSource
from ppr_scraper.sources.errors import SourceNotIntegratedError

logger = logging.getLogger(__name__)

_SAFE_SOURCE_FAILURE = "Source execution failed"
_SAFE_NOT_INTEGRATED_FAILURE = "Source scraper is not integrated"
_SAFE_NO_LISTINGS_FAILURE = "Source returned no usable canonical listings"
_SAFE_PPR_FAILURE = "PPR ingestion request failed"
_SAFE_INVALID_PPR_RESPONSE = "PPR returned an invalid ingestion response"


class NoUsableCanonicalListingsError(ValueError):
    """A full source run completed without anything safe to submit."""


class RunStatusDatabase(Protocol):
    """Status writes needed after a source has already been claimed."""

    async def complete_source_success(
        self,
        source_name: str,
        completed_at: datetime,
        *,
        submitted_count: int,
        imported_count: int,
        rejected_count: int | None,
        property_batch_id: int,
    ) -> None: ...

    async def complete_source_failure(
        self,
        source_name: str,
        completed_at: datetime,
        error: str,
    ) -> None: ...


async def run_claimed_source(
    *,
    source: RegisteredSource,
    database: RunStatusDatabase,
    ingestion_client: PprIngestionClient,
    batch_reference: str,
) -> None:
    """Scrape, submit, and finish one source that the request already claimed."""
    logger.info(
        "Source execution started [batch_reference=%s source=%s]",
        batch_reference,
        source.slug,
    )
    try:
        listings = await source.scrape_all()
        if not listings:
            raise NoUsableCanonicalListingsError(
                "A full source run returned no canonical listings"
            )

        batch = IngestionBatchV1(
            contract_version=INGESTION_CONTRACT_VERSION,
            batch_reference=batch_reference,
            listings=listings,
        )
    except Exception as error:
        logger.exception(
            "Source execution failed [batch_reference=%s source=%s]",
            batch_reference,
            source.slug,
        )
        await _record_failure(
            database=database,
            source_slug=source.slug,
            batch_reference=batch_reference,
            safe_error=_safe_source_failure(error),
        )
        return

    logger.info(
        "PPR submission started [batch_reference=%s source=%s listing_count=%d]",
        batch_reference,
        source.slug,
        len(listings),
    )
    try:
        acceptance = await ingestion_client.submit_batch(batch)
    except Exception as error:
        logger.exception(
            "PPR submission failed [batch_reference=%s source=%s]",
            batch_reference,
            source.slug,
        )
        await _record_failure(
            database=database,
            source_slug=source.slug,
            batch_reference=batch_reference,
            safe_error=_safe_ppr_failure(error),
        )
        return

    logger.info(
        "PPR submission accepted "
        "[batch_reference=%s source=%s property_batch_id=%d "
        "submitted_count=%d imported_count=%d rejected_count=%s replayed=%s]",
        batch_reference,
        source.slug,
        acceptance.batch_id,
        len(listings),
        acceptance.imported_count,
        acceptance.rejected_count,
        acceptance.replayed,
    )
    completed_at = datetime.now(UTC)
    try:
        await database.complete_source_success(
            source.slug,
            completed_at,
            submitted_count=len(listings),
            imported_count=acceptance.imported_count,
            rejected_count=acceptance.rejected_count,
            property_batch_id=acceptance.batch_id,
        )
    except Exception:
        logger.exception(
            "Could not record successful source run [batch_reference=%s source=%s]",
            batch_reference,
            source.slug,
        )
        return

    logger.info(
        "Source run completed successfully [batch_reference=%s source=%s]",
        batch_reference,
        source.slug,
    )


async def run_claimed_sources_sequentially(
    *,
    claimed_sources: Sequence[tuple[RegisteredSource, str]],
    database: RunStatusDatabase,
    ingestion_client: PprIngestionClient,
) -> None:
    """Run an already-reserved set one at a time in its supplied order."""
    for source, batch_reference in claimed_sources:
        await run_claimed_source(
            source=source,
            database=database,
            ingestion_client=ingestion_client,
            batch_reference=batch_reference,
        )


def _safe_source_failure(error: Exception) -> str:
    """Classify a source failure without copying exception data to storage."""
    if isinstance(error, SourceNotIntegratedError):
        return _SAFE_NOT_INTEGRATED_FAILURE
    if isinstance(error, NoUsableCanonicalListingsError):
        return _SAFE_NO_LISTINGS_FAILURE
    return _SAFE_SOURCE_FAILURE


def _safe_ppr_failure(error: Exception) -> str:
    """Classify a PPR failure without copying response or request details."""
    if isinstance(error, InvalidPprIngestionResponseError):
        return _SAFE_INVALID_PPR_RESPONSE
    return _SAFE_PPR_FAILURE


async def _record_failure(
    *,
    database: RunStatusDatabase,
    source_slug: str,
    batch_reference: str,
    safe_error: str,
) -> None:
    """Persist a bounded safe outcome while leaving database errors observable."""
    try:
        await database.complete_source_failure(
            source_slug,
            datetime.now(UTC),
            safe_error[:2000],
        )
    except Exception:
        logger.exception(
            "Could not record failed source run after %s "
            "[batch_reference=%s source=%s]",
            safe_error,
            batch_reference,
            source_slug,
        )
