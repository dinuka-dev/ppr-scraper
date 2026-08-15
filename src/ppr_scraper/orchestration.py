"""Shared full-source run orchestration."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from uuid import uuid4

from ppr_scraper.contracts import INGESTION_CONTRACT_VERSION, IngestionBatchV1
from ppr_scraper.database import (
    AttemptOrigin,
    SkippedSourceReservation,
    SourceReservationResult,
)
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
        inserted_count: int,
        updated_count: int,
        unchanged_count: int,
        rejected_count: int,
        ingestion_run_id: int,
    ) -> None: ...

    async def complete_source_failure(
        self,
        source_name: str,
        completed_at: datetime,
        error: str,
    ) -> None: ...


class RunAllDatabase(RunStatusDatabase, Protocol):
    """Reservation and completion writes needed by an in-process run-all."""

    async def reserve_eligible_sources(
        self,
        registered_source_names: Collection[str],
        attempt_origin: AttemptOrigin = "manual",
    ) -> SourceReservationResult: ...


@dataclass(frozen=True, slots=True)
class StartedSourceRun:
    """Correlation details for one source reserved by run-all."""

    source_name: str
    batch_reference: str


@dataclass(frozen=True, slots=True)
class RunAllResult:
    """Transport-neutral acceptance result for one run-all operation."""

    started_sources: tuple[StartedSourceRun, ...]
    skipped_sources: tuple[SkippedSourceReservation, ...]


RunAllExecution = Callable[[], Awaitable[None]]
ScheduleRunAllExecution = Callable[[RunAllExecution], None]


async def reserve_and_schedule_all_sources(
    *,
    sources: Mapping[str, RegisteredSource],
    database: RunAllDatabase,
    ingestion_client: PprIngestionClient,
    schedule_execution: ScheduleRunAllExecution,
    attempt_origin: AttemptOrigin = "manual",
) -> RunAllResult:
    """Reserve eligible coded sources and schedule their sequential execution."""
    reservation = await database.reserve_eligible_sources(
        tuple(sources),
        attempt_origin,
    )
    reserved_runs_by_source = {
        run.source_name: run for run in reservation.reserved_runs
    }
    started_sources = tuple(
        StartedSourceRun(
            source_name=source_name,
            batch_reference=(
                reserved_run.batch_reference
                if (reserved_run := reserved_runs_by_source.get(source_name))
                is not None
                else f"{source_name}-{uuid4()}"
            ),
        )
        for source_name in reservation.reserved_source_names
    )

    if started_sources:

        async def execute_reserved_sources() -> None:
            await run_claimed_sources_sequentially(
                claimed_sources=tuple(
                    (sources[item.source_name], item.batch_reference)
                    for item in started_sources
                ),
                database=database,
                ingestion_client=ingestion_client,
            )

        schedule_execution(execute_reserved_sources)

    return RunAllResult(
        started_sources=started_sources,
        skipped_sources=reservation.skipped_sources,
    )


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
        "[batch_reference=%s source=%s ingestion_run_id=%d "
        "submitted_count=%d inserted_count=%d updated_count=%d "
        "unchanged_count=%d rejected_count=%d replayed=%s]",
        batch_reference,
        source.slug,
        acceptance.ingestion_run_id,
        len(listings),
        acceptance.inserted_count,
        acceptance.updated_count,
        acceptance.unchanged_count,
        acceptance.rejected_count,
        acceptance.replayed,
    )
    completed_at = datetime.now(UTC)
    try:
        await database.complete_source_success(
            source.slug,
            completed_at,
            submitted_count=len(listings),
            inserted_count=acceptance.inserted_count,
            updated_count=acceptance.updated_count,
            unchanged_count=acceptance.unchanged_count,
            rejected_count=acceptance.rejected_count,
            ingestion_run_id=acceptance.ingestion_run_id,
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
