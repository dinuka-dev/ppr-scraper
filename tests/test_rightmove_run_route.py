from __future__ import annotations

import json
import logging
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from threading import Event
from time import monotonic

import pytest
from fastapi.testclient import TestClient
from httpx2 import AsyncClient, MockTransport, Request, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ppr_scraper.app import ApplicationDependencies, create_app
from ppr_scraper.config import Settings
from ppr_scraper.contracts import CanonicalListing
from ppr_scraper.ingestion import HttpPprIngestionClient
from ppr_scraper.sources import RegisteredSource, SourceRunResult

RUN_PATH = "/v1/scrapers/rightmove/run"
AUTHORIZATION = {"Authorization": "Bearer inbound-test-token"}


def canonical_listing(listing_id: str) -> CanonicalListing:
    return CanonicalListing(
        source="rightmove",
        source_listing_id=listing_id,
        listing_url=f"https://example.invalid/rightmove/{listing_id}",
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


@dataclass
class SuccessfulSource:
    database: RecordingRunDatabase | None = None
    response_sent: Event | None = None
    calls: int = 0
    observed_rows: list[dict[str, object]] = field(default_factory=list)

    async def scrape_all(self) -> SourceRunResult:
        self.calls += 1
        assert self.database is not None
        assert self.response_sent is not None
        assert self.response_sent.is_set(), (
            "source work started before the 202 was sent"
        )
        self.observed_rows.append(deepcopy(self.database.source_row))
        return SourceRunResult(
            listings=[canonical_listing("RM-1"), canonical_listing("RM-2")],
            source_complete=True,
        )

    async def fetch_listing(self, listing_id: str) -> CanonicalListing:
        raise AssertionError(f"full run fetched individual listing {listing_id!r}")

    def registered(self) -> RegisteredSource:
        return RegisteredSource(
            slug="rightmove",
            scrape_all=self.scrape_all,
            fetch_listing=self.fetch_listing,
        )


@dataclass
class RecordingRunDatabase:
    source_row: dict[str, object] = field(
        default_factory=lambda: {
            "source_name": "rightmove",
            "current_status": "idle",
            "last_run_status": "failed",
            "last_run": datetime.fromisoformat("2026-08-09T10:00:00+00:00"),
            "error": "previous safe error",
            "enabled": True,
        }
    )
    claim_error: Exception | None = None
    claim_calls: list[str] = field(default_factory=list)
    completed_at: datetime | None = None
    completion_outcome: dict[str, int | None] | None = None
    completion_monotonic: float | None = None
    started_with: list[tuple[str, ...]] = field(default_factory=list)

    async def start(self, registered_source_names: tuple[str, ...]) -> None:
        self.started_with.append(registered_source_names)

    async def close(self) -> None:
        pass

    async def get_source_current_status(self, source_name: str) -> str:
        return str(self.source_row["current_status"])

    async def claim_source_run(self, source_name: str) -> bool:
        self.claim_calls.append(source_name)
        if self.claim_error is not None:
            raise self.claim_error
        if (
            not self.source_row["enabled"]
            or self.source_row["current_status"] != "idle"
        ):
            return False
        self.source_row["current_status"] = "running"
        return True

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
        assert source_name == "rightmove"
        assert isinstance(completed_at, datetime)
        self.completed_at = completed_at
        self.completion_outcome = {
            "submitted_count": submitted_count,
            "inserted_count": inserted_count,
            "updated_count": updated_count,
            "unchanged_count": unchanged_count,
            "rejected_count": rejected_count,
            "ingestion_run_id": ingestion_run_id,
        }
        self.completion_monotonic = monotonic()
        self.source_row.update(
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
        raise AssertionError(
            f"successful run recorded failure: {source_name}, {completed_at}, {error}"
        )


@dataclass
class CapturedRequest:
    request: Request
    body: object
    submitted_at: float


class ResponseSentObserver:
    """Mark when the HTTP response body reaches the ASGI send boundary."""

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


def run_app(
    *,
    source: SuccessfulSource,
    database: RecordingRunDatabase,
    captured_requests: list[CapturedRequest],
):
    def accept_batch(request: Request) -> Response:
        body = json.loads(request.content)
        captured_requests.append(
            CapturedRequest(
                request=request,
                body=body,
                submitted_at=monotonic(),
            )
        )
        return Response(
            202,
            json={
                "status": "accepted",
                "ingestion_run_id": "101",
                "batch_reference": body["batch_reference"],
                "replayed": False,
                "received_count": len(body["listings"]),
                "inserted_count": len(body["listings"]),
                "updated_count": 0,
                "unchanged_count": 0,
                "rejected_count": 0,
            },
        )

    ingestion_client = HttpPprIngestionClient(
        endpoint_url="https://ppr.invalid/v1/property-batches",
        token=Settings(
            database_url="postgresql://test:test@database.invalid:5432/ppr",
            scraper_api_token="inbound-test-token",
            ppr_ingestion_url="https://ppr.invalid/v1/property-batches",
            ppr_ingestion_token="outbound-test-token",
            _env_file=None,
        ).ppr_ingestion_token,
        http_client=AsyncClient(transport=MockTransport(accept_batch)),
    )
    response_sent = Event()
    source.database = database
    source.response_sent = response_sent
    app = create_app(
        dependencies=ApplicationDependencies(
            settings=Settings(
                database_url="postgresql://test:test@database.invalid:5432/ppr",
                scraper_api_token="inbound-test-token",
                ppr_ingestion_url="https://ppr.invalid/v1/property-batches",
                ppr_ingestion_token="outbound-test-token",
                _env_file=None,
            ),
            sources={"rightmove": source.registered()},
            database=database,
            ingestion_client=ingestion_client,
        )
    )
    app.add_middleware(ResponseSentObserver, sent=response_sent)
    return app


def test_successful_run_claims_submits_once_and_records_success(
    caplog: pytest.LogCaptureFixture,
) -> None:
    database = RecordingRunDatabase()
    source = SuccessfulSource()
    captured_requests: list[CapturedRequest] = []
    previous_history = {
        key: database.source_row[key]
        for key in ("last_run_status", "last_run", "error")
    }

    with (
        caplog.at_level(logging.INFO),
        TestClient(
            run_app(
                source=source,
                database=database,
                captured_requests=captured_requests,
            )
        ) as client,
    ):
        response = client.post(RUN_PATH, headers=AUTHORIZATION)

    assert response.status_code == 202
    accepted = response.json()
    assert accepted["source"] == "rightmove"
    assert datetime.fromisoformat(accepted["started_at"].replace("Z", "+00:00")).tzinfo
    assert accepted["batch_reference"].startswith("rightmove-")

    assert database.claim_calls == ["rightmove"]
    assert source.calls == 1
    assert source.observed_rows == [
        {
            **database.source_row,
            "current_status": "running",
            **previous_history,
        }
    ]

    assert len(captured_requests) == 1
    submission = captured_requests[0]
    assert str(submission.request.url) == "https://ppr.invalid/v1/property-batches"
    assert submission.request.headers["authorization"] == "Bearer outbound-test-token"
    assert submission.body == {
        "contract_version": 1,
        "batch_reference": accepted["batch_reference"],
        "source": "rightmove",
        "source_complete": True,
        "listings": [
            canonical_listing("RM-1").model_dump(mode="json", exclude_none=False),
            canonical_listing("RM-2").model_dump(mode="json", exclude_none=False),
        ],
    }

    assert database.source_row["current_status"] == "idle"
    assert database.source_row["last_run_status"] == "success"
    assert database.source_row["last_run"] == database.completed_at
    assert database.source_row["error"] is None
    assert database.completion_outcome == {
        "submitted_count": 2,
        "inserted_count": 2,
        "updated_count": 0,
        "unchanged_count": 0,
        "rejected_count": 0,
        "ingestion_run_id": 101,
    }
    assert database.completed_at is not None
    assert database.completed_at.tzinfo is not None
    assert database.completion_monotonic is not None
    assert database.completion_monotonic >= submission.submitted_at

    correlated_records = [
        record
        for record in caplog.records
        if accepted["batch_reference"] in record.message
    ]
    assert len(correlated_records) >= 5
    messages = [record.getMessage() for record in caplog.records]
    assert all("outbound-test-token" not in message for message in messages)
    assert all("inbound-test-token" not in message for message in messages)
    assert all("RM-1" not in message for message in messages)


@pytest.mark.parametrize(
    ("enabled", "current_status"),
    [(False, "idle"), (True, "running")],
)
def test_ineligible_run_returns_conflict_without_source_or_ppr_work(
    enabled: bool,
    current_status: str,
) -> None:
    database = RecordingRunDatabase()
    database.source_row.update(enabled=enabled, current_status=current_status)
    original_row = deepcopy(database.source_row)
    source = SuccessfulSource()
    captured_requests: list[CapturedRequest] = []

    with TestClient(
        run_app(
            source=source,
            database=database,
            captured_requests=captured_requests,
        )
    ) as client:
        response = client.post(RUN_PATH, headers=AUTHORIZATION)

    assert response.status_code == 409
    assert response.json() == {"detail": "Rightmove is disabled or already running"}
    assert database.source_row == original_row
    assert source.calls == 0
    assert captured_requests == []


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer wrong-token"}],
)
def test_authentication_precedes_claiming(headers: dict[str, str]) -> None:
    database = RecordingRunDatabase()
    source = SuccessfulSource()
    captured_requests: list[CapturedRequest] = []

    with TestClient(
        run_app(
            source=source,
            database=database,
            captured_requests=captured_requests,
        )
    ) as client:
        response = client.post(RUN_PATH, headers=headers)

    assert response.status_code == 401
    assert database.claim_calls == []
    assert source.calls == 0
    assert captured_requests == []


def test_database_claim_failure_starts_no_untracked_work() -> None:
    database = RecordingRunDatabase(claim_error=OSError("database unavailable"))
    source = SuccessfulSource()
    captured_requests: list[CapturedRequest] = []

    with TestClient(
        run_app(
            source=source,
            database=database,
            captured_requests=captured_requests,
        )
    ) as client:
        response = client.post(RUN_PATH, headers=AUTHORIZATION)

    assert response.status_code == 503
    assert response.json() == {"detail": "Scraper source status is unavailable"}
    assert source.calls == 0
    assert captured_requests == []


def test_each_accepted_run_gets_a_unique_source_prefixed_reference() -> None:
    database = RecordingRunDatabase()
    source = SuccessfulSource()
    captured_requests: list[CapturedRequest] = []

    with TestClient(
        run_app(
            source=source,
            database=database,
            captured_requests=captured_requests,
        )
    ) as client:
        first = client.post(RUN_PATH, headers=AUTHORIZATION)
        second = client.post(RUN_PATH, headers=AUTHORIZATION)

    references = {
        first.json()["batch_reference"],
        second.json()["batch_reference"],
    }
    assert first.status_code == second.status_code == 202
    assert len(references) == 2
    assert all(reference.startswith("rightmove-") for reference in references)
    assert len(captured_requests) == 2
