from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

from fastapi.testclient import TestClient

from ppr_scraper.app import ApplicationDependencies, create_app
from ppr_scraper.config import Settings
from ppr_scraper.database import (
    DailyScheduleRecord,
    ScheduledOccurrenceRecord,
    SkippedSourceReservation,
)

SCHEDULE_PATH = "/v1/schedule"
AUTHORIZATION = {"Authorization": "Bearer inbound-test-token"}


def settings() -> Settings:
    return Settings(
        database_url="postgresql://test:test@database.invalid:5432/ppr",
        scraper_api_token="inbound-test-token",
        ppr_ingestion_url="https://ppr.invalid/v1/property-batches",
        ppr_ingestion_token="outbound-test-token",
        _env_file=None,
    )


@dataclass
class RecordingScheduleDatabase:
    schedule: DailyScheduleRecord
    read_error: Exception | None = None
    read_count: int = 0
    update_error: Exception | None = None
    updates: list[dict[str, object]] = field(default_factory=list)

    async def start(self, _: tuple[str, ...]) -> None:
        pass

    async def close(self) -> None:
        pass

    async def get_daily_schedule(self) -> DailyScheduleRecord:
        self.read_count += 1
        if self.read_error is not None:
            raise self.read_error
        return self.schedule

    async def update_daily_schedule(
        self,
        *,
        enabled: bool,
        daily_time: str,
        next_run_at: datetime | None,
        updated_at: datetime,
    ) -> DailyScheduleRecord:
        self.updates.append(
            {
                "daily_time": daily_time,
                "enabled": enabled,
                "next_run_at": next_run_at,
                "updated_at": updated_at,
            }
        )
        if self.update_error is not None:
            raise self.update_error
        self.schedule = DailyScheduleRecord(
            enabled=enabled,
            daily_time=daily_time,
            timezone="Europe/London",
            next_run_at=next_run_at,
            updated_at=updated_at,
            latest_occurrence=self.schedule.latest_occurrence,
        )
        return self.schedule


def schedule_app(
    database: RecordingScheduleDatabase,
    now: datetime = datetime(2026, 8, 14, 7, 30, tzinfo=UTC),
):
    return create_app(
        dependencies=ApplicationDependencies(
            settings=settings(),
            database=database,
            now=lambda: now,
        )
    )


def disabled_schedule() -> DailyScheduleRecord:
    return DailyScheduleRecord(
        enabled=False,
        daily_time="02:00",
        timezone="Europe/London",
        next_run_at=None,
        updated_at=datetime(2026, 8, 14, 7, 30, tzinfo=UTC),
        latest_occurrence=None,
    )


def test_read_returns_default_disabled_schedule() -> None:
    database = RecordingScheduleDatabase(disabled_schedule())

    with TestClient(schedule_app(database)) as client:
        response = client.get(SCHEDULE_PATH, headers=AUTHORIZATION)

    assert response.status_code == 200
    assert response.json() == {
        "enabled": False,
        "daily_time": "02:00",
        "timezone": "Europe/London",
        "next_run_at": None,
        "updated_at": "2026-08-14T07:30:00Z",
        "latest_occurrence": None,
    }
    assert database.read_count == 1


def test_read_returns_complete_latest_occurrence_projection() -> None:
    database = RecordingScheduleDatabase(
        DailyScheduleRecord(
            enabled=True,
            daily_time="03:15",
            timezone="Europe/London",
            next_run_at=datetime(2026, 8, 15, 2, 15, tzinfo=UTC),
            updated_at=datetime(2026, 8, 14, 7, 30, tzinfo=UTC),
            latest_occurrence=ScheduledOccurrenceRecord(
                scheduled_at=datetime(2026, 8, 14, 2, 15, tzinfo=UTC),
                triggered_at=datetime(2026, 8, 14, 2, 15, 8, tzinfo=UTC),
                outcome="started",
                started_source_names=("rightmove",),
                skipped_sources=(
                    SkippedSourceReservation("paused-source", "disabled"),
                ),
                missed_reason=None,
            ),
        )
    )

    with TestClient(schedule_app(database)) as client:
        response = client.get(SCHEDULE_PATH, headers=AUTHORIZATION)

    assert response.status_code == 200
    assert response.json()["latest_occurrence"] == {
        "scheduled_at": "2026-08-14T02:15:00Z",
        "triggered_at": "2026-08-14T02:15:08Z",
        "outcome": "started",
        "started": ["rightmove"],
        "skipped": [{"source": "paused-source", "reason": "disabled"}],
        "missed_reason": None,
    }


def test_read_returns_bounded_missed_occurrence_projection() -> None:
    database = RecordingScheduleDatabase(
        DailyScheduleRecord(
            enabled=True,
            daily_time="01:30",
            timezone="Europe/London",
            next_run_at=datetime(2026, 3, 30, 0, 30, tzinfo=UTC),
            updated_at=datetime(2026, 3, 28, 12, 0, tzinfo=UTC),
            latest_occurrence=ScheduledOccurrenceRecord(
                scheduled_at=datetime(2026, 3, 29, 1, 30, tzinfo=UTC),
                triggered_at=None,
                outcome="missed",
                started_source_names=(),
                skipped_sources=(),
                missed_reason="clock_change",
            ),
        )
    )

    with TestClient(schedule_app(database)) as client:
        response = client.get(SCHEDULE_PATH, headers=AUTHORIZATION)

    assert response.status_code == 200
    assert response.json()["latest_occurrence"] == {
        "scheduled_at": "2026-03-29T01:30:00Z",
        "triggered_at": None,
        "outcome": "missed",
        "started": [],
        "skipped": [],
        "missed_reason": "clock_change",
    }


