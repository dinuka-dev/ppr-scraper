"""Authenticated Rightmove run and fetch-only listing operations."""

import logging

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status

from ppr_scraper.auth import require_scraper_api_token
from ppr_scraper.contracts import CanonicalListing
from ppr_scraper.routers.scrapers import AcceptedSourceRun, claim_and_schedule_source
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
    """Retain the Rightmove operation as an alias of generic start behavior."""
    return await claim_and_schedule_source(
        source_name="rightmove",
        background_tasks=background_tasks,
        request=request,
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
