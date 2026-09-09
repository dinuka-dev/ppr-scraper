from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field

import pytest
from fastapi.testclient import TestClient

from ppr_scraper.app import ApplicationDependencies, create_app
from ppr_scraper.config import Settings
from ppr_scraper.contracts import CanonicalListing
from ppr_scraper.sources import SOURCE_REGISTRY, RegisteredSource
from ppr_scraper.sources.errors import (
    SourceListingNotFoundError,
    SourceUpstreamError,
)

LISTING_PATH = "/v1/scrapers/rightmove/listings/RM-123"
AUTHORIZATION = {"Authorization": "Bearer inbound-test-token"}


def canonical_rightmove_listing(listing_id: str = "RM-123") -> CanonicalListing:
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
class FakeRightmove:
    result: CanonicalListing | None = None
    error: Exception | None = None
    fetched_ids: list[str] = field(default_factory=list)
    complete_scrape_count: int = 0

    async def scrape_all(self) -> list[CanonicalListing]:
        self.complete_scrape_count += 1
        raise AssertionError("single-listing inspection started a complete scrape")

    async def fetch_listing(self, listing_id: str) -> CanonicalListing:
        self.fetched_ids.append(listing_id)
        if self.error is not None:
            raise self.error
        assert self.result is not None
        return self.result

    def registered(
        self,
        *,
        slug: str = "rightmove",
        name: str | None = None,
    ) -> RegisteredSource:
        return RegisteredSource(
            slug=slug,
            name=name,
            scrape_all=self.scrape_all,
            fetch_listing=self.fetch_listing,
        )


@dataclass
class RecordingStatusDatabase:
    source_row: dict[str, object] = field(
        default_factory=lambda: {
            "source_name": "rightmove",
            "current_status": "idle",
            "last_run_status": "failed",
            "last_run": "2026-08-09T10:00:00Z",
            "error": "previous safe error",
            "enabled": False,
        }
    )
    status_reads: list[str] = field(default_factory=list)
    started_with: list[tuple[str, ...]] = field(default_factory=list)
    close_count: int = 0

    async def start(self, registered_source_names: tuple[str, ...]) -> None:
        self.started_with.append(registered_source_names)

    async def close(self) -> None:
        self.close_count += 1

    async def get_source_current_status(self, source_name: str) -> str:
        self.status_reads.append(source_name)
        return str(self.source_row["current_status"])


def listing_app(
    source: FakeRightmove,
    database: RecordingStatusDatabase,
    *,
    source_name: str = "rightmove",
    source_label: str | None = None,
):
    return create_app(
        dependencies=ApplicationDependencies(
            settings=Settings(
                database_url="postgresql://test:test@database.invalid:5432/ppr",
                scraper_api_token="inbound-test-token",
                ppr_ingestion_url="https://ppr.invalid/v1/property-batches",
                ppr_ingestion_token="outbound-test-token",
                _env_file=None,
            ),
            sources={
                source_name: source.registered(slug=source_name, name=source_label)
            },
            database=database,
        )
    )


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong-token"},
        {"Authorization": "Basic inbound-test-token"},
    ],
)
def test_authentication_is_rejected_before_status_or_source_access(
    headers: dict[str, str],
) -> None:
    source = FakeRightmove(result=canonical_rightmove_listing())
    database = RecordingStatusDatabase()

    with TestClient(listing_app(source, database)) as client:
        response = client.get(LISTING_PATH, headers=headers)

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert database.status_reads == []
    assert source.fetched_ids == []


def test_disabled_rightmove_can_return_one_canonical_listing_fetch_only() -> None:
    listing = canonical_rightmove_listing()
    source = FakeRightmove(result=listing)
    database = RecordingStatusDatabase()
    original_source_row = deepcopy(database.source_row)

    with TestClient(listing_app(source, database)) as client:
        response = client.get(LISTING_PATH, headers=AUTHORIZATION)

    assert response.status_code == 200
    assert response.json() == listing.model_dump(mode="json")
    assert source.fetched_ids == ["RM-123"]
    assert source.complete_scrape_count == 0
    assert database.status_reads == ["rightmove"]
    assert database.source_row == original_source_row


