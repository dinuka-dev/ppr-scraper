import asyncio
from dataclasses import dataclass, field
from threading import Event

import pytest
from fastapi.testclient import TestClient

from ppr_scraper.app import ApplicationDependencies, create_app
from ppr_scraper.config import Settings


def controlled_dependencies() -> ApplicationDependencies:
    return ApplicationDependencies(
        settings=Settings(
            database_url="postgresql://test:test@database.invalid:5432/ppr",
            scraper_api_token="inbound-test-token",
            ppr_ingestion_url="https://ppr.invalid/v1/property-batches",
            ppr_ingestion_token="outbound-test-token",
        )
    )


def test_create_app_uses_caller_controlled_dependencies() -> None:
    dependencies = controlled_dependencies()

    app = create_app(dependencies=dependencies)

    assert app.state.dependencies is dependencies


def test_health_is_public_and_reports_process_liveness() -> None:
    app = create_app(dependencies=controlled_dependencies())

    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert "www-authenticate" not in response.headers


def test_framework_documentation_endpoints_are_not_exposed() -> None:
    app = create_app(dependencies=controlled_dependencies())

    with TestClient(app) as client:
        assert client.get("/docs").status_code == 404
        assert client.get("/redoc").status_code == 404
        assert client.get("/openapi.json").status_code == 404


def test_health_does_not_access_application_dependencies() -> None:
    app = create_app(dependencies=controlled_dependencies())
    app.state.dependencies = DependenciesThatMustNotBeAccessed()

    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200


def test_lifespan_reconciles_registered_sources_and_closes_database() -> None:
    database = RecordingDatabase()
    dependencies = controlled_dependencies()
    dependencies = ApplicationDependencies(
        settings=dependencies.settings,
        sources=dependencies.sources,
        database=database,
    )
    app = create_app(dependencies=dependencies)

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert database.started_with == [
            ("rightmove", "lsh", "allsop", "savills", "vailwilliams")
        ]
        assert database.close_count == 0

    assert database.close_count == 1


def test_database_failure_refuses_application_startup() -> None:
    database = RecordingDatabase(start_error=RuntimeError("database unavailable"))
    dependencies = controlled_dependencies()
    app = create_app(
        dependencies=ApplicationDependencies(
            settings=dependencies.settings,
            sources=dependencies.sources,
            database=database,
        )
    )

    with pytest.raises(RuntimeError, match="database unavailable"), TestClient(app):
        pass

    assert database.close_count == 0


def test_lifespan_starts_and_stops_scheduler_around_database_lifecycle() -> None:
    events: list[str] = []
    scheduler_checked = Event()
    database = RecordingDatabase(events=events)
    ingestion_client = RecordingIngestionClient(events)
    dependencies = controlled_dependencies()

    async def schedule_check(
        *,
        checked_at,
        sources,
        database,
        ingestion_client,
        schedule_execution,
    ) -> None:
        del checked_at, sources, database, ingestion_client

        async def source_execution() -> None:
            events.append("source_execution_started")
            try:
                await asyncio.Event().wait()
            finally:
                events.append("source_execution_stopped")

        events.append("scheduler_checked")
        schedule_execution(source_execution)
        scheduler_checked.set()

    app = create_app(
        dependencies=ApplicationDependencies(
            settings=dependencies.settings,
            sources=dependencies.sources,
            database=database,
            ingestion_client=ingestion_client,
            schedule_check=schedule_check,
        )
    )

    with TestClient(app) as client:
        assert scheduler_checked.wait(timeout=1)
        assert client.get("/health").status_code == 200
        assert events[0:2] == ["database_started", "scheduler_checked"]
        assert "database_closed" not in events

    assert events.index("source_execution_stopped") < events.index("ingestion_closed")
    assert events.index("ingestion_closed") < events.index("database_closed")


class DependenciesThatMustNotBeAccessed:
    def __getattribute__(self, name: str) -> object:
        raise AssertionError(f"health accessed application dependency {name!r}")


@dataclass
class RecordingDatabase:
    start_error: Exception | None = None
    started_with: list[tuple[str, ...]] = field(default_factory=list)
    close_count: int = 0
    events: list[str] | None = None

    async def start(self, registered_source_names: tuple[str, ...]) -> None:
        self.started_with.append(registered_source_names)
        if self.events is not None:
            self.events.append("database_started")
        if self.start_error is not None:
            raise self.start_error

    async def close(self) -> None:
        self.close_count += 1
        if self.events is not None:
            self.events.append("database_closed")


@dataclass
class RecordingIngestionClient:
    events: list[str]

    async def submit_batch(self, batch: object) -> None:
        raise AssertionError(f"Unexpected ingestion submission: {batch!r}")

    async def close(self) -> None:
        self.events.append("ingestion_closed")
