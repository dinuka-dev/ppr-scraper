from __future__ import annotations

import json
import logging
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from httpx2 import (
    AsyncClient,
    ConnectError,
    MockTransport,
    ReadTimeout,
    Request,
    Response,
)

from ppr_scraper.app import ApplicationDependencies, create_app
from ppr_scraper.config import Settings
from ppr_scraper.contracts import CanonicalListing
from ppr_scraper.ingestion import HttpPprIngestionClient
from ppr_scraper.sources import SOURCE_REGISTRY, RegisteredSource, SourceRunResult
from ppr_scraper.sources.errors import SourceUpstreamError

RUN_PATH = "/v1/scrapers/rightmove/run"
AUTHORIZATION = {"Authorization": "Bearer inbound-test-token"}


def canonical_listing(listing_id: str = "RM-usable") -> CanonicalListing:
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
class RecordingDatabase:
    source_row: dict[str, object] = field(
        default_factory=lambda: {
            "source_name": "rightmove",
            "current_status": "idle",
            "last_run_status": "success",
            "last_run": datetime(2026, 8, 9, 10, 0, tzinfo=UTC),
            "error": None,
            "enabled": True,
        }
    )
    failure_write_error: Exception | None = None
    failure_completions: list[tuple[datetime, str]] = field(default_factory=list)
    success_outcome: dict[str, int | None] | None = None

    async def start(self, registered_source_names: tuple[str, ...]) -> None:
        assert registered_source_names == ("rightmove",)

    async def close(self) -> None:
        pass

    async def get_source_current_status(self, source_name: str) -> str:
        assert source_name == "rightmove"
        return str(self.source_row["current_status"])

    async def claim_source_run(self, source_name: str) -> bool:
        assert source_name == "rightmove"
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
        self.success_outcome = {
            "submitted_count": submitted_count,
            "inserted_count": inserted_count,
            "updated_count": updated_count,
            "unchanged_count": unchanged_count,
            "rejected_count": rejected_count,
            "ingestion_run_id": ingestion_run_id,
        }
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
        assert source_name == "rightmove"
        self.failure_completions.append((completed_at, error))
        if self.failure_write_error is not None:
            raise self.failure_write_error
        self.source_row.update(
            current_status="idle",
            last_run_status="failed",
            last_run=completed_at,
            error=error,
        )


@dataclass
class ScriptedSource:
    actions: list[list[CanonicalListing] | Exception]
    database: RecordingDatabase | None = None
    source_complete: bool = True
    calls: int = 0
    observed_rows: list[dict[str, object]] = field(default_factory=list)

    async def scrape_all(self) -> SourceRunResult:
        self.calls += 1
        if self.database is not None:
            self.observed_rows.append(deepcopy(self.database.source_row))
        action = self.actions.pop(0)
        if isinstance(action, Exception):
            raise action
        return SourceRunResult(
            listings=action,
            source_complete=self.source_complete,
        )

    async def fetch_listing(self, listing_id: str) -> CanonicalListing:
        raise AssertionError(f"full run fetched listing {listing_id!r}")

    def registered(self) -> RegisteredSource:
        return RegisteredSource(
            slug="rightmove",
            scrape_all=self.scrape_all,
            fetch_listing=self.fetch_listing,
        )


def settings() -> Settings:
    return Settings(
        database_url="postgresql://test:test@database.invalid:5432/ppr",
        scraper_api_token="inbound-test-token",
        ppr_ingestion_url="https://ppr.invalid/v1/property-batches",
        ppr_ingestion_token="outbound-test-token",
        _env_file=None,
    )


def run_app(
    *,
    source: RegisteredSource,
    database: RecordingDatabase,
    handler: Callable[[Request], Response],
):
    app_settings = settings()
    ingestion_client = HttpPprIngestionClient(
        endpoint_url=str(app_settings.ppr_ingestion_url),
        token=app_settings.ppr_ingestion_token,
        http_client=AsyncClient(transport=MockTransport(handler)),
    )
    return create_app(
        dependencies=ApplicationDependencies(
            settings=app_settings,
            sources={"rightmove": source},
            database=database,
            ingestion_client=ingestion_client,
        )
    )


def trigger_run(app) -> Response:
    with TestClient(app) as client:
        response = client.post(RUN_PATH, headers=AUTHORIZATION)
    assert response.status_code == 202
    return response


def accepted_response(
    request: Request,
    *,
    inserted_count: int | None = None,
    rejected_count: int = 0,
) -> Response:
    body = json.loads(request.content)
    submitted_count = len(body["listings"])
    resolved_inserted_count = (
        submitted_count - rejected_count if inserted_count is None else inserted_count
    )
    return Response(
        202,
        json={
            "status": "accepted",
            "ingestion_run_id": "101",
            "batch_reference": body["batch_reference"],
            "replayed": False,
            "received_count": submitted_count,
            "inserted_count": resolved_inserted_count,
            "updated_count": 0,
            "unchanged_count": submitted_count
            - rejected_count
            - resolved_inserted_count,
            "rejected_count": rejected_count,
        },
    )


