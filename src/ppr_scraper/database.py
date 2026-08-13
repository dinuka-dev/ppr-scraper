"""PostgreSQL lifecycle and persistent scraper-source reconciliation."""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal, cast
from uuid import uuid4

import asyncpg
from asyncpg import Connection, Pool

logger = logging.getLogger(__name__)

RESTART_INTERRUPTION_ERROR = "Scrape interrupted by service restart."


@dataclass(frozen=True, slots=True)
class ReconciliationResult:
    """Observable result of reconciling database state with coded sources."""

    reset_source_count: int
    registered_source_count: int
    obsolete_source_names: tuple[str, ...]


SkipReason = Literal[
    "disabled",
    "already_running",
    "not_registered",
    "missing_status",
]


@dataclass(frozen=True, slots=True)
class SkippedSourceReservation:
    """One source excluded from a run-all reservation and the safe reason."""

    source_name: str
    reason: SkipReason


AttemptStatus = Literal["running", "success", "failed"]


@dataclass(frozen=True, slots=True)
class SourceRunClaim:
    """Correlation details persisted by one successful atomic reservation."""

    source_name: str
    started_at: datetime
    batch_reference: str


@dataclass(frozen=True, slots=True)
class SourceAttemptRecord:
    """Current or latest attempt data read from one source-status row."""

    status: AttemptStatus
    started_at: datetime | None
    completed_at: datetime | None
    batch_reference: str | None
    submitted_count: int | None
    imported_count: int | None
    rejected_count: int | None
    property_batch_id: int | None
    error: str | None


@dataclass(frozen=True, slots=True)
class SourceStatusRecord:
    """Persistent status projection for one requested coded source."""

    source_name: str
    enabled: bool
    latest_attempt: SourceAttemptRecord | None


@dataclass(frozen=True, slots=True)
class SourceReservationResult:
    """Atomic run-all reservation in deterministic source-registry order."""

    reserved_source_names: tuple[str, ...]
    skipped_sources: tuple[SkippedSourceReservation, ...]
    reserved_runs: tuple[SourceRunClaim, ...] = ()


async def reconcile_source_status(
    connection: Connection,
    registered_source_names: Collection[str],
) -> ReconciliationResult:
    """Fail interrupted work and register coded sources without overwriting state.

    The initial query deliberately reads every required column. PostgreSQL will
    therefore reject startup when the migration is missing or incomplete.
    """
    source_names = tuple(registered_source_names)
    reconciled_at = datetime.now(UTC)

    async with connection.transaction():
        rows = await connection.fetch(
            """
            SELECT
                source_name,
                current_status,
                current_started_at,
                current_batch_reference,
                latest_run_status,
                latest_started_at,
                latest_completed_at,
                latest_batch_reference,
                latest_submitted_count,
                latest_imported_count,
                latest_rejected_count,
                latest_property_batch_id,
                latest_error,
                enabled
            FROM scraper_sources
            """
        )
        existing_source_names = {row["source_name"] for row in rows}

        reset_result = await connection.execute(
            """
            UPDATE scraper_sources
            SET
                current_status = 'idle',
                current_started_at = NULL,
                current_batch_reference = NULL,
                latest_run_status = 'failed',
                latest_started_at = current_started_at,
                latest_completed_at = $1,
                latest_batch_reference = current_batch_reference,
                latest_submitted_count = NULL,
                latest_imported_count = NULL,
                latest_rejected_count = NULL,
                latest_property_batch_id = NULL,
                latest_error = $2
            WHERE current_status = 'running'
            """,
            reconciled_at,
            RESTART_INTERRUPTION_ERROR,
        )

        for source_name in source_names:
            await connection.execute(
                """
                INSERT INTO scraper_sources (source_name)
                VALUES ($1)
                ON CONFLICT (source_name) DO NOTHING
                """,
                source_name,
            )

    obsolete_source_names = tuple(sorted(existing_source_names - set(source_names)))
    for source_name in obsolete_source_names:
        logger.warning(
            "Ignoring database-only scraper source without coded implementation: %s",
            source_name,
        )

    return ReconciliationResult(
        reset_source_count=_affected_row_count(reset_result),
        registered_source_count=len(source_names),
        obsolete_source_names=obsolete_source_names,
    )


