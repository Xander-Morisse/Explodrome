"""All settings. Each one is an environment variable with the same name in capitals."""

from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings

from .keeper import FIELDS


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
    musicbrainz_timeout_seconds: float = Field(12, gt=0)
    musicbrainz_cache_hours: float = Field(24, gt=0)
    musicbrainz_requests_per_second: float = Field(1, gt=0, le=50)
    musicbrainz_url: str = "https://musicbrainz.org"
    covers_url: str = "https://coverartarchive.org"

    slskd_url: str = ""
    slskd_api_key: str = ""
    slskd_formats: str = "flac,mp3"
    slskd_min_mp3_kbps: int = Field(256, ge=0)
    slskd_max_megabytes: float = Field(150, gt=0)
    slskd_prefer_hi_res: bool = False
    slskd_length_tolerance_seconds: float = Field(5, ge=0)
    slskd_avoid_words: str = "live,remix,cover,karaoke,instrumental,acoustic,demo,tribute"
    slskd_search_seconds: float = Field(12, gt=0)
    slskd_tries: int = Field(4, ge=1)
    slskd_stall_seconds: float = Field(15, gt=0)
    slskd_timeout_seconds: float = Field(180, gt=0, le=3600)
    slskd_min_free_megabytes: float = Field(1000, ge=0)
    slskd_downloads_at_once: int = Field(3, ge=1)
    slskd_folder: Path = Path("/slskd-downloads")
    # The proxy's own notes, and the songs that versions before 0.5 saved
    data_folder: Path = Path("/songs")
    music_folder: str = ""
    library_folder: Path = Path("/music")
    keep_as: str = "{artist}/{album}/{track} {title}"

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

    @field_validator("slskd_url")
    @classmethod
    def _check_optional_url(cls, value: str) -> str:
        return cls._check_url(value) if value else value

    @field_validator("slskd_formats")
    @classmethod
    def _check_formats(cls, value: str) -> str:
        parts = _parts(value)
        if not parts or not set(parts) <= {"flac", "mp3"}:
            raise ValueError("must be flac, mp3 or both, with the best one first")
        return ",".join(parts)

    @field_validator("keep_as")
    @classmethod
    def _check_pattern(cls, value: str) -> str:
        try:
            value.format(**dict.fromkeys(FIELDS, ""))
        except (KeyError, ValueError, IndexError) as error:
            names = ", ".join(f"{{{name}}}" for name in FIELDS)
            raise ValueError(f"can only use {names}") from error
        if "{title}" not in value.rpartition("/")[2]:
            raise ValueError("must have {title} in the last part")
        return value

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

    @property
    def formats(self) -> list[str]:
        return self.slskd_formats.split(",")

    @property
    def avoid_words(self) -> frozenset[str]:
        return frozenset(_parts(self.slskd_avoid_words))


def _parts(value: str) -> list[str]:
    return [part.strip().lower() for part in value.split(",") if part.strip()]
