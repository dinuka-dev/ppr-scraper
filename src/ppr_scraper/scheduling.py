"""Single-check coordination for the global daily scraper schedule."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

from ppr_scraper.database import (
    DailyScheduleRecord,
    ScheduledOccurrenceRecord,
    ScheduleMissedReason,
)
from ppr_scraper.ingestion import PprIngestionClient
from ppr_scraper.orchestration import (
    RunAllDatabase,
    RunAllExecution,
    ScheduleRunAllExecution,
    reserve_and_schedule_all_sources,
)
from ppr_scraper.sources import RegisteredSource

UK_TIMEZONE = ZoneInfo("Europe/London")
DUE_WINDOW = timedelta(minutes=1)
SCHEDULER_INTERVAL_SECONDS = 60.0

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class DailyOccurrence:
    """One intended UK wall-clock occurrence and its processing instant."""

    scheduled_at: datetime
    claim_at: datetime
    exists: bool


def next_daily_occurrence(daily_time: str, now: datetime) -> datetime:
    """Return the next strictly future UK occurrence marker in UTC."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("The current time must be timezone-aware")

    hour, minute = (int(part) for part in daily_time.split(":"))
    local_date = now.astimezone(UK_TIMEZONE).date()
    now_utc = now.astimezone(UTC)

    for days_ahead in range(2):
        occurrence = _daily_occurrence_on(
            local_date + timedelta(days=days_ahead),
            time(hour=hour, minute=minute),
        )
        if occurrence.claim_at > now_utc:
            return occurrence.claim_at

    raise RuntimeError("Could not calculate the next daily schedule occurrence")


def _daily_occurrence_on(local_date: date, daily_time: time) -> DailyOccurrence:
    """Resolve one UK wall time, preferring the first repeated occurrence."""
    local_wall_time = datetime.combine(local_date, daily_time)
    valid_candidates: set[datetime] = set()
    possible_candidates: set[datetime] = set()
    for fold in (0, 1):
        local_candidate = local_wall_time.replace(tzinfo=UK_TIMEZONE, fold=fold)
        utc_candidate = local_candidate.astimezone(UTC)
        possible_candidates.add(utc_candidate)
        round_trip = utc_candidate.astimezone(UK_TIMEZONE)
        if round_trip.replace(tzinfo=None) == local_wall_time:
            valid_candidates.add(utc_candidate)

    if valid_candidates:
        first_candidate = min(valid_candidates)
        return DailyOccurrence(
            scheduled_at=first_candidate,
            claim_at=first_candidate,
            exists=True,
        )

    return DailyOccurrence(
        scheduled_at=local_wall_time.replace(tzinfo=UTC),
        claim_at=_first_instant_after_missing_time(
            local_wall_time,
            possible_candidates,
        ),
        exists=False,
    )


def _first_instant_after_missing_time(
    local_wall_time: datetime,
    possible_candidates: set[datetime],
) -> datetime:
    """Find the clock-change instant immediately after a missing wall time."""
    candidate = min(possible_candidates)
    last_candidate = max(possible_candidates)
    while candidate <= last_candidate:
        round_trip = candidate.astimezone(UK_TIMEZONE).replace(tzinfo=None)
        if round_trip > local_wall_time:
            return candidate
        candidate += timedelta(minutes=1)

    raise RuntimeError("Could not resolve a missing daily schedule occurrence")


def _latest_due_occurrence(daily_time: str, checked_at: datetime) -> DailyOccurrence:
    """Return the most recent UK occurrence whose processing marker has passed."""
    hour, minute = (int(part) for part in daily_time.split(":"))
    local_date = checked_at.astimezone(UK_TIMEZONE).date()
    wall_time = time(hour=hour, minute=minute)

    today = _daily_occurrence_on(local_date, wall_time)
    if today.claim_at <= checked_at:
        return today

    return _daily_occurrence_on(local_date - timedelta(days=1), wall_time)


class DailySchedulerDatabase(RunAllDatabase, Protocol):
    """Schedule and source writes needed by one explicit scheduler check."""

    async def get_daily_schedule(self) -> DailyScheduleRecord: ...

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


class DailyScheduleCheck(Protocol):
    """One scheduler check, replaceable at the application boundary."""

    async def __call__(
        self,
        *,
        checked_at: datetime,
        sources: Mapping[str, RegisteredSource],
        database: DailySchedulerDatabase,
        ingestion_client: PprIngestionClient,
        schedule_execution: ScheduleRunAllExecution,
    ) -> DailyScheduleRecord | None: ...


SchedulerCheck = Callable[[ScheduleRunAllExecution], Awaitable[object]]
SchedulerWait = Callable[[asyncio.Event, float], Awaitable[bool]]


async def wait_for_scheduler_stop(
    stop_requested: asyncio.Event,
    delay_seconds: float,
) -> bool:
    """Wait for shutdown, returning false after one check interval."""
    try:
        await asyncio.wait_for(stop_requested.wait(), timeout=delay_seconds)
    except TimeoutError:
        return False
    return True


