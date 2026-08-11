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
    PostgresSourceStatusDatabase,
    claim_source_run,
    reconcile_source_status,
    reserve_eligible_sources,
)

MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations"
    / "001_create_scraper_sources.sql"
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


@pytest.mark.integration
@pytest.mark.anyio
async def test_migration_enforces_source_status_contract() -> None:
    async with isolated_postgres_schema() as connection:
        await connection.execute(MIGRATION_PATH.read_text())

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
            "last_run_status",
            "last_run",
            "error",
            "enabled",
        }
        assert columns["last_run"]["data_type"] == "timestamp with time zone"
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

        await connection.execute(
            "INSERT INTO scraper_sources (source_name) VALUES ('rightmove')"
        )
        row = await connection.fetchrow(
            "SELECT * FROM scraper_sources WHERE source_name = 'rightmove'"
        )
        assert row is not None
        assert row["current_status"] == "idle"
        assert row["last_run_status"] is None
        assert row["last_run"] is None
        assert row["error"] is None
        assert row["enabled"] is False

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
            UPDATE scraper_sources
            SET last_run_status = 'success', last_run = $1
            WHERE source_name = 'rightmove'
            """,
            completed_at,
        )
        persisted_time = await connection.fetchval(
            "SELECT last_run FROM scraper_sources WHERE source_name = 'rightmove'"
        )
        assert persisted_time.tzinfo is not None
        assert persisted_time == completed_at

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
                INSERT INTO scraper_sources (source_name, last_run_status)
                VALUES ('bad-last-status', 'unknown')
                """
            )


@pytest.mark.integration
@pytest.mark.anyio
async def test_reconciliation_preserves_history_and_ignores_obsolete_sources(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with isolated_postgres_schema() as connection:
        await connection.execute(MIGRATION_PATH.read_text())
        completed_at = datetime(2026, 8, 10, 12, 0, tzinfo=UTC)
        await connection.executemany(
            """
            INSERT INTO scraper_sources (
                source_name,
                current_status,
                last_run_status,
                last_run,
                error,
                enabled
            )
            VALUES ($1, $2, $3, $4, $5, $6)
            """,
            [
                (
                    "rightmove",
                    "running",
                    "failed",
                    completed_at,
                    "previous safe error",
                    True,
                ),
                (
                    "disabled-coded",
                    "idle",
                    "success",
                    completed_at,
                    None,
                    False,
                ),
                (
                    "obsolete-database-only",
                    "running",
                    "success",
                    completed_at,
                    None,
                    True,
                ),
            ],
        )

        with caplog.at_level(logging.WARNING, logger="ppr_scraper.database"):
            result = await reconcile_source_status(
                connection,
                ("rightmove", "disabled-coded", "missing-coded"),
            )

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
        assert rightmove["last_run_status"] == "failed"
        assert rightmove["last_run"] == completed_at
        assert rightmove["error"] == "previous safe error"

        disabled = rows["disabled-coded"]
        assert disabled["current_status"] == "idle"
        assert disabled["enabled"] is False
        assert disabled["last_run_status"] == "success"
        assert disabled["last_run"] == completed_at

        missing = rows["missing-coded"]
        assert missing["current_status"] == "idle"
        assert missing["enabled"] is False
        assert missing["last_run_status"] is None
        assert missing["last_run"] is None
        assert missing["error"] is None

        obsolete = rows["obsolete-database-only"]
        assert obsolete["current_status"] == "idle"
        assert obsolete["enabled"] is True
        assert obsolete["last_run_status"] == "success"
        assert "obsolete-database-only" in caplog.text


@pytest.mark.integration
@pytest.mark.anyio
async def test_reconciliation_fails_when_required_table_is_missing() -> None:
    async with isolated_postgres_schema() as connection:
        with pytest.raises(asyncpg.UndefinedTableError):
            await reconcile_source_status(connection, ("rightmove",))


@pytest.mark.integration
@pytest.mark.anyio
async def test_run_all_atomically_reserves_only_eligible_coded_sources() -> None:
    async with isolated_postgres_schema() as connection:
        await connection.execute(MIGRATION_PATH.read_text())
        completed_at = datetime(2026, 8, 9, 10, 0, tzinfo=UTC)
        await connection.executemany(
            """
            INSERT INTO scraper_sources (
                source_name,
                current_status,
                last_run_status,
                last_run,
                error,
                enabled
            )
            VALUES ($1, $2, 'failed', $3, 'previous safe error', $4)
            """,
            [
                ("alpha", "idle", completed_at, True),
                ("bravo", "idle", completed_at, True),
                ("disabled", "idle", completed_at, False),
                ("busy", "running", completed_at, True),
                ("obsolete", "idle", completed_at, True),
            ],
        )

        result = await reserve_eligible_sources(
            connection,
            ("bravo", "alpha", "disabled", "busy", "missing"),
        )

        assert result.reserved_source_names == ("bravo", "alpha")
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
            assert rows[source_name]["last_run_status"] == "failed"
            assert rows[source_name]["last_run"] == completed_at
            assert rows[source_name]["error"] == "previous safe error"

        assert await claim_source_run(connection, "alpha") is False
        assert await claim_source_run(connection, "bravo") is False


@pytest.mark.integration
@pytest.mark.anyio
async def test_atomic_claim_allows_only_one_nearly_simultaneous_request() -> None:
    database_url = os.environ.get("TEST_DATABASE_URL")
    async with isolated_postgres_schema() as first_connection:
        await first_connection.execute(MIGRATION_PATH.read_text())
        completed_at = datetime(2026, 8, 9, 10, 0, tzinfo=UTC)
        await first_connection.execute(
            """
            INSERT INTO scraper_sources (
                source_name,
                enabled,
                last_run_status,
                last_run,
                error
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

        assert sorted(claims) == [False, True]
        row = await first_connection.fetchrow(
            "SELECT * FROM scraper_sources WHERE source_name = 'rightmove'"
        )
        assert row is not None
        assert row["current_status"] == "running"
        assert row["enabled"] is True
        assert row["last_run_status"] == "failed"
        assert row["last_run"] == completed_at
        assert row["error"] == "previous safe error"
