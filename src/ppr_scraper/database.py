"""PostgreSQL lifecycle and persistent scraper-source reconciliation."""

from __future__ import annotations

import logging
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

import asyncpg
from asyncpg import Connection, Pool

logger = logging.getLogger(__name__)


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


@dataclass(frozen=True, slots=True)
class SourceReservationResult:
    """Atomic run-all reservation in deterministic source-registry order."""

    reserved_source_names: tuple[str, ...]
    skipped_sources: tuple[SkippedSourceReservation, ...]


async def reconcile_source_status(
    connection: Connection,
    registered_source_names: Collection[str],
) -> ReconciliationResult:
    """Reset stale work and register every coded source without overwriting state.

    The initial query deliberately reads every required column. PostgreSQL will
    therefore reject startup when the migration is missing or incomplete.
    """
    source_names = tuple(registered_source_names)

    async with connection.transaction():
        rows = await connection.fetch(
            """
            SELECT
                source_name,
                current_status,
                last_run_status,
                last_run,
                error,
                enabled
            FROM scraper_sources
            """
        )
        existing_source_names = {row["source_name"] for row in rows}

        reset_result = await connection.execute(
            """
            UPDATE scraper_sources
            SET current_status = 'idle'
            WHERE current_status = 'running'
            """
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


async def claim_source_run(connection: Connection, source_name: str) -> bool:
    """Atomically reserve one enabled, idle source without changing its history."""
    claimed_source = await connection.fetchval(
        """
        UPDATE scraper_sources
        SET current_status = 'running'
        WHERE source_name = $1
          AND enabled = TRUE
          AND current_status = 'idle'
        RETURNING source_name
        """,
        source_name,
    )
    return claimed_source is not None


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

        if reserved_source_names:
            await connection.execute(
                """
                UPDATE scraper_sources
                SET current_status = 'running'
                WHERE source_name = ANY($1::text[])
                """,
                reserved_source_names,
            )

        database_only_names = sorted(set(rows_by_name) - registered_source_name_set)
        skipped_sources.extend(
            SkippedSourceReservation(source_name, "not_registered")
            for source_name in database_only_names
        )

    return SourceReservationResult(
        reserved_source_names=tuple(reserved_source_names),
        skipped_sources=tuple(skipped_sources),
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

    async def claim_source_run(self, source_name: str) -> bool:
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
    ) -> None:
        """Record one successfully scraped and accepted source batch."""
        result = await self.pool.execute(
            """
            UPDATE scraper_sources
            SET
                current_status = 'idle',
                last_run_status = 'success',
                last_run = $2,
                error = NULL
            WHERE source_name = $1
              AND current_status = 'running'
            """,
            source_name,
            completed_at,
        )
        if _affected_row_count(result) != 1:
            raise LookupError(
                f"Running scraper source status is missing for {source_name!r}"
            )

    async def complete_source_failure(
        self,
        source_name: str,
        completed_at: datetime,
        error: str,
    ) -> None:
        """Return failed work to idle with a bounded, caller-sanitized summary."""
        result = await self.pool.execute(
            """
            UPDATE scraper_sources
            SET
                current_status = 'idle',
                last_run_status = 'failed',
                last_run = $2,
                error = $3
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
