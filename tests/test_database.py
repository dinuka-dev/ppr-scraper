from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest

from ppr_scraper.database import (
    RESTART_INTERRUPTION_ERROR,
    PostgresSourceStatusDatabase,
    ScheduledOccurrenceRecord,
    SkippedSourceReservation,
    claim_due_daily_occurrence,
    claim_source_run,
    complete_source_failure,
    complete_source_success,
    read_daily_schedule,
    read_registered_source_statuses,
    reconcile_source_status,
    record_scheduled_occurrence,
    reserve_eligible_sources,
    update_daily_schedule,
    verify_daily_schedule_schema,
)

BASE_MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "001_create_scraper_sources.sql"
)
EXPANSION_MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "002_expand_scraper_attempt_status.sql"
)
ORIGIN_MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "003_add_scraper_attempt_origin.sql"
)
SCHEDULE_MIGRATION_PATH = (
    Path(__file__).resolve().parents[1] / "migrations" / "004_create_daily_schedule.sql"
)
INGESTION_OUTCOMES_MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "005_report_ingestion_outcomes.sql"
)


@pytest.mark.integration
@pytest.mark.anyio
async def test_daily_schedule_migration_creates_one_safe_default() -> None:
    async with isolated_postgres_schema() as connection:
        await connection.execute(SCHEDULE_MIGRATION_PATH.read_text())

        columns = {
            row["column_name"]: row
            for row in await connection.fetch(
                """
                SELECT column_name, data_type, is_nullable
                FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND table_name = 'scraper_daily_schedule'
                """
            )
        }
        assert columns["daily_time"]["data_type"] == "time without time zone"
        assert columns["next_run_at"]["data_type"] == "timestamp with time zone"
        assert columns["updated_at"]["data_type"] == "timestamp with time zone"
        assert columns["latest_occurrence_scheduled_at"]["is_nullable"] == "YES"
        assert columns["latest_skipped_sources"]["data_type"] == "jsonb"

        schedule = await read_daily_schedule(connection)
        assert schedule.enabled is False
        assert schedule.daily_time == "02:00"
        assert schedule.timezone == "Europe/London"
        assert schedule.next_run_at is None
        assert schedule.updated_at.tzinfo is not None
        assert schedule.latest_occurrence is None

        with pytest.raises(asyncpg.CheckViolationError):
            await connection.execute(
                "INSERT INTO scraper_daily_schedule (schedule_id) VALUES (2)"
            )
        with pytest.raises(asyncpg.UniqueViolationError):
            await connection.execute(
                "INSERT INTO scraper_daily_schedule (schedule_id) VALUES (1)"
            )
        with pytest.raises(asyncpg.CheckViolationError):
            await connection.execute(
                """
                UPDATE scraper_daily_schedule
                SET timezone_name = 'UTC'
                WHERE schedule_id = 1
                """
            )


@pytest.mark.integration
@pytest.mark.anyio
async def test_daily_schedule_update_replaces_only_configuration_fields() -> None:
    async with isolated_postgres_schema() as connection:
        await connection.execute(SCHEDULE_MIGRATION_PATH.read_text())
        scheduled_at = datetime(2026, 8, 13, 1, 0, tzinfo=UTC)
        triggered_at = datetime(2026, 8, 13, 1, 0, 5, tzinfo=UTC)
        await connection.execute(
            """
            UPDATE scraper_daily_schedule
            SET
                latest_occurrence_scheduled_at = $1,
                latest_occurrence_triggered_at = $2,
                latest_occurrence_outcome = 'started',
                latest_started_sources = ARRAY['rightmove']
            WHERE schedule_id = 1
            """,
            scheduled_at,
            triggered_at,
        )
        updated_at = datetime(2026, 8, 14, 7, 30, tzinfo=UTC)
        next_run_at = datetime(2026, 8, 14, 8, 15, tzinfo=UTC)

        saved = await update_daily_schedule(
            connection,
            enabled=True,
            daily_time="09:15",
            next_run_at=next_run_at,
            updated_at=updated_at,
        )

        assert saved.enabled is True
        assert saved.daily_time == "09:15"
        assert saved.next_run_at == next_run_at
        assert saved.updated_at == updated_at
        assert saved.latest_occurrence is not None
        assert saved.latest_occurrence.scheduled_at == scheduled_at
        assert saved.latest_occurrence.triggered_at == triggered_at
        assert saved.latest_occurrence.started_source_names == ("rightmove",)
        with pytest.raises(asyncpg.CheckViolationError):
            await connection.execute(
                """
                UPDATE scraper_daily_schedule
                SET daily_time = TIME '02:00:30'
                WHERE schedule_id = 1
                """
            )