def _affected_row_count(command_status: str) -> int:
    """Read asyncpg's trailing affected-row count from a command status."""
    try:
        return int(command_status.rsplit(maxsplit=1)[-1])
    except (IndexError, ValueError):
        return 0


def _new_source_run_claim(source_name: str) -> SourceRunClaim:
    """Create source-prefixed correlation details for an attempted reservation."""
    return SourceRunClaim(
        source_name=source_name,
        started_at=datetime.now(UTC),
        batch_reference=f"{source_name}-{uuid4()}",
    )


async def claim_source_run(
    connection: Connection,
    source_name: str,
) -> SourceRunClaim | None:
    """Atomically reserve one enabled, idle source and persist its attempt."""
    claim = _new_source_run_claim(source_name)
    claimed_row = await connection.fetchrow(
        """
        UPDATE scraper_sources
        SET
            current_status = 'running',
            current_started_at = $2,
            current_batch_reference = $3
        WHERE source_name = $1
          AND enabled = TRUE
          AND current_status = 'idle'
        RETURNING source_name, current_started_at, current_batch_reference
        """,
        source_name,
        claim.started_at,
        claim.batch_reference,
    )
    if claimed_row is None:
        return None
    return SourceRunClaim(
        source_name=claimed_row["source_name"],
        started_at=claimed_row["current_started_at"],
        batch_reference=claimed_row["current_batch_reference"],
    )


async def read_registered_source_statuses(
    connection: Connection,
    registered_source_names: Collection[str],
) -> tuple[SourceStatusRecord, ...]:
    """Read coded sources only and preserve their supplied registry order."""
    source_names = tuple(registered_source_names)
    rows = await connection.fetch(
        """
        SELECT
            source_name,
            current_status,
            current_started_at,
            current_batch_reference,
            latest_run_status,
            latest_started_at,
            latest_completed_at,
            latest_batch_reference,
            latest_submitted_count,
            latest_imported_count,
            latest_rejected_count,
            latest_property_batch_id,
            latest_error,
            enabled
        FROM scraper_sources
        WHERE source_name = ANY($1::text[])
        """,
        list(source_names),
    )
    rows_by_name = {row["source_name"]: row for row in rows}
    missing_source_names = [name for name in source_names if name not in rows_by_name]
    if missing_source_names:
        raise LookupError(
            "Scraper source status is missing for " + ", ".join(missing_source_names)
        )
    return tuple(_source_status_record(rows_by_name[name]) for name in source_names)


def _source_status_record(row: Mapping[str, object]) -> SourceStatusRecord:
    """Project one database row without leaking an older result while running."""
    current_status = row["current_status"]
    if current_status == "running":
        attempt = SourceAttemptRecord(
            status="running",
            started_at=cast(datetime | None, row["current_started_at"]),
            completed_at=None,
            batch_reference=cast(str | None, row["current_batch_reference"]),
            submitted_count=None,
            imported_count=None,
            rejected_count=None,
            property_batch_id=None,
            error=None,
        )
    elif row["latest_run_status"] == "failed":
        attempt = SourceAttemptRecord(
            status="failed",
            started_at=cast(datetime | None, row["latest_started_at"]),
            completed_at=cast(datetime | None, row["latest_completed_at"]),
            batch_reference=cast(str | None, row["latest_batch_reference"]),
            submitted_count=None,
            imported_count=None,
            rejected_count=None,
            property_batch_id=None,
            error=cast(str | None, row["latest_error"]),
        )
    elif row["latest_run_status"] == "success":
        attempt = SourceAttemptRecord(
            status="success",
            started_at=cast(datetime | None, row["latest_started_at"]),
            completed_at=cast(datetime | None, row["latest_completed_at"]),
            batch_reference=cast(str | None, row["latest_batch_reference"]),
            submitted_count=cast(int | None, row["latest_submitted_count"]),
            imported_count=cast(int | None, row["latest_imported_count"]),
            rejected_count=cast(int | None, row["latest_rejected_count"]),
            property_batch_id=cast(int | None, row["latest_property_batch_id"]),
            error=None,
        )
    else:
        attempt = None
    return SourceStatusRecord(
        source_name=str(row["source_name"]),
        enabled=bool(row["enabled"]),
        latest_attempt=attempt,
    )


