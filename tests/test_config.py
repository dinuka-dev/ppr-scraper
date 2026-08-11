import pytest
from pydantic import ValidationError

from ppr_scraper.config import Settings

REQUIRED_ENVIRONMENT_VARIABLES = (
    "DATABASE_URL",
    "SCRAPER_API_TOKEN",
    "PPR_INGESTION_URL",
    "PPR_INGESTION_TOKEN",
)


def test_all_environment_values_are_required(monkeypatch: pytest.MonkeyPatch) -> None:
    for variable in REQUIRED_ENVIRONMENT_VARIABLES:
        monkeypatch.delenv(variable, raising=False)

    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None)

    missing_fields = {item["loc"][0] for item in error.value.errors()}
    assert missing_fields == {
        "database_url",
        "scraper_api_token",
        "ppr_ingestion_url",
        "ppr_ingestion_token",
    }


def test_inbound_and_outbound_credentials_are_distinct_settings() -> None:
    settings = Settings(
        database_url="postgresql://test:test@database.invalid:5432/ppr",
        scraper_api_token="inbound-token",
        ppr_ingestion_url="https://ppr.invalid/v1/property-batches",
        ppr_ingestion_token="outbound-token",
        _env_file=None,
    )

    assert settings.scraper_api_token.get_secret_value() == "inbound-token"
    assert settings.ppr_ingestion_token.get_secret_value() == "outbound-token"
    assert "inbound-token" not in repr(settings)
    assert "outbound-token" not in repr(settings)


@pytest.mark.parametrize("token_field", ["scraper_api_token", "ppr_ingestion_token"])
def test_credentials_cannot_be_empty(token_field: str) -> None:
    values = {
        "database_url": "postgresql://test:test@database.invalid:5432/ppr",
        "scraper_api_token": "inbound-token",
        "ppr_ingestion_url": "https://ppr.invalid/v1/property-batches",
        "ppr_ingestion_token": "outbound-token",
        token_field: "",
    }

    with pytest.raises(ValidationError):
        Settings(**values, _env_file=None)
