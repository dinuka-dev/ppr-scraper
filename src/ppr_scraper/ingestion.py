"""Outbound transport for PPR's canonical property-ingestion boundary."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Protocol, Self

from httpx2 import AsyncClient
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)

from ppr_scraper.contracts import IngestionBatchV1


class InvalidPprIngestionResponseError(RuntimeError):
    """PPR returned 2xx but did not acknowledge accepting the batch."""


class PprIngestionAcceptance(BaseModel):
    """Validated details from PPR's accepted property-batch acknowledgement."""

    model_config = ConfigDict(extra="ignore", frozen=True, strict=True)

    status: Literal["accepted"]
    batch_id: int = Field(gt=0, le=9_223_372_036_854_775_807)
    batch_reference: str
    replayed: bool
    received_count: int | None = Field(default=None, ge=0)
    inserted_count: int | None = Field(default=None, ge=0)
    rejected_count: int | None = Field(default=None, ge=0)
    property_count: int | None = Field(default=None, ge=0)

    @field_validator("batch_id", mode="before")
    @classmethod
    def normalize_postgres_bigint(cls, value: object) -> object:
        """Accept node-postgres' decimal-string encoding for a BIGINT identity."""
        if isinstance(value, str) and value.isascii() and value.isdecimal():
            return int(value)
        return value

    @field_validator("batch_reference")
    @classmethod
    def batch_reference_must_not_be_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("batch_reference must not be blank")
        return value

    @model_validator(mode="after")
    def acknowledgement_counts_match_replay_state(self) -> Self:
        if self.replayed:
            if self.property_count is None:
                raise ValueError("replay acknowledgements require property_count")
        elif (
            self.received_count is None
            or self.inserted_count is None
            or self.rejected_count is None
        ):
            raise ValueError(
                "new-batch acknowledgements require received, inserted, "
                "and rejected counts"
            )
        return self

    @property
    def imported_count(self) -> int:
        """Return the count PPR confirms is staged in the accepted batch."""
        count = self.property_count if self.replayed else self.inserted_count
        if count is None:  # guarded by acknowledgement_counts_match_replay_state
            raise AssertionError("validated acknowledgement has no imported count")
        return count


class PprIngestionClient(Protocol):
    """Replaceable boundary for submitting one completed canonical batch."""

    async def submit_batch(self, batch: IngestionBatchV1) -> PprIngestionAcceptance: ...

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

    async def submit_batch(self, batch: IngestionBatchV1) -> PprIngestionAcceptance:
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
        except (UnicodeDecodeError, ValueError):
            raise InvalidPprIngestionResponseError(
                "PPR returned a non-JSON ingestion response"
            ) from None

        try:
            acceptance = PprIngestionAcceptance.model_validate(response_body)
        except ValidationError:
            raise InvalidPprIngestionResponseError(
                "PPR did not acknowledge accepting the ingestion batch"
            ) from None

        if acceptance.batch_reference != batch.batch_reference:
            raise InvalidPprIngestionResponseError(
                "PPR acknowledged a different ingestion batch"
            )

        return acceptance

    async def close(self) -> None:
        """Release the application-owned HTTP connection pool."""
        await self.http_client.aclose()
