"""Keeps a downloaded song: copies it into the music library when it is liked or put in a playlist.

Navidrome gives the song an ID of its own once it has noticed the file. The like or the playlist
change is passed on then, and from that moment requests for the old ID go to the real song.
"""

import asyncio
import json
import logging
import re
import shutil
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import anyio

from . import tags
from .downloads import DownloadFailed, Downloads
from .musicbrainz import MusicBrainzError

log = logging.getLogger("placeholder_name.keeper")

# Something to do with the song once Navidrome has it. Gets Navidrome's ID for it.
Wish = Callable[[str], Awaitable[bool]]
# Finds the Navidrome ID of a song, with the login of the user who wants to keep it.
Find = Callable[[dict], Awaitable[str | None]]

FIELDS = ("artist", "album", "year", "track", "title")
_LOOK_EVERY_SECONDS = 3
_LOOK_FOR_SECONDS = 900
_SCAN_AFTER_SECONDS = 20
_FORBIDDEN = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


class Keeper:
    def __init__(self, downloads: Downloads, library: Path, pattern: str, notes: Path):
        self._downloads = downloads
        self._library = library
        self._pattern = pattern
        self._notes = notes
        # Per song: where it is now ("path"), and Navidrome's ID for it ("id") once known.
        self._kept: dict[str, dict[str, str]] = {}
        self._wishes: dict[str, dict[str, Wish]] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}

    def start(self) -> None:
        try:
            self._kept = json.loads(self._notes.read_text())
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as error:
            log.error("Could not read which songs were kept: %s", error)
        try:
            probe = self._library / ".placeholder-name-test"
            probe.touch()
            probe.unlink()
        except OSError:
            log.error("CANNOT WRITE to the music library. Check MUSIC_FOLDER and PROXY_USER")

    async def close(self) -> None:
        for task in self._tasks.values():
            task.cancel()
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)

    # --- Songs that were kept before ---

    def navidrome_id(self, song_id: str) -> str | None:
        return self._kept.get(song_id, {}).get("id")

    def path(self, song_id: str) -> Path | None:
        """The file, for as long as Navidrome does not know the song yet."""
        place = self._kept.get(song_id, {}).get("path")
        return Path(place) if place and Path(place).is_file() else None

    def forget(self, song_id: str) -> None:
        """The song is not in the library any more, so it can be downloaded again."""
        if self._kept.pop(song_id, None):
            self._save()

    # --- Keeping a song ---

    def wants(self, song_id: str) -> set[str]:
        """What still has to be done for this song, such as "star listener"."""
        return set(self._wishes.get(song_id, ()))

    def drop(self, song_id: str, name: str) -> None:
        """The user changed their mind before the song was there."""
        self._wishes.get(song_id, {}).pop(name, None)

    def keep(
        self,
        song_id: str,
        name: str,
        wish: Wish,
        look_up: Callable[[], Awaitable[dict]],
        cover: Callable[[], Awaitable[tuple[bytes, str] | None]],
        find: Find,
        scan: Callable[[], Awaitable[bool]],
    ) -> None:
        """Start keeping the song. This goes on after the player got its answer."""
        self._wishes.setdefault(song_id, {})[name] = wish
        if song_id not in self._tasks:
            task = asyncio.create_task(self._run(song_id, look_up, cover, find, scan))
            self._tasks[song_id] = task

    async def _run(self, song_id: str, look_up, cover, find, scan) -> None:
        name = song_id
        try:
            song = await look_up()
            name = f"{song['artist']} - {song['title']}"
            if not self.path(song_id):
                source = await self._downloads.get(song_id, look_up)
                if not self._wishes.get(song_id):
                    return
                picture = await self._picture(cover)
                place = await asyncio.to_thread(self._copy, source, song, picture)
                self._kept[song_id] = {"path": str(place)}
                self._save()
                log.info("%s: kept as %s", name, place.relative_to(self._library))
            real_id = await self._wait_for_navidrome(song, find, scan)
            if real_id is None:
                log.error(
                    "%s: NAVIDROME DID NOT FIND THE SONG. Check that MUSIC_FOLDER is Navidrome's "
                    "music folder, and like the song again",
                    name,
                )
                return
            self._kept[song_id]["id"] = real_id
            self._save()
            # One at a time, because more can be added in the meantime.
            while wishes := self._wishes.get(song_id):
                what = next(iter(wishes))
                wish = wishes.pop(what)
                done = await wish(real_id)
                log.log(
                    logging.INFO if done else logging.WARNING,
                    "%s: %s %s",
                    name,
                    what,
                    "passed on to Navidrome" if done else "WAS REFUSED by Navidrome",
                )
        except (DownloadFailed, MusicBrainzError, tags.BadFile) as error:
            log.warning("%s: could not be kept. %s", name, error)
        except OSError as error:
            log.error("%s: COULD NOT BE COPIED to the music library: %s", name, error)
        except Exception:
            log.exception("%s: something went wrong while keeping it", name)
        finally:
            self._wishes.pop(song_id, None)
            del self._tasks[song_id]

    async def _wait_for_navidrome(self, song: dict, find: Find, scan) -> str | None:
        started, scanned = time.monotonic(), False
        while time.monotonic() - started < _LOOK_FOR_SECONDS:
            if real_id := await find(song):
                return real_id
            # Navidrome normally notices new files by itself. Otherwise ask, which only works
            # when the user is an administrator.
            if not scanned and time.monotonic() - started > _SCAN_AFTER_SECONDS:
                scanned = True
                await scan()
            await asyncio.sleep(_LOOK_EVERY_SECONDS)
        return None

    async def _picture(self, cover) -> tuple[bytes, str] | None:
        with anyio.move_on_after(5):
            try:
                return await cover()
            except MusicBrainzError as error:
                log.info("Keeping a song without a new cover: %s", error)
        return None

    def _copy(self, source: Path, song: dict, picture: tuple[bytes, str] | None) -> Path:
        """Put a copy with the right tags in the library. The downloaded file stays as it is."""
        suffix = source.suffix.lower()
        wanted = self._library / f"{file_name(self._pattern, song)}{suffix}"
        wanted.parent.mkdir(parents=True, exist_ok=True)
        place, number = wanted, 2
        while place.exists():
            place = wanted.with_name(f"{wanted.stem} ({number}){wanted.suffix}")
            number += 1
        # Navidrome ignores this name, so it never sees half a song.
        part = place.with_name(f".{place.name}.part")
        try:
            shutil.copyfile(source, part)
            tags.write(part, suffix, song, picture)
            part.replace(place)
        finally:
            part.unlink(missing_ok=True)
        return place

    def _save(self) -> None:
        part = self._notes.with_suffix(".part")
        try:
            part.write_text(json.dumps(self._kept, indent=1))
            part.replace(self._notes)
        except OSError as error:
            log.error("Could not save which songs were kept: %s", error)


def file_name(pattern: str, song: dict) -> str:
    """The place in the library, such as "Radiohead/OK Computer/06 Karma Police"."""
    artist = song["artists"][0]["name"] if song.get("artists") else song["artist"]
    values = {
        "artist": artist,
        "album": song.get("album") or "Unknown album",
        "year": song.get("year", ""),
        "track": f"{song['track']:02d}" if song.get("track") else "",
        "title": song["title"],
    }
    values = {key: _FORBIDDEN.sub("_", str(value)) for key, value in values.items()}
    parts = [part.format(**values) for part in pattern.split("/")]
    return "/".join(_tidy(part) for part in parts)


def _tidy(part: str) -> str:
    # File systems allow 255 bytes. A name must not start with a dot, or Navidrome skips it.
    part = " ".join(part.split()).strip(" .-")
    return part.encode()[:200].decode(errors="ignore").strip(" .") or "Unknown"
