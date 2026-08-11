"""Outbound transport for PPR's canonical property-ingestion boundary."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from httpx2 import AsyncClient
from pydantic import SecretStr

from ppr_scraper.contracts import IngestionBatchV1


class InvalidPprIngestionResponseError(RuntimeError):
    """PPR returned 2xx but did not acknowledge accepting the batch."""


class PprIngestionClient(Protocol):
    """Replaceable boundary for submitting one completed canonical batch."""

    async def submit_batch(self, batch: IngestionBatchV1) -> None: ...

    async def close(self) -> None: ...


@dataclass(slots=True)
class HttpPprIngestionClient:
    """Submit canonical batches to PPR with the outbound-only credential."""

    endpoint_url: str
    token: SecretStr
    http_client: AsyncClient = field(
        default_factory=lambda: AsyncClient(timeout=30.0),
        repr=False,
    )

    async def submit_batch(self, batch: IngestionBatchV1) -> None:
        """Send one request and require PPR's explicit acceptance acknowledgement.

        An accepted response may include listing-level rejection details. Those
        details do not fail the source run because PPR has retained the usable
        subset. Non-2xx responses and malformed acknowledgements remain fatal.
        """
        response = await self.http_client.post(
            self.endpoint_url,
            headers={
                "Authorization": f"Bearer {self.token.get_secret_value()}",
                "Content-Type": "application/json",
            },
            json=batch.model_dump(mode="json", exclude_none=False),
        )
        response.raise_for_status()
        try:
            response_body = response.json()
        except (UnicodeDecodeError, ValueError) as error:
            raise InvalidPprIngestionResponseError(
                "PPR returned a non-JSON ingestion response"
            ) from error

        if (
            not isinstance(response_body, dict)
            or response_body.get("status") != "accepted"
        ):
            raise InvalidPprIngestionResponseError(
                "PPR did not acknowledge accepting the ingestion batch"
            )

    async def close(self) -> None:
        """Release the application-owned HTTP connection pool."""
        await self.http_client.aclose()