async def reserve_eligible_sources(
    connection: Connection,
    registered_source_names: Collection[str],
) -> SourceReservationResult:
    """Atomically reserve every enabled, idle coded source for run-all.

    Locking all status rows makes the eligibility snapshot and the complete set
    of status changes indivisible from competing direct and run-all claims.
    """
    source_names = tuple(registered_source_names)
    registered_source_name_set = set(source_names)

    async with connection.transaction():
        rows = await connection.fetch(
            """
            SELECT source_name, enabled, current_status
            FROM scraper_sources
            ORDER BY source_name
            FOR UPDATE
            """
        )
        rows_by_name = {row["source_name"]: row for row in rows}

        reserved_source_names: list[str] = []
        reserved_runs: list[SourceRunClaim] = []
        skipped_sources: list[SkippedSourceReservation] = []
        for source_name in source_names:
            row = rows_by_name.get(source_name)
            if row is None:
                skipped_sources.append(
                    SkippedSourceReservation(source_name, "missing_status")
                )
            elif row["current_status"] == "running":
                skipped_sources.append(
                    SkippedSourceReservation(source_name, "already_running")
                )
            elif not row["enabled"]:
                skipped_sources.append(
                    SkippedSourceReservation(source_name, "disabled")
                )
            else:
                reserved_source_names.append(source_name)
                reserved_runs.append(_new_source_run_claim(source_name))

        if reserved_runs:
            await connection.executemany(
                """
                UPDATE scraper_sources
                SET
                    current_status = 'running',
                    current_started_at = $2,
                    current_batch_reference = $3
                WHERE source_name = $1
                """,
                [
                    (run.source_name, run.started_at, run.batch_reference)
                    for run in reserved_runs
                ],
            )

        database_only_names = sorted(set(rows_by_name) - registered_source_name_set)
        skipped_sources.extend(
            SkippedSourceReservation(source_name, "not_registered")
            for source_name in database_only_names
        )

    return SourceReservationResult(
        reserved_source_names=tuple(reserved_source_names),
        skipped_sources=tuple(skipped_sources),
        reserved_runs=tuple(reserved_runs),
    )


async def complete_source_success(
    connection: Connection,
    source_name: str,
    completed_at: datetime,
    *,
    submitted_count: int,
    imported_count: int,
    rejected_count: int | None,
    property_batch_id: int,
) -> None:
    """Replace the latest result with one accepted PPR ingestion outcome."""
    result = await connection.execute(
        """
        UPDATE scraper_sources
        SET
            current_status = 'idle',
            current_started_at = NULL,
            current_batch_reference = NULL,
            latest_run_status = 'success',
            latest_started_at = current_started_at,
            latest_completed_at = $2,
            latest_batch_reference = current_batch_reference,
            latest_submitted_count = $3,
            latest_imported_count = $4,
            latest_rejected_count = $5,
            latest_property_batch_id = $6,
            latest_error = NULL
        WHERE source_name = $1
          AND current_status = 'running'
        """,
        source_name,
        completed_at,
        submitted_count,
        imported_count,
        rejected_count,
        property_batch_id,
    )
    if _affected_row_count(result) != 1:
        raise LookupError(
            f"Running scraper source status is missing for {source_name!r}"
        )


