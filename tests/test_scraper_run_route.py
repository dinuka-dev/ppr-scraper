from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from threading import Lock

import pytest
from fastapi.testclient import TestClient

from ppr_scraper.app import ApplicationDependencies, create_app
from ppr_scraper.config import Settings
from ppr_scraper.contracts import CanonicalListing, IngestionBatchV1
from ppr_scraper.database import SourceRunClaim
from ppr_scraper.ingestion import PprIngestionAcceptance
from ppr_scraper.sources import RegisteredSource, SourceRunResult

AUTHORIZATION = {"Authorization": "Bearer inbound-test-token"}


def settings() -> Settings:
    return Settings(
        database_url="postgresql://test:test@database.invalid:5432/ppr",
        scraper_api_token="inbound-test-token",
        ppr_ingestion_url="https://ppr.invalid/v1/property-batches",
        ppr_ingestion_token="outbound-test-token",
        _env_file=None,
    )


def canonical_listing(source: str) -> CanonicalListing:
    return CanonicalListing(
        source=source,
        source_listing_id=f"{source}-1",
        listing_url=f"https://example.invalid/{source}/1",
        observed_at="2026-08-13T09:30:00Z",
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
    states: dict[str, tuple[bool, str]]
    claims: list[str] = field(default_factory=list)
    completions: list[str] = field(default_factory=list)

    async def start(self, _: tuple[str, ...]) -> None:
        pass

    async def close(self) -> None:
        pass

    async def claim_source_run(self, source_name: str) -> SourceRunClaim | None:
        self.claims.append(source_name)
        enabled, current_status = self.states[source_name]
        if not enabled or current_status != "idle":
            return None
        self.states[source_name] = (enabled, "running")
        return SourceRunClaim(
            source_name=source_name,
            started_at=datetime(2026, 8, 13, 6, 30, tzinfo=UTC),
            batch_reference=f"{source_name}-accepted",
        )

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
        enabled, _ = self.states[source_name]
        self.states[source_name] = (enabled, "idle")
        self.completions.append(source_name)
        assert submitted_count == inserted_count == 1
        assert updated_count == 0
        assert unchanged_count == 0
        assert rejected_count == 0
        assert ingestion_run_id > 0

    async def complete_source_failure(
        self, source_name: str, completed_at: datetime, error: str
    ) -> None:
        raise AssertionError((source_name, completed_at, error))


@dataclass
class OneWinnerDatabase(RecordingDatabase):
    claim_lock: Lock = field(default_factory=Lock)
    winner_claimed: bool = False

    async def claim_source_run(self, source_name: str) -> SourceRunClaim | None:
        with self.claim_lock:
            self.claims.append(source_name)
            if self.winner_claimed:
                return None
            self.winner_claimed = True

        return SourceRunClaim(
            source_name=source_name,
            started_at=datetime(2026, 8, 13, 6, 30, tzinfo=UTC),
            batch_reference=f"{source_name}-only-winner",
        )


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
            inserted_count=len(batch.listings),
            updated_count=0,
            unchanged_count=0,
            rejected_count=0,
        )

    async def close(self) -> None:
        pass


@dataclass
class RecordingSource:
    slug: str
    calls: int = 0

    async def scrape_all(self) -> SourceRunResult:
        self.calls += 1
        return SourceRunResult(
            listings=[canonical_listing(self.slug)],
            source_complete=True,
        )

    async def fetch_listing(self, _: str) -> CanonicalListing:
        raise AssertionError("full run used listing inspection")

    def registered(self) -> RegisteredSource:
        return RegisteredSource(
            slug=self.slug,
            name=self.slug.title(),
            scrape_all=self.scrape_all,
            fetch_listing=self.fetch_listing,
        )


def run_app(
    database: RecordingDatabase,
    ingestion_client: RecordingIngestionClient,
    sources: dict[str, RecordingSource],
):
    return create_app(
        dependencies=ApplicationDependencies(
            settings=settings(),
            sources={slug: source.registered() for slug, source in sources.items()},
            database=database,
            ingestion_client=ingestion_client,
        )
    )


