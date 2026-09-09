from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime

import pytest

from ppr_scraper.contracts import IngestionBatchV1
from ppr_scraper.database import (
    AttemptOrigin,
    DailyScheduleRecord,
    ScheduledOccurrenceRecord,
    SkippedSourceReservation,
    SourceReservationResult,
    SourceRunClaim,
)
from ppr_scraper.ingestion import PprIngestionAcceptance
from ppr_scraper.scheduling import (
    SCHEDULER_INTERVAL_SECONDS,
    check_daily_schedule_once,
    next_daily_occurrence,
    run_daily_scheduler,
)
from ppr_scraper.sources import RegisteredSource, SourceRunResult


@dataclass
class RecordingSchedulerDatabase:
    schedule: DailyScheduleRecord
    rows: dict[str, dict[str, object]]
    claim_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    reservation_origins: list[AttemptOrigin] = field(default_factory=list)
    occurrence_writes: list[ScheduledOccurrenceRecord] = field(default_factory=list)
    completion_order: list[str] = field(default_factory=list)
    reservation_error: Exception | None = None

    async def get_daily_schedule(self) -> DailyScheduleRecord:
        return self.schedule

    async def claim_due_daily_occurrence(
        self,
        *,
        expected_run_at: datetime,
        next_run_at: datetime,
        checked_at: datetime,
    ) -> bool:
        async with self.claim_lock:
            if (
                not self.schedule.enabled
                or self.schedule.next_run_at != expected_run_at
                or expected_run_at > checked_at
            ):
                return False
            self.schedule = replace(self.schedule, next_run_at=next_run_at)
            return True

    async def record_scheduled_occurrence(
        self,
        occurrence: ScheduledOccurrenceRecord,
    ) -> DailyScheduleRecord:
        self.occurrence_writes.append(occurrence)
        self.schedule = replace(self.schedule, latest_occurrence=occurrence)
        return self.schedule

    async def reserve_eligible_sources(
        self,
        registered_source_names: tuple[str, ...],
        attempt_origin: AttemptOrigin = "manual",
    ) -> SourceReservationResult:
        self.reservation_origins.append(attempt_origin)
        if self.reservation_error is not None:
            raise self.reservation_error
        reserved_runs: list[SourceRunClaim] = []
        skipped: list[SkippedSourceReservation] = []
        for source_name in registered_source_names:
            row = self.rows[source_name]
            if row["status"] == "running":
                skipped.append(SkippedSourceReservation(source_name, "already_running"))
            elif not row["enabled"]:
                skipped.append(SkippedSourceReservation(source_name, "disabled"))
            else:
                row["status"] = "running"
                row["origin"] = attempt_origin
                reserved_runs.append(
                    SourceRunClaim(
                        source_name=source_name,
                        started_at=CHECKED_AT,
                        batch_reference=f"{source_name}-scheduled",
                        origin=attempt_origin,
                    )
                )
        return SourceReservationResult(
            reserved_source_names=tuple(item.source_name for item in reserved_runs),
            skipped_sources=tuple(skipped),
            reserved_runs=tuple(reserved_runs),
        )

    async def complete_source_success(
        self,
        source_name: str,
        *_: object,
        **__: object,
    ) -> None:
        self.rows[source_name]["status"] = "idle"
        self.completion_order.append(source_name)

    async def complete_source_failure(
        self,
        source_name: str,
        completed_at: datetime,
        error: str,
    ) -> None:
        del completed_at, error
        self.rows[source_name]["status"] = "idle"
        self.completion_order.append(source_name)


@dataclass
class UnusedIngestionClient:
    async def submit_batch(self, batch: object) -> None:
        raise AssertionError(f"Unexpected ingestion submission: {batch!r}")

    async def close(self) -> None:
        pass


@dataclass
class RecordingIngestionClient:
    batches: list[IngestionBatchV1] = field(default_factory=list)

    async def submit_batch(self, batch: IngestionBatchV1) -> PprIngestionAcceptance:
        self.batches.append(batch)
        return PprIngestionAcceptance(
            status="accepted",
            ingestion_run_id=len(self.batches),
            batch_reference=batch.batch_reference,
            replayed=False,
            received_count=len(batch.listings),
            inserted_count=0,
            updated_count=0,
            unchanged_count=len(batch.listings),
            rejected_count=0,
        )

    async def close(self) -> None:
        pass


