"""Authenticated Rightmove compatibility operations."""

from fastapi import APIRouter, BackgroundTasks, Depends, Request, status

from ppr_scraper.auth import require_scraper_api_token
from ppr_scraper.contracts import CanonicalListing
from ppr_scraper.routers.scrapers import (
    AcceptedSourceRun,
    claim_and_schedule_source,
    fetch_source_listing,
)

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
    """Retain the Rightmove URL as an alias of generic inspection behavior."""
    return await fetch_source_listing(
        source_name="rightmove",
        listing_id=listing_id,
        request=request,
    )