def test_generic_savills_route_uses_the_registered_fetch_only_operation() -> None:
    listing_id = "GB0455L301285"
    listing = canonical_rightmove_listing(listing_id).model_copy(
        update={
            "source": "savills",
            "listing_url": f"https://search.savills.com/property-detail/{listing_id}",
        }
    )
    source = FakeRightmove(result=listing)
    database = RecordingStatusDatabase()
    database.source_row["source_name"] = "savills"
    original_source_row = deepcopy(database.source_row)

    with TestClient(
        listing_app(
            source,
            database,
            source_name="savills",
            source_label="Savills",
        )
    ) as client:
        response = client.get(
            f"/v1/scrapers/savills/listings/{listing_id}",
            headers=AUTHORIZATION,
        )

    assert response.status_code == 200
    assert response.json() == listing.model_dump(mode="json")
    assert source.fetched_ids == [listing_id]
    assert source.complete_scrape_count == 0
    assert database.status_reads == ["savills"]
    assert database.source_row == original_source_row


@pytest.mark.parametrize(
    ("source_error", "expected_status", "expected_detail"),
    [
        (SourceListingNotFoundError("missing"), 404, "Savills listing not found"),
        (
            SourceUpstreamError("private upstream detail"),
            502,
            "Savills could not be accessed or interpreted",
        ),
    ],
)
def test_generic_savills_route_keeps_safe_source_failure_semantics(
    source_error: Exception,
    expected_status: int,
    expected_detail: str,
) -> None:
    source = FakeRightmove(error=source_error)
    database = RecordingStatusDatabase()
    database.source_row["source_name"] = "savills"

    with TestClient(
        listing_app(
            source,
            database,
            source_name="savills",
            source_label="Savills",
        )
    ) as client:
        response = client.get(
            "/v1/scrapers/savills/listings/GB0455L301285",
            headers=AUTHORIZATION,
        )

    assert response.status_code == expected_status
    assert response.json() == {"detail": expected_detail}
    assert "private" not in response.text
    assert source.fetched_ids == ["GB0455L301285"]


def test_generic_vailwilliams_route_uses_the_registered_fetch_only_operation() -> None:
    listing_id = "48213"
    listing = canonical_rightmove_listing(listing_id).model_copy(
        update={
            "source": "vailwilliams",
            "listing_url": f"https://www.vailwilliams.com/property/{listing_id}",
        }
    )
    source = FakeRightmove(result=listing)
    database = RecordingStatusDatabase()
    database.source_row["source_name"] = "vailwilliams"
    original_source_row = deepcopy(database.source_row)

    with TestClient(
        listing_app(
            source,
            database,
            source_name="vailwilliams",
            source_label="Vail Williams",
        )
    ) as client:
        response = client.get(
            f"/v1/scrapers/vailwilliams/listings/{listing_id}",
            headers=AUTHORIZATION,
        )

    assert response.status_code == 200
    assert response.json() == listing.model_dump(mode="json")
    assert source.fetched_ids == [listing_id]
    assert source.complete_scrape_count == 0
    assert database.status_reads == ["vailwilliams"]
    assert database.source_row == original_source_row


@pytest.mark.parametrize(
    ("source_error", "expected_status", "expected_detail"),
    [
        (SourceListingNotFoundError("missing"), 404, "Vail Williams listing not found"),
        (
            SourceUpstreamError("private upstream detail"),
            502,
            "Vail Williams could not be accessed or interpreted",
        ),
    ],
)
def test_generic_vailwilliams_route_keeps_safe_source_failure_semantics(
    source_error: Exception,
    expected_status: int,
    expected_detail: str,
) -> None:
    source = FakeRightmove(error=source_error)
    database = RecordingStatusDatabase()
    database.source_row["source_name"] = "vailwilliams"

    with TestClient(
        listing_app(
            source,
            database,
            source_name="vailwilliams",
            source_label="Vail Williams",
        )
    ) as client:
        response = client.get(
            "/v1/scrapers/vailwilliams/listings/48213",
            headers=AUTHORIZATION,
        )

    assert response.status_code == expected_status
    assert response.json() == {"detail": expected_detail}
    assert "private" not in response.text
    assert source.fetched_ids == ["48213"]


def test_listing_url_is_not_accepted_in_place_of_a_stable_listing_id() -> None:
    source = FakeRightmove(result=canonical_rightmove_listing())
    database = RecordingStatusDatabase()
    url_shaped_path = (
        "/v1/scrapers/rightmove/listings/"
        "https%3A%2F%2Fwww.rightmove.co.uk%2Fproperties%2F123456"
    )

    with TestClient(listing_app(source, database)) as client:
        response = client.get(url_shaped_path, headers=AUTHORIZATION)

    assert response.status_code == 404
    assert database.status_reads == []
    assert source.fetched_ids == []


