"""Downloads a song when it is played, and keeps the player waiting until it is there.

The songs stay where slskd puts them. The proxy only remembers which file belongs to which song.
"""

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import anyio
from starlette.requests import Request
from starlette.responses import FileResponse, Response, StreamingResponse

from . import subsonic, tags
from .matching import Candidate, Wishes, candidates, queries
from .musicbrainz import MusicBrainzError
from .slskd import Slskd, SlskdError

log = logging.getLogger("placeholder_name.downloads")

TYPES = {"flac": "audio/flac", "mp3": "audio/mpeg"}
# Players such as Resonus on Android may stop after 10 seconds without any data.
QUIET_SECONDS = 8
PADDING_PER_SECOND = 1024
# A player that failed asks again at once. Don't start the same hopeless search each time.
REMEMBER_FAILURE_SECONDS = 60
DISK_FULL = "The server's disk is full"
# Resonus asks for the first bytes of the next songs, so that they are ready in time.
_PEEK = re.compile(r"bytes=0-\d{1,3}")

# The longest wait before a song from the search results may be downloaded.
MAX_HOLD_SECONDS = 900


class DownloadFailed(Exception):
    """The song could not be downloaded. The text is shown in the player."""


class Downloads:
    def __init__(
        self,
        slskd: Slskd,
        data_folder: Path,
        slskd_folder: Path,
        wishes: Wishes,
        tries: int,
        stall_seconds: float,
        timeout_seconds: float,
        at_once: int,
        min_free_megabytes: float,
    ):
        self._slskd = slskd
        self._data = data_folder
        self._notes = data_folder / "downloads.json"
        # Per song: the path of its file inside slskd's downloads.
        self._places: dict[str, str] = {}
        self._slskd_folder = slskd_folder
        self._wishes = wishes
        self._tries = tries
        self._stall = stall_seconds
        self._timeout = timeout_seconds
        self._room = asyncio.Semaphore(at_once)
        self._min_free = min_free_megabytes * 1_000_000
        self._jobs: dict[str, asyncio.Task[Path]] = {}
        self._failures: dict[str, tuple[float, str]] = {}

    def start(self) -> None:
        """Read which songs are here, and say so when a folder can't be used."""
        try:
            self._data.mkdir(parents=True, exist_ok=True)
            if self._notes.exists():
                self._places = json.loads(self._notes.read_text())
        except (OSError, ValueError) as error:
            log.error("Could not read where the downloaded songs are: %s", error)
        if not self._slskd_folder.is_dir() or not os.access(self._slskd_folder, os.R_OK | os.X_OK):
            log.error("CANNOT READ slskd's downloads. Check SLSKD_DOWNLOADS and PROXY_USER")
        with contextlib.suppress(OSError, DownloadFailed):
            self._check_space()

    def _check_space(self, size: int = 0) -> None:
        """Stop before a download that would fill up the disk, which other programs need too."""
        free = shutil.disk_usage(self._slskd_folder).free
        if free - size < self._min_free:
            log.error(
                "DISK FULL: the disk with slskd's downloads has %.0f MB free. The song needs "
                "%.0f MB, and %.0f MB has to stay free",
                free / 1_000_000,
                size / 1_000_000,
                self._min_free / 1_000_000,
            )
            raise DownloadFailed(DISK_FULL)

    async def close(self) -> None:
        for job in self._jobs.values():
            job.cancel()
        await asyncio.gather(*self._jobs.values(), return_exceptions=True)

    # --- Songs that are here ---

    def find(self, song_id: str) -> Path | None:
        if place := self._places.get(song_id):
            path = self._slskd_folder / place
            if path.is_file():
                return path
        # Versions before 0.5 made copies in the data folder.
        for extension in TYPES:
            path = self._data / f"{song_id}.{extension}"
            if path.is_file():
                return path
        return None

    def details(self, song_id: str) -> dict:
        """What a player may want to know about the file, once there is one."""
        path = self.find(song_id)
        if path is None:
            return {}
        extension = _format(path)
        size = path.stat().st_size
        return {"suffix": extension, "contentType": TYPES[extension], "size": size}

    # --- Playing ---

    async def play(
        self,
        request: Request,
        fmt: str,
        song_id: str,
        look_up: Callable[[], Awaitable[dict]],
        may_start: Callable[[], bool] = lambda: True,
    ) -> Response:
        """The song. When it is not here yet, download it while the player waits.

        The download starts once `may_start` says so.
        """
        if path := self.find(song_id):
            return song_file(path)
        if request.method == "HEAD":
            return Response(media_type=TYPES[self._wishes.formats[0]])
        failed_at, reason = self._failures.get(song_id, (-1e9, ""))
        if time.monotonic() - failed_at < REMEMBER_FAILURE_SECONDS:
            return subsonic.failed(fmt, 70, reason)

        peek = _PEEK.fullmatch(request.headers.get("range", ""))
        quiet_until = time.monotonic() + QUIET_SECONDS
        while song_id not in self._jobs and not may_start():
            if peek:
                return subsonic.failed(fmt, 70, "This song is downloaded when you play it")
            if time.monotonic() > quiet_until:
                return self._keep_waiting(song_id, look_up, may_start)
            await anyio.sleep(0.2)

        job = self._job(song_id, look_up)
        # The download goes on when the player hangs up: the next try then finds the song.
        await asyncio.wait([job], timeout=None if peek else QUIET_SECONDS)
        if not job.done():
            return self._keep_waiting(song_id, look_up, may_start)
        try:
            return song_file(job.result())
        except DownloadFailed as error:
            return subsonic.failed(fmt, 70, str(error))

    async def get(self, song_id: str, look_up) -> Path:
        """The file, downloaded first when it is not here yet."""
        path = self.find(song_id)
        return path or await asyncio.shield(self._job(song_id, look_up))

    def _job(self, song_id: str, look_up) -> asyncio.Task[Path]:
        job = self._jobs.get(song_id)
        if job is None:
            job = asyncio.create_task(self._run(song_id, look_up))
            # The player may be gone by the time it fails, and then nobody asks for the error.
            job.add_done_callback(lambda done: done.cancelled() or done.exception())
            self._jobs[song_id] = job
        return job

    def _keep_waiting(self, song_id: str, look_up, may_start: Callable[[], bool]) -> Response:
        """An ID3 tag of only padding, which players skip, followed by the song."""
        seconds = MAX_HOLD_SECONDS + int(self._timeout) + 10

        async def body():
            left = seconds * PADDING_PER_SECOND
            yield b"ID3\x04\x00\x00" + bytes((left >> shift) & 0x7F for shift in (21, 14, 7, 0))
            job = None
            while job is None or not job.done():
                if job is None and (song_id in self._jobs or may_start()):
                    job = asyncio.create_task(self.get(song_id, look_up))
                    job.add_done_callback(lambda done: done.cancelled() or done.exception())
                # Keep the last block back, so the tag never ends before the song is ready.
                if left > PADDING_PER_SECOND:
                    yield bytes(PADDING_PER_SECOND)
                    left -= PADDING_PER_SECOND
                if job:
                    await asyncio.wait([job], timeout=1)
                else:
                    await anyio.sleep(1)
            # When the download failed, the player gets a broken answer and reports an error.
            path = job.result()
            yield bytes(left)
            async with await anyio.open_file(path, "rb") as file:
                while chunk := await file.read(256 * 1024):
                    yield chunk

        return StreamingResponse(
            _quiet(body()),
            media_type=TYPES[self._wishes.formats[0]],
            headers={"accept-ranges": "none", "cache-control": "no-store"},
        )

    # --- Downloading ---

    async def _run(self, song_id: str, look_up) -> Path:
        started = time.monotonic()
        name = song_id
        try:
            async with self._room:
                with anyio.fail_after(self._timeout):
                    song = await look_up()
                    name = f"{song['artist']} - {song['title']}"
                    log.info("%s: looking for it on Soulseek", name)
                    path = await self._download(song_id, name, song)
            log.info("%s: ready after %.0fs", name, time.monotonic() - started)
            return path
        except TimeoutError:
            reason = "The download took too long"
        except (DownloadFailed, SlskdError) as error:
            reason = str(error)
        except MusicBrainzError as error:
            reason = f"MusicBrainz did not answer ({error})"
        except OSError as error:
            log.error("CANNOT READ slskd's downloads: %s", error)
            reason = f"The song could not be read ({error.strerror})"
        except Exception as error:
            log.exception("%s: something went wrong", name)
            reason = f"The download failed ({type(error).__name__})"
        finally:
            del self._jobs[song_id]
        log.warning("%s: FAILED after %.0fs. %s", name, time.monotonic() - started, reason)
        self._failures[song_id] = (time.monotonic(), reason)
        raise DownloadFailed(reason)

    async def _download(self, song_id: str, name: str, song: dict) -> Path:
        self._check_space()
        found: list[Candidate] = []
        for query in queries(song):
            responses = await self._slskd.search(query)
            found = candidates(responses, song, self._wishes)
            files = sum(len(response.get("files", [])) for response in responses)
            log.info('%s: "%s" gave %d files, %d usable', name, query, files, len(found))
            if found:
                break
        if not found:
            raise DownloadFailed("Nobody on Soulseek shares this song right now")

        for number, candidate in enumerate(found[: self._tries], 1):
            try:
                # slskd would download it again, under another name.
                path = await asyncio.to_thread(self._locate, candidate)
                if path:
                    log.info("%s: try %d, %s was downloaded before", name, number, candidate.name)
                else:
                    self._check_space(candidate.size)
                    who = candidate.username
                    log.info("%s: try %d, %s from %s", name, number, candidate.name, who)
                    path = await self._fetch(candidate)
                return await self._use(path, song_id, song)
            except (SlskdError, tags.BadFile) as error:
                log.warning("%s: try %d did not work: %s", name, number, error)
        raise DownloadFailed("None of the downloads worked")

    async def _fetch(self, candidate: Candidate) -> Path:
        """Have slskd download the file. Gives its place."""
        await self._slskd.download(candidate.username, candidate.filename, candidate.size)
        transfer = None
        received, progress_at = 0, time.monotonic()
        try:
            while True:
                transfer = await self._slskd.transfer(candidate.username, candidate.filename)
                state = transfer["state"] if transfer else ""
                if "Completed" in state:
                    if "Succeeded" not in state:
                        raise SlskdError(transfer.get("exception") or state)
                    transfer = None
                    break
                now = transfer.get("bytesTransferred", 0) if transfer else 0
                if now > received:
                    received, progress_at = now, time.monotonic()
                elif time.monotonic() - progress_at > self._stall:
                    raise SlskdError(f"nothing arrived for {self._stall:.0f}s")
                await anyio.sleep(0.5)
        finally:
            # Also when it failed: slskd may try again by itself later.
            if transfer:
                with anyio.CancelScope(shield=True):
                    await self._slskd.cancel(candidate.username, transfer["id"])

        for _ in range(10):
            path = await asyncio.to_thread(self._locate, candidate)
            if path:
                return path
            await anyio.sleep(0.5)
        raise DownloadFailed(
            "slskd downloaded the song, but the proxy can't find it. Check SLSKD_DOWNLOADS"
        )

    def _locate(self, candidate: Candidate) -> Path | None:
        """The newest file with the right name and size in slskd's downloads."""
        stem, _, extension = candidate.name.rpartition(".")
        # slskd adds a number to the name when there is a file with that name already.
        names = re.compile(rf"{re.escape(stem)}(_\d+)?\.{re.escape(extension)}")
        found = []
        for folder, _, files in os.walk(self._slskd_folder):
            for file in files:
                if names.fullmatch(file):
                    path = Path(folder, file)
                    try:
                        about = path.stat()
                    except OSError:
                        continue
                    if about.st_size == candidate.size:
                        found.append((about.st_mtime, path))
        return max(found)[1] if found else None

    async def _use(self, path: Path, song_id: str, song: dict) -> Path:
        """Check the file and remember where it is. It stays as and where slskd put it."""
        await asyncio.to_thread(
            tags.check, path, song.get("duration"), self._wishes.length_tolerance
        )
        self._places[song_id] = str(path.relative_to(self._slskd_folder))
        part = self._notes.with_suffix(".part")
        try:
            part.write_text(json.dumps(self._places, indent=1))
            part.replace(self._notes)
        except OSError as error:
            log.error("Could not save where the downloaded songs are: %s", error)
        return path


def song_file(path: Path) -> Response:
    return FileResponse(path, media_type=TYPES[_format(path)])


def _format(path: Path) -> str:
    return path.suffix[1:].lower()


async def _quiet(body):
    """Stop without an error in the log when the download failed: that was logged already."""
    try:
        async for chunk in body:
            yield chunk
    except DownloadFailed:
        return