async def run_daily_scheduler(
    *,
    check_schedule: SchedulerCheck,
    stop_requested: asyncio.Event,
    wait_for_stop: SchedulerWait = wait_for_scheduler_stop,
    interval_seconds: float = SCHEDULER_INTERVAL_SECONDS,
) -> None:
    """Run one schedule check per interval until application shutdown."""
    execution_tasks: set[asyncio.Task[None]] = set()

    try:
        while not stop_requested.is_set():
            try:
                await check_schedule(
                    lambda execution: _start_scheduled_execution(
                        execution,
                        execution_tasks,
                    )
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Daily scheduler check failed")

            if await wait_for_stop(stop_requested, interval_seconds):
                break
    finally:
        await _stop_scheduled_executions(execution_tasks)


def _start_scheduled_execution(
    execution: RunAllExecution,
    execution_tasks: set[asyncio.Task[None]],
) -> None:
    task = asyncio.create_task(execution(), name="daily-scraper-source-execution")
    execution_tasks.add(task)
    task.add_done_callback(
        lambda finished: _scheduled_execution_finished(
            finished,
            execution_tasks,
        )
    )


def _scheduled_execution_finished(
    task: asyncio.Task[None],
    execution_tasks: set[asyncio.Task[None]],
) -> None:
    execution_tasks.discard(task)
    if task.cancelled():
        return

    error = task.exception()
    if error is not None:
        logger.error(
            "Scheduled source execution stopped unexpectedly",
            exc_info=(type(error), error, error.__traceback__),
        )


async def _stop_scheduled_executions(
    execution_tasks: set[asyncio.Task[None]],
) -> None:
    tasks = tuple(execution_tasks)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def check_daily_schedule_once(
    *,
    checked_at: datetime,
    sources: Mapping[str, RegisteredSource],
    database: DailySchedulerDatabase,
    ingestion_client: PprIngestionClient,
    schedule_execution: ScheduleRunAllExecution,
) -> DailyScheduleRecord | None:
    """Consume and accept at most one due occurrence at an explicit instant."""
    if checked_at.tzinfo is None or checked_at.utcoffset() is None:
        raise ValueError("The scheduler check time must be timezone-aware")

    checked_at = checked_at.astimezone(UTC)
    schedule = await database.get_daily_schedule()
    scheduled_at = schedule.next_run_at
    if not schedule.enabled or scheduled_at is None or scheduled_at > checked_at:
        return None

    occurrence = _latest_due_occurrence(schedule.daily_time, checked_at)
    following_run_at = next_daily_occurrence(schedule.daily_time, checked_at)
    claimed = await database.claim_due_daily_occurrence(
        expected_run_at=scheduled_at,
        next_run_at=following_run_at,
        checked_at=checked_at,
    )
    if not claimed:
        return None

    missed_reason = _missed_reason(occurrence, checked_at)
    if missed_reason is not None:
        return await _record_missed_occurrence(
            database=database,
            occurrence=occurrence,
            reason=missed_reason,
        )

    reserved_executions: list[RunAllExecution] = []
    try:
        result = await reserve_and_schedule_all_sources(
            sources=sources,
            database=database,
            ingestion_client=ingestion_client,
            schedule_execution=reserved_executions.append,
            attempt_origin="scheduled",
        )
    except Exception:
        logger.exception("Daily scheduler could not reserve scraper sources")
        return await _record_missed_occurrence(
            database=database,
            occurrence=occurrence,
            reason="reservation_failed",
        )

    occurrence_record = ScheduledOccurrenceRecord(
        scheduled_at=occurrence.scheduled_at,
        triggered_at=checked_at,
        outcome="started" if result.started_sources else "no_eligible",
        started_source_names=tuple(item.source_name for item in result.started_sources),
        skipped_sources=result.skipped_sources,
        missed_reason=None,
    )

    try:
        accepted_schedule = await database.record_scheduled_occurrence(
            occurrence_record
        )
    finally:
        for execution in reserved_executions:
            schedule_execution(execution)

    return accepted_schedule


def _missed_reason(
    occurrence: DailyOccurrence,
    checked_at: datetime,
) -> ScheduleMissedReason | None:
    if not occurrence.exists:
        return "clock_change"
    if checked_at >= occurrence.claim_at + DUE_WINDOW:
        return "service_unavailable"
    return None


async def _record_missed_occurrence(
    *,
    database: DailySchedulerDatabase,
    occurrence: DailyOccurrence,
    reason: ScheduleMissedReason,
) -> DailyScheduleRecord:
    return await database.record_scheduled_occurrence(
        ScheduledOccurrenceRecord(
            scheduled_at=occurrence.scheduled_at,
            triggered_at=None,
            outcome="missed",
            started_source_names=(),
            skipped_sources=(),
            missed_reason=reason,
        )
    )
