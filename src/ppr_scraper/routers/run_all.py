"""Authenticated run-all operation for registered scraper sources."""

import logging
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict

from ppr_scraper.auth import require_scraper_api_token
from ppr_scraper.database import SkipReason
from ppr_scraper.orchestration import run_claimed_sources_sequentially

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/scrapers", tags=["scrapers"])


class StartedSource(BaseModel):
    """Correlation details for one source reserved by run-all."""

    model_config = ConfigDict(frozen=True)

    source: str
    batch_reference: str


class SkippedSource(BaseModel):
    """One source not reserved by run-all and its operational reason."""

    model_config = ConfigDict(frozen=True)

    source: str
    reason: SkipReason


class AcceptedRunAll(BaseModel):
    """Complete non-persistent acceptance result for a run-all request."""

    model_config = ConfigDict(frozen=True)

    started: list[StartedSource]
    skipped: list[SkippedSource]


@router.post(
    "/run-all",
    response_model=AcceptedRunAll,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_scraper_api_token)],
)
async def run_all_sources(
    background_tasks: BackgroundTasks,
    request: Request,
) -> AcceptedRunAll:
    """Reserve all eligible coded sources and schedule sequential execution."""
    dependencies = request.app.state.dependencies
    database = dependencies.database
    ingestion_client = dependencies.ingestion_client
    if database is None or ingestion_client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Scraper run dependencies are unavailable",
        )

    registered_source_names = tuple(dependencies.sources)
    try:
        reservation = await database.reserve_eligible_sources(registered_source_names)
    except Exception:
        logger.exception("Could not reserve scraper sources for run-all")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Scraper source status is unavailable",
        ) from None

    reserved_runs_by_source = {
        run.source_name: run for run in reservation.reserved_runs
    }
    started = []
    for source_name in reservation.reserved_source_names:
        reserved_run = reserved_runs_by_source.get(source_name)
        started.append(
            StartedSource(
                source=source_name,
                batch_reference=(
                    reserved_run.batch_reference
                    if reserved_run is not None
                    else f"{source_name}-{uuid4()}"
                ),
            )
        )
    skipped = [
        SkippedSource(source=item.source_name, reason=item.reason)
        for item in reservation.skipped_sources
    ]

    for item in started:
        logger.info(
            "Source run reserved by run-all [batch_reference=%s source=%s]",
            item.batch_reference,
            item.source,
        )

    if started:
        background_tasks.add_task(
            run_claimed_sources_sequentially,
            claimed_sources=tuple(
                (dependencies.sources[item.source], item.batch_reference)
                for item in started
            ),
            database=database,
            ingestion_client=ingestion_client,
        )

    return AcceptedRunAll(started=started, skipped=skipped)
