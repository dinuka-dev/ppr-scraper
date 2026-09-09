from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime
from threading import Event

import pytest
from fastapi.testclient import TestClient
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ppr_scraper.app import ApplicationDependencies, create_app
from ppr_scraper.config import Settings
from ppr_scraper.contracts import CanonicalListing, IngestionBatchV1
from ppr_scraper.database import (
    AttemptOrigin,
    SkippedSourceReservation,
    SourceReservationResult,
)
from ppr_scraper.ingestion import PprIngestionAcceptance
from ppr_scraper.orchestration import reserve_and_schedule_all_sources
from ppr_scraper.sources import RegisteredSource, SourceRunResult

RUN_ALL_PATH = "/v1/scrapers/run-all"
AUTHORIZATION = {"Authorization": "Bearer inbound-test-token"}


def canonical_listing(source: str) -> CanonicalListing:
    return CanonicalListing(
        source=source,
        source_listing_id=f"{source}-1",
        listing_url=f"https://example.invalid/{source}/1",
        observed_at="2026-08-10T09:30:00Z",
        status="unavailable",
        listed_at=None,
        source_updated_at=None,
        address=None,
        postcode=None,
        local_authority=None,
        region=None,
        latitude=None,
        longitude=None,
        sector=None,
        sub_sector=None,
        property_type=None,
        transaction_type="unknown",
        tenure="unknown",
        price=None,
        price_qualifier=None,
        property_size_sqft=None,
        site_area_acres=None,
        parking_spaces=None,
        parking_description=None,
        description=None,
        key_features=[],
        image_url=None,
    )


def source_row(
    source_name: str,
    *,
    enabled: bool = True,
    current_status: str = "idle",
) -> dict[str, object]:
    return {
        "source_name": source_name,
        "current_status": current_status,
        "last_run_status": "success",
        "last_run": datetime(2026, 8, 9, 10, 0, tzinfo=UTC),
        "error": None,
        "enabled": enabled,
    }


@dataclass
class RecordingRunAllDatabase:
    rows: dict[str, dict[str, object]]
    reservation_error: Exception | None = None
    reserve_calls: list[tuple[str, ...]] = field(default_factory=list)
    reservation_origins: list[AttemptOrigin] = field(default_factory=list)
    claim_calls: list[str] = field(default_factory=list)
    completion_order: list[str] = field(default_factory=list)
    started_with: list[tuple[str, ...]] = field(default_factory=list)

    async def start(self, registered_source_names: tuple[str, ...]) -> None:
        self.started_with.append(registered_source_names)

    async def close(self) -> None:
        pass

    async def get_source_current_status(self, source_name: str) -> str:
        return str(self.rows[source_name]["current_status"])

    async def claim_source_run(self, source_name: str) -> bool:
        self.claim_calls.append(source_name)
        row = self.rows[source_name]
        if not row["enabled"] or row["current_status"] != "idle":
            return False
        row["current_status"] = "running"
        return True

    async def reserve_eligible_sources(
        self,
        registered_source_names: tuple[str, ...],
        attempt_origin: AttemptOrigin = "manual",
    ) -> SourceReservationResult:
        self.reserve_calls.append(registered_source_names)
        self.reservation_origins.append(attempt_origin)
        if self.reservation_error is not None:
            raise self.reservation_error

        registered = set(registered_source_names)
        reserved: list[str] = []
        skipped: list[SkippedSourceReservation] = []
        for source_name in registered_source_names:
            row = self.rows.get(source_name)
            if row is None:
                skipped.append(SkippedSourceReservation(source_name, "missing_status"))
            elif row["current_status"] == "running":
                skipped.append(SkippedSourceReservation(source_name, "already_running"))
            elif not row["enabled"]:
                skipped.append(SkippedSourceReservation(source_name, "disabled"))
            else:
                reserved.append(source_name)

        skipped.extend(
            SkippedSourceReservation(source_name, "not_registered")
            for source_name in sorted(set(self.rows) - registered)
        )
        for source_name in reserved:
            self.rows[source_name]["current_status"] = "running"
        return SourceReservationResult(tuple(reserved), tuple(skipped))

    async def complete_source_success(
        self,
        source_name: str,
        completed_at: datetime,
        *,
        submitted_count: int,
        inserted_count: int,
        updated_count: int,
        unchanged_count: int,
        rejected_count: int,
        ingestion_run_id: int,
    ) -> None:
        self.completion_order.append(source_name)
        assert submitted_count == inserted_count == 1
        assert updated_count == 0
        assert unchanged_count == 0
        assert rejected_count == 0
        assert ingestion_run_id > 0
        self.rows[source_name].update(
            current_status="idle",
            last_run_status="success",
            last_run=completed_at,
            error=None,
        )

    async def complete_source_failure(
        self,
        source_name: str,
        completed_at: datetime,
        error: str,
    ) -> None:
        self.completion_order.append(source_name)
        self.rows[source_name].update(
            current_status="idle",
            last_run_status="failed",
            last_run=completed_at,
            error=error,
        )