@pytest.mark.integration
@pytest.mark.anyio
async def test_due_occurrence_claim_has_one_winner_and_advances() -> None:
    database_url = os.environ.get("TEST_DATABASE_URL")
    async with isolated_postgres_schema() as first_connection:
        await first_connection.execute(SCHEDULE_MIGRATION_PATH.read_text())
        due_at = datetime(2026, 8, 14, 1, 0, tzinfo=UTC)
        checked_at = datetime(2026, 8, 14, 1, 0, 12, tzinfo=UTC)
        following_run_at = datetime(2026, 8, 15, 1, 0, tzinfo=UTC)
        await first_connection.execute(
            """
            UPDATE scraper_daily_schedule
            SET enabled = TRUE, next_run_at = $1
            WHERE schedule_id = 1
            """,
            due_at,
        )

        assert database_url is not None
        schema_name = await first_connection.fetchval("SELECT current_schema()")
        second_connection = await asyncpg.connect(database_url)
        await second_connection.execute(f'SET search_path TO "{schema_name}"')
        try:
            claims = await asyncio.gather(
                claim_due_daily_occurrence(
                    first_connection,
                    expected_run_at=due_at,
                    next_run_at=following_run_at,
                    checked_at=checked_at,
                ),
                claim_due_daily_occurrence(
                    second_connection,
                    expected_run_at=due_at,
                    next_run_at=following_run_at,
                    checked_at=checked_at,
                ),
            )
        finally:
            await second_connection.close()

        assert sorted(claims) == [False, True]
        schedule = await read_daily_schedule(first_connection)
        assert schedule.next_run_at == following_run_at
        assert schedule.latest_occurrence is None


@pytest.mark.integration
@pytest.mark.anyio
async def test_latest_occurrence_summary_is_replaced_as_one_projection() -> None:
    async with isolated_postgres_schema() as connection:
        await connection.execute(SCHEDULE_MIGRATION_PATH.read_text())
        first_occurrence = ScheduledOccurrenceRecord(
            scheduled_at=datetime(2026, 8, 13, 1, 0, tzinfo=UTC),
            triggered_at=datetime(2026, 8, 13, 1, 0, 8, tzinfo=UTC),
            outcome="started",
            started_source_names=("rightmove",),
            skipped_sources=(SkippedSourceReservation("zoopla", "disabled"),),
            missed_reason=None,
        )
        await record_scheduled_occurrence(connection, first_occurrence)
        latest_occurrence = ScheduledOccurrenceRecord(
            scheduled_at=datetime(2026, 8, 14, 1, 0, tzinfo=UTC),
            triggered_at=datetime(2026, 8, 14, 1, 0, 12, tzinfo=UTC),
            outcome="no_eligible",
            started_source_names=(),
            skipped_sources=(SkippedSourceReservation("rightmove", "already_running"),),
            missed_reason=None,
        )

        saved = await record_scheduled_occurrence(connection, latest_occurrence)

        assert saved.latest_occurrence == latest_occurrence
        row = await connection.fetchrow(
            "SELECT * FROM scraper_daily_schedule WHERE schedule_id = 1"
        )
        assert row is not None
        assert row["latest_occurrence_outcome"] == "no_eligible"
        assert row["latest_started_sources"] == []
        assert row["latest_missed_reason"] is None


@pytest.mark.integration
@pytest.mark.anyio
async def test_missed_occurrence_replaces_prior_summary_safely() -> None:
    async with isolated_postgres_schema() as connection:
        await connection.execute(SCHEDULE_MIGRATION_PATH.read_text())
        await record_scheduled_occurrence(
            connection,
            ScheduledOccurrenceRecord(
                scheduled_at=datetime(2026, 8, 13, 1, 0, tzinfo=UTC),
                triggered_at=datetime(2026, 8, 13, 1, 0, 8, tzinfo=UTC),
                outcome="started",
                started_source_names=("rightmove",),
                skipped_sources=(),
                missed_reason=None,
            ),
        )
        missed = ScheduledOccurrenceRecord(
            scheduled_at=datetime(2026, 8, 14, 1, 0, tzinfo=UTC),
            triggered_at=None,
            outcome="missed",
            started_source_names=(),
            skipped_sources=(),
            missed_reason="service_unavailable",
        )

        saved = await record_scheduled_occurrence(connection, missed)

        assert saved.latest_occurrence == missed
        row = await connection.fetchrow(
            "SELECT * FROM scraper_daily_schedule WHERE schedule_id = 1"
        )
        assert row is not None
        assert row["latest_occurrence_triggered_at"] is None
        assert row["latest_started_sources"] == []
        assert row["latest_skipped_sources"] == []
        assert row["latest_missed_reason"] == "service_unavailable"
        with pytest.raises(asyncpg.CheckViolationError):
            await connection.execute(
                """
                UPDATE scraper_daily_schedule
                SET latest_missed_reason = 'private database diagnostics'
                WHERE schedule_id = 1
                """
            )


@pytest.mark.integration
@pytest.mark.anyio
async def test_schedule_verification_fails_when_migration_is_missing() -> None:
    async with isolated_postgres_schema() as connection:
        with pytest.raises(asyncpg.UndefinedTableError):
            await verify_daily_schedule_schema(connection)


