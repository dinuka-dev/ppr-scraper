from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

from fastapi.testclient import TestClient

from ppr_scraper.app import ApplicationDependencies, create_app
from ppr_scraper.config import Settings
from ppr_scraper.database import SourceAttemptRecord, SourceStatusRecord
from ppr_scraper.sources import RegisteredSource

STATUS_PATH = "/v1/scrapers"
AUTHORIZATION = {"Authorization": "Bearer inbound-test-token"}


async def unused_source_operation(*_: object) -> list[object]:
    raise AssertionError("status listing executed source work")


def registered_source(slug: str, name: str | None) -> RegisteredSource:
    return RegisteredSource(
        slug=slug,
        name=name,
        scrape_all=unused_source_operation,
        fetch_listing=unused_source_operation,
    )


def settings() -> Settings:
    return Settings(
        database_url="postgresql://test:test@database.invalid:5432/ppr",
        scraper_api_token="inbound-test-token",
        ppr_ingestion_url="https://ppr.invalid/v1/property-batches",
        ppr_ingestion_token="outbound-test-token",
        _env_file=None,
    )


@dataclass
class RecordingStatusDatabase:
    statuses: tuple[SourceStatusRecord, ...]
    list_error: Exception | None = None
    list_calls: list[tuple[str, ...]] = field(default_factory=list)

    async def start(self, _: tuple[str, ...]) -> None:
        pass

    async def close(self) -> None:
        pass

    async def list_source_statuses(
        self,
        registered_source_names: tuple[str, ...],
    ) -> tuple[SourceStatusRecord, ...]:
        self.list_calls.append(registered_source_names)
        if self.list_error is not None:
            raise self.list_error
        return self.statuses


def status_app(
    *,
    database: RecordingStatusDatabase,
    sources: dict[str, RegisteredSource],
):
    return create_app(
        dependencies=ApplicationDependencies(
            settings=settings(),
            sources=sources,
            database=database,
        )
    )


def test_list_returns_only_coded_sources_in_registry_order() -> None:
    database = RecordingStatusDatabase(
        statuses=(
            SourceStatusRecord("lsh", False, None),
            SourceStatusRecord(
                "database-only",
                True,
                SourceAttemptRecord(
                    status="failed",
                    started_at=None,
                    completed_at=datetime(2026, 8, 1, tzinfo=UTC),
                    batch_reference=None,
                    submitted_count=None,
                    inserted_count=None,
                    updated_count=None,
                    unchanged_count=None,
                    rejected_count=None,
                    ingestion_run_id=None,
                    error="safe database-only error",
                    origin="manual",
                ),
            ),
            SourceStatusRecord("rightmove", True, None),
            SourceStatusRecord("savills", False, None),
            SourceStatusRecord("allsop", True, None),
            SourceStatusRecord("vailwilliams", False, None),
        )
    )
    app = status_app(
        database=database,
        sources={
            "rightmove": registered_source("rightmove", "Rightmove"),
            "lsh": registered_source("lsh", "LSH"),
            "allsop": registered_source("allsop", "Allsop"),
            "savills": registered_source("savills", "Savills"),
            "vailwilliams": registered_source("vailwilliams", "Vail Williams"),
        },
    )

    with TestClient(app) as client:
        response = client.get(STATUS_PATH, headers=AUTHORIZATION)

    assert response.status_code == 200
    assert response.json() == [
        {
            "source": "rightmove",
            "name": "Rightmove",
            "enabled": True,
            "latest_attempt": None,
        },
        {
            "source": "lsh",
            "name": "LSH",
            "enabled": False,
            "latest_attempt": None,
        },
        {
            "source": "allsop",
            "name": "Allsop",
            "enabled": True,
            "latest_attempt": None,
        },
        {
            "source": "savills",
            "name": "Savills",
            "enabled": False,
            "latest_attempt": None,
        },
        {
            "source": "vailwilliams",
            "name": "Vail Williams",
            "enabled": False,
            "latest_attempt": None,
        },
    ]
    assert database.list_calls == [
        ("rightmove", "lsh", "allsop", "savills", "vailwilliams")
    ]


