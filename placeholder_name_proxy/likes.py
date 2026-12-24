"""Notices likes and playlist changes for songs from outside the library, and has them kept."""

import json
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import subsonic
from .downloads import song_file
from .keeper import Find, Keeper, Wish
from .musicbrainz import MusicBrainz, MusicBrainzError, match_key, parse_id
from .upstream import Upstream, edited

# Where a playlist request holds the songs to add.
PLAYLIST_SONGS = {"updatePlaylist": "songIdToAdd", "createPlaylist": "songId"}
_TRACKS_PATH = re.compile(r"/api/playlist/([^/]+)/tracks")

Pairs = list[tuple[str, str]]


class Likes:
    def __init__(self, keeper: Keeper, musicbrainz: MusicBrainz, upstream: Upstream):
        self._keeper = keeper
        self._musicbrainz = musicbrainz
        self._upstream = upstream

    async def answer(self, request: Request, endpoint: str) -> Response | None:
        """The answer for a like, a playlist change or a kept song, or None for anything else."""
        pairs = await subsonic.read_params(request)
        if not any(_is_song(value) for _, value in pairs):
            return None
        params = dict(pairs)
        fmt = params.get("f", "xml")
        if not await self._upstream.login_ok(params):
            return subsonic.failed(fmt, 40, "Wrong username or password")

        pairs = [(key, await self._real(value, params)) for key, value in pairs]
        outside = [value for _, value in pairs if _is_song(value)]
        if not outside:
            return await self._upstream.forward(request, form=pairs)
        if endpoint in {"star", "unstar"}:
            return await self._star(fmt, params, pairs, endpoint)
        if endpoint in PLAYLIST_SONGS:
            return await self._playlist(request, fmt, params, pairs, PLAYLIST_SONGS[endpoint])
        if endpoint in {"stream", "download"} and (path := self._keeper.path(outside[0])):
            return song_file(path)
        if endpoint == "getSong" and _star_of(params) in self._keeper.wants(outside[0]):
            try:
                song = await self._musicbrainz.song(*parse_id(outside[0])[1:])
            except MusicBrainzError:
                return None
            now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            return subsonic.ok(fmt, song=song | {"starred": now})
        return None

    async def answer_native(self, request: Request, kind: str, item_id: str) -> Response | None:
        return None

    async def add_on_web_page(self, request: Request) -> Response | None:
        """Songs that are added to a playlist on Navidrome's web page."""
        match = _TRACKS_PATH.fullmatch(request.url.path)
        if request.method != "POST" or not match:
            return None
        try:
            content = json.loads(await request.body())
            ids = [str(value) for value in content.get("ids") or []]
        except (ValueError, AttributeError, TypeError):
            return None
        if not any(_is_song(value) for value in ids):
            return None

        path = request.url.path
        headers = {
            name: request.headers[name]
            for name in ("x-nd-authorization", "authorization")
            if name in request.headers
        }
        known = [self._keeper.navidrome_id(value) or value for value in ids]
        body = content | {"ids": [value for value in known if not _is_song(value)]}
        # Also when nothing is left to add: this checks the login and the playlist's address.
        answer = await self._upstream.send("POST", path, headers, body)
        if answer is None:
            return JSONResponse({"error": "Navidrome refused this"}, 403)

        async def find(song: dict) -> str | None:
            query = str(httpx.QueryParams({"title": song["title"], "_start": 0, "_end": 100}))
            found = await self._upstream.send("GET", f"/api/song?{query}", headers)
            songs = found.json() if found is not None else []
            wanted = song["musicBrainzId"]
            return next((s["id"] for s in songs if s.get("mbzRecordingID") == wanted), None)

        async def scan() -> bool:
            return False  # needs a Subsonic login

        async def add(real_id: str) -> bool:
            done = await self._upstream.send("POST", path, headers, {"ids": [real_id]})
            return done is not None

        for outside in filter(_is_song, known):
            self._keep(outside, f"playlist {match[1]}", add, find, scan)
        added = answer.json().get("added", 0) + sum(_is_song(value) for value in known)
        return JSONResponse({"added": added})

    # --- Subsonic ---

    async def _real(self, value: str, params: dict[str, str]) -> str:
        """Navidrome's own ID for a song that was kept, or the value as it is."""
        real_id = self._keeper.navidrome_id(value) if _is_song(value) else None
        if real_id is None:
            return value
        if not self._keeper.path(value) and not await self._upstream.ask(
            params, "getSong", id=real_id
        ):
            self._keeper.forget(value)
            return value
        return real_id

    async def _star(
        self, fmt: str, params: dict[str, str], pairs: Pairs, endpoint: str
    ) -> Response:
        others = [(k, v) for k, v in pairs if k in {"id", "albumId", "artistId"}]
        for key, value in others:
            if _is_song(value):
                name = _star_of(params)
                if endpoint == "unstar":
                    self._keeper.drop(value, name)
                else:
                    self._keep(value, name, self._wish(params, "star", "id"), *self._tools(params))
            elif parse_id(value):
                return subsonic.failed(fmt, 70, "Only songs can be kept, not albums or artists")
            elif not await self._upstream.ask(params, endpoint, **{key: value}):
                return subsonic.failed(fmt, 70, "Navidrome refused this")
        return subsonic.ok(fmt)

    async def _playlist(
        self, request: Request, fmt: str, params: dict[str, str], pairs: Pairs, field: str
    ) -> Response:
        """Let Navidrome handle the rest of the change first. That gives a new playlist its ID."""
        songs = [value for key, value in pairs if key == field and _is_song(value)]
        rest = [(key, value) for key, value in pairs if not _is_song(value)]
        answer = await self._upstream.fetch(request, form=rest)
        if not isinstance(answer, httpx.Response):
            return answer
        playlist = params.get("playlistId") or _playlist_id(answer.content, fmt)
        if playlist and _went_well(answer.content, fmt):
            for song in songs:
                wish = self._wish(params, "updatePlaylist", "songIdToAdd", playlistId=playlist)
                self._keep(song, f"playlist {playlist}", wish, *self._tools(params))
        return edited(answer, answer.content)

    def _wish(self, params: dict[str, str], endpoint: str, field: str, **extra: str) -> Wish:
        async def wish(real_id: str) -> bool:
            answer = await self._upstream.ask(params, endpoint, **extra, **{field: real_id})
            return answer is not None

        return wish

    def _tools(self, params: dict[str, str]):
        async def find(song: dict) -> str | None:
            answer = await self._upstream.ask(
                params,
                "search3",
                query=song["title"],
                songCount="100",
                albumCount="0",
                artistCount="0",
            )
            songs = (answer or {}).get("searchResult3", {}).get("song", [])
            wanted = song["musicBrainzId"]
            return next((s["id"] for s in songs if s.get("musicBrainzId") == wanted), None)

        async def scan() -> bool:
            return await self._upstream.ask(params, "startScan") is not None

        return find, scan

    # --- Both ---

    def _keep(self, song_id: str, name: str, wish: Wish, find: Find, scan) -> None:
        _, recording, group = parse_id(song_id)
        self._keeper.keep(
            song_id,
            name,
            wish,
            lambda: self._look_up(recording, group),
            lambda: self._musicbrainz.cover(group, 500),
            find,
            scan,
        )

    async def _look_up(self, recording: str, group: str) -> dict:
        """The song, with its place on the album when that can be found."""
        song = await self._musicbrainz.song(recording, group)
        if song.get("track"):
            return song
        try:
            album = await self._musicbrainz.album(group)
        except MusicBrainzError:
            return song
        for track in album["song"]:
            same = track["musicBrainzId"] == recording
            if same or match_key(track["title"], "") == match_key(song["title"], ""):
                return song | {"track": track["track"], "discNumber": track["discNumber"]}
        return song


def _is_song(value: str) -> bool:
    return (parse_id(value) or ("",))[0] == "so"


def _star_of(params: dict[str, str]) -> str:
    # With an API key there is no user name.
    return f"like {params.get('u', '')}".strip()


def _went_well(body: bytes, fmt: str) -> bool:
    return _root(body, fmt).get("status") == "ok"


def _playlist_id(body: bytes, fmt: str) -> str | None:
    root = _root(body, fmt)
    if isinstance(root, dict):
        return root.get("playlist", {}).get("id")
    playlist = root.find(f"{{{subsonic.NAMESPACE}}}playlist")
    return None if playlist is None else playlist.get("id")


def _root(body: bytes, fmt: str):
    try:
        return json.loads(body)["subsonic-response"] if fmt == "json" else ET.fromstring(body)
    except (ValueError, KeyError, ET.ParseError):
        return {}