CHECKED_AT = datetime(2026, 8, 14, 1, 0, 12, tzinfo=UTC)
DUE_AT = datetime(2026, 8, 14, 1, 0, tzinfo=UTC)
NEXT_AT = datetime(2026, 8, 15, 1, 0, tzinfo=UTC)


def daily_schedule(
    *,
    enabled: bool,
    next_run_at: datetime | None,
    daily_time: str = "02:00",
) -> DailyScheduleRecord:
    return DailyScheduleRecord(
        enabled=enabled,
        daily_time=daily_time,
        timezone="Europe/London",
        next_run_at=next_run_at,
        updated_at=datetime(2026, 8, 13, 12, 0, tzinfo=UTC),
        latest_occurrence=None,
    )


def registered_sources(
    database: RecordingSchedulerDatabase,
    execution_order: list[str],
    *source_names: str,
) -> dict[str, RegisteredSource]:
    result: dict[str, RegisteredSource] = {}
    for source_name in source_names:

        async def scrape(name: str = source_name) -> SourceRunResult:
            assert database.schedule.latest_occurrence is not None
            execution_order.append(name)
            if name == "first":
                raise RuntimeError("private source failure")
            return SourceRunResult(listings=[], source_complete=True)

        async def fetch(_: str):
            raise AssertionError("The scheduler must run complete sources")

        result[source_name] = RegisteredSource(
            slug=source_name,
            scrape_all=scrape,
            fetch_listing=fetch,
        )
    return result


@pytest.mark.anyio
async def test_scheduler_loop_delegates_once_then_waits_for_one_minute() -> None:
    stop_requested = asyncio.Event()
    checks: list[str] = []
    waits: list[float] = []

    async def check_schedule(schedule_execution) -> None:
        del schedule_execution
        checks.append("checked")

    async def stop_after_first_wait(
        event: asyncio.Event,
        delay_seconds: float,
    ) -> bool:
        waits.append(delay_seconds)
        event.set()
        return True

    await run_daily_scheduler(
        check_schedule=check_schedule,
        stop_requested=stop_requested,
        wait_for_stop=stop_after_first_wait,
    )

    assert checks == ["checked"]
    assert waits == [SCHEDULER_INTERVAL_SECONDS]


@pytest.mark.anyio
async def test_scheduler_loop_waits_after_a_failed_check_without_retrying() -> None:
    stop_requested = asyncio.Event()
    check_count = 0
    waits: list[float] = []

    async def failing_check(schedule_execution) -> None:
        nonlocal check_count
        del schedule_execution
        check_count += 1
        raise RuntimeError("private scheduler diagnostics")

    async def stop_after_failure(
        event: asyncio.Event,
        delay_seconds: float,
    ) -> bool:
        waits.append(delay_seconds)
        event.set()
        return True

    await run_daily_scheduler(
        check_schedule=failing_check,
        stop_requested=stop_requested,
        wait_for_stop=stop_after_failure,
    )

    assert check_count == 1
    assert waits == [SCHEDULER_INTERVAL_SECONDS]


@pytest.mark.anyio
async def test_scheduler_stop_cancels_and_awaits_source_execution() -> None:
    stop_requested = asyncio.Event()
    execution_started = asyncio.Event()
    execution_stopped = asyncio.Event()

    async def check_schedule(schedule_execution) -> None:
        async def execute_until_shutdown() -> None:
            execution_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                execution_stopped.set()

        schedule_execution(execute_until_shutdown)

    async def request_stop(
        event: asyncio.Event,
        delay_seconds: float,
    ) -> bool:
        del delay_seconds
        await execution_started.wait()
        event.set()
        return True

    await run_daily_scheduler(
        check_schedule=check_schedule,
        stop_requested=stop_requested,
        wait_for_stop=request_stop,
    )

    assert execution_stopped.is_set()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("schedule", "checked_at"),
    [
        (daily_schedule(enabled=False, next_run_at=None), CHECKED_AT),
        (daily_schedule(enabled=True, next_run_at=NEXT_AT), CHECKED_AT),
    ],
)
async def test_disabled_or_future_schedule_does_nothing(
    schedule: DailyScheduleRecord,
    checked_at: datetime,
) -> None:
    database = RecordingSchedulerDatabase(
        schedule=schedule,
        rows={"rightmove": {"enabled": True, "status": "idle"}},
    )

    result = await check_daily_schedule_once(
        checked_at=checked_at,
        sources=registered_sources(database, [], "rightmove"),
        database=database,
        ingestion_client=UnusedIngestionClient(),
        schedule_execution=lambda _: None,
    )

    assert result is None
    assert database.reservation_origins == []
    assert database.occurrence_writes == []


