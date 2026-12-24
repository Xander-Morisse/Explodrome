"""Test songs that start late on purpose, to learn how long a player waits.

Three ways of making the player wait are compared:

* silent:  nothing is sent until the song is ready
* headers: the answer starts at once, then stays quiet until the song is ready
* trickle: a little ID3 tag padding is sent every second until the song is ready
"""

import logging
import re
import time
from dataclasses import dataclass
from importlib.resources import files

import anyio
import httpx
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse

from . import subsonic
from .upstream import Upstream, edited

log = logging.getLogger("placeholder_name.wait_test")

TONE = files("placeholder_name_proxy").joinpath("tone.mp3").read_bytes()
TONE_SECONDS = 10
PADDING_PER_SECOND = 1024
MODES = ("silent", "headers", "trickle")
_ID = re.compile(r"placeholder-name-wait-(silent|headers|trickle)-(\d{1,3})")
_RANGE = re.compile(r"bytes=(\d*)-(\d*)")


@dataclass
class Run:
    """One pretend download. Requests that arrive while it runs share its clock."""

    ready_at: float
    requests: int = 0


class WaitTest:
    def __init__(self, upstream: Upstream, waits: list[int], query: str, reset_seconds: float):
        self._upstream = upstream
        self._waits = waits
        self._query = _normal(query)
        self._reset = reset_seconds
        self._runs: dict[str, Run] = {}

    def matches(self, query: str) -> bool:
        return _normal(query) == self._query

    def owns(self, song_id: str) -> bool:
        match = _ID.fullmatch(song_id)
        return bool(match) and int(match[2]) in self._waits

    def songs(self) -> list[dict]:
        return [
            self.song(f"placeholder-name-wait-{mode}-{wait}")
            for wait in self._waits
            for mode in MODES
        ]

    def song(self, song_id: str) -> dict:
        mode, wait = self._parse(song_id)
        return {
            "id": song_id,
            "isDir": False,
            "title": f"Wait {wait}s ({mode})",
            "artist": "PLACEHOLDER NAME wait test",
            "album": "PLACEHOLDER NAME wait test",
            "duration": TONE_SECONDS,
            "size": len(TONE),
            "suffix": "mp3",
            "contentType": "audio/mpeg",
            "bitRate": 64,
            "type": "music",
            "mediaType": "song",
        }

    async def answer(self, request: Request, endpoint: str) -> Response | None:
        """The answer for a test song or the test search, or None for anything else."""
        params = dict(await subsonic.read_params(request))
        fmt = params.get("f", "xml")
        if endpoint == "search3" and self.matches(params.get("query", "")):
            answer = await self._upstream.fetch(request)
            if not isinstance(answer, httpx.Response):
                return answer
            found = subsonic.SearchAnswer(answer.content, fmt, "3")
            if not found.ok:
                return edited(answer, answer.content)
            found.add("song", self.songs())
            return edited(answer, found.body())

        song_id = params.get("id", "")
        if endpoint not in {"stream", "download", "getSong", "scrobble"} or not self.owns(song_id):
            return None
        if not await self._upstream.login_ok(params):
            return subsonic.failed(fmt, 40, "Wrong username or password")
        if endpoint in {"stream", "download"}:
            return await self.stream(request, song_id)
        if endpoint == "getSong":
            return subsonic.ok(fmt, song=self.song(song_id))
        return subsonic.ok(fmt)  # scrobble: nothing to record for a test song

    async def stream(self, request: Request, song_id: str) -> Response:
        mode, wait = self._parse(song_id)
        run = self._join(song_id, wait)
        run.requests += 1
        started = time.monotonic()
        name = f"{mode} {wait}s, request {run.requests}"
        log.info(
            "%s: player asked for the song (range: %s), ready in %.1fs",
            name,
            request.headers.get("range", "none"),
            max(0, run.ready_at - started),
        )
        if mode == "silent":
            while (left := run.ready_at - time.monotonic()) > 0:
                if await request.is_disconnected():
                    log.warning("%s: PLAYER GAVE UP after %.1fs", name, time.monotonic() - started)
                    return Response(status_code=499)
                await anyio.sleep(min(left, 0.25))
            log.info("%s: PLAYER WAITED %.1fs, sending audio", name, time.monotonic() - started)
            return _ranged(request.headers.get("range"))

        body = _headers_body(run) if mode == "headers" else _trickle_body(run, wait)
        length = len(TONE) + (10 + wait * PADDING_PER_SECOND if mode == "trickle" else 0)
        return StreamingResponse(
            _logged(body, name, started),
            media_type="audio/mpeg",
            headers={"content-length": str(length), "accept-ranges": "none"},
        )

    def _parse(self, song_id: str) -> tuple[str, int]:
        match = _ID.fullmatch(song_id)
        if not match:
            raise ValueError(f"not a test song: {song_id}")
        return match[1], int(match[2])

    def _join(self, song_id: str, wait: int) -> Run:
        now = time.monotonic()
        run = self._runs.get(song_id)
        if run is None or now > run.ready_at + self._reset:
            run = self._runs[song_id] = Run(ready_at=now + wait)
        return run


async def _headers_body(run: Run):
    await anyio.sleep(max(0, run.ready_at - time.monotonic()))
    yield TONE


async def _trickle_body(run: Run, wait: int):
    """An ID3 tag of only padding, which players skip, followed by the audio."""
    left = wait * PADDING_PER_SECOND
    yield b"ID3\x04\x00\x00" + bytes((left >> shift) & 0x7F for shift in (21, 14, 7, 0))
    while (remaining := run.ready_at - time.monotonic()) > 0:
        # Keep the last block back, so the tag never ends before the audio is ready.
        if left > PADDING_PER_SECOND:
            yield bytes(PADDING_PER_SECOND)
            left -= PADDING_PER_SECOND
        await anyio.sleep(min(remaining, 1))
    yield bytes(left) + TONE


async def _logged(body, name: str, started: float):
    finished = False
    try:
        async for chunk in body:
            yield chunk
        finished = True
    finally:
        seconds = time.monotonic() - started
        if finished:
            log.info("%s: PLAYER WAITED, all audio sent after %.1fs", name, seconds)
        else:
            log.warning("%s: PLAYER GAVE UP after %.1fs", name, seconds)


def _ranged(header: str | None) -> Response:
    """The tone, or the part of it that a Range header asks for."""
    size = len(TONE)
    headers = {"accept-ranges": "bytes"}
    match = _RANGE.fullmatch(header or "")
    if not match or not (match[1] or match[2]):
        return Response(TONE, media_type="audio/mpeg", headers=headers)
    if match[1]:
        start, end = int(match[1]), min(int(match[2] or size - 1), size - 1)
    else:
        start, end = max(0, size - int(match[2])), size - 1
    if start > end:
        return Response(status_code=416, headers=headers | {"content-range": f"bytes */{size}"})
    headers["content-range"] = f"bytes {start}-{end}/{size}"
    return Response(TONE[start : end + 1], 206, headers=headers, media_type="audio/mpeg")


def _normal(query: str) -> str:
    return " ".join(query.strip().strip('"').lower().split())
