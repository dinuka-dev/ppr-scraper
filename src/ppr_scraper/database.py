"""PostgreSQL lifecycle and persistent scraper-source reconciliation."""

from __future__ import annotations

import json
import logging
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, time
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
AttemptOrigin = Literal["manual", "scheduled"]
ScheduleOccurrenceOutcome = Literal["started", "no_eligible", "missed"]
ScheduleMissedReason = Literal[
    "service_unavailable",
    "clock_change",
    "reservation_failed",
]


@dataclass(frozen=True, slots=True)
class SourceRunClaim:
    """Correlation details persisted by one successful atomic reservation."""

    source_name: str
    started_at: datetime
    batch_reference: str
    origin: AttemptOrigin = "manual"


@dataclass(frozen=True, slots=True)
class SourceAttemptRecord:
    """Current or latest attempt data read from one source-status row."""

    status: AttemptStatus
    started_at: datetime | None
    completed_at: datetime | None
    batch_reference: str | None
    submitted_count: int | None
    inserted_count: int | None
    updated_count: int | None
    unchanged_count: int | None
    rejected_count: int | None
    ingestion_run_id: int | None
    error: str | None
    origin: AttemptOrigin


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


@dataclass(frozen=True, slots=True)
class ScheduledOccurrenceRecord:
    """The one latest daily trigger decision retained by the schedule."""

    scheduled_at: datetime
    triggered_at: datetime | None
    outcome: ScheduleOccurrenceOutcome
    started_source_names: tuple[str, ...]
    skipped_sources: tuple[SkippedSourceReservation, ...]
    missed_reason: ScheduleMissedReason | None


@dataclass(frozen=True, slots=True)
class DailyScheduleRecord:
    """Authoritative projection of the singleton daily schedule."""

    enabled: bool
    daily_time: str
    timezone: str
    next_run_at: datetime | None
    updated_at: datetime
    latest_occurrence: ScheduledOccurrenceRecord | None


async def read_daily_schedule(connection: Connection) -> DailyScheduleRecord:
    """Read the complete singleton schedule without deriving client-side state."""
    rows = await connection.fetch(
        """
        SELECT
            enabled,
            to_char(daily_time, 'HH24:MI') AS daily_time,
            timezone_name,
            next_run_at,
            updated_at,
            latest_occurrence_scheduled_at,
            latest_occurrence_triggered_at,
            latest_occurrence_outcome,
            latest_started_sources,
            latest_skipped_sources::text AS latest_skipped_sources,
            latest_missed_reason
        FROM scraper_daily_schedule
        """
    )
    if len(rows) != 1:
        raise RuntimeError("The global daily schedule row is missing")

    row = rows[0]
    timezone_name = str(row["timezone_name"])
    daily_time = str(row["daily_time"])
    next_run_at = cast(datetime | None, row["next_run_at"])
    updated_at = cast(datetime, row["updated_at"])
    enabled = bool(row["enabled"])
    if (
        timezone_name != "Europe/London"
        or len(daily_time) != 5
        or not _is_aware_datetime(updated_at)
        or (next_run_at is not None and not _is_aware_datetime(next_run_at))
        or enabled != (next_run_at is not None)
    ):
        raise RuntimeError("The global daily schedule is invalid")

    outcome = cast(
        ScheduleOccurrenceOutcome | None,
        row["latest_occurrence_outcome"],
    )
    latest_occurrence = None
    if outcome is not None:
        skipped_payload = json.loads(str(row["latest_skipped_sources"]))
        scheduled_at = cast(datetime | None, row["latest_occurrence_scheduled_at"])
        triggered_at = cast(datetime | None, row["latest_occurrence_triggered_at"])
        started_source_names = tuple(row["latest_started_sources"])
        missed_reason = cast(str | None, row["latest_missed_reason"])
        if (
            outcome not in ("started", "no_eligible", "missed")
            or scheduled_at is None
            or not _is_aware_datetime(scheduled_at)
            or (triggered_at is not None and not _is_aware_datetime(triggered_at))
            or not isinstance(skipped_payload, list)
            or not _valid_occurrence_shape(
                outcome=outcome,
                triggered_at=triggered_at,
                started_source_names=started_source_names,
                skipped_payload=skipped_payload,
                missed_reason=missed_reason,
            )
        ):
            raise RuntimeError("The latest scheduled occurrence is invalid")
        latest_occurrence = ScheduledOccurrenceRecord(
            scheduled_at=scheduled_at,
            triggered_at=triggered_at,
            outcome=outcome,
            started_source_names=started_source_names,
            skipped_sources=tuple(
                SkippedSourceReservation(
                    source_name=str(item["source"]),
                    reason=cast(SkipReason, item["reason"]),
                )
                for item in skipped_payload
            ),
            missed_reason=cast(ScheduleMissedReason | None, missed_reason),
        )

    return DailyScheduleRecord(
        enabled=enabled,
        daily_time=daily_time,
        timezone=timezone_name,
        next_run_at=next_run_at,
        updated_at=updated_at,
        latest_occurrence=latest_occurrence,
    )