def test_authentication_precedes_schedule_database_access() -> None:
    database = RecordingScheduleDatabase(disabled_schedule())

    with TestClient(schedule_app(database)) as client:
        response = client.get(SCHEDULE_PATH)

    assert response.status_code == 401
    assert database.read_count == 0


def test_schedule_database_failure_is_safe() -> None:
    database = RecordingScheduleDatabase(
        disabled_schedule(),
        read_error=RuntimeError("sensitive database detail"),
    )

    with TestClient(schedule_app(database)) as client:
        response = client.get(SCHEDULE_PATH, headers=AUTHORIZATION)

    assert response.status_code == 503
    assert response.json() == {"detail": "Daily schedule is unavailable"}
    assert "sensitive" not in response.text


def test_update_enables_a_later_uk_time_today_without_starting_work() -> None:
    database = RecordingScheduleDatabase(disabled_schedule())

    with TestClient(schedule_app(database)) as client:
        response = client.put(
            SCHEDULE_PATH,
            headers=AUTHORIZATION,
            json={"enabled": True, "daily_time": "09:15"},
        )

    assert response.status_code == 200
    assert response.json() == {
        "enabled": True,
        "daily_time": "09:15",
        "timezone": "Europe/London",
        "next_run_at": "2026-08-14T08:15:00Z",
        "updated_at": "2026-08-14T07:30:00Z",
        "latest_occurrence": None,
    }
    assert database.updates == [
        {
            "daily_time": "09:15",
            "enabled": True,
            "next_run_at": datetime(2026, 8, 14, 8, 15, tzinfo=UTC),
            "updated_at": datetime(2026, 8, 14, 7, 30, tzinfo=UTC),
        }
    ]


def test_update_schedules_a_passed_uk_time_for_tomorrow() -> None:
    database = RecordingScheduleDatabase(disabled_schedule())

    with TestClient(schedule_app(database)) as client:
        response = client.put(
            SCHEDULE_PATH,
            headers=AUTHORIZATION,
            json={"enabled": True, "daily_time": "07:00"},
        )

    assert response.status_code == 200
    assert response.json()["next_run_at"] == "2026-08-15T06:00:00Z"


def test_disabling_retains_time_and_latest_occurrence() -> None:
    latest_occurrence = ScheduledOccurrenceRecord(
        scheduled_at=datetime(2026, 8, 14, 2, 15, tzinfo=UTC),
        triggered_at=datetime(2026, 8, 14, 2, 15, 8, tzinfo=UTC),
        outcome="started",
        started_source_names=("rightmove",),
        skipped_sources=(),
        missed_reason=None,
    )
    database = RecordingScheduleDatabase(
        DailyScheduleRecord(
            enabled=True,
            daily_time="03:15",
            timezone="Europe/London",
            next_run_at=datetime(2026, 8, 15, 2, 15, tzinfo=UTC),
            updated_at=datetime(2026, 8, 14, 7, 0, tzinfo=UTC),
            latest_occurrence=latest_occurrence,
        )
    )

    with TestClient(schedule_app(database)) as client:
        response = client.put(
            SCHEDULE_PATH,
            headers=AUTHORIZATION,
            json={"enabled": False, "daily_time": "03:15"},
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["daily_time"] == "03:15"
    assert payload["next_run_at"] is None
    assert payload["latest_occurrence"]["started"] == ["rightmove"]


def test_update_authentication_precedes_validation_and_database_access() -> None:
    database = RecordingScheduleDatabase(disabled_schedule())

    with TestClient(schedule_app(database)) as client:
        response = client.put(
            SCHEDULE_PATH,
            json={"enabled": True, "daily_time": "09:15"},
        )

    assert response.status_code == 401
    assert database.updates == []


def test_update_rejects_values_outside_the_exact_editable_contract() -> None:
    invalid_payloads = [
        {},
        {"enabled": True},
        {"daily_time": "09:15"},
        {"enabled": "true", "daily_time": "09:15"},
        {"enabled": True, "daily_time": 915},
        {"enabled": True, "daily_time": ""},
        {"enabled": True, "daily_time": "9:15"},
        {"enabled": True, "daily_time": "24:00"},
        {"enabled": True, "daily_time": "09:15:00"},
        {"enabled": True, "daily_time": "0 9 * * *"},
        {"enabled": True, "daily_time": "09:15", "timezone": "UTC"},
    ]
    database = RecordingScheduleDatabase(disabled_schedule())

    with TestClient(schedule_app(database)) as client:
        responses = [
            client.put(SCHEDULE_PATH, headers=AUTHORIZATION, json=payload)
            for payload in invalid_payloads
        ]

    assert all(response.status_code == 422 for response in responses)
    assert database.updates == []


def test_successive_updates_are_last_save_wins() -> None:
    database = RecordingScheduleDatabase(disabled_schedule())

    with TestClient(schedule_app(database)) as client:
        first = client.put(
            SCHEDULE_PATH,
            headers=AUTHORIZATION,
            json={"enabled": True, "daily_time": "09:15"},
        )
        second = client.put(
            SCHEDULE_PATH,
            headers=AUTHORIZATION,
            json={"enabled": False, "daily_time": "04:45"},
        )
        saved = client.get(SCHEDULE_PATH, headers=AUTHORIZATION)

    assert first.status_code == 200
    assert second.status_code == 200
    assert saved.json()["enabled"] is False
    assert saved.json()["daily_time"] == "04:45"
    assert saved.json()["next_run_at"] is None