@pytest.mark.parametrize(
    "failure",
    [
        SourceUpstreamError(
            "discovery failed Authorization: Bearer source-secret "
            "canonical batch raw source payload <html>upstream</html>"
        ),
        RuntimeError("all discovered listings failed adaptation"),
        RuntimeError("no usable canonical listings remained"),
        OSError("another fatal source-level failure"),
    ],
    ids=["discovery", "total-listing-failure", "no-usable", "other-fatal"],
)
def test_source_failures_record_safe_outcomes_without_ppr_submission(
    failure: Exception,
) -> None:
    database = RecordingDatabase()
    source = ScriptedSource(actions=[failure], database=database)
    requests: list[Request] = []

    def unexpected_submission(request: Request) -> Response:
        requests.append(request)
        return Response(202, json={"status": "accepted"})

    response = trigger_run(
        run_app(
            source=source.registered(),
            database=database,
            handler=unexpected_submission,
        )
    )

    assert response.json()["batch_reference"].startswith("rightmove-")
    assert requests == []
    assert source.calls == 1
    assert database.source_row["current_status"] == "idle"
    assert database.source_row["last_run_status"] == "failed"
    assert database.source_row["last_run"] != datetime(2026, 8, 9, 10, 0, tzinfo=UTC)
    persisted_error = database.source_row["error"]
    assert persisted_error == "Source execution failed"
    assert isinstance(persisted_error, str)
    assert len(persisted_error) <= 2000
    assert str(failure) not in persisted_error
    for sensitive_value in (
        "source-secret",
        "Authorization",
        "canonical batch",
        "raw source payload",
        "<html>",
    ):
        assert sensitive_value not in persisted_error


def test_complete_zero_listing_run_submits_an_empty_snapshot() -> None:
    database = RecordingDatabase()
    source = ScriptedSource(actions=[[]])
    submissions: list[dict[str, object]] = []

    def accept_empty_snapshot(request: Request) -> Response:
        submissions.append(json.loads(request.content))
        return accepted_response(request)

    trigger_run(
        run_app(
            source=source.registered(),
            database=database,
            handler=accept_empty_snapshot,
        )
    )

    assert submissions == [
        {
            "contract_version": 1,
            "batch_reference": submissions[0]["batch_reference"],
            "source": "rightmove",
            "source_complete": True,
            "listings": [],
        }
    ]
    assert database.source_row["current_status"] == "idle"
    assert database.source_row["last_run_status"] == "success"
    assert database.source_row["error"] is None


def test_partial_source_run_submits_usable_listings_as_incomplete() -> None:
    database = RecordingDatabase()
    source = ScriptedSource(
        actions=[[canonical_listing()]],
        source_complete=False,
    )
    submissions: list[dict[str, object]] = []

    def accept_partial_snapshot(request: Request) -> Response:
        submissions.append(json.loads(request.content))
        return accepted_response(request)

    trigger_run(
        run_app(
            source=source.registered(),
            database=database,
            handler=accept_partial_snapshot,
        )
    )

    assert len(submissions) == 1
    assert submissions[0]["source"] == "rightmove"
    assert submissions[0]["source_complete"] is False
    submitted_listings = submissions[0]["listings"]
    assert isinstance(submitted_listings, list)
    assert len(submitted_listings) == 1
    assert database.source_row["last_run_status"] == "success"


def test_usable_subset_and_partial_ppr_rejection_succeed() -> None:
    database = RecordingDatabase()
    source = ScriptedSource(
        actions=[[canonical_listing("RM-usable"), canonical_listing("RM-rejected")]]
    )
    submissions: list[dict[str, object]] = []

    def partially_accept(request: Request) -> Response:
        submissions.append(json.loads(request.content))
        response = accepted_response(
            request,
            inserted_count=1,
            rejected_count=1,
        )
        return response

    trigger_run(
        run_app(
            source=source.registered(),
            database=database,
            handler=partially_accept,
        )
    )

    assert len(submissions) == 1
    assert len(submissions[0]["listings"]) == 2  # type: ignore[arg-type]
    assert database.source_row["current_status"] == "idle"
    assert database.source_row["last_run_status"] == "success"
    assert database.source_row["error"] is None
    assert database.success_outcome == {
        "submitted_count": 2,
        "inserted_count": 1,
        "updated_count": 0,
        "unchanged_count": 0,
        "rejected_count": 1,
        "ingestion_run_id": 101,
    }