@pytest.mark.integration
@pytest.mark.anyio
async def test_schedule_verification_fails_when_singleton_row_is_missing() -> None:
    async with isolated_postgres_schema() as connection:
        await connection.execute(SCHEDULE_MIGRATION_PATH.read_text())
        await connection.execute("DELETE FROM scraper_daily_schedule")

        with pytest.raises(RuntimeError, match="schedule row is missing"):
            await verify_daily_schedule_schema(connection)


@pytest.mark.anyio
async def test_postgres_connection_failure_is_not_hidden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fail_to_connect(**_: object) -> None:
        raise OSError("PostgreSQL unavailable")

    monkeypatch.setattr("ppr_scraper.database.asyncpg.create_pool", fail_to_connect)
    database = PostgresSourceStatusDatabase(
        "postgresql://test:test@database.invalid:5432/ppr"
    )

    with pytest.raises(OSError, match="PostgreSQL unavailable"):
        await database.start(("rightmove",))

    with pytest.raises(RuntimeError, match="has not been started"):
        _ = database.pool


@asynccontextmanager
async def isolated_postgres_schema() -> AsyncIterator[asyncpg.Connection]:
    database_url = os.environ.get("TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")

    connection = await asyncpg.connect(database_url)
    schema_name = f"ppr_scraper_test_{uuid4().hex}"
    await connection.execute(f'CREATE SCHEMA "{schema_name}"')
    await connection.execute(f'SET search_path TO "{schema_name}"')
    try:
        yield connection
    finally:
        await connection.execute("RESET search_path")
        await connection.execute(f'DROP SCHEMA "{schema_name}" CASCADE')
        await connection.close()


async def apply_expanded_schema(connection: asyncpg.Connection) -> None:
    await connection.execute(
        """
        CREATE TABLE properties_batches (
            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY
        )
        """
    )
    await connection.execute(BASE_MIGRATION_PATH.read_text())
    await connection.execute(EXPANSION_MIGRATION_PATH.read_text())
    await connection.execute(ORIGIN_MIGRATION_PATH.read_text())
    await connection.execute(INGESTION_OUTCOMES_MIGRATION_PATH.read_text())


