from __future__ import annotations

from collections.abc import Callable

import pytest
from httpx2 import AsyncClient, HTTPStatusError, MockTransport, Request, Response
from pydantic import SecretStr

from ppr_scraper.contracts import CanonicalListing, IngestionBatchV1
from ppr_scraper.ingestion import (
    HttpPprIngestionClient,
    InvalidPprIngestionResponseError,
)


def ingestion_batch() -> IngestionBatchV1:
    return IngestionBatchV1(
        contract_version=1,
        batch_reference="rightmove-accepted-batch",
        source="rightmove",
        source_complete=False,
        listings=[
            CanonicalListing(
                source="rightmove",
                source_listing_id="RM-1",
                listing_url="https://example.invalid/rightmove/RM-1",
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
        ],
    )


def ingestion_client(
    handler: Callable[[Request], Response],
) -> HttpPprIngestionClient:
    return HttpPprIngestionClient(
        endpoint_url="https://ppr.invalid/api/properties/ingestion",
        token=SecretStr("outbound-secret"),
        http_client=AsyncClient(transport=MockTransport(handler)),
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("rejected_count", "inserted_count"),
    [(0, 1), (1, 0)],
    ids=["clean-acceptance", "partial-acceptance"],
)
async def test_new_batch_acceptance_returns_validated_identity_and_counts(
    rejected_count: int,
    inserted_count: int,
) -> None:
    def accept(_: Request) -> Response:
        return Response(
            202,
            json={
                "status": "accepted",
                "ingestion_run_id": "84",
                "batch_reference": "rightmove-accepted-batch",
                "replayed": False,
                "received_count": 1,
                "inserted_count": inserted_count,
                "updated_count": 0,
                "unchanged_count": 0,
                "rejected_count": rejected_count,
                "listing_errors": [{"sensitive": "ignored"}],
            },
        )

    client = ingestion_client(accept)
    try:
        result = await client.submit_batch(ingestion_batch())
    finally:
        await client.close()

    assert result.ingestion_run_id == 84
    assert result.replayed is False
    assert result.received_count == 1
    assert result.inserted_count == inserted_count
    assert result.rejected_count == rejected_count


@pytest.mark.anyio
async def test_replay_acceptance_returns_retained_counts() -> None:
    def accept(_: Request) -> Response:
        return Response(
            200,
            json={
                "status": "accepted",
                "ingestion_run_id": "91",
                "batch_reference": "rightmove-accepted-batch",
                "replayed": True,
                "received_count": 7,
                "inserted_count": 0,
                "updated_count": 0,
                "unchanged_count": 7,
                "rejected_count": 0,
            },
        )

    client = ingestion_client(accept)
    try:
        result = await client.submit_batch(ingestion_batch())
    finally:
        await client.close()

    assert result.ingestion_run_id == 91
    assert result.replayed is True
    assert result.unchanged_count == 7
    assert result.rejected_count == 0


@pytest.mark.anyio
@pytest.mark.parametrize(
    "handler",
    [
        lambda _: Response(
            422,
            json={"sensitive": "rejected-response-content"},
        ),
        lambda _: Response(202, content=b"not-json-sensitive-content"),
        lambda _: Response(
            202,
            json={
                "status": "accepted",
                "ingestion_run_id": "not-an-id-sensitive-content",
                "batch_reference": "rightmove-accepted-batch",
                "replayed": False,
                "received_count": 1,
                "inserted_count": 1,
                "updated_count": 0,
                "unchanged_count": 0,
                "rejected_count": 0,
            },
        ),
        lambda _: Response(
            202,
            json={
                "status": "accepted",
                "ingestion_run_id": "84",
                "batch_reference": "different-sensitive-batch",
                "replayed": False,
                "received_count": 1,
                "inserted_count": 1,
                "updated_count": 0,
                "unchanged_count": 0,
                "rejected_count": 0,
            },
        ),
    ],
    ids=["non-2xx", "non-json", "malformed", "wrong-batch"],
)
async def test_invalid_acknowledgements_fail_without_response_content(
    handler: Callable[[Request], Response],
) -> None:
    client = ingestion_client(handler)
    try:
        with pytest.raises(
            (HTTPStatusError, InvalidPprIngestionResponseError)
        ) as captured:
            await client.submit_batch(ingestion_batch())
    finally:
        await client.close()

    assert "sensitive" not in str(captured.value)
    assert not (
        isinstance(captured.value, InvalidPprIngestionResponseError)
        and captured.value.__cause__ is not None
    )


@pytest.mark.anyio
async def test_inconsistent_counts_fail_without_being_treated_as_success() -> None:
    def accept_with_inconsistent_counts(_: Request) -> Response:
        return Response(
            202,
            json={
                "status": "accepted",
                "ingestion_run_id": "84",
                "batch_reference": "rightmove-accepted-batch",
                "replayed": False,
                "received_count": 1,
                "inserted_count": 1,
                "updated_count": 0,
                "unchanged_count": 0,
                "rejected_count": 1,
            },
        )

    client = ingestion_client(accept_with_inconsistent_counts)
    try:
        with pytest.raises(InvalidPprIngestionResponseError):
            await client.submit_batch(ingestion_batch())
    finally:
        await client.close()
