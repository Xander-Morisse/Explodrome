"""All settings. Each one is an environment variable with the same name in capitals."""

from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    navidrome_url: str = "http://navidrome:4533"
    port: int = Field(4544, ge=1, le=65535)
    log_level: str = "INFO"
    connect_timeout_seconds: float = Field(10, gt=0)

    musicbrainz: Literal["fallback", "always", "off"] = "fallback"
    musicbrainz_contact: str = ""
    musicbrainz_songs: int = Field(20, ge=0, le=100)
    musicbrainz_albums: int = Field(10, ge=0, le=100)
    musicbrainz_artists: int = Field(5, ge=0, le=25)
    musicbrainz_album_types: str = "album,ep,single"
    musicbrainz_min_letters: int = Field(2, ge=1)
    musicbrainz_timeout_seconds: float = Field(10, gt=0)
    musicbrainz_cache_hours: float = Field(24, gt=0)
    musicbrainz_requests_per_second: float = Field(1, gt=0, le=50)
    musicbrainz_url: str = "https://musicbrainz.org"
    covers_url: str = "https://coverartarchive.org"

    wait_test: bool = False
    wait_test_query: str = Field("wait test", min_length=1)
    wait_test_seconds: str = "5,15,30,60"
    wait_test_reset_seconds: float = Field(30, ge=0)

    @field_validator("navidrome_url", "musicbrainz_url", "covers_url")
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

    @field_validator("musicbrainz_album_types")
    @classmethod
    def _check_types(cls, value: str) -> str:
        parts = [part.strip().lower() for part in value.split(",")]
        if not set(parts) <= {"album", "ep", "single", "broadcast", "other"}:
            raise ValueError("must be a list of album, ep, single, broadcast and other")
        return ",".join(parts)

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

    @property
    def album_types(self) -> list[str]:
        return self.musicbrainz_album_types.split(",")
