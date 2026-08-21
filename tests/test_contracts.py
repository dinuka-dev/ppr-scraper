import pytest
from pydantic import ValidationError

from ppr_scraper.contracts import CanonicalListing, IngestionBatchV1


def canonical_listing(**overrides: object) -> CanonicalListing:
    values = {
        "source": "example-source",
        "source_listing_id": "listing-123",
        "listing_url": "https://example.com/properties/listing-123",
        "observed_at": "2026-08-10T09:30:00+05:30",
        "status": "unavailable",
        "listed_at": None,
        "source_updated_at": None,
        "address": None,
        "postcode": None,
        "local_authority": None,
        "region": None,
        "latitude": None,
        "longitude": None,
        "sector": None,
        "sub_sector": None,
        "property_type": None,
        "transaction_type": "unknown",
        "tenure": "unknown",
        "price": None,
        "price_qualifier": None,
        "property_size_sqft": None,
        "site_area_acres": None,
        "parking_spaces": None,
        "parking_description": None,
        "description": None,
        "key_features": [],
        "image_url": None,
    }
    values.update(overrides)
    return CanonicalListing.model_validate(values)


def test_version_1_batch_serializes_the_canonical_wire_shape() -> None:
    listing = canonical_listing()

    batch = IngestionBatchV1(
        contract_version=1,
        batch_reference="example-source-20260810",
        source="example-source",
        source_complete=True,
        listings=[listing],
    )

    assert batch.model_dump(mode="json", exclude_none=False) == {
        "contract_version": 1,
        "batch_reference": "example-source-20260810",
        "source": "example-source",
        "source_complete": True,
        "listings": [
            {
                "source": "example-source",
                "source_listing_id": "listing-123",
                "listing_url": "https://example.com/properties/listing-123",
                "observed_at": "2026-08-10T09:30:00+05:30",
                "status": "unavailable",
                "listed_at": None,
                "source_updated_at": None,
                "address": None,
                "postcode": None,
                "local_authority": None,
                "region": None,
                "latitude": None,
                "longitude": None,
                "sector": None,
                "sub_sector": None,
                "property_type": None,
                "transaction_type": "unknown",
                "tenure": "unknown",
                "price": None,
                "price_qualifier": None,
                "property_size_sqft": None,
                "site_area_acres": None,
                "parking_spaces": None,
                "parking_description": None,
                "description": None,
                "key_features": [],
                "image_url": None,
            }
        ],
    }


def test_source_diagnostics_is_omitted_when_absent_and_retained_when_present() -> None:
    absent = canonical_listing()
    present = canonical_listing(source_diagnostics={"adapter_version": 3})

    assert "source_diagnostics" not in absent.model_dump(mode="json")
    assert present.model_dump(mode="json")["source_diagnostics"] == {
        "adapter_version": 3
    }

    with pytest.raises(ValidationError):
        canonical_listing(source_diagnostics=None)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("status", "sold"),
        ("transaction_type", "sale"),
        ("tenure", "virtual_freehold"),
    ],
)
def test_source_specific_vocabulary_is_rejected(field: str, value: str) -> None:
    with pytest.raises(ValidationError):
        canonical_listing(**{field: value})


def test_contract_version_is_required_and_fixed_at_one() -> None:
    listing = canonical_listing()

    with pytest.raises(ValidationError):
        IngestionBatchV1(
            contract_version=2,
            batch_reference="unsupported-contract",
            source="example-source",
            source_complete=True,
            listings=[listing],
        )


def test_available_listing_requires_canonical_address_and_size() -> None:
    with pytest.raises(ValidationError):
        canonical_listing(status="available")

    listing = canonical_listing(
        status="available",
        address="1 Canonical Street, London",
        property_size_sqft=1.0,
    )

    assert listing.status == "available"
