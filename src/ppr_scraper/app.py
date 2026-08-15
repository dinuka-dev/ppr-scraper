import asyncio
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol

from fastapi import FastAPI

from ppr_scraper.config import Settings
from ppr_scraper.database import (
    AttemptOrigin,
    DailyScheduleRecord,
    PostgresSourceStatusDatabase,
    ScheduledOccurrenceRecord,
    SourceReservationResult,
    SourceRunClaim,
    SourceStatusRecord,
)
from ppr_scraper.ingestion import HttpPprIngestionClient, PprIngestionClient
from ppr_scraper.routers import health, rightmove, run_all, schedule, scrapers
from ppr_scraper.scheduling import (
    DailyScheduleCheck,
    SchedulerWait,
    check_daily_schedule_once,
    run_daily_scheduler,
    wait_for_scheduler_stop,
)
from ppr_scraper.sources import SOURCE_REGISTRY, RegisteredSource


class DatabaseLifecycle(Protocol):
    """Database startup boundary replaceable by isolated tests."""

    async def start(self, registered_source_names: tuple[str, ...]) -> None: ...

    async def close(self) -> None: ...

    async def get_source_current_status(self, source_name: str) -> str: ...

    async def list_source_statuses(
        self,
        registered_source_names: tuple[str, ...],
    ) -> tuple[SourceStatusRecord, ...]: ...

    async def get_daily_schedule(self) -> DailyScheduleRecord: ...

    async def update_daily_schedule(
        self,
        *,
        enabled: bool,
        daily_time: str,
        next_run_at: datetime | None,
        updated_at: datetime,
    ) -> DailyScheduleRecord: ...

    async def claim_due_daily_occurrence(
        self,
        *,
        expected_run_at: datetime,
        next_run_at: datetime,
        checked_at: datetime,
    ) -> bool: ...

    async def record_scheduled_occurrence(
        self,
        occurrence: ScheduledOccurrenceRecord,
    ) -> DailyScheduleRecord: ...

    async def claim_source_run(
        self,
        source_name: str,
    ) -> SourceRunClaim | None: ...

    async def reserve_eligible_sources(
        self,
        registered_source_names: tuple[str, ...],
        attempt_origin: AttemptOrigin = "manual",
    ) -> SourceReservationResult: ...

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


@dataclass(frozen=True, slots=True)
class ApplicationDependencies:
    """Application-owned dependencies, replaceable at the service boundary."""

    settings: Settings
    sources: Mapping[str, RegisteredSource] = field(
        default_factory=lambda: SOURCE_REGISTRY
    )
    database: DatabaseLifecycle | None = None
    ingestion_client: PprIngestionClient | None = None
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    schedule_check: DailyScheduleCheck = check_daily_schedule_once
    scheduler_wait: SchedulerWait = wait_for_scheduler_stop


def build_dependencies() -> ApplicationDependencies:
    """Build production dependencies from the process environment."""
    settings = Settings()
    return ApplicationDependencies(
        settings=settings,
        database=PostgresSourceStatusDatabase(str(settings.database_url)),
        ingestion_client=HttpPprIngestionClient(
            endpoint_url=str(settings.ppr_ingestion_url),
            token=settings.ppr_ingestion_token,
        ),
    )


def create_app(*, dependencies: ApplicationDependencies | None = None) -> FastAPI:
    """Create the API with production or caller-controlled dependencies."""
    resolved_dependencies = dependencies or build_dependencies()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        database = resolved_dependencies.database
        ingestion_client = resolved_dependencies.ingestion_client
        scheduler_stop: asyncio.Event | None = None
        scheduler_task: asyncio.Task[None] | None = None
        if database is not None:
            await database.start(tuple(resolved_dependencies.sources))
        if database is not None and ingestion_client is not None:
            scheduler_stop = asyncio.Event()

            async def check_schedule(schedule_execution):
                return await resolved_dependencies.schedule_check(
                    checked_at=resolved_dependencies.now(),
                    sources=resolved_dependencies.sources,
                    database=database,
                    ingestion_client=ingestion_client,
                    schedule_execution=schedule_execution,
                )

            scheduler_task = asyncio.create_task(
                run_daily_scheduler(
                    check_schedule=check_schedule,
                    stop_requested=scheduler_stop,
                    wait_for_stop=resolved_dependencies.scheduler_wait,
                ),
                name="daily-scraper-scheduler",
            )
        try:
            yield
        finally:
            try:
                if scheduler_stop is not None and scheduler_task is not None:
                    scheduler_stop.set()
                    await scheduler_task
            finally:
                try:
                    if ingestion_client is not None:
                        await ingestion_client.close()
                finally:
                    if database is not None:
                        await database.close()

    app = FastAPI(
        title="PPR Scraper",
        version="0.1.0",
        description="Internal boundary for PPR property-source integrations.",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.dependencies = resolved_dependencies
    app.include_router(health.router)
    # Keep the exact Rightmove compatibility route ahead of the generic source
    # route. Both delegate to the same claim-and-schedule operation.
    app.include_router(rightmove.router)
    app.include_router(scrapers.router)
    app.include_router(run_all.router)
    app.include_router(schedule.router)
    return app
