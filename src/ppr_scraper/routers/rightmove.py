"""Authenticated Rightmove run and fetch-only listing operations."""

import logging
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict

from ppr_scraper.auth import require_scraper_api_token
from ppr_scraper.contracts import CanonicalListing
from ppr_scraper.orchestration import run_claimed_source
from ppr_scraper.sources.errors import (
    SourceListingNotFoundError,
    SourceNotIntegratedError,
    SourceUpstreamError,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/v1/scrapers/rightmove",
    tags=["rightmove"],
)


class AcceptedSourceRun(BaseModel):
    """Correlation details for an accepted in-process source run."""

    model_config = ConfigDict(frozen=True)

    source: str
    batch_reference: str


@router.post(
    "/run",
    response_model=AcceptedSourceRun,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_scraper_api_token)],
)
async def run_rightmove(
    background_tasks: BackgroundTasks,
    request: Request,
) -> AcceptedSourceRun:
    """Atomically claim Rightmove and schedule one complete source run."""
    dependencies = request.app.state.dependencies
    database = dependencies.database
    ingestion_client = dependencies.ingestion_client
    if database is None or ingestion_client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Scraper run dependencies are unavailable",
        )

    try:
        claimed = await database.claim_source_run("rightmove")
    except Exception:
        logger.exception("Could not claim Rightmove source run")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Scraper source status is unavailable",
        ) from None

    if not claimed:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Rightmove is disabled or already running",
        )

    batch_reference = f"rightmove-{uuid4()}"
    logger.info(
        "Source run claimed [batch_reference=%s source=rightmove]",
        batch_reference,
    )
    background_tasks.add_task(
        run_claimed_source,
        source=dependencies.sources["rightmove"],
        database=database,
        ingestion_client=ingestion_client,
        batch_reference=batch_reference,
    )
    return AcceptedSourceRun(
        source="rightmove",
        batch_reference=batch_reference,
    )


@router.get(
    "/listings/{listing_id}",
    response_model=CanonicalListing,
    dependencies=[Depends(require_scraper_api_token)],
)
async def fetch_listing(listing_id: str, request: Request) -> CanonicalListing:
    """Fetch one canonical listing without importing or changing run status."""
    dependencies = request.app.state.dependencies
    database = dependencies.database
    if database is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Scraper source status is unavailable",
        )

    try:
        current_status = await database.get_source_current_status("rightmove")
    except Exception:
        logger.exception("Could not read Rightmove source status")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Scraper source status is unavailable",
        ) from None

    if current_status == "running":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Rightmove has a full run reserved or in progress",
        )

    source = dependencies.sources["rightmove"]
    try:
        return await source.fetch_listing(listing_id)
    except SourceListingNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Rightmove listing not found",
        ) from None
    except SourceUpstreamError:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Rightmove could not be accessed or interpreted",
        ) from None
    except SourceNotIntegratedError:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail="The Rightmove scraper is not integrated",
        ) from None
