"""All settings. Each one is an environment variable that starts with PLACEHOLDER_NAME_."""

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PLACEHOLDER_NAME_")

    navidrome_url: str = "http://navidrome:4533"
    port: int = Field(4544, ge=1, le=65535)
    log_level: str = "INFO"
    connect_timeout_seconds: float = Field(10, gt=0)

    wait_test: bool = False
    wait_test_query: str = Field("placeholder name wait test", min_length=1)
    wait_test_seconds: str = "5,15,30,60"
    wait_test_reset_seconds: float = Field(30, ge=0)

    @field_validator("navidrome_url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("must start with http:// or https://")
        return value.rstrip("/")

    @field_validator("log_level")
    @classmethod
    def _check_level(cls, value: str) -> str:
        if value.upper() not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
            raise ValueError("must be DEBUG, INFO, WARNING or ERROR")
        return value.upper()

    @field_validator("wait_test_seconds")
    @classmethod
    def _check_waits(cls, value: str) -> str:
        parts = [part.strip() for part in value.split(",")]
        if not all(part.isdigit() and 1 <= int(part) <= 600 for part in parts):
            raise ValueError("must be whole seconds from 1 to 600, separated by commas")
        return ",".join(parts)

    @property
    def waits(self) -> list[int]:
        return [int(part) for part in self.wait_test_seconds.split(",")]
