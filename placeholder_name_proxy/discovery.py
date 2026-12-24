"""Shows music from MusicBrainz in the player when the library does not have it."""

import json
import logging
from xml.etree.ElementTree import ParseError

import anyio
import httpx
from starlette.requests import Request
from starlette.responses import Response

from . import subsonic
from .musicbrainz import MusicBrainz, MusicBrainzError, NotFound, match_key, parse_id
from .upstream import Upstream, edited

log = logging.getLogger("placeholder_name.discovery")

NOT_YET = "This song is not on the server, and downloading does not work yet"
# Songs first: when time runs out, what was already found is still shown.
ORDER = ("song", "album", "artist")
# Extra details that MusicBrainz music does not have. An empty answer keeps players happy.
EMPTY = {
    "getArtistInfo": {"artistInfo": {}},
    "getArtistInfo2": {"artistInfo2": {}},
    "getAlbumInfo": {"albumInfo": {}},
    "getAlbumInfo2": {"albumInfo": {}},
    "getSimilarSongs": {"similarSongs": {}},
    "getSimilarSongs2": {"similarSongs2": {}},
    "getLyricsBySongId": {"lyricsList": {}},
    "scrobble": {},
    "reportPlayback": {},
    "savePlayQueue": {},
    "savePlayQueueByIndex": {},
}


class Discovery:
    def __init__(
        self,
        musicbrainz: MusicBrainz,
        upstream: Upstream,
        always: bool,
        min_letters: int,
        seconds: float,
        limits: dict[str, int],
    ):
        self._musicbrainz = musicbrainz
        self._upstream = upstream
        self._always = always
        self._min_letters = min_letters
        self._seconds = seconds
        self._limits = limits
        self._running: dict[str, tuple[str, anyio.CancelScope]] = {}

    async def answer(self, request: Request, endpoint: str) -> Response | None:
        """The proxy's own answer, or None when the request is Navidrome's to answer."""
        pairs = await subsonic.read_params(request)
        params = dict(pairs)
        if endpoint in {"search2", "search3"} and self._searchable(params):
            return await self._search(request, params, endpoint[-1])

        ids = [parsed for _, value in pairs if (parsed := parse_id(value))]
        if not ids:
            return None
        fmt = params.get("f", "xml")
        if not await self._upstream.login_ok(params):
            return subsonic.failed(fmt, 40, "Wrong username or password")
        if endpoint in EMPTY:
            return subsonic.ok(fmt, **EMPTY[endpoint])
        try:
            with anyio.fail_after(self._seconds):
                return await self._item(endpoint, fmt, params, ids[0])
        except NotFound:
            return subsonic.failed(fmt, 70, "MusicBrainz does not have this item")
        except (MusicBrainzError, TimeoutError) as error:
            reason = str(error) or "it took too long"
            log.warning("MusicBrainz did not answer %s: %s", endpoint, reason)
            return subsonic.failed(fmt, 0, "MusicBrainz did not answer")

    async def _item(
        self, endpoint: str, fmt: str, params: dict[str, str], item: tuple[str, ...]
    ) -> Response:
        match endpoint, item:
            case "getSong", ("so", recording, group):
                return subsonic.ok(fmt, song=await self._musicbrainz.song(recording, group))
            case "getAlbum", ("al", group):
                return subsonic.ok(fmt, album=await self._musicbrainz.album(group))
            case "getArtist", ("ar", artist):
                return subsonic.ok(fmt, artist=await self._musicbrainz.artist(artist))
            case "getCoverArt", ("al", group) | ("so", _, group):
                size = params.get("size", "")
                cover = await self._musicbrainz.cover(group, int(size) if size.isdigit() else 0)
                if cover is None:
                    return subsonic.failed(fmt, 70, "There is no cover")
                headers = {"cache-control": "private, max-age=86400"}
                return Response(cover[0], media_type=cover[1], headers=headers)
        # Playing, liking and playlists need the file. Navidrome must never see these IDs.
        return subsonic.failed(fmt, 70, NOT_YET)

    # --- Searching ---

    def _searchable(self, params: dict[str, str]) -> bool:
        text = params.get("query", "").strip().strip('"')
        first_page = all(params.get(f"{kind}Offset", "0") in {"", "0"} for kind in ORDER)
        return first_page and len(text) >= self._min_letters

    async def _search(self, request: Request, params: dict[str, str], version: str) -> Response:
        answer = await self._upstream.fetch(request)
        if not isinstance(answer, httpx.Response):
            return answer
        unchanged = edited(answer, answer.content)
        try:
            found = subsonic.SearchAnswer(answer.content, params.get("f", "xml"), version)
        except (ValueError, KeyError, ParseError, json.JSONDecodeError):
            return unchanged
        if not found.ok or (not self._always and any(found.items(kind) for kind in ORDER)):
            return unchanged

        text = params["query"].strip().strip('"')
        for kind, items in (await self._outside(params.get("u", ""), text, params)).items():
            own = {_key(kind, item) for item in found.items(kind)}
            found.add(kind, [item for item in items if _key(kind, item) not in own])
        return edited(answer, found.body())

    async def _outside(self, user: str, text: str, params: dict[str, str]) -> dict[str, list]:
        """What MusicBrainz finds in time. A newer search by the same user stops this one."""
        results: dict[str, list] = {}
        previous = self._running.get(user)
        if previous and previous[0] != text:
            previous[1].cancel()
        with anyio.move_on_after(self._seconds) as scope:
            self._running[user] = (text, scope)
            try:
                for kind in ORDER:
                    asked = params.get(f"{kind}Count", "")
                    count = min(int(asked) if asked.isdigit() else 20, self._limits[kind])
                    results[kind] = await self._musicbrainz.search(kind, text, count)
            except MusicBrainzError as error:
                log.warning("MusicBrainz search failed: %s", error)
            finally:
                if self._running.get(user, (None, None))[1] is scope:
                    del self._running[user]
        if scope.cancelled_caught and anyio.current_time() >= scope.deadline:
            log.warning("MusicBrainz was too slow: showing what was found in time")
        return results


def _key(kind: str, item: dict) -> tuple[str, str]:
    name = item.get("title") or item.get("name") or ""
    return match_key(name, "" if kind == "artist" else item.get("artist", ""))
