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
    claim_source_run,
    complete_source_failure,
    complete_source_success,
    read_registered_source_statuses,
    reconcile_source_status,
    reserve_eligible_sources,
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
            "latest_run_status",
            "latest_started_at",
            "latest_completed_at",
            "latest_batch_reference",
            "latest_submitted_count",
            "latest_imported_count",
            "latest_rejected_count",
            "latest_property_batch_id",
            "latest_error",
            "enabled",
        }
        assert columns["current_started_at"]["data_type"] == (
            "timestamp with time zone"
        )
        assert columns["latest_completed_at"]["data_type"] == (
            "timestamp with time zone"
        )
        assert columns["latest_property_batch_id"]["data_type"] == "bigint"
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
        assert row["enabled"] is True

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
                INSERT INTO scraper_sources (
                    source_name,
                    latest_submitted_count
                )
                VALUES ('negative-count', -1)
                """
            )

        property_batch_id = await connection.fetchval(
            "INSERT INTO properties_batches DEFAULT VALUES RETURNING id"
        )
        await connection.execute(
            """
            UPDATE scraper_sources
            SET latest_property_batch_id = $1
            WHERE source_name = 'rightmove'
            """,
            property_batch_id,
        )
        await connection.execute(
            "DELETE FROM properties_batches WHERE id = $1", property_batch_id
        )
        after_delete = await connection.fetchrow(
            "SELECT * FROM scraper_sources WHERE source_name = 'rightmove'"
        )
        assert after_delete is not None
        assert after_delete["latest_property_batch_id"] is None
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
                latest_run_status,
                latest_completed_at,
                latest_error,
                enabled
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            """,
            [
                (
                    "rightmove",
                    "running",
                    active_started_at,
                    "rightmove-active",
                    "success",
                    previous_completed_at,
                    None,
                    True,
                ),
                (
                    "disabled-coded",
                    "idle",
                    None,
                    None,
                    "success",
                    previous_completed_at,
                    None,
                    False,
                ),
                (
                    "obsolete-database-only",
                    "running",
                    active_started_at,
                    "obsolete-active",
                    "success",
                    previous_completed_at,
                    None,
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
                latest_imported_count = 10,
                latest_rejected_count = 2,
                latest_property_batch_id = $2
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
        assert rightmove["latest_run_status"] == "failed"
        assert rightmove["latest_started_at"] == active_started_at
        assert (
            reconciliation_started_at
            <= rightmove["latest_completed_at"]
            <= reconciliation_finished_at
        )
        assert rightmove["latest_batch_reference"] == "rightmove-active"
        assert rightmove["latest_submitted_count"] is None
        assert rightmove["latest_imported_count"] is None
        assert rightmove["latest_rejected_count"] is None
        assert rightmove["latest_property_batch_id"] is None
        assert rightmove["latest_error"] == RESTART_INTERRUPTION_ERROR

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
        assert interrupted_attempt.imported_count is None
        assert interrupted_attempt.rejected_count is None
        assert interrupted_attempt.property_batch_id is None
        assert interrupted_attempt.error == RESTART_INTERRUPTION_ERROR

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
                latest_run_status,
                latest_completed_at,
                latest_error,
                enabled
            )
            VALUES ($1, $2, $3, $4, 'failed', $5, 'previous safe error', $6)
            """,
            [
                ("alpha", "idle", None, None, completed_at, True),
                ("bravo", "idle", None, None, completed_at, True),
                ("disabled", "idle", None, None, completed_at, False),
                ("busy", "running", completed_at, "busy-active", completed_at, True),
                ("obsolete", "idle", None, None, completed_at, True),
            ],
        )

        result = await reserve_eligible_sources(
            connection,
            ("bravo", "alpha", "disabled", "busy", "missing"),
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
                latest_error
            )
            VALUES ('rightmove', TRUE, 'failed', $1, 'previous safe error')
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
        row = await first_connection.fetchrow(
            "SELECT * FROM scraper_sources WHERE source_name = 'rightmove'"
        )
        assert row is not None
        assert row["current_status"] == "running"
        assert row["enabled"] is True
        assert row["current_started_at"] == winner.started_at
        assert row["current_batch_reference"] == winner.batch_reference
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
                latest_run_status,
                latest_completed_at,
                latest_batch_reference,
                latest_error,
                enabled
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
            """,
            [
                (
                    "running-coded",
                    "running",
                    started_at,
                    "running-coded-active",
                    "failed",
                    completed_at,
                    "running-coded-old",
                    "old safe error",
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
                    False,
                ),
                (
                    "database-only",
                    "idle",
                    None,
                    None,
                    "failed",
                    completed_at,
                    "database-only-old",
                    "safe error",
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
                latest_run_status,
                latest_completed_at,
                latest_error,
                enabled
            )
            VALUES (
                'rightmove',
                'running',
                $1,
                'rightmove-accepted',
                'failed',
                $1,
                'previous safe error',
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
            imported_count=10,
            rejected_count=2,
            property_batch_id=property_batch_id,
        )

        completed = await connection.fetchrow(
            "SELECT * FROM scraper_sources WHERE source_name = 'rightmove'"
        )
        assert completed is not None
        assert completed["current_status"] == "idle"
        assert completed["current_started_at"] is None
        assert completed["current_batch_reference"] is None
        assert completed["latest_run_status"] == "success"
        assert completed["latest_started_at"] == started_at
        assert completed["latest_completed_at"] == completed_at
        assert completed["latest_batch_reference"] == "rightmove-accepted"
        assert completed["latest_submitted_count"] == 12
        assert completed["latest_imported_count"] == 10
        assert completed["latest_rejected_count"] == 2
        assert completed["latest_property_batch_id"] == property_batch_id
        assert completed["latest_error"] is None

        await connection.execute(
            "DELETE FROM properties_batches WHERE id = $1",
            property_batch_id,
        )

        after_delete = await connection.fetchrow(
            "SELECT * FROM scraper_sources WHERE source_name = 'rightmove'"
        )
        assert after_delete is not None
        assert after_delete["latest_property_batch_id"] is None
        assert after_delete["latest_run_status"] == "success"
        assert after_delete["latest_started_at"] == started_at
        assert after_delete["latest_completed_at"] == completed_at
        assert after_delete["latest_batch_reference"] == "rightmove-accepted"
        assert after_delete["latest_submitted_count"] == 12
        assert after_delete["latest_imported_count"] == 10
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
            )
            VALUES (
                'rightmove',
                'running',
                $1,
                'rightmove-failed-attempt',
                'success',
                $2,
                $2,
                'rightmove-previous-success',
                12,
                10,
                2,
                $3,
                NULL,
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
        assert row["latest_run_status"] == "failed"
        assert row["latest_started_at"] == current_started_at
        assert row["latest_completed_at"] == completed_at
        assert row["latest_batch_reference"] == "rightmove-failed-attempt"
        assert row["latest_submitted_count"] is None
        assert row["latest_imported_count"] is None
        assert row["latest_rejected_count"] is None
        assert row["latest_property_batch_id"] is None
        assert row["latest_error"] == "PPR ingestion request failed"

        statuses = await read_registered_source_statuses(connection, ("rightmove",))
        failed_attempt = statuses[0].latest_attempt
        assert failed_attempt is not None
        assert failed_attempt.status == "failed"
        assert failed_attempt.started_at == current_started_at
        assert failed_attempt.completed_at == completed_at
        assert failed_attempt.batch_reference == "rightmove-failed-attempt"
        assert failed_attempt.submitted_count is None
        assert failed_attempt.imported_count is None
        assert failed_attempt.rejected_count is None
        assert failed_attempt.property_batch_id is None
        assert failed_attempt.error == "PPR ingestion request failed"

        next_claim = await claim_source_run(connection, "rightmove")
        assert next_claim is not None
        assert next_claim.batch_reference.startswith("rightmove-")