def test_running_attempt_contains_no_previous_completed_result() -> None:
    started_at = datetime(2026, 8, 13, 3, 15, tzinfo=UTC)
    database = RecordingStatusDatabase(
        statuses=(
            SourceStatusRecord(
                "rightmove",
                True,
                SourceAttemptRecord(
                    status="running",
                    started_at=started_at,
                    completed_at=None,
                    batch_reference="rightmove-active",
                    submitted_count=None,
                    inserted_count=None,
                    updated_count=None,
                    unchanged_count=None,
                    rejected_count=None,
                    ingestion_run_id=None,
                    error=None,
                    origin="scheduled",
                ),
            ),
        )
    )
    app = status_app(
        database=database,
        sources={"rightmove": registered_source("rightmove", "Rightmove")},
    )

    with TestClient(app) as client:
        response = client.get(STATUS_PATH, headers=AUTHORIZATION)

    assert response.status_code == 200
    assert response.json()[0]["latest_attempt"] == {
        "status": "running",
        "origin": "scheduled",
        "started_at": "2026-08-13T03:15:00Z",
        "completed_at": None,
        "batch_reference": "rightmove-active",
        "submitted_count": None,
        "inserted_count": None,
        "updated_count": None,
        "unchanged_count": None,
        "rejected_count": None,
        "ingestion_run_id": None,
        "error": None,
    }


def test_completed_attempt_serializes_retained_outcome_fields() -> None:
    database = RecordingStatusDatabase(
        statuses=(
            SourceStatusRecord(
                "rightmove",
                True,
                SourceAttemptRecord(
                    status="success",
                    started_at=datetime(2026, 8, 13, 2, 0, tzinfo=UTC),
                    completed_at=datetime(2026, 8, 13, 2, 5, tzinfo=UTC),
                    batch_reference="rightmove-completed",
                    submitted_count=12,
                    inserted_count=6,
                    updated_count=3,
                    unchanged_count=1,
                    rejected_count=2,
                    ingestion_run_id=84,
                    error=None,
                    origin="manual",
                ),
            ),
        )
    )
    app = status_app(
        database=database,
        sources={"rightmove": registered_source("rightmove", "Rightmove")},
    )

    with TestClient(app) as client:
        response = client.get(STATUS_PATH, headers=AUTHORIZATION)

    assert response.status_code == 200
    assert response.json()[0]["latest_attempt"] == {
        "status": "success",
        "origin": "manual",
        "started_at": "2026-08-13T02:00:00Z",
        "completed_at": "2026-08-13T02:05:00Z",
        "batch_reference": "rightmove-completed",
        "submitted_count": 12,
        "inserted_count": 6,
        "updated_count": 3,
        "unchanged_count": 1,
        "rejected_count": 2,
        "ingestion_run_id": 84,
        "error": None,
    }


def test_interrupted_attempt_serializes_only_safe_failure_and_correlation() -> None:
    database = RecordingStatusDatabase(
        statuses=(
            SourceStatusRecord(
                "rightmove",
                True,
                SourceAttemptRecord(
                    status="failed",
                    started_at=datetime(2026, 8, 13, 4, 0, tzinfo=UTC),
                    completed_at=datetime(2026, 8, 13, 4, 5, tzinfo=UTC),
                    batch_reference="rightmove-interrupted-attempt",
                    submitted_count=None,
                    inserted_count=None,
                    updated_count=None,
                    unchanged_count=None,
                    rejected_count=None,
                    ingestion_run_id=None,
                    error="Scrape interrupted by service restart.",
                    origin="scheduled",
                ),
            ),
        )
    )
    app = status_app(
        database=database,
        sources={"rightmove": registered_source("rightmove", "Rightmove")},
    )

    with TestClient(app) as client:
        response = client.get(STATUS_PATH, headers=AUTHORIZATION)

    assert response.status_code == 200
    assert response.json()[0]["latest_attempt"] == {
        "status": "failed",
        "origin": "scheduled",
        "started_at": "2026-08-13T04:00:00Z",
        "completed_at": "2026-08-13T04:05:00Z",
        "batch_reference": "rightmove-interrupted-attempt",
        "submitted_count": None,
        "inserted_count": None,
        "updated_count": None,
        "unchanged_count": None,
        "rejected_count": None,
        "ingestion_run_id": None,
        "error": "Scrape interrupted by service restart.",
    }


def test_authentication_precedes_status_database_access() -> None:
    database = RecordingStatusDatabase(statuses=())
    app = status_app(
        database=database,
        sources={"rightmove": registered_source("rightmove", "Rightmove")},
    )

    with TestClient(app) as client:
        response = client.get(STATUS_PATH)

    assert response.status_code == 401
    assert database.list_calls == []


def test_status_database_failure_is_safe() -> None:
    database = RecordingStatusDatabase(
        statuses=(),
        list_error=RuntimeError("sensitive database detail"),
    )
    app = status_app(
        database=database,
        sources={"rightmove": registered_source("rightmove", "Rightmove")},
    )

    with TestClient(app) as client:
        response = client.get(STATUS_PATH, headers=AUTHORIZATION)

    assert response.status_code == 503
    assert response.json() == {"detail": "Scraper source status is unavailable"}
    assert "sensitive" not in response.text