@dataclass
class RecordingIngestionClient:
    submissions: list[IngestionBatchV1] = field(default_factory=list)

    async def submit_batch(self, batch: IngestionBatchV1) -> PprIngestionAcceptance:
        self.submissions.append(batch)
        return PprIngestionAcceptance(
            status="accepted",
            ingestion_run_id=len(self.submissions),
            batch_reference=batch.batch_reference,
            replayed=False,
            received_count=len(batch.listings),
            inserted_count=len(batch.listings),
            updated_count=0,
            unchanged_count=0,
            rejected_count=0,
        )

    async def close(self) -> None:
        pass


@dataclass
class ScriptedSource:
    slug: str
    database: RecordingRunAllDatabase
    response_sent: Event
    execution_events: list[str]
    error: Exception | None = None
    competing_claim_target: str | None = None
    calls: int = 0
    observed_rows: list[dict[str, dict[str, object]]] = field(default_factory=list)
    competing_claim_results: list[bool] = field(default_factory=list)

    async def scrape_all(self) -> SourceRunResult:
        assert self.response_sent.is_set(), "source work began before the HTTP 202"
        self.calls += 1
        self.execution_events.append(f"start:{self.slug}")
        self.observed_rows.append(deepcopy(self.database.rows))
        if self.competing_claim_target is not None:
            claimed = await self.database.claim_source_run(self.competing_claim_target)
            self.competing_claim_results.append(claimed)
        self.execution_events.append(f"end:{self.slug}")
        if self.error is not None:
            raise self.error
        return SourceRunResult(
            listings=[canonical_listing(self.slug)],
            source_complete=True,
        )

    async def fetch_listing(self, listing_id: str) -> CanonicalListing:
        raise AssertionError(f"run-all fetched individual listing {listing_id!r}")

    def registered(self) -> RegisteredSource:
        return RegisteredSource(
            slug=self.slug,
            scrape_all=self.scrape_all,
            fetch_listing=self.fetch_listing,
        )


class ResponseSentObserver:
    """Mark when the complete HTTP response reaches the ASGI send boundary."""

    def __init__(self, app: ASGIApp, *, sent: Event) -> None:
        self.app = app
        self.sent = sent

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def observe(message: Message) -> None:
            await send(message)
            if message["type"] == "http.response.body" and not message.get(
                "more_body", False
            ):
                self.sent.set()

        await self.app(scope, receive, observe)


def settings() -> Settings:
    return Settings(
        database_url="postgresql://test:test@database.invalid:5432/ppr",
        scraper_api_token="inbound-test-token",
        ppr_ingestion_url="https://ppr.invalid/v1/property-batches",
        ppr_ingestion_token="outbound-test-token",
        _env_file=None,
    )


def run_all_app(
    *,
    database: RecordingRunAllDatabase,
    ingestion_client: RecordingIngestionClient,
    source_specs: list[tuple[str, Exception | None, str | None]],
) -> tuple[ASGIApp, dict[str, ScriptedSource], list[str]]:
    response_sent = Event()
    execution_events: list[str] = []
    scripted_sources = {
        slug: ScriptedSource(
            slug=slug,
            database=database,
            response_sent=response_sent,
            execution_events=execution_events,
            error=error,
            competing_claim_target=claim_target,
        )
        for slug, error, claim_target in source_specs
    }
    app = create_app(
        dependencies=ApplicationDependencies(
            settings=settings(),
            sources={
                slug: source.registered() for slug, source in scripted_sources.items()
            },
            database=database,
            ingestion_client=ingestion_client,
        )
    )
    app.add_middleware(ResponseSentObserver, sent=response_sent)
    return app, scripted_sources, execution_events