async def update_daily_schedule(
    connection: Connection,
    *,
    enabled: bool,
    daily_time: str,
    next_run_at: datetime | None,
    updated_at: datetime,
) -> DailyScheduleRecord:
    """Replace the editable singleton fields and return the saved projection."""
    hour, minute = (int(part) for part in daily_time.split(":"))

    async with connection.transaction():
        await connection.execute(
            """
            UPDATE scraper_daily_schedule
            SET
                enabled = $1,
                daily_time = $2,
                next_run_at = $3,
                updated_at = $4
            WHERE schedule_id = 1
            """,
            enabled,
            time(hour=hour, minute=minute),
            next_run_at,
            updated_at,
        )
        return await read_daily_schedule(connection)


async def claim_due_daily_occurrence(
    connection: Connection,
    *,
    expected_run_at: datetime,
    next_run_at: datetime,
    checked_at: datetime,
) -> bool:
    """Advance one due occurrence only when it is still the current next run."""
    result = await connection.fetchrow(
        """
        UPDATE scraper_daily_schedule
        SET next_run_at = $2
        WHERE schedule_id = 1
          AND enabled = TRUE
          AND next_run_at = $1
          AND next_run_at <= $3
        RETURNING schedule_id
        """,
        expected_run_at,
        next_run_at,
        checked_at,
    )
    return result is not None


async def record_scheduled_occurrence(
    connection: Connection,
    occurrence: ScheduledOccurrenceRecord,
) -> DailyScheduleRecord:
    """Atomically replace every field in the latest occurrence summary."""
    skipped_sources = json.dumps(
        [
            {"source": item.source_name, "reason": item.reason}
            for item in occurrence.skipped_sources
        ]
    )
    async with connection.transaction():
        result = await connection.execute(
            """
            UPDATE scraper_daily_schedule
            SET
                latest_occurrence_scheduled_at = $1,
                latest_occurrence_triggered_at = $2,
                latest_occurrence_outcome = $3,
                latest_started_sources = $4,
                latest_skipped_sources = $5::jsonb,
                latest_missed_reason = $6
            WHERE schedule_id = 1
            """,
            occurrence.scheduled_at,
            occurrence.triggered_at,
            occurrence.outcome,
            list(occurrence.started_source_names),
            skipped_sources,
            occurrence.missed_reason,
        )
        if _affected_row_count(result) != 1:
            raise RuntimeError("The global daily schedule row is missing")
        return await read_daily_schedule(connection)


def _is_aware_datetime(value: object) -> bool:
    """Recognize timestamps that retain a concrete UTC offset."""
    return (
        isinstance(value, datetime)
        and value.tzinfo is not None
        and value.utcoffset() is not None
    )


def _valid_occurrence_shape(
    *,
    outcome: ScheduleOccurrenceOutcome,
    triggered_at: datetime | None,
    started_source_names: tuple[str, ...],
    skipped_payload: list[object],
    missed_reason: str | None,
) -> bool:
    if outcome == "missed":
        return (
            triggered_at is None
            and not started_source_names
            and not skipped_payload
            and missed_reason
            in ("service_unavailable", "clock_change", "reservation_failed")
        )
    if triggered_at is None or missed_reason is not None:
        return False
    if outcome == "started":
        return bool(started_source_names)
    return not started_source_names


