from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from fastapi import FastAPI

from ppr_scraper.config import Settings
from ppr_scraper.database import (
    PostgresSourceStatusDatabase,
    SourceReservationResult,
    SourceRunClaim,
    SourceStatusRecord,
)
from ppr_scraper.ingestion import HttpPprIngestionClient, PprIngestionClient
from ppr_scraper.routers import health, rightmove, run_all, scrapers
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

    async def claim_source_run(
        self,
        source_name: str,
    ) -> SourceRunClaim | None: ...

    async def reserve_eligible_sources(
        self,
        registered_source_names: tuple[str, ...],
    ) -> SourceReservationResult: ...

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


@dataclass(frozen=True, slots=True)
class ApplicationDependencies:
    """Application-owned dependencies, replaceable at the service boundary."""

    settings: Settings
    sources: Mapping[str, RegisteredSource] = field(
        default_factory=lambda: SOURCE_REGISTRY
    )
    database: DatabaseLifecycle | None = None
    ingestion_client: PprIngestionClient | None = None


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
        if database is not None:
            await database.start(tuple(resolved_dependencies.sources))
        try:
            yield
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
    return app