def test_run_all_reserves_reports_and_runs_eligible_sources_sequentially() -> None:
    database = RecordingRunAllDatabase(
        rows={
            "rightmove": source_row("rightmove"),
            "disabled": source_row("disabled", enabled=False),
            "busy": source_row("busy", current_status="running"),
            "lsh": source_row("lsh"),
            "allsop": source_row("allsop"),
            "savills": source_row("savills"),
            "vailwilliams": source_row("vailwilliams"),
            "obsolete": source_row("obsolete"),
        }
    )
    ingestion_client = RecordingIngestionClient()
    app, sources, execution_events = run_all_app(
        database=database,
        ingestion_client=ingestion_client,
        source_specs=[
            ("rightmove", None, "lsh"),
            ("disabled", None, None),
            ("busy", None, None),
            ("lsh", None, None),
            ("allsop", None, None),
            ("savills", None, None),
            ("vailwilliams", None, None),
            ("missing", None, None),
        ],
    )

    with TestClient(app) as client:
        response = client.post(RUN_ALL_PATH, headers=AUTHORIZATION)

    assert response.status_code == 202
    body = response.json()
    assert [item["source"] for item in body["started"]] == [
        "rightmove",
        "lsh",
        "allsop",
        "savills",
        "vailwilliams",
    ]
    assert body["skipped"] == [
        {"source": "disabled", "reason": "disabled"},
        {"source": "busy", "reason": "already_running"},
        {"source": "missing", "reason": "missing_status"},
        {"source": "obsolete", "reason": "not_registered"},
    ]
    references = {item["source"]: item["batch_reference"] for item in body["started"]}
    assert references["rightmove"].startswith("rightmove-")
    assert references["lsh"].startswith("lsh-")
    assert references["allsop"].startswith("allsop-")
    assert references["savills"].startswith("savills-")
    assert references["vailwilliams"].startswith("vailwilliams-")
    assert len(set(references.values())) == 5

    assert execution_events == [
        "start:rightmove",
        "end:rightmove",
        "start:lsh",
        "end:lsh",
        "start:allsop",
        "end:allsop",
        "start:savills",
        "end:savills",
        "start:vailwilliams",
        "end:vailwilliams",
    ]
    assert sources["rightmove"].competing_claim_results == [False]
    assert sources["disabled"].calls == 0
    assert sources["busy"].calls == 0
    assert sources["missing"].calls == 0
    assert (
        sources["rightmove"].observed_rows[0]["rightmove"]["current_status"]
        == "running"
    )
    assert sources["rightmove"].observed_rows[0]["lsh"]["current_status"] == "running"

    assert database.completion_order == [
        "rightmove",
        "lsh",
        "allsop",
        "savills",
        "vailwilliams",
    ]
    assert database.reservation_origins == ["manual"]
    assert database.rows["rightmove"]["last_run_status"] == "success"
    assert database.rows["lsh"]["last_run_status"] == "success"
    assert database.rows["allsop"]["last_run_status"] == "success"
    assert database.rows["savills"]["last_run_status"] == "success"
    assert database.rows["vailwilliams"]["last_run_status"] == "success"
    assert database.rows["disabled"]["current_status"] == "idle"
    assert database.rows["busy"]["current_status"] == "running"
    assert database.rows["obsolete"]["current_status"] == "idle"

    assert [batch.batch_reference for batch in ingestion_client.submissions] == [
        references["rightmove"],
        references["lsh"],
        references["allsop"],
        references["savills"],
        references["vailwilliams"],
    ]
    assert [batch.listings[0].source for batch in ingestion_client.submissions] == [
        "rightmove",
        "lsh",
        "allsop",
        "savills",
        "vailwilliams",
    ]
    assert [batch.source for batch in ingestion_client.submissions] == [
        "rightmove",
        "lsh",
        "allsop",
        "savills",
        "vailwilliams",
    ]
    assert all(batch.source_complete for batch in ingestion_client.submissions)


