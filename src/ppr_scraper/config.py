from typing import Annotated

from pydantic import AnyHttpUrl, Field, PostgresDsn, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Required deployment configuration for the scraper service."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        frozen=True,
    )

    database_url: PostgresDsn
    scraper_api_token: Annotated[SecretStr, Field(min_length=1)]
    ppr_ingestion_url: AnyHttpUrl
    ppr_ingestion_token: Annotated[SecretStr, Field(min_length=1)]