def ppr_failure_cases() -> list[tuple[str, Callable[[Request], Response], str]]:
    def reject_batch(request: Request) -> Response:
        return Response(
            422,
            request=request,
            json={"error": "batch rejected", "authorization": "secret-token"},
        )

    def time_out(request: Request) -> Response:
        raise ReadTimeout(
            "timed out Authorization: Bearer secret-token",
            request=request,
        )

    def unavailable(request: Request) -> Response:
        raise ConnectError("PPR unavailable with secret-token", request=request)

    def malformed(_: Request) -> Response:
        return Response(202, content=b"<html>secret upstream response</html>")

    def failed_request(_: Request) -> Response:
        raise RuntimeError("unexpected request failure with secret-token")

    return [
        ("batch-rejection", reject_batch, "PPR ingestion request failed"),
        ("timeout", time_out, "PPR ingestion request failed"),
        ("unavailability", unavailable, "PPR ingestion request failed"),
        (
            "malformed-response",
            malformed,
            "PPR returned an invalid ingestion response",
        ),
        ("other-request-failure", failed_request, "PPR ingestion request failed"),
    ]


@pytest.mark.parametrize(
    ("_case", "handler", "expected_safe_error"),
    ppr_failure_cases(),
    ids=[case[0] for case in ppr_failure_cases()],
)
def test_ppr_failures_are_not_retried_and_record_only_safe_error(
    _case: str,
    handler: Callable[[Request], Response],
    expected_safe_error: str,
) -> None:
    database = RecordingDatabase()
    source = ScriptedSource(actions=[[canonical_listing("RM-sensitive-listing")]])
    requests: list[Request] = []

    def count_requests(request: Request) -> Response:
        requests.append(request)
        return handler(request)

    trigger_run(
        run_app(
            source=source.registered(),
            database=database,
            handler=count_requests,
        )
    )

    assert len(requests) == 1
    assert database.source_row["current_status"] == "idle"
    assert database.source_row["last_run_status"] == "failed"
    persisted_error = database.source_row["error"]
    assert persisted_error == expected_safe_error
    assert isinstance(persisted_error, str)
    assert len(persisted_error) <= 2000
    for sensitive_value in (
        "secret-token",
        "Authorization",
        "RM-sensitive-listing",
        "<html>",
        "listings",
    ):
        assert sensitive_value not in persisted_error


def test_a_later_success_clears_error_after_preserving_it_while_running() -> None:
    database = RecordingDatabase()
    source = ScriptedSource(
        actions=[
            RuntimeError("first run failed"),
            [canonical_listing("RM-recovered")],
        ],
        database=database,
    )

    def accept(request: Request) -> Response:
        return accepted_response(request)

    app = run_app(source=source.registered(), database=database, handler=accept)
    with TestClient(app) as client:
        first = client.post(RUN_PATH, headers=AUTHORIZATION)
        first_history = deepcopy(database.source_row)
        second = client.post(RUN_PATH, headers=AUTHORIZATION)

    assert first.status_code == second.status_code == 202
    assert first_history["last_run_status"] == "failed"
    assert first_history["error"] == "Source execution failed"
    assert source.observed_rows[1] == {
        **first_history,
        "current_status": "running",
    }
    assert database.source_row["last_run_status"] == "success"
    assert database.source_row["error"] is None


def test_failed_status_write_logs_both_run_and_database_failures(
    caplog: pytest.LogCaptureFixture,
) -> None:
    database = RecordingDatabase(
        failure_write_error=OSError("status database write failed")
    )
    source = ScriptedSource(actions=[RuntimeError("original source traceback detail")])

    def unexpected_submission(_: Request) -> Response:
        raise AssertionError("failed source must not be submitted")

    with caplog.at_level(logging.ERROR, logger="ppr_scraper.orchestration"):
        response = trigger_run(
            run_app(
                source=source.registered(),
                database=database,
                handler=unexpected_submission,
            )
        )

    batch_reference = response.json()["batch_reference"]
    assert database.source_row["current_status"] == "running"
    assert len(database.failure_completions) == 1
    assert "original source traceback detail" in caplog.text
    assert "status database write failed" in caplog.text
    assert batch_reference in caplog.text
    assert "Could not record failed source run after Source execution failed" in (
        caplog.text
    )


def test_real_rightmove_upstream_failure_is_recorded_safely(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = RecordingDatabase()
    requests: list[Request] = []

    class UnavailableRightmoveClient:
        async def discover_candidates(self) -> list[object]:
            raise SourceUpstreamError("original source traceback detail")

    monkeypatch.setattr(
        "ppr_scraper.sources.rightmove.integration.RightmoveClient",
        UnavailableRightmoveClient,
    )

    def unexpected_submission(request: Request) -> Response:
        requests.append(request)
        return Response(202, json={"status": "accepted"})

    trigger_run(
        run_app(
            source=SOURCE_REGISTRY["rightmove"],
            database=database,
            handler=unexpected_submission,
        )
    )

    assert requests == []
    assert database.source_row["current_status"] == "idle"
    assert database.source_row["last_run_status"] == "failed"
    assert database.source_row["error"] == "Source execution failed"