@pytest.mark.anyio
async def test_due_check_claims_once_records_acceptance_and_runs_in_order() -> None:
    database = RecordingSchedulerDatabase(
        schedule=daily_schedule(enabled=True, next_run_at=DUE_AT),
        rows={
            "first": {"enabled": True, "status": "idle"},
            "disabled": {"enabled": False, "status": "idle"},
            "busy": {"enabled": True, "status": "running"},
            "last": {"enabled": True, "status": "idle"},
        },
    )
    execution_order: list[str] = []
    executions = []
    sources = registered_sources(database, execution_order, *database.rows)
    ingestion_client = RecordingIngestionClient()

    accepted, repeated = await asyncio.gather(
        check_daily_schedule_once(
            checked_at=CHECKED_AT,
            sources=sources,
            database=database,
            ingestion_client=ingestion_client,
            schedule_execution=executions.append,
        ),
        check_daily_schedule_once(
            checked_at=CHECKED_AT,
            sources=sources,
            database=database,
            ingestion_client=ingestion_client,
            schedule_execution=executions.append,
        ),
    )

    assert (accepted is None) != (repeated is None)
    assert database.schedule.next_run_at == NEXT_AT
    assert database.reservation_origins == ["scheduled"]
    assert len(database.occurrence_writes) == 1
    occurrence = database.occurrence_writes[0]
    assert occurrence.scheduled_at == DUE_AT
    assert occurrence.triggered_at == CHECKED_AT
    assert occurrence.outcome == "started"
    assert occurrence.started_source_names == ("first", "last")
    assert occurrence.skipped_sources == (
        SkippedSourceReservation("disabled", "disabled"),
        SkippedSourceReservation("busy", "already_running"),
    )
    assert database.rows["first"]["origin"] == "scheduled"
    assert database.rows["last"]["origin"] == "scheduled"

    assert len(executions) == 1
    await executions[0]()
    assert execution_order == ["first", "last"]
    assert database.completion_order == ["first", "last"]
    assert len(ingestion_client.batches) == 1
    assert ingestion_client.batches[0].source == "last"
    assert ingestion_client.batches[0].source_complete is True
    assert ingestion_client.batches[0].listings == []


@pytest.mark.anyio
async def test_due_check_records_no_eligible_and_does_not_retry_that_day() -> None:
    database = RecordingSchedulerDatabase(
        schedule=daily_schedule(enabled=True, next_run_at=DUE_AT),
        rows={
            "disabled": {"enabled": False, "status": "idle"},
            "busy": {"enabled": True, "status": "running"},
        },
    )
    sources = registered_sources(database, [], *database.rows)

    accepted = await check_daily_schedule_once(
        checked_at=CHECKED_AT,
        sources=sources,
        database=database,
        ingestion_client=UnusedIngestionClient(),
        schedule_execution=lambda _: None,
    )
    repeated = await check_daily_schedule_once(
        checked_at=CHECKED_AT,
        sources=sources,
        database=database,
        ingestion_client=UnusedIngestionClient(),
        schedule_execution=lambda _: None,
    )

    assert accepted is not None
    assert accepted.latest_occurrence is not None
    assert accepted.latest_occurrence.outcome == "no_eligible"
    assert accepted.latest_occurrence.started_source_names == ()
    assert repeated is None
    assert database.reservation_origins == ["scheduled"]
    assert len(database.occurrence_writes) == 1