async def verify_daily_schedule_schema(connection: Connection) -> None:
    """Fail startup when the required singleton schedule is absent or invalid."""
    await read_daily_schedule(connection)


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
                current_attempt_origin,
                latest_run_status,
                latest_started_at,
                latest_completed_at,
                latest_batch_reference,
                latest_submitted_count,
                latest_inserted_count,
                latest_updated_count,
                latest_unchanged_count,
                latest_rejected_count,
                latest_ingestion_run_id,
                latest_error,
                latest_attempt_origin,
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
                current_attempt_origin = NULL,
                latest_run_status = 'failed',
                latest_started_at = current_started_at,
                latest_completed_at = $1,
                latest_batch_reference = current_batch_reference,
                latest_submitted_count = NULL,
                latest_inserted_count = NULL,
                latest_updated_count = NULL,
                latest_unchanged_count = NULL,
                latest_rejected_count = NULL,
                latest_ingestion_run_id = NULL,
                latest_error = $2,
                latest_attempt_origin = current_attempt_origin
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


def _new_source_run_claim(
    source_name: str,
    origin: AttemptOrigin = "manual",
) -> SourceRunClaim:
    """Create source-prefixed correlation details for an attempted reservation."""
    return SourceRunClaim(
        source_name=source_name,
        started_at=datetime.now(UTC),
        batch_reference=f"{source_name}-{uuid4()}",
        origin=origin,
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
            current_batch_reference = $3,
            current_attempt_origin = 'manual'
        WHERE source_name = $1
          AND enabled = TRUE
          AND current_status = 'idle'
        RETURNING
            source_name,
            current_started_at,
            current_batch_reference,
            current_attempt_origin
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
        origin=claimed_row["current_attempt_origin"],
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
            current_attempt_origin,
            latest_run_status,
            latest_started_at,
            latest_completed_at,
            latest_batch_reference,
            latest_submitted_count,
            latest_inserted_count,
            latest_updated_count,
            latest_unchanged_count,
            latest_rejected_count,
            latest_ingestion_run_id,
            latest_error,
            latest_attempt_origin,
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
            inserted_count=None,
            updated_count=None,
            unchanged_count=None,
            rejected_count=None,
            ingestion_run_id=None,
            error=None,
            origin=cast(AttemptOrigin, row["current_attempt_origin"]),
        )
    elif row["latest_run_status"] == "failed":
        attempt = SourceAttemptRecord(
            status="failed",
            started_at=cast(datetime | None, row["latest_started_at"]),
            completed_at=cast(datetime | None, row["latest_completed_at"]),
            batch_reference=cast(str | None, row["latest_batch_reference"]),
            submitted_count=None,
            inserted_count=None,
            updated_count=None,
            unchanged_count=None,
            rejected_count=None,
            ingestion_run_id=None,
            error=cast(str | None, row["latest_error"]),
            origin=cast(AttemptOrigin, row["latest_attempt_origin"]),
        )
    elif row["latest_run_status"] == "success":
        attempt = SourceAttemptRecord(
            status="success",
            started_at=cast(datetime | None, row["latest_started_at"]),
            completed_at=cast(datetime | None, row["latest_completed_at"]),
            batch_reference=cast(str | None, row["latest_batch_reference"]),
            submitted_count=cast(int | None, row["latest_submitted_count"]),
            inserted_count=cast(int | None, row["latest_inserted_count"]),
            updated_count=cast(int | None, row["latest_updated_count"]),
            unchanged_count=cast(int | None, row["latest_unchanged_count"]),
            rejected_count=cast(int | None, row["latest_rejected_count"]),
            ingestion_run_id=cast(int | None, row["latest_ingestion_run_id"]),
            error=None,
            origin=cast(AttemptOrigin, row["latest_attempt_origin"]),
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
    attempt_origin: AttemptOrigin = "manual",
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
                reserved_runs.append(_new_source_run_claim(source_name, attempt_origin))

        if reserved_runs:
            await connection.executemany(
                """
                UPDATE scraper_sources
                SET
                    current_status = 'running',
                    current_started_at = $2,
                    current_batch_reference = $3,
                    current_attempt_origin = $4
                WHERE source_name = $1
                """,
                [
                    (
                        run.source_name,
                        run.started_at,
                        run.batch_reference,
                        run.origin,
                    )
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
    inserted_count: int,
    updated_count: int,
    unchanged_count: int,
    rejected_count: int,
    ingestion_run_id: int,
) -> None:
    """Replace the latest result with one accepted PPR ingestion outcome."""
    result = await connection.execute(
        """
        UPDATE scraper_sources
        SET
            current_status = 'idle',
            current_started_at = NULL,
            current_batch_reference = NULL,
            current_attempt_origin = NULL,
            latest_run_status = 'success',
            latest_started_at = current_started_at,
            latest_completed_at = $2,
            latest_batch_reference = current_batch_reference,
            latest_submitted_count = $3,
            latest_inserted_count = $4,
            latest_updated_count = $5,
            latest_unchanged_count = $6,
            latest_rejected_count = $7,
            latest_ingestion_run_id = $8,
            latest_error = NULL,
            latest_attempt_origin = current_attempt_origin
        WHERE source_name = $1
          AND current_status = 'running'
        """,
        source_name,
        completed_at,
        submitted_count,
        inserted_count,
        updated_count,
        unchanged_count,
        rejected_count,
        ingestion_run_id,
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
            current_attempt_origin = NULL,
            latest_run_status = 'failed',
            latest_started_at = current_started_at,
            latest_completed_at = $2,
            latest_batch_reference = current_batch_reference,
            latest_submitted_count = NULL,
            latest_inserted_count = NULL,
            latest_updated_count = NULL,
            latest_unchanged_count = NULL,
            latest_rejected_count = NULL,
            latest_ingestion_run_id = NULL,
            latest_error = $3,
            latest_attempt_origin = current_attempt_origin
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
                await verify_daily_schedule_schema(connection)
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

    async def get_daily_schedule(self) -> DailyScheduleRecord:
        """Read the service-owned global daily schedule."""
        async with self.pool.acquire() as connection:
            return await read_daily_schedule(connection)

    async def update_daily_schedule(
        self,
        *,
        enabled: bool,
        daily_time: str,
        next_run_at: datetime | None,
        updated_at: datetime,
    ) -> DailyScheduleRecord:
        """Persist one last-save-wins update to the global daily schedule."""
        async with self.pool.acquire() as connection:
            return await update_daily_schedule(
                connection,
                enabled=enabled,
                daily_time=daily_time,
                next_run_at=next_run_at,
                updated_at=updated_at,
            )

    async def claim_due_daily_occurrence(
        self,
        *,
        expected_run_at: datetime,
        next_run_at: datetime,
        checked_at: datetime,
    ) -> bool:
        """Advance a due occurrence only for the caller that claims it."""
        async with self.pool.acquire() as connection:
            return await claim_due_daily_occurrence(
                connection,
                expected_run_at=expected_run_at,
                next_run_at=next_run_at,
                checked_at=checked_at,
            )

    async def record_scheduled_occurrence(
        self,
        occurrence: ScheduledOccurrenceRecord,
    ) -> DailyScheduleRecord:
        """Replace the latest accepted trigger summary in one transaction."""
        async with self.pool.acquire() as connection:
            return await record_scheduled_occurrence(connection, occurrence)

    async def claim_source_run(self, source_name: str) -> SourceRunClaim | None:
        """Atomically reserve an enabled, idle source for a full run."""
        async with self.pool.acquire() as connection:
            return await claim_source_run(connection, source_name)

    async def reserve_eligible_sources(
        self,
        registered_source_names: Collection[str],
        attempt_origin: AttemptOrigin = "manual",
    ) -> SourceReservationResult:
        """Reserve the complete run-all set in one database transaction."""
        async with self.pool.acquire() as connection:
            return await reserve_eligible_sources(
                connection,
                registered_source_names,
                attempt_origin,
            )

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
    ) -> None:
        """Record one successfully scraped and accepted ingestion run."""
        async with self.pool.acquire() as connection:
            await complete_source_success(
                connection,
                source_name,
                completed_at,
                submitted_count=submitted_count,
                inserted_count=inserted_count,
                updated_count=updated_count,
                unchanged_count=unchanged_count,
                rejected_count=rejected_count,
                ingestion_run_id=ingestion_run_id,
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