def test_generic_and_rightmove_compatibility_paths_share_start_behavior() -> None:
    database = RecordingDatabase(
        states={
            "rightmove": (True, "idle"),
            "lsh": (True, "idle"),
            "savills": (True, "idle"),
            "vailwilliams": (True, "idle"),
        }
    )
    ingestion = RecordingIngestionClient()
    sources = {
        "rightmove": RecordingSource("rightmove"),
        "lsh": RecordingSource("lsh"),
        "savills": RecordingSource("savills"),
        "vailwilliams": RecordingSource("vailwilliams"),
    }

    with TestClient(run_app(database, ingestion, sources)) as client:
        compatibility = client.post("/v1/scrapers/rightmove/run", headers=AUTHORIZATION)
        generic = client.post("/v1/scrapers/lsh/run", headers=AUTHORIZATION)
        savills = client.post("/v1/scrapers/savills/run", headers=AUTHORIZATION)
        vailwilliams = client.post(
            "/v1/scrapers/vailwilliams/run", headers=AUTHORIZATION
        )

    assert (
        compatibility.status_code
        == generic.status_code
        == savills.status_code
        == vailwilliams.status_code
        == 202
    )
    assert compatibility.json() == {
        "source": "rightmove",
        "started_at": "2026-08-13T06:30:00Z",
        "batch_reference": "rightmove-accepted",
    }
    assert generic.json() == {
        "source": "lsh",
        "started_at": "2026-08-13T06:30:00Z",
        "batch_reference": "lsh-accepted",
    }
    assert savills.json() == {
        "source": "savills",
        "started_at": "2026-08-13T06:30:00Z",
        "batch_reference": "savills-accepted",
    }
    assert vailwilliams.json() == {
        "source": "vailwilliams",
        "started_at": "2026-08-13T06:30:00Z",
        "batch_reference": "vailwilliams-accepted",
    }
    assert database.claims == ["rightmove", "lsh", "savills", "vailwilliams"]
    assert database.completions == ["rightmove", "lsh", "savills", "vailwilliams"]
    assert all(source.calls == 1 for source in sources.values())
    assert [batch.batch_reference for batch in ingestion.batches] == [
        "rightmove-accepted",
        "lsh-accepted",
        "savills-accepted",
        "vailwilliams-accepted",
    ]
    assert [batch.source for batch in ingestion.batches] == [
        "rightmove",
        "lsh",
        "savills",
        "vailwilliams",
    ]
    assert all(batch.source_complete for batch in ingestion.batches)


def test_concurrent_public_starts_have_one_winner_and_schedule_once() -> None:
    database = OneWinnerDatabase(states={"rightmove": (True, "idle")})
    ingestion = RecordingIngestionClient()
    source = RecordingSource("rightmove")

    with (
        TestClient(run_app(database, ingestion, {"rightmove": source})) as client,
        ThreadPoolExecutor(max_workers=2) as executor,
    ):
        responses = tuple(
            executor.map(
                lambda _: client.post(
                    "/v1/scrapers/rightmove/run",
                    headers=AUTHORIZATION,
                ),
                range(2),
            )
        )

    assert sorted(response.status_code for response in responses) == [202, 409]
    accepted = next(response for response in responses if response.status_code == 202)
    conflict = next(response for response in responses if response.status_code == 409)
    assert accepted.json() == {
        "source": "rightmove",
        "started_at": "2026-08-13T06:30:00Z",
        "batch_reference": "rightmove-only-winner",
    }
    assert conflict.json() == {"detail": "Rightmove is disabled or already running"}
    assert database.claims == ["rightmove", "rightmove"]
    assert source.calls == 1
    assert len(ingestion.batches) == 1


@pytest.mark.parametrize(
    ("source_name", "state"),
    [("disabled", (False, "idle")), ("busy", (True, "running"))],
)
def test_generic_start_rejects_ineligible_sources_without_scheduling(
    source_name: str,
    state: tuple[bool, str],
) -> None:
    database = RecordingDatabase(states={source_name: state})
    ingestion = RecordingIngestionClient()
    source = RecordingSource(source_name)

    with TestClient(run_app(database, ingestion, {source_name: source})) as client:
        response = client.post(f"/v1/scrapers/{source_name}/run", headers=AUTHORIZATION)

    assert response.status_code == 409
    assert response.json() == {
        "detail": f"{source_name.title()} is disabled or already running"
    }
    assert database.claims == [source_name]
    assert source.calls == 0
    assert ingestion.batches == []


def test_unknown_source_is_not_found_before_database_access() -> None:
    database = RecordingDatabase(states={"rightmove": (True, "idle")})
    ingestion = RecordingIngestionClient()
    source = RecordingSource("rightmove")

    with TestClient(run_app(database, ingestion, {"rightmove": source})) as client:
        response = client.post("/v1/scrapers/unknown/run", headers=AUTHORIZATION)

    assert response.status_code == 404
    assert response.json() == {"detail": "Scraper source not found"}
    assert database.claims == []
    assert source.calls == 0
    assert ingestion.batches == []