@pytest.mark.anyio
async def test_due_check_reserves_enabled_savills_through_generic_run_all() -> None:
    database = RecordingSchedulerDatabase(
        schedule=daily_schedule(enabled=True, next_run_at=DUE_AT),
        rows={"savills": {"enabled": True, "status": "idle"}},
    )
    execution_order: list[str] = []
    executions = []
    ingestion_client = RecordingIngestionClient()

    accepted = await check_daily_schedule_once(
        checked_at=CHECKED_AT,
        sources=registered_sources(database, execution_order, "savills"),
        database=database,
        ingestion_client=ingestion_client,
        schedule_execution=executions.append,
    )

    assert accepted is not None
    assert accepted.latest_occurrence is not None
    assert accepted.latest_occurrence.started_source_names == ("savills",)
    assert database.rows["savills"]["origin"] == "scheduled"
    assert database.reservation_origins == ["scheduled"]

    await executions[0]()

    assert execution_order == ["savills"]
    assert database.completion_order == ["savills"]
    assert [batch.source for batch in ingestion_client.batches] == ["savills"]


@pytest.mark.anyio
async def test_due_check_reserves_enabled_vail_williams_through_run_all() -> None:
    database = RecordingSchedulerDatabase(
        schedule=daily_schedule(enabled=True, next_run_at=DUE_AT),
        rows={"vailwilliams": {"enabled": True, "status": "idle"}},
    )
    execution_order: list[str] = []
    executions = []
    ingestion_client = RecordingIngestionClient()

    accepted = await check_daily_schedule_once(
        checked_at=CHECKED_AT,
        sources=registered_sources(database, execution_order, "vailwilliams"),
        database=database,
        ingestion_client=ingestion_client,
        schedule_execution=executions.append,
    )

    assert accepted is not None
    assert accepted.latest_occurrence is not None
    assert accepted.latest_occurrence.started_source_names == ("vailwilliams",)
    assert database.rows["vailwilliams"]["origin"] == "scheduled"
    assert database.reservation_origins == ["scheduled"]

    await executions[0]()

    assert execution_order == ["vailwilliams"]
    assert database.completion_order == ["vailwilliams"]
    assert [batch.source for batch in ingestion_client.batches] == ["vailwilliams"]


@pytest.mark.anyio
async def test_past_occurrence_is_recorded_as_missed_without_catch_up() -> None:
    checked_at = datetime(2026, 8, 14, 12, 0, tzinfo=UTC)
    database = RecordingSchedulerDatabase(
        schedule=daily_schedule(enabled=True, next_run_at=DUE_AT),
        rows={"rightmove": {"enabled": True, "status": "idle"}},
    )

    accepted = await check_daily_schedule_once(
        checked_at=checked_at,
        sources=registered_sources(database, [], "rightmove"),
        database=database,
        ingestion_client=UnusedIngestionClient(),
        schedule_execution=lambda _: None,
    )
    repeated = await check_daily_schedule_once(
        checked_at=checked_at,
        sources=registered_sources(database, [], "rightmove"),
        database=database,
        ingestion_client=UnusedIngestionClient(),
        schedule_execution=lambda _: None,
    )

    assert accepted is not None
    assert accepted.next_run_at == NEXT_AT
    assert accepted.latest_occurrence == ScheduledOccurrenceRecord(
        scheduled_at=DUE_AT,
        triggered_at=None,
        outcome="missed",
        started_source_names=(),
        skipped_sources=(),
        missed_reason="service_unavailable",
    )
    assert repeated is None
    assert database.reservation_origins == []
    assert database.rows["rightmove"]["status"] == "idle"


@pytest.mark.anyio
async def test_several_missed_days_retain_only_the_most_recent() -> None:
    checked_at = datetime(2026, 8, 14, 12, 0, tzinfo=UTC)
    database = RecordingSchedulerDatabase(
        schedule=daily_schedule(
            enabled=True,
            next_run_at=datetime(2026, 8, 11, 1, 0, tzinfo=UTC),
        ),
        rows={"rightmove": {"enabled": True, "status": "idle"}},
    )

    accepted = await check_daily_schedule_once(
        checked_at=checked_at,
        sources=registered_sources(database, [], "rightmove"),
        database=database,
        ingestion_client=UnusedIngestionClient(),
        schedule_execution=lambda _: None,
    )

    assert accepted is not None
    assert accepted.next_run_at == NEXT_AT
    assert len(database.occurrence_writes) == 1
    assert database.occurrence_writes[0].scheduled_at == DUE_AT
    assert database.occurrence_writes[0].missed_reason == "service_unavailable"
    assert database.reservation_origins == []


