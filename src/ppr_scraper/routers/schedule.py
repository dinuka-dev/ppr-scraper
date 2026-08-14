"""Authenticated projection of the global daily scraper schedule."""

import logging
from datetime import UTC
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool

from ppr_scraper.auth import require_scraper_api_token
from ppr_scraper.database import DailyScheduleRecord, ScheduleMissedReason, SkipReason
from ppr_scraper.scheduling import next_daily_occurrence

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/schedule", tags=["schedule"])
DAILY_TIME_PATTERN = r"^([01][0-9]|2[0-3]):[0-5][0-9]$"


class ScheduledSkip(BaseModel):
    """One source omitted from the latest scheduled occurrence."""

    model_config = ConfigDict(frozen=True)

    source: str
    reason: SkipReason


class LatestScheduledOccurrence(BaseModel):
    """The latest retained daily trigger decision, not a source result."""

    model_config = ConfigDict(frozen=True)

    scheduled_at: AwareDatetime
    triggered_at: AwareDatetime | None
    outcome: Literal["started", "no_eligible", "missed"]
    started: list[str]
    skipped: list[ScheduledSkip]
    missed_reason: ScheduleMissedReason | None


class DailySchedule(BaseModel):
    """Complete authoritative global schedule projection."""

    model_config = ConfigDict(frozen=True)

    enabled: bool
    daily_time: str
    timezone: Literal["Europe/London"]
    next_run_at: AwareDatetime | None
    updated_at: AwareDatetime
    latest_occurrence: LatestScheduledOccurrence | None


class DailyScheduleUpdate(BaseModel):
    """The only caller-editable global schedule fields."""

    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool
    daily_time: str = Field(strict=True, pattern=DAILY_TIME_PATTERN)


def project_daily_schedule(schedule: DailyScheduleRecord) -> DailySchedule:
    """Translate the database record into the public schedule contract."""
    latest_occurrence = schedule.latest_occurrence
    return DailySchedule(
        enabled=schedule.enabled,
        daily_time=schedule.daily_time,
        timezone=schedule.timezone,
        next_run_at=schedule.next_run_at,
        updated_at=schedule.updated_at,
        latest_occurrence=(
            LatestScheduledOccurrence(
                scheduled_at=latest_occurrence.scheduled_at,
                triggered_at=latest_occurrence.triggered_at,
                outcome=latest_occurrence.outcome,
                started=list(latest_occurrence.started_source_names),
                skipped=[
                    ScheduledSkip(source=item.source_name, reason=item.reason)
                    for item in latest_occurrence.skipped_sources
                ],
                missed_reason=latest_occurrence.missed_reason,
            )
            if latest_occurrence is not None
            else None
        ),
    )


@router.get(
    "",
    response_model=DailySchedule,
    dependencies=[Depends(require_scraper_api_token)],
)
async def get_daily_schedule(request: Request) -> DailySchedule:
    """Return the scraper service's one persisted daily schedule."""
    database = request.app.state.dependencies.database
    if database is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Daily schedule is unavailable",
        )

    try:
        return project_daily_schedule(await database.get_daily_schedule())
    except Exception:
        logger.exception("Could not read the daily scraper schedule")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Daily schedule is unavailable",
        ) from None


@router.put(
    "",
    response_model=DailySchedule,
    dependencies=[Depends(require_scraper_api_token)],
)
async def update_schedule(
    update: DailyScheduleUpdate,
    request: Request,
) -> DailySchedule:
    """Save future schedule configuration without starting scraper work."""
    database = request.app.state.dependencies.database
    if database is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Daily schedule is unavailable",
        )

    try:
        updated_at = request.app.state.dependencies.now().astimezone(UTC)
        next_run_at = (
            next_daily_occurrence(update.daily_time, updated_at)
            if update.enabled
            else None
        )
        schedule = await database.update_daily_schedule(
            enabled=update.enabled,
            daily_time=update.daily_time,
            next_run_at=next_run_at,
            updated_at=updated_at,
        )
        return project_daily_schedule(schedule)
    except Exception:
        logger.exception("Could not update the daily scraper schedule")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Daily schedule is unavailable",
        ) from None