@pytest.mark.integration
@pytest.mark.anyio
async def test_migration_enforces_source_status_contract() -> None:
    async with isolated_postgres_schema() as connection:
        await connection.execute(
            """
            CREATE TABLE properties_batches (
                id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY
            )
            """
        )
        await connection.execute(BASE_MIGRATION_PATH.read_text())
        completed_at = datetime(
            2026,
            8,
            10,
            18,
            30,
            tzinfo=timezone(timedelta(hours=5, minutes=30)),
        )
        await connection.execute(
            """
            INSERT INTO scraper_sources (
                source_name,
                current_status,
                last_run_status,
                last_run,
                error,
                enabled
            )
            VALUES (
                'rightmove',
                'running',
                'failed',
                $1,
                'previous safe error',
                TRUE
            )
            """,
            completed_at,
        )
        await connection.execute(EXPANSION_MIGRATION_PATH.read_text())
        active_started_at = datetime(2026, 8, 11, 2, 0, tzinfo=UTC)
        await connection.execute(
            """
            INSERT INTO scraper_sources (
                source_name,
                current_status,
                current_started_at,
                current_batch_reference,
                enabled
            )
            VALUES ('active-source', 'running', $1, 'active-source-existing', TRUE)
            """,
            active_started_at,
        )
        property_batch_id = await connection.fetchval(
            "INSERT INTO properties_batches DEFAULT VALUES RETURNING id"
        )
        await connection.execute(
            """
            INSERT INTO scraper_sources (
                source_name,
                latest_run_status,
                latest_started_at,
                latest_completed_at,
                latest_batch_reference,
                latest_submitted_count,
                latest_imported_count,
                latest_rejected_count,
                latest_property_batch_id,
                enabled
            )
            VALUES (
                'completed-source', 'success', $1, $2, 'completed-existing',
                12, 10, 2, $3, FALSE
            )
            """,
            active_started_at,
            completed_at,
            property_batch_id,
        )
        await connection.execute(ORIGIN_MIGRATION_PATH.read_text())
        await connection.execute(INGESTION_OUTCOMES_MIGRATION_PATH.read_text())

        columns = {
            row["column_name"]: row
            for row in await connection.fetch(
                """
                SELECT column_name, data_type, is_nullable, column_default
                FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND table_name = 'scraper_sources'
                """
            )
        }
        assert set(columns) == {
            "source_name",
            "current_status",
            "current_started_at",
            "current_batch_reference",
            "current_attempt_origin",
            "latest_run_status",
            "latest_started_at",
            "latest_completed_at",
            "latest_batch_reference",
            "latest_submitted_count",
            "latest_inserted_count",
            "latest_updated_count",
            "latest_unchanged_count",
            "latest_rejected_count",
            "latest_ingestion_run_id",
            "latest_error",
            "latest_attempt_origin",
            "enabled",
        }
        assert columns["current_started_at"]["data_type"] == (
            "timestamp with time zone"
        )
        assert columns["latest_completed_at"]["data_type"] == (
            "timestamp with time zone"
        )
        assert columns["latest_ingestion_run_id"]["data_type"] == "bigint"
        primary_key_columns = await connection.fetch(
            """
            SELECT key_column_usage.column_name
            FROM information_schema.table_constraints
            JOIN information_schema.key_column_usage
              ON key_column_usage.constraint_schema =
                 table_constraints.constraint_schema
             AND key_column_usage.constraint_name =
                 table_constraints.constraint_name
            WHERE table_constraints.table_schema = current_schema()
              AND table_constraints.table_name = 'scraper_sources'
              AND table_constraints.constraint_type = 'PRIMARY KEY'
            ORDER BY key_column_usage.ordinal_position
            """
        )
        assert [row["column_name"] for row in primary_key_columns] == ["source_name"]

        row = await connection.fetchrow(
            "SELECT * FROM scraper_sources WHERE source_name = 'rightmove'"
        )
        assert row is not None
        assert row["current_status"] == "idle"
        assert row["current_started_at"] is None
        assert row["current_batch_reference"] is None
        assert row["latest_run_status"] == "failed"
        assert row["latest_completed_at"] == completed_at
        assert row["latest_error"] == "previous safe error"
        assert row["latest_attempt_origin"] == "manual"
        assert row["enabled"] is True

        active_row = await connection.fetchrow(
            "SELECT * FROM scraper_sources WHERE source_name = 'active-source'"
        )
        assert active_row is not None
        assert active_row["current_status"] == "running"
        assert active_row["current_started_at"] == active_started_at
        assert active_row["current_batch_reference"] == "active-source-existing"
        assert active_row["current_attempt_origin"] == "manual"

        completed_row = await connection.fetchrow(
            "SELECT * FROM scraper_sources WHERE source_name = 'completed-source'"
        )
        assert completed_row is not None
        assert completed_row["enabled"] is False
        assert completed_row["latest_run_status"] == "success"
        assert completed_row["latest_started_at"] == active_started_at
        assert completed_row["latest_completed_at"] == completed_at
        assert completed_row["latest_batch_reference"] == "completed-existing"
        assert completed_row["latest_submitted_count"] == 12
        assert completed_row["latest_inserted_count"] == 10
        assert completed_row["latest_rejected_count"] == 2
        assert completed_row["latest_ingestion_run_id"] == property_batch_id
        assert completed_row["latest_attempt_origin"] == "manual"

        with pytest.raises(asyncpg.UniqueViolationError):
            await connection.execute(
                "INSERT INTO scraper_sources (source_name) VALUES ('rightmove')"
            )
        with pytest.raises(asyncpg.CheckViolationError):
            await connection.execute(
                """
                INSERT INTO scraper_sources (source_name, current_status)
                VALUES ('bad-current-status', 'queued')
                """
            )
        with pytest.raises(asyncpg.CheckViolationError):
            await connection.execute(
                """
                INSERT INTO scraper_sources (source_name, latest_run_status)
                VALUES ('bad-last-status', 'unknown')
                """
            )
        with pytest.raises(asyncpg.CheckViolationError):
            await connection.execute(
                """
                INSERT INTO scraper_sources (source_name, current_status)
                VALUES ('missing-active-details', 'running')
                """
            )
        with pytest.raises(asyncpg.CheckViolationError):
            await connection.execute(
                """
                UPDATE scraper_sources
                SET current_attempt_origin = 'automatic'
                WHERE source_name = 'active-source'
                """
            )
        with pytest.raises(asyncpg.CheckViolationError):
            await connection.execute(
                """
                UPDATE scraper_sources
                SET latest_attempt_origin = 'automatic'
                WHERE source_name = 'rightmove'
                """
            )
        with pytest.raises(asyncpg.CheckViolationError):
            await connection.execute(
                """
                INSERT INTO scraper_sources (
                    source_name,
                    latest_submitted_count
                )
                VALUES ('negative-count', -1)
                """
            )

        delete_test_property_batch_id = await connection.fetchval(
            "INSERT INTO properties_batches DEFAULT VALUES RETURNING id"
        )
        await connection.execute(
            """
            UPDATE scraper_sources
            SET latest_ingestion_run_id = $1
            WHERE source_name = 'rightmove'
            """,
            delete_test_property_batch_id,
        )
        await connection.execute(
            "DELETE FROM properties_batches WHERE id = $1",
            delete_test_property_batch_id,
        )
        after_delete = await connection.fetchrow(
            "SELECT * FROM scraper_sources WHERE source_name = 'rightmove'"
        )
        assert after_delete is not None
        assert after_delete["latest_ingestion_run_id"] is None
        assert after_delete["latest_run_status"] == "failed"
        assert after_delete["latest_completed_at"] == completed_at
        assert after_delete["latest_error"] == "previous safe error"