async def complete_source_failure(
    connection: Connection,
    source_name: str,
    completed_at: datetime,
    error: str,
) -> None:
    """Replace the latest result with one bounded failed attempt."""
    result = await connection.execute(
        """
        UPDATE scraper_sources
        SET
            current_status = 'idle',
            current_started_at = NULL,
            current_batch_reference = NULL,
            latest_run_status = 'failed',
            latest_started_at = current_started_at,
            latest_completed_at = $2,
            latest_batch_reference = current_batch_reference,
            latest_submitted_count = NULL,
            latest_imported_count = NULL,
            latest_rejected_count = NULL,
            latest_property_batch_id = NULL,
            latest_error = $3
        WHERE source_name = $1
          AND current_status = 'running'
        """,
        source_name,
        completed_at,
        error[:2000],
    )
    if _affected_row_count(result) != 1:
        raise LookupError(
            f"Running scraper source status is missing for {source_name!r}"
        )


@dataclass(slots=True)
class PostgresSourceStatusDatabase:
    """Own the service pool and reconcile source status during startup."""

    database_url: str
    _pool: Pool | None = field(default=None, init=False, repr=False)

    @property
    def pool(self) -> Pool:
        """Return the started pool for later status operations."""
        if self._pool is None:
            raise RuntimeError("PostgreSQL pool has not been started")
        return self._pool

    async def start(self, registered_source_names: Collection[str]) -> None:
        """Connect and reconcile before the application accepts requests."""
        if self._pool is not None:
            raise RuntimeError("PostgreSQL pool has already been started")

        self._pool = await asyncpg.create_pool(
            dsn=self.database_url,
            min_size=1,
            max_size=5,
        )
        try:
            async with self._pool.acquire() as connection:
                result = await reconcile_source_status(
                    connection,
                    registered_source_names,
                )
        except BaseException:
            await self.close()
            raise

        logger.info(
            "Scraper source status reconciled: registered=%d reset=%d obsolete=%d",
            result.registered_source_count,
            result.reset_source_count,
            len(result.obsolete_source_names),
        )

    async def close(self) -> None:
        """Close the application-owned pool when one has been created."""
        pool, self._pool = self._pool, None
        if pool is not None:
            await pool.close()

    async def get_source_current_status(self, source_name: str) -> str:
        """Read one coded source's current full-run status without changing it."""
        async with self.pool.acquire() as connection:
            current_status = await connection.fetchval(
                """
                SELECT current_status
                FROM scraper_sources
                WHERE source_name = $1
                """,
                source_name,
            )

        if current_status is None:
            raise LookupError(f"Scraper source status is missing for {source_name!r}")
        return current_status

    async def list_source_statuses(
        self,
        registered_source_names: Collection[str],
    ) -> tuple[SourceStatusRecord, ...]:
        """Read current/latest status for coded sources in registry order."""
        async with self.pool.acquire() as connection:
            return await read_registered_source_statuses(
                connection,
                registered_source_names,
            )

    async def claim_source_run(self, source_name: str) -> SourceRunClaim | None:
        """Atomically reserve an enabled, idle source for a full run."""
        async with self.pool.acquire() as connection:
            return await claim_source_run(connection, source_name)

    async def reserve_eligible_sources(
        self,
        registered_source_names: Collection[str],
    ) -> SourceReservationResult:
        """Reserve the complete run-all set in one database transaction."""
        async with self.pool.acquire() as connection:
            return await reserve_eligible_sources(
                connection,
                registered_source_names,
            )

    async def complete_source_success(
        self,
        source_name: str,
        completed_at: datetime,
        *,
        submitted_count: int,
        imported_count: int,
        rejected_count: int | None,
        property_batch_id: int,
    ) -> None:
        """Record one successfully scraped and accepted source batch."""
        async with self.pool.acquire() as connection:
            await complete_source_success(
                connection,
                source_name,
                completed_at,
                submitted_count=submitted_count,
                imported_count=imported_count,
                rejected_count=rejected_count,
                property_batch_id=property_batch_id,
            )

    async def complete_source_failure(
        self,
        source_name: str,
        completed_at: datetime,
        error: str,
    ) -> None:
        """Return failed work to idle with a bounded, caller-sanitized summary."""
        async with self.pool.acquire() as connection:
            await complete_source_failure(
                connection,
                source_name,
                completed_at,
                error,
            )