def test_reserved_or_running_full_run_blocks_listing_fetch() -> None:
    source = FakeRightmove(result=canonical_rightmove_listing())
    database = RecordingStatusDatabase()
    database.source_row["current_status"] = "running"
    original_source_row = deepcopy(database.source_row)

    with TestClient(listing_app(source, database)) as client:
        response = client.get(LISTING_PATH, headers=AUTHORIZATION)

    assert response.status_code == 409
    assert response.json() == {
        "detail": "Rightmove has a full run reserved or in progress"
    }
    assert source.fetched_ids == []
    assert database.source_row == original_source_row


def test_reserved_or_running_vailwilliams_full_run_blocks_listing_fetch() -> None:
    source = FakeRightmove(result=canonical_rightmove_listing())
    database = RecordingStatusDatabase()
    database.source_row["source_name"] = "vailwilliams"
    database.source_row["current_status"] = "running"
    original_source_row = deepcopy(database.source_row)

    with TestClient(
        listing_app(
            source,
            database,
            source_name="vailwilliams",
            source_label="Vail Williams",
        )
    ) as client:
        response = client.get(
            "/v1/scrapers/vailwilliams/listings/48213",
            headers=AUTHORIZATION,
        )

    assert response.status_code == 409
    assert response.json() == {
        "detail": "Vail Williams has a full run reserved or in progress"
    }
    assert source.fetched_ids == []
    assert database.source_row == original_source_row


@pytest.mark.parametrize(
    ("source_error", "expected_status", "expected_detail"),
    [
        (
            SourceListingNotFoundError("missing"),
            404,
            "Rightmove listing not found",
        ),
        (
            SourceUpstreamError("temporary upstream failure"),
            502,
            "Rightmove could not be accessed or interpreted",
        ),
    ],
)
def test_source_failures_have_distinct_safe_http_outcomes(
    source_error: Exception,
    expected_status: int,
    expected_detail: str,
) -> None:
    source = FakeRightmove(error=source_error)
    database = RecordingStatusDatabase()

    with TestClient(listing_app(source, database)) as client:
        response = client.get(LISTING_PATH, headers=AUTHORIZATION)

    assert response.status_code == expected_status
    assert response.json() == {"detail": expected_detail}
    assert source.fetched_ids == ["RM-123"]


def test_real_source_rejects_invalid_id_without_a_live_request() -> None:
    database = RecordingStatusDatabase()
    dependencies = ApplicationDependencies(
        settings=Settings(
            database_url="postgresql://test:test@database.invalid:5432/ppr",
            scraper_api_token="inbound-test-token",
            ppr_ingestion_url="https://ppr.invalid/v1/property-batches",
            ppr_ingestion_token="outbound-test-token",
            _env_file=None,
        ),
        sources=SOURCE_REGISTRY,
        database=database,
    )

    with TestClient(create_app(dependencies=dependencies)) as client:
        response = client.get(LISTING_PATH, headers=AUTHORIZATION)

    assert response.status_code == 404
    assert response.json() == {"detail": "Rightmove listing not found"}


def test_registered_savills_route_rejects_invalid_id_without_a_live_request() -> None:
    database = RecordingStatusDatabase()
    database.source_row["source_name"] = "savills"
    dependencies = ApplicationDependencies(
        settings=Settings(
            database_url="postgresql://test:test@database.invalid:5432/ppr",
            scraper_api_token="inbound-test-token",
            ppr_ingestion_url="https://ppr.invalid/v1/property-batches",
            ppr_ingestion_token="outbound-test-token",
            _env_file=None,
        ),
        sources=SOURCE_REGISTRY,
        database=database,
    )

    with TestClient(create_app(dependencies=dependencies)) as client:
        response = client.get(
            "/v1/scrapers/savills/listings/not_a_listing_id",
            headers=AUTHORIZATION,
        )

    assert response.status_code == 404
    assert response.json() == {"detail": "Savills listing not found"}
    assert database.status_reads == ["savills"]


def test_registered_vailwilliams_route_rejects_invalid_id_without_a_live_request() -> (
    None
):
    database = RecordingStatusDatabase()
    database.source_row["source_name"] = "vailwilliams"
    dependencies = ApplicationDependencies(
        settings=Settings(
            database_url="postgresql://test:test@database.invalid:5432/ppr",
            scraper_api_token="inbound-test-token",
            ppr_ingestion_url="https://ppr.invalid/v1/property-batches",
            ppr_ingestion_token="outbound-test-token",
            _env_file=None,
        ),
        sources=SOURCE_REGISTRY,
        database=database,
    )

    with TestClient(create_app(dependencies=dependencies)) as client:
        response = client.get(
            "/v1/scrapers/vailwilliams/listings/not_a_listing_id",
            headers=AUTHORIZATION,
        )

    assert response.status_code == 404
    assert response.json() == {"detail": "Vail Williams listing not found"}
    assert database.status_reads == ["vailwilliams"]