@pytest.mark.integration
@pytest.mark.anyio
async def test_reconciliation_preserves_history_and_ignores_obsolete_sources(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with isolated_postgres_schema() as connection:
        await apply_expanded_schema(connection)
        previous_completed_at = datetime(2026, 8, 10, 12, 0, tzinfo=UTC)
        active_started_at = datetime(2026, 8, 13, 4, 0, tzinfo=UTC)
        await connection.executemany(
            """
            INSERT INTO scraper_sources (
                source_name,
                current_status,
                current_started_at,
                current_batch_reference,
                current_attempt_origin,
                latest_run_status,
                latest_completed_at,
                latest_error,
                latest_attempt_origin,
                enabled
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
            """,
            [
                (
                    "rightmove",
                    "running",
                    active_started_at,
                    "rightmove-active",
                    "scheduled",
                    "success",
                    previous_completed_at,
                    None,
                    "manual",
                    True,
                ),
                (
                    "disabled-coded",
                    "idle",
                    None,
                    None,
                    None,
                    "success",
                    previous_completed_at,
                    None,
                    "manual",
                    False,
                ),
                (
                    "obsolete-database-only",
                    "running",
                    active_started_at,
                    "obsolete-active",
                    "manual",
                    "success",
                    previous_completed_at,
                    None,
                    "manual",
                    True,
                ),
            ],
        )
        previous_property_batch_id = await connection.fetchval(
            "INSERT INTO properties_batches DEFAULT VALUES RETURNING id"
        )
        await connection.execute(
            """
            UPDATE scraper_sources
            SET
                latest_started_at = $1,
                latest_batch_reference = 'rightmove-previous-success',
                latest_submitted_count = 12,
                latest_inserted_count = 10,
                latest_updated_count = 0,
                latest_unchanged_count = 0,
                latest_rejected_count = 2,
                latest_ingestion_run_id = $2
            WHERE source_name = 'rightmove'
            """,
            previous_completed_at,
            previous_property_batch_id,
        )

        reconciliation_started_at = datetime.now(UTC)
        with caplog.at_level(logging.WARNING, logger="ppr_scraper.database"):
            result = await reconcile_source_status(
                connection,
                ("rightmove", "disabled-coded", "missing-coded"),
            )
        reconciliation_finished_at = datetime.now(UTC)

        rows = {
            row["source_name"]: row
            for row in await connection.fetch(
                "SELECT * FROM scraper_sources ORDER BY source_name"
            )
        }

        assert result.reset_source_count == 2
        assert result.obsolete_source_names == ("obsolete-database-only",)

        rightmove = rows["rightmove"]
        assert rightmove["current_status"] == "idle"
        assert rightmove["enabled"] is True
        assert rightmove["current_started_at"] is None
        assert rightmove["current_batch_reference"] is None
        assert rightmove["current_attempt_origin"] is None
        assert rightmove["latest_run_status"] == "failed"
        assert rightmove["latest_started_at"] == active_started_at
        assert (
            reconciliation_started_at
            <= rightmove["latest_completed_at"]
            <= reconciliation_finished_at
        )
        assert rightmove["latest_batch_reference"] == "rightmove-active"
        assert rightmove["latest_submitted_count"] is None
        assert rightmove["latest_inserted_count"] is None
        assert rightmove["latest_updated_count"] is None
        assert rightmove["latest_unchanged_count"] is None
        assert rightmove["latest_rejected_count"] is None
        assert rightmove["latest_ingestion_run_id"] is None
        assert rightmove["latest_error"] == RESTART_INTERRUPTION_ERROR
        assert rightmove["latest_attempt_origin"] == "scheduled"

        statuses = await read_registered_source_statuses(
            connection,
            ("rightmove",),
        )
        interrupted_attempt = statuses[0].latest_attempt
        assert interrupted_attempt is not None
        assert interrupted_attempt.status == "failed"
        assert interrupted_attempt.started_at == active_started_at
        assert interrupted_attempt.completed_at == rightmove["latest_completed_at"]
        assert interrupted_attempt.batch_reference == "rightmove-active"
        assert interrupted_attempt.submitted_count is None
        assert interrupted_attempt.inserted_count is None
        assert interrupted_attempt.updated_count is None
        assert interrupted_attempt.unchanged_count is None
        assert interrupted_attempt.rejected_count is None
        assert interrupted_attempt.ingestion_run_id is None
        assert interrupted_attempt.error == RESTART_INTERRUPTION_ERROR
        assert interrupted_attempt.origin == "scheduled"

        disabled = rows["disabled-coded"]
        assert disabled["current_status"] == "idle"
        assert disabled["enabled"] is False
        assert disabled["latest_run_status"] == "success"
        assert disabled["latest_completed_at"] == previous_completed_at

        missing = rows["missing-coded"]
        assert missing["current_status"] == "idle"
        assert missing["enabled"] is False
        assert missing["latest_run_status"] is None
        assert missing["latest_completed_at"] is None
        assert missing["latest_error"] is None

        obsolete = rows["obsolete-database-only"]
        assert obsolete["current_status"] == "idle"
        assert obsolete["enabled"] is True
        assert obsolete["current_started_at"] is None
        assert obsolete["current_batch_reference"] is None
        assert obsolete["latest_run_status"] == "failed"
        assert obsolete["latest_started_at"] == active_started_at
        assert obsolete["latest_batch_reference"] == "obsolete-active"
        assert obsolete["latest_error"] == RESTART_INTERRUPTION_ERROR
        assert "obsolete-database-only" in caplog.text


@pytest.mark.integration
@pytest.mark.anyio
async def test_reconciliation_fails_when_required_table_is_missing() -> None:
    async with isolated_postgres_schema() as connection:
        with pytest.raises(asyncpg.UndefinedTableError):
            await reconcile_source_status(connection, ("rightmove",))


@pytest.mark.integration
@pytest.mark.anyio
async def test_reconciliation_fails_before_writes_with_incomplete_migration() -> None:
    async with isolated_postgres_schema() as connection:
        await connection.execute(BASE_MIGRATION_PATH.read_text())
        await connection.execute(
            """
            INSERT INTO scraper_sources (source_name, enabled)
            VALUES ('existing-coded', TRUE)
            """
        )

        with pytest.raises(asyncpg.UndefinedColumnError):
            await reconcile_source_status(
                connection,
                ("existing-coded", "missing-coded"),
            )

        rows = await connection.fetch(
            "SELECT source_name, current_status, enabled FROM scraper_sources"
        )
        assert [dict(row) for row in rows] == [
            {
                "source_name": "existing-coded",
                "current_status": "idle",
                "enabled": True,
            }
        ]


@pytest.mark.integration
@pytest.mark.anyio
async def test_run_all_atomically_reserves_only_eligible_coded_sources() -> None:
    async with isolated_postgres_schema() as connection:
        await apply_expanded_schema(connection)
        completed_at = datetime(2026, 8, 9, 10, 0, tzinfo=UTC)
        await connection.executemany(
            """
            INSERT INTO scraper_sources (
                source_name,
                current_status,
                current_started_at,
                current_batch_reference,
                current_attempt_origin,
                latest_run_status,
                latest_completed_at,
                latest_error,
                latest_attempt_origin,
                enabled
            )
            VALUES (
                $1, $2, $3, $4, $5,
                'failed', $6, 'previous safe error', 'manual', $7
            )
            """,
            [
                ("alpha", "idle", None, None, None, completed_at, True),
                ("bravo", "idle", None, None, None, completed_at, True),
                ("disabled", "idle", None, None, None, completed_at, False),
                (
                    "busy",
                    "running",
                    completed_at,
                    "busy-active",
                    "manual",
                    completed_at,
                    True,
                ),
                ("obsolete", "idle", None, None, None, completed_at, True),
            ],
        )

        result = await reserve_eligible_sources(
            connection,
            ("bravo", "alpha", "disabled", "busy", "missing"),
            "scheduled",
        )

        assert result.reserved_source_names == ("bravo", "alpha")
        assert tuple(run.source_name for run in result.reserved_runs) == (
            "bravo",
            "alpha",
        )
        assert [(item.source_name, item.reason) for item in result.skipped_sources] == [
            ("disabled", "disabled"),
            ("busy", "already_running"),
            ("missing", "missing_status"),
            ("obsolete", "not_registered"),
        ]

        rows = {
            row["source_name"]: row
            for row in await connection.fetch(
                "SELECT * FROM scraper_sources ORDER BY source_name"
            )
        }
        assert rows["alpha"]["current_status"] == "running"
        assert rows["bravo"]["current_status"] == "running"
        assert rows["disabled"]["current_status"] == "idle"
        assert rows["busy"]["current_status"] == "running"
        assert rows["obsolete"]["current_status"] == "idle"
        for source_name in ("alpha", "bravo"):
            reserved_run = next(
                run for run in result.reserved_runs if run.source_name == source_name
            )
            assert rows[source_name]["current_started_at"].tzinfo is not None
            assert rows[source_name]["current_started_at"] == reserved_run.started_at
            assert (
                rows[source_name]["current_batch_reference"]
                == reserved_run.batch_reference
            )
            assert reserved_run.batch_reference.startswith(f"{source_name}-")
            assert reserved_run.origin == "scheduled"
            assert rows[source_name]["current_attempt_origin"] == "scheduled"
            assert rows[source_name]["latest_run_status"] == "failed"
            assert rows[source_name]["latest_completed_at"] == completed_at
            assert rows[source_name]["latest_error"] == "previous safe error"

        assert await claim_source_run(connection, "alpha") is None
        assert await claim_source_run(connection, "bravo") is None


@pytest.mark.integration
@pytest.mark.anyio
async def test_atomic_claim_allows_only_one_nearly_simultaneous_request() -> None:
    database_url = os.environ.get("TEST_DATABASE_URL")
    async with isolated_postgres_schema() as first_connection:
        await apply_expanded_schema(first_connection)
        completed_at = datetime(2026, 8, 9, 10, 0, tzinfo=UTC)
        await first_connection.execute(
            """
            INSERT INTO scraper_sources (
                source_name,
                enabled,
                latest_run_status,
                latest_completed_at,
                latest_error,
                latest_attempt_origin
            )
            VALUES (
                'rightmove', TRUE, 'failed', $1, 'previous safe error', 'manual'
            )
            """,
            completed_at,
        )

        assert database_url is not None
        schema_name = await first_connection.fetchval("SELECT current_schema()")
        second_connection = await asyncpg.connect(database_url)
        await second_connection.execute(f'SET search_path TO "{schema_name}"')
        try:
            claims = await asyncio.gather(
                claim_source_run(first_connection, "rightmove"),
                claim_source_run(second_connection, "rightmove"),
            )
        finally:
            await second_connection.close()

        assert sum(claim is not None for claim in claims) == 1
        winner = next(claim for claim in claims if claim is not None)
        assert winner.source_name == "rightmove"
        assert winner.started_at.tzinfo is not None
        assert winner.batch_reference.startswith("rightmove-")
        assert winner.origin == "manual"
        row = await first_connection.fetchrow(
            "SELECT * FROM scraper_sources WHERE source_name = 'rightmove'"
        )
        assert row is not None
        assert row["current_status"] == "running"
        assert row["enabled"] is True
        assert row["current_started_at"] == winner.started_at
        assert row["current_batch_reference"] == winner.batch_reference
        assert row["current_attempt_origin"] == "manual"
        assert row["latest_run_status"] == "failed"
        assert row["latest_completed_at"] == completed_at
        assert row["latest_error"] == "previous safe error"


@pytest.mark.integration
@pytest.mark.anyio
async def test_status_projection_uses_active_attempt_and_registry_order() -> None:
    async with isolated_postgres_schema() as connection:
        await apply_expanded_schema(connection)
        started_at = datetime(2026, 8, 13, 4, 0, tzinfo=UTC)
        completed_at = datetime(2026, 8, 12, 4, 0, tzinfo=UTC)
        await connection.executemany(
            """
            INSERT INTO scraper_sources (
                source_name,
                current_status,
                current_started_at,
                current_batch_reference,
                current_attempt_origin,
                latest_run_status,
                latest_completed_at,
                latest_batch_reference,
                latest_error,
                latest_attempt_origin,
                enabled
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
            """,
            [
                (
                    "running-coded",
                    "running",
                    started_at,
                    "running-coded-active",
                    "scheduled",
                    "failed",
                    completed_at,
                    "running-coded-old",
                    "old safe error",
                    "manual",
                    True,
                ),
                (
                    "idle-coded",
                    "idle",
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    False,
                ),
                (
                    "database-only",
                    "idle",
                    None,
                    None,
                    None,
                    "failed",
                    completed_at,
                    "database-only-old",
                    "safe error",
                    "manual",
                    True,
                ),
            ],
        )

        statuses = await read_registered_source_statuses(
            connection,
            ("idle-coded", "running-coded"),
        )

        assert tuple(item.source_name for item in statuses) == (
            "idle-coded",
            "running-coded",
        )
        assert statuses[0].enabled is False
        assert statuses[0].latest_attempt is None
        running = statuses[1].latest_attempt
        assert running is not None
        assert running.status == "running"
        assert running.started_at == started_at
        assert running.batch_reference == "running-coded-active"
        assert running.completed_at is None
        assert running.error is None
        assert running.origin == "scheduled"


@pytest.mark.integration
@pytest.mark.anyio
async def test_success_completion_retains_outcome_after_batch_deletion() -> None:
    async with isolated_postgres_schema() as connection:
        await apply_expanded_schema(connection)
        started_at = datetime(2026, 8, 13, 4, 0, tzinfo=UTC)
        completed_at = datetime(2026, 8, 13, 4, 5, tzinfo=UTC)
        property_batch_id = await connection.fetchval(
            "INSERT INTO properties_batches DEFAULT VALUES RETURNING id"
        )
        await connection.execute(
            """
            INSERT INTO scraper_sources (
                source_name,
                current_status,
                current_started_at,
                current_batch_reference,
                current_attempt_origin,
                latest_run_status,
                latest_completed_at,
                latest_error,
                latest_attempt_origin,
                enabled
            )
            VALUES (
                'rightmove',
                'running',
                $1,
                'rightmove-accepted',
                'scheduled',
                'failed',
                $1,
                'previous safe error',
                'manual',
                TRUE
            )
            """,
            started_at,
        )

        await complete_source_success(
            connection,
            "rightmove",
            completed_at,
            submitted_count=12,
            inserted_count=10,
            updated_count=0,
            unchanged_count=0,
            rejected_count=2,
            ingestion_run_id=property_batch_id,
        )

        completed = await connection.fetchrow(
            "SELECT * FROM scraper_sources WHERE source_name = 'rightmove'"
        )
        assert completed is not None
        assert completed["current_status"] == "idle"
        assert completed["current_started_at"] is None
        assert completed["current_batch_reference"] is None
        assert completed["current_attempt_origin"] is None
        assert completed["latest_run_status"] == "success"
        assert completed["latest_started_at"] == started_at
        assert completed["latest_completed_at"] == completed_at
        assert completed["latest_batch_reference"] == "rightmove-accepted"
        assert completed["latest_submitted_count"] == 12
        assert completed["latest_inserted_count"] == 10
        assert completed["latest_updated_count"] == 0
        assert completed["latest_unchanged_count"] == 0
        assert completed["latest_rejected_count"] == 2
        assert completed["latest_ingestion_run_id"] == property_batch_id
        assert completed["latest_error"] is None
        assert completed["latest_attempt_origin"] == "scheduled"

        await connection.execute(
            "DELETE FROM properties_batches WHERE id = $1",
            property_batch_id,
        )

        after_delete = await connection.fetchrow(
            "SELECT * FROM scraper_sources WHERE source_name = 'rightmove'"
        )
        assert after_delete is not None
        assert after_delete["latest_ingestion_run_id"] is None
        assert after_delete["latest_run_status"] == "success"
        assert after_delete["latest_started_at"] == started_at
        assert after_delete["latest_completed_at"] == completed_at
        assert after_delete["latest_batch_reference"] == "rightmove-accepted"
        assert after_delete["latest_submitted_count"] == 12
        assert after_delete["latest_inserted_count"] == 10
        assert after_delete["latest_rejected_count"] == 2


@pytest.mark.integration
@pytest.mark.anyio
async def test_failure_completion_replaces_success_and_allows_a_new_claim() -> None:
    async with isolated_postgres_schema() as connection:
        await apply_expanded_schema(connection)
        previous_started_at = datetime(2026, 8, 12, 4, 0, tzinfo=UTC)
        current_started_at = datetime(2026, 8, 13, 4, 0, tzinfo=UTC)
        completed_at = datetime(2026, 8, 13, 4, 5, tzinfo=UTC)
        property_batch_id = await connection.fetchval(
            "INSERT INTO properties_batches DEFAULT VALUES RETURNING id"
        )
        await connection.execute(
            """
            INSERT INTO scraper_sources (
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
                latest_rejected_count,
                latest_ingestion_run_id,
                latest_error,
                latest_attempt_origin,
                enabled
            )
            VALUES (
                'rightmove',
                'running',
                $1,
                'rightmove-failed-attempt',
                'scheduled',
                'success',
                $2,
                $2,
                'rightmove-previous-success',
                12,
                10,
                2,
                $3,
                NULL,
                'manual',
                TRUE
            )
            """,
            current_started_at,
            previous_started_at,
            property_batch_id,
        )

        await complete_source_failure(
            connection,
            "rightmove",
            completed_at,
            "PPR ingestion request failed",
        )

        row = await connection.fetchrow(
            "SELECT * FROM scraper_sources WHERE source_name = 'rightmove'"
        )
        assert row is not None
        assert row["current_status"] == "idle"
        assert row["current_started_at"] is None
        assert row["current_batch_reference"] is None
        assert row["current_attempt_origin"] is None
        assert row["latest_run_status"] == "failed"
        assert row["latest_started_at"] == current_started_at
        assert row["latest_completed_at"] == completed_at
        assert row["latest_batch_reference"] == "rightmove-failed-attempt"
        assert row["latest_submitted_count"] is None
        assert row["latest_inserted_count"] is None
        assert row["latest_rejected_count"] is None
        assert row["latest_ingestion_run_id"] is None
        assert row["latest_error"] == "PPR ingestion request failed"
        assert row["latest_attempt_origin"] == "scheduled"

        statuses = await read_registered_source_statuses(connection, ("rightmove",))
        failed_attempt = statuses[0].latest_attempt
        assert failed_attempt is not None
        assert failed_attempt.status == "failed"
        assert failed_attempt.started_at == current_started_at
        assert failed_attempt.completed_at == completed_at
        assert failed_attempt.batch_reference == "rightmove-failed-attempt"
        assert failed_attempt.submitted_count is None
        assert failed_attempt.inserted_count is None
        assert failed_attempt.rejected_count is None
        assert failed_attempt.ingestion_run_id is None
        assert failed_attempt.error == "PPR ingestion request failed"
        assert failed_attempt.origin == "scheduled"

        next_claim = await claim_source_run(connection, "rightmove")
        assert next_claim is not None
        assert next_claim.batch_reference.startswith("rightmove-")
