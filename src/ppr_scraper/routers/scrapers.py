"""Authenticated current/latest status for coded scraper sources."""

import logging
from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from pydantic import AwareDatetime, BaseModel, ConfigDict

from ppr_scraper.auth import require_scraper_api_token
from ppr_scraper.contracts import CanonicalListing
from ppr_scraper.database import SourceRunClaim
from ppr_scraper.orchestration import run_claimed_source
from ppr_scraper.sources.errors import (
    SourceListingNotFoundError,
    SourceNotIntegratedError,
    SourceUpstreamError,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["scrapers"])


class LatestAttempt(BaseModel):
    """One active or latest completed source attempt."""

    model_config = ConfigDict(frozen=True)

    status: Literal["running", "success", "failed"]
    origin: Literal["manual", "scheduled"]
    started_at: AwareDatetime | None
    completed_at: AwareDatetime | None
    batch_reference: str | None
    submitted_count: int | None
    inserted_count: int | None
    updated_count: int | None
    unchanged_count: int | None
    rejected_count: int | None
    ingestion_run_id: int | None
    error: str | None


class ScraperSourceStatus(BaseModel):
    """Dashboard-safe status for one source in the coded registry."""

    model_config = ConfigDict(frozen=True)

    source: str
    name: str
    enabled: bool
    latest_attempt: LatestAttempt | None


class AcceptedSourceRun(BaseModel):
    """Correlation details for an accepted in-process source run."""

    model_config = ConfigDict(frozen=True)

    source: str
    started_at: AwareDatetime
    batch_reference: str


@router.get(
    "/scrapers",
    response_model=list[ScraperSourceStatus],
    dependencies=[Depends(require_scraper_api_token)],
)
async def list_scrapers(request: Request) -> list[ScraperSourceStatus]:
    """List coded sources in deterministic registry order."""
    dependencies = request.app.state.dependencies
    database = dependencies.database
    if database is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Scraper source status is unavailable",
        )

    source_names = tuple(dependencies.sources)
    try:
        source_statuses = await database.list_source_statuses(source_names)
    except Exception:
        logger.exception("Could not list scraper source status")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Scraper source status is unavailable",
        ) from None

    statuses_by_name = {item.source_name: item for item in source_statuses}
    if any(source_name not in statuses_by_name for source_name in source_names):
        logger.error("Database omitted status for a coded scraper source")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Scraper source status is unavailable",
        )
    return [
        ScraperSourceStatus(
            source=source_name,
            name=source.name or _humanize_source_name(source_name),
            enabled=status_record.enabled,
            latest_attempt=(
                LatestAttempt.model_validate(
                    status_record.latest_attempt,
                    from_attributes=True,
                )
                if status_record.latest_attempt is not None
                else None
            ),
        )
        for source_name, source in dependencies.sources.items()
        if (status_record := statuses_by_name.get(source_name)) is not None
    ]


@router.get(
    "/scrapers/{source_name}/listings/{listing_id}",
    response_model=CanonicalListing,
    dependencies=[Depends(require_scraper_api_token)],
)
async def fetch_listing(
    source_name: str,
    listing_id: str,
    request: Request,
) -> CanonicalListing:
    """Fetch one canonical listing without importing or changing run status."""
    return await fetch_source_listing(
        source_name=source_name,
        listing_id=listing_id,
        request=request,
    )


async def fetch_source_listing(
    *,
    source_name: str,
    listing_id: str,
    request: Request,
) -> CanonicalListing:
    """Share listing-inspection behavior across every registered source."""
    dependencies = request.app.state.dependencies
    source = dependencies.sources.get(source_name)
    if source is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Scraper source not found",
        )

    source_label = source.name or _humanize_source_name(source_name)
    database = dependencies.database
    if database is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Scraper source status is unavailable",
        )

    try:
        current_status = await database.get_source_current_status(source_name)
    except Exception:
        logger.exception("Could not read source status [source=%s]", source_name)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Scraper source status is unavailable",
        ) from None

    if current_status == "running":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{source_label} has a full run reserved or in progress",
        )

    try:
        return await source.fetch_listing(listing_id)
    except SourceListingNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"{source_label} listing not found",
        ) from None
    except SourceUpstreamError:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"{source_label} could not be accessed or interpreted",
        ) from None
    except SourceNotIntegratedError:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail=f"The {source_label} scraper is not integrated",
        ) from None


@router.post(
    "/scrapers/{source_name}/run",
    response_model=AcceptedSourceRun,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_scraper_api_token)],
)
async def run_scraper(
    source_name: str,
    background_tasks: BackgroundTasks,
    request: Request,
) -> AcceptedSourceRun:
    """Start one known coded source with its existing fixed configuration."""
    return await claim_and_schedule_source(
        source_name=source_name,
        background_tasks=background_tasks,
        request=request,
    )


async def claim_and_schedule_source(
    *,
    source_name: str,
    background_tasks: BackgroundTasks,
    request: Request,
) -> AcceptedSourceRun:
    """Share authoritative claim and scheduling behavior with compatibility routes."""
    dependencies = request.app.state.dependencies
    source = dependencies.sources.get(source_name)
    if source is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Scraper source not found",
        )

    database = dependencies.database
    ingestion_client = dependencies.ingestion_client
    if database is None or ingestion_client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Scraper run dependencies are unavailable",
        )

    try:
        claimed = await database.claim_source_run(source_name)
    except Exception:
        logger.exception("Could not claim scraper source run [source=%s]", source_name)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Scraper source status is unavailable",
        ) from None

    if not claimed:
        source_label = source.name or _humanize_source_name(source_name)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{source_label} is disabled or already running",
        )

    # A boolean result is retained as a narrow compatibility seam for older
    # injected test databases. Production claims always return persisted data.
    claim = (
        claimed
        if isinstance(claimed, SourceRunClaim)
        else SourceRunClaim(
            source_name=source_name,
            started_at=datetime.now(UTC),
            batch_reference=f"{source_name}-{uuid4()}",
        )
    )
    logger.info(
        "Source run claimed [batch_reference=%s source=%s]",
        claim.batch_reference,
        source_name,
    )
    background_tasks.add_task(
        run_claimed_source,
        source=source,
        database=database,
        ingestion_client=ingestion_client,
        batch_reference=claim.batch_reference,
    )
    return AcceptedSourceRun(
        source=source_name,
        started_at=claim.started_at,
        batch_reference=claim.batch_reference,
    )


def _humanize_source_name(source_name: str) -> str:
    """Provide a stable fallback for injected sources without an explicit name."""
    return source_name.replace("-", " ").replace("_", " ").title()
