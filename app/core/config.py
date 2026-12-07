from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "RHV ERP API"
    environment: str = "development"
    database_url: str | None = None
    database_schema: str = "rhv"
    api_prefix: str = ""
    frontend_origins: list[str] = Field(default_factory=list)
    log_level: str = "INFO"
    jwt_secret: str | None = None
    access_token_minutes: int = 30

    @field_validator("api_prefix")
    @classmethod
    def normalize_api_prefix(cls, value: str) -> str:
        if not value or value == "/":
            return ""
        return "/" + value.strip("/")


@lru_cache
def get_settings() -> Settings:
    return Settings()