def test_run_all_continues_after_one_reserved_source_fails() -> None:
    database = RecordingRunAllDatabase(
        rows={
            "lsh": source_row("lsh"),
            "rightmove": source_row("rightmove"),
        }
    )
    ingestion_client = RecordingIngestionClient()
    app, sources, execution_events = run_all_app(
        database=database,
        ingestion_client=ingestion_client,
        source_specs=[
            ("lsh", RuntimeError("source failure with secret payload"), None),
            ("rightmove", None, None),
        ],
    )

    with TestClient(app) as client:
        response = client.post(RUN_ALL_PATH, headers=AUTHORIZATION)

    assert response.status_code == 202
    assert execution_events == [
        "start:lsh",
        "end:lsh",
        "start:rightmove",
        "end:rightmove",
    ]
    assert sources["lsh"].calls == sources["rightmove"].calls == 1
    assert database.completion_order == ["lsh", "rightmove"]
    assert database.rows["lsh"]["current_status"] == "idle"
    assert database.rows["lsh"]["last_run_status"] == "failed"
    assert database.rows["lsh"]["error"] == "Source execution failed"
    assert database.rows["rightmove"]["current_status"] == "idle"
    assert database.rows["rightmove"]["last_run_status"] == "success"
    assert len(ingestion_client.submissions) == 1
    assert ingestion_client.submissions[0].listings[0].source == "rightmove"


def test_shared_run_all_operation_can_reserve_scheduled_attempts() -> None:
    database = RecordingRunAllDatabase(rows={"alpha": source_row("alpha")})
    source = ScriptedSource(
        slug="alpha",
        database=database,
        response_sent=Event(),
        execution_events=[],
    )

    async def reserve_operation():
        scheduled_executions = []
        result = await reserve_and_schedule_all_sources(
            sources={"alpha": source.registered()},
            database=database,
            ingestion_client=RecordingIngestionClient(),
            schedule_execution=scheduled_executions.append,
            attempt_origin="scheduled",
        )
        await scheduled_executions[0]()
        return result

    result = asyncio.run(reserve_operation())

    assert [item.source_name for item in result.started_sources] == ["alpha"]
    assert database.reservation_origins == ["scheduled"]


def test_shared_run_all_operation_can_run_without_http() -> None:
    database = RecordingRunAllDatabase(rows={"alpha": source_row("alpha")})
    ingestion_client = RecordingIngestionClient()
    response_sent = Event()
    response_sent.set()
    source = ScriptedSource(
        slug="alpha",
        database=database,
        response_sent=response_sent,
        execution_events=[],
    )

    async def run_operation():
        scheduled_executions = []
        result = await reserve_and_schedule_all_sources(
            sources={"alpha": source.registered()},
            database=database,
            ingestion_client=ingestion_client,
            schedule_execution=scheduled_executions.append,
        )
        await scheduled_executions[0]()
        return result

    result = asyncio.run(run_operation())

    assert [item.source_name for item in result.started_sources] == ["alpha"]
    assert result.skipped_sources == ()
    assert source.calls == 1
    assert database.completion_order == ["alpha"]
    assert len(ingestion_client.submissions) == 1


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong-token"}])
def test_run_all_authentication_precedes_reservation(headers: dict[str, str]) -> None:
    database = RecordingRunAllDatabase(rows={"alpha": source_row("alpha")})
    ingestion_client = RecordingIngestionClient()
    app, sources, _ = run_all_app(
        database=database,
        ingestion_client=ingestion_client,
        source_specs=[("alpha", None, None)],
    )

    with TestClient(app) as client:
        response = client.post(RUN_ALL_PATH, headers=headers)

    assert response.status_code == 401
    assert database.reserve_calls == []
    assert sources["alpha"].calls == 0
    assert ingestion_client.submissions == []


def test_run_all_database_failure_starts_no_background_work() -> None:
    database = RecordingRunAllDatabase(
        rows={"alpha": source_row("alpha")},
        reservation_error=OSError("database unavailable"),
    )
    ingestion_client = RecordingIngestionClient()
    app, sources, _ = run_all_app(
        database=database,
        ingestion_client=ingestion_client,
        source_specs=[("alpha", None, None)],
    )

    with TestClient(app) as client:
        response = client.post(RUN_ALL_PATH, headers=AUTHORIZATION)

    assert response.status_code == 503
    assert response.json() == {"detail": "Scraper source status is unavailable"}
    assert database.rows["alpha"]["current_status"] == "idle"
    assert sources["alpha"].calls == 0
    assert ingestion_client.submissions == []
