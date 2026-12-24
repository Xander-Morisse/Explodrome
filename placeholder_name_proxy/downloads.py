"""Downloads a song when it is played, and keeps the player waiting until it is there.

The songs are kept in a folder of their own that Navidrome does not scan. The file name is the
song's ID, and the file's date is when it was last played.
"""

import asyncio
import contextlib
import errno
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

Cover = tuple[bytes, str] | None


class DownloadFailed(Exception):
    """The song could not be downloaded. The text is shown in the player."""


class Downloads:
    def __init__(
        self,
        slskd: Slskd,
        songs_folder: Path,
        slskd_folder: Path,
        wishes: Wishes,
        tries: int,
        stall_seconds: float,
        timeout_seconds: float,
        at_once: int,
        keep_days: float,
        min_free_megabytes: float,
    ):
        self._slskd = slskd
        self._songs = songs_folder
        self._slskd_folder = slskd_folder
        self._wishes = wishes
        self._tries = tries
        self._stall = stall_seconds
        self._timeout = timeout_seconds
        self._room = asyncio.Semaphore(at_once)
        self._keep_seconds = keep_days * 86400
        self._min_free = min_free_megabytes * 1_000_000
        self._jobs: dict[str, asyncio.Task[Path]] = {}
        self._failures: dict[str, tuple[float, str]] = {}

    def check_folders(self) -> None:
        """Say so at the start when a folder is missing or can't be used."""
        try:
            self._songs.mkdir(parents=True, exist_ok=True)
            for left_over in self._songs.glob("*.part.*"):
                left_over.unlink()
            usable = os.access(self._songs, os.W_OK)
        except OSError:
            usable = False
        if not usable:
            log.error("CANNOT WRITE to %s, the folder for downloaded songs", self._songs)
        if not self._slskd_folder.is_dir() or not os.access(self._slskd_folder, os.R_OK):
            log.error("CANNOT READ slskd's downloads. Check SLSKD_DOWNLOADS")
        elif not os.access(self._slskd_folder, os.W_OK):
            log.warning("Songs stay in slskd's downloads too, because the proxy can't delete there")
        with contextlib.suppress(OSError, DownloadFailed):
            self._check_space()

    def _check_space(self, size: int = 0) -> None:
        """Stop before a download that would fill up a disk, which other programs need too."""
        places = (
            (self._songs, "the folder for downloaded songs", "SONGS_FOLDER"),
            (self._slskd_folder, "slskd's downloads", "SLSKD_DOWNLOADS"),
        )
        for folder, name, setting in places:
            free = shutil.disk_usage(folder).free
            if free - size < self._min_free:
                log.error(
                    "DISK FULL: the disk with %s (%s) has %.0f MB free. The song needs %.0f MB, "
                    "and SLSKD_MIN_FREE_MEGABYTES keeps %.0f MB free",
                    name,
                    setting,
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
        for extension in TYPES:
            path = self._songs / f"{song_id}.{extension}"
            if path.is_file():
                return path
        return None

    def details(self, song_id: str) -> dict:
        """What a player may want to know about the file, once there is one."""
        path = self.find(song_id)
        if path is None:
            return {}
        extension = path.suffix[1:]
        size = path.stat().st_size
        return {"suffix": extension, "contentType": TYPES[extension], "size": size}

    async def delete_old_songs(self) -> None:
        """Every hour, delete the songs that were not played for the set number of days."""
        while True:
            for path in self._songs.glob("mb-so-*"):
                try:
                    if time.time() - path.stat().st_mtime > self._keep_seconds:
                        path.unlink()
                        log.info("Deleted %s: not played for a while", path.name)
                except OSError as error:
                    log.warning("Could not delete %s: %s", path.name, error)
            await anyio.sleep(3600)

    # --- Playing ---

    async def play(
        self,
        request: Request,
        fmt: str,
        song_id: str,
        look_up: Callable[[], Awaitable[dict]],
        cover: Callable[[], Awaitable[Cover]],
    ) -> Response:
        """The song. When it is not here yet, download it while the player waits."""
        if path := self.find(song_id):
            return song_file(path)
        if request.method == "HEAD":
            return Response(media_type=TYPES[self._wishes.formats[0]])
        failed_at, reason = self._failures.get(song_id, (-1e9, ""))
        if time.monotonic() - failed_at < REMEMBER_FAILURE_SECONDS:
            return subsonic.failed(fmt, 70, reason)

        job = self._job(song_id, look_up, cover)
        # The download goes on when the player hangs up: the next try then finds the song.
        peek = _PEEK.fullmatch(request.headers.get("range", ""))
        await asyncio.wait([job], timeout=None if peek else QUIET_SECONDS)
        if not job.done():
            return self._keep_waiting(job)
        try:
            return song_file(job.result())
        except DownloadFailed as error:
            return subsonic.failed(fmt, 70, str(error))

    async def get(self, song_id: str, look_up, cover) -> Path:
        """The file, downloaded first when it is not here yet."""
        path = self.find(song_id)
        return path or await asyncio.shield(self._job(song_id, look_up, cover))

    def _job(self, song_id: str, look_up, cover) -> asyncio.Task[Path]:
        job = self._jobs.get(song_id)
        if job is None:
            job = asyncio.create_task(self._run(song_id, look_up, cover))
            # The player may be gone by the time it fails, and then nobody asks for the error.
            job.add_done_callback(lambda done: done.cancelled() or done.exception())
            self._jobs[song_id] = job
        return job

    def _keep_waiting(self, job: asyncio.Task[Path]) -> Response:
        """An ID3 tag of only padding, which players skip, followed by the song."""
        seconds = int(self._timeout) + 10

        async def body():
            left = seconds * PADDING_PER_SECOND
            yield b"ID3\x04\x00\x00" + bytes((left >> shift) & 0x7F for shift in (21, 14, 7, 0))
            while not job.done():
                # Keep the last block back, so the tag never ends before the song is ready.
                if left > PADDING_PER_SECOND:
                    yield bytes(PADDING_PER_SECOND)
                    left -= PADDING_PER_SECOND
                await asyncio.wait([job], timeout=1)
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

    async def _run(self, song_id: str, look_up, cover) -> Path:
        started = time.monotonic()
        name = song_id
        try:
            async with self._room:
                with anyio.fail_after(self._timeout):
                    song = await look_up()
                    name = f"{song['artist']} - {song['title']}"
                    log.info("%s: looking for it on Soulseek", name)
                    path = await self._download(song_id, name, song, cover)
            log.info("%s: ready after %.0fs", name, time.monotonic() - started)
            return path
        except TimeoutError:
            reason = "The download took too long"
        except (DownloadFailed, SlskdError) as error:
            reason = str(error)
        except MusicBrainzError as error:
            reason = f"MusicBrainz did not answer ({error})"
        except OSError as error:
            full = error.errno in {errno.ENOSPC, errno.EDQUOT}
            reason = DISK_FULL if full else f"The song could not be saved ({error.strerror})"
            log.error("%s: %s", "DISK FULL" if full else "COULD NOT SAVE THE SONG", error)
        except Exception as error:
            log.exception("%s: something went wrong", name)
            reason = f"The download failed ({type(error).__name__})"
        finally:
            del self._jobs[song_id]
        log.warning("%s: FAILED after %.0fs. %s", name, time.monotonic() - started, reason)
        self._failures[song_id] = (time.monotonic(), reason)
        raise DownloadFailed(reason)

    async def _download(self, song_id: str, name: str, song: dict, cover) -> Path:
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
            self._check_space(candidate.size)
            log.info("%s: try %d, %s from %s", name, number, candidate.name, candidate.username)
            try:
                source = await self._fetch(candidate)
                return await self._take(source, song_id, candidate, song, cover)
            except (SlskdError, tags.BadFile) as error:
                log.warning("%s: try %d did not work: %s", name, number, error)
        raise DownloadFailed("None of the downloads worked")

    async def _fetch(self, candidate: Candidate) -> tuple[Path, float]:
        """Have slskd download the file. Gives its place and when the download started."""
        started = time.time()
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
                return path, started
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

    async def _take(
        self, source: tuple[Path, float], song_id: str, candidate: Candidate, song: dict, cover
    ) -> Path:
        """Move the file to the songs folder, checked and with the right tags."""
        path, started = source
        part = self._songs / f"{song_id}.part.{candidate.format}"
        final = self._songs / f"{song_id}.{candidate.format}"
        try:
            await asyncio.to_thread(self._copy, path, part, started)
            await asyncio.to_thread(
                tags.check, part, song.get("duration"), self._wishes.length_tolerance
            )
            picture = None
            with anyio.move_on_after(5):
                try:
                    picture = await cover()
                except MusicBrainzError as error:
                    log.info("Saving %s without a new cover: %s", part.name, error)
            await asyncio.to_thread(tags.write, part, song, picture)
            part.replace(final)
            return final
        finally:
            part.unlink(missing_ok=True)

    def _copy(self, path: Path, part: Path, started: float) -> None:
        try:
            shutil.copyfile(path, part)
        finally:
            # Also when it failed. Otherwise each new try leaves another copy in slskd's folder.
            self._remove_source(path, started)

    def _remove_source(self, path: Path, started: float) -> None:
        """Delete slskd's copy, but never a file that was there before this download."""
        try:
            if path.stat().st_ctime < started - 5:
                return
            path.unlink()
            if path.parent != self._slskd_folder:
                path.parent.rmdir()  # only works when the folder is empty
        except OSError as error:
            log.debug("Left something behind in slskd's downloads: %s", error)


def song_file(path: Path) -> Response:
    # Remember when it was last played. Not at every request: a new date makes a player that
    # reads the song in parts start over.
    if time.time() - path.stat().st_mtime > 3600:
        # Not allowed when the file has another owner, after PROXY_USER was changed.
        with contextlib.suppress(PermissionError):
            os.utime(path)
    return FileResponse(path, media_type=TYPES[path.suffix[1:]])


async def _quiet(body):
    """Stop without an error in the log when the download failed: that was logged already."""
    try:
        async for chunk in body:
            yield chunk
    except DownloadFailed:
        return