@pytest.mark.anyio
async def test_missing_spring_time_is_consumed_as_missed() -> None:
    spring_marker = datetime(2026, 3, 29, 1, 0, tzinfo=UTC)
    checked_at = datetime(2026, 3, 29, 1, 0, 5, tzinfo=UTC)
    assert (
        next_daily_occurrence(
            "01:30",
            datetime(2026, 3, 28, 12, 0, tzinfo=UTC),
        )
        == spring_marker
    )
    database = RecordingSchedulerDatabase(
        schedule=daily_schedule(
            enabled=True,
            daily_time="01:30",
            next_run_at=spring_marker,
        ),
        rows={"rightmove": {"enabled": True, "status": "idle"}},
    )

    accepted = await check_daily_schedule_once(
        checked_at=checked_at,
        sources=registered_sources(database, [], "rightmove"),
        database=database,
        ingestion_client=UnusedIngestionClient(),
        schedule_execution=lambda _: None,
    )

    assert accepted is not None
    assert accepted.next_run_at == datetime(2026, 3, 30, 0, 30, tzinfo=UTC)
    assert accepted.latest_occurrence == ScheduledOccurrenceRecord(
        scheduled_at=datetime(2026, 3, 29, 1, 30, tzinfo=UTC),
        triggered_at=None,
        outcome="missed",
        started_source_names=(),
        skipped_sources=(),
        missed_reason="clock_change",
    )
    assert database.reservation_origins == []


@pytest.mark.anyio
async def test_repeated_autumn_time_uses_first_occurrence_only() -> None:
    first_occurrence = datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    second_occurrence = datetime(2026, 10, 25, 1, 30, tzinfo=UTC)
    database = RecordingSchedulerDatabase(
        schedule=daily_schedule(
            enabled=True,
            daily_time="01:30",
            next_run_at=first_occurrence,
        ),
        rows={"rightmove": {"enabled": True, "status": "idle"}},
    )
    executions = []
    sources = registered_sources(database, [], "rightmove")

    accepted = await check_daily_schedule_once(
        checked_at=first_occurrence.replace(second=12),
        sources=sources,
        database=database,
        ingestion_client=UnusedIngestionClient(),
        schedule_execution=executions.append,
    )
    repeated = await check_daily_schedule_once(
        checked_at=second_occurrence.replace(second=12),
        sources=sources,
        database=database,
        ingestion_client=UnusedIngestionClient(),
        schedule_execution=executions.append,
    )

    assert accepted is not None
    assert accepted.latest_occurrence is not None
    assert accepted.latest_occurrence.scheduled_at == first_occurrence
    assert accepted.next_run_at == datetime(2026, 10, 26, 1, 30, tzinfo=UTC)
    assert repeated is None
    assert database.reservation_origins == ["scheduled"]
    assert len(executions) == 1


def test_ordinary_bst_and_gmt_dates_keep_the_same_wall_time() -> None:
    summer = next_daily_occurrence(
        "02:00",
        datetime(2026, 6, 1, 0, 0, tzinfo=UTC),
    )
    winter = next_daily_occurrence(
        "02:00",
        datetime(2026, 12, 1, 0, 0, tzinfo=UTC),
    )

    assert summer == datetime(2026, 6, 1, 1, 0, tzinfo=UTC)
    assert winter == datetime(2026, 12, 1, 2, 0, tzinfo=UTC)


@pytest.mark.anyio
async def test_reservation_failure_is_consumed_with_a_bounded_safe_reason() -> None:
    database = RecordingSchedulerDatabase(
        schedule=daily_schedule(enabled=True, next_run_at=DUE_AT),
        rows={"rightmove": {"enabled": True, "status": "idle"}},
        reservation_error=RuntimeError("private database diagnostics"),
    )

    accepted = await check_daily_schedule_once(
        checked_at=CHECKED_AT,
        sources=registered_sources(database, [], "rightmove"),
        database=database,
        ingestion_client=UnusedIngestionClient(),
        schedule_execution=lambda _: None,
    )

    assert accepted is not None
    assert accepted.next_run_at == NEXT_AT
    assert accepted.latest_occurrence is not None
    assert accepted.latest_occurrence.outcome == "missed"
    assert accepted.latest_occurrence.missed_reason == "reservation_failed"
    assert "private" not in accepted.latest_occurrence.missed_reason
    assert database.rows["rightmove"]["status"] == "idle"
