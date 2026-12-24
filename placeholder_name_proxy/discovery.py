"""Shows music from MusicBrainz in the player when the library does not have it."""

import json
import logging
import re
import time
from collections.abc import Callable
from xml.etree.ElementTree import ParseError

import anyio
import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from . import native, subsonic
from .cache import Cache
from .downloads import MAX_HOLD_SECONDS, Downloads
from .musicbrainz import MusicBrainz, MusicBrainzError, NotFound, match_key, parse_id, song_id
from .upstream import Upstream, edited

log = logging.getLogger("placeholder_name.discovery")

NOT_OWNED = "This does not work for music that is not in your library"
NO_DOWNLOADS = "This song is not in your library, and slskd is not set up"
# Songs first: when time runs out, what was already found is still shown.
ORDER = ("song", "album", "artist")
# Navidrome's web page puts the kind of cover in front of the ID, and sometimes a hash behind it.
_COVER_ID = re.compile(r"(?:mf|al|ar)-(mb-[^_]+)(?:_.*)?")
# The web page's filters that do not rule out music from outside the library.
_NEUTRAL = {"_start", "_end", "_sort", "_order", "seed", "missing", "library_id", "role"}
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


# Start downloading the next search result this long before the current song ends.
READY_BEFORE_END_SECONDS = 30
# For songs without a length on MusicBrainz
USUAL_SONG_SECONDS = 240


class Discovery:
    def __init__(
        self,
        musicbrainz: MusicBrainz,
        upstream: Upstream,
        always: bool,
        min_letters: int,
        seconds: float,
        limits: dict[str, int],
        downloads: Downloads | None = None,
    ):
        self._musicbrainz = musicbrainz
        self._upstream = upstream
        self._always = always
        self._min_letters = min_letters
        self._seconds = seconds
        self._limits = limits
        self._downloads = downloads
        self._running: dict[str, tuple[str, anyio.CancelScope]] = {}
        # Per user and song: the length, when it was last shown as a search result and not on an
        # album.
        self._search_results = Cache(5000, 86400)
        # Per player: the song it says it is playing, and when it will want the next one.
        self._playing: dict[tuple[str, str], tuple[str, float]] = {}
        # Players that name the song they start before they have its sound.
        self._announcing: set[tuple[str, str]] = set()

    async def answer(self, request: Request, endpoint: str) -> Response | None:
        """The proxy's own answer, or None when the request is Navidrome's to answer."""
        pairs = await subsonic.read_params(request)
        params = dict(pairs)
        if endpoint in {"search2", "search3"} and self._searchable(params):
            return await self._search(request, params, endpoint[-1])

        ids = [parsed for _, value in pairs if (parsed := parse_id(_COVER_ID.sub(r"\1", value)))]
        if not ids:
            if _announced(endpoint, params):
                self._playing.pop(_player(params), None)
            return None
        fmt = params.get("f", "xml")
        if not await self._upstream.login_ok(params):
            return subsonic.failed(fmt, 40, "Wrong username or password")
        if (song := _announced(endpoint, params)) and parse_id(song):
            self._note_playing(params, song)
        if endpoint in EMPTY:
            return subsonic.ok(fmt, **EMPTY[endpoint])
        if endpoint in {"stream", "download"} and ids[0][0] == "so":
            return await self._play(request, fmt, params, *ids[0][1:])
        try:
            with anyio.fail_after(self._seconds):
                return await self._item(endpoint, fmt, params, ids[0])
        except NotFound:
            return subsonic.failed(fmt, 70, "MusicBrainz does not have this item")
        except (MusicBrainzError, TimeoutError) as error:
            reason = str(error) or "it took too long"
            log.warning("MusicBrainz did not answer %s: %s", endpoint, reason)
            return subsonic.failed(fmt, 0, "MusicBrainz did not answer")

    async def _play(
        self, request: Request, fmt: str, params: dict[str, str], recording: str, group: str
    ) -> Response:
        if self._downloads is None:
            return subsonic.failed(fmt, 70, NO_DOWNLOADS)
        return await self._downloads.play(
            request,
            fmt,
            song_id(recording, group),
            lambda: self._musicbrainz.song(recording, group),
            self._turn(params, song_id(recording, group)),
        )

    def _note_playing(self, params: dict[str, str], song: str) -> None:
        player = _player(params)
        if self._downloads and self._downloads.find(song) is None:
            self._announcing.add(player)
        length = self._search_results.get((player[0], song)) or USUAL_SONG_SECONDS
        position = params.get("positionMs", "")
        left = length - (int(position) / 1000 if position.isdigit() else 0)
        wait = min(max(left - READY_BEFORE_END_SECONDS, 0), MAX_HOLD_SECONDS)
        self._playing[player] = (song, time.monotonic() + wait)

    def _turn(self, params: dict[str, str], song: str) -> Callable[[], bool]:
        """Tells when a song may be downloaded.

        Resonus puts all search results in its queue when you click one, and asks for the next one
        as soon as it has the first. That one is only downloaded when its turn has come.
        """
        player = _player(params)
        current, until = self._playing.get(player, ("", 0.0))
        shown = self._search_results
        if (
            player not in self._announcing
            or shown.get((player[0], current)) is None
            or shown.get((player[0], song)) is None
        ):
            return lambda: True

        def may_start() -> bool:
            playing, its_end = self._playing.get(player, (current, until))
            return playing == song or time.monotonic() >= (its_end if playing == current else until)

        return may_start

    async def _item(
        self, endpoint: str, fmt: str, params: dict[str, str], item: tuple[str, ...]
    ) -> Response:
        match endpoint, item:
            case "getSong", ("so", recording, group):
                song = await self._musicbrainz.song(recording, group)
                if self._downloads:
                    song = song | self._downloads.details(song["id"])
                return subsonic.ok(fmt, song=song)
            case "getAlbum", ("al", group):
                album = await self._musicbrainz.album(group)
                for song in album["song"]:
                    self._search_results.put((_player(params)[0], song["id"]), None)
                return subsonic.ok(fmt, album=album)
            case "getArtist", ("ar", artist):
                return subsonic.ok(fmt, artist=await self._musicbrainz.artist(artist))
            case "getCoverArt", ("al", group) | ("so", _, group):
                size = params.get("size", "")
                cover = await self._musicbrainz.cover(group, int(size) if size.isdigit() else 0)
                if cover is None:
                    return subsonic.failed(fmt, 70, "There is no cover")
                headers = {"cache-control": "private, max-age=86400"}
                return Response(cover[0], media_type=cover[1], headers=headers)
        # Liking and playlists need a song that Navidrome has. Navidrome must never see these IDs.
        return subsonic.failed(fmt, 70, NOT_OWNED)

    async def answer_native(self, request: Request, kind: str, item_id: str) -> Response | None:
        """The same for Navidrome's own API, which its web page uses."""
        asked = request.query_params
        text = asked.get(native.SEARCH_FILTERS[kind], "")
        if item_id:
            item = parse_id(item_id)
        elif kind == "song":
            item = parse_id(asked.get("album_id", ""))
        elif kind == "album":
            item = parse_id(asked.get("artist_id", ""))
        else:
            item = None

        if item is None:
            filters = asked.keys() - _NEUTRAL - {native.SEARCH_FILTERS[kind]}
            if item_id or filters or not native.first_page(request) or not self._long_enough(text):
                return None
            return await self._search_native(request, kind, text)

        if item_id:
            answer = await native.check_login(request, self._upstream, kind)
        else:
            answer = await self._upstream.fetch(request)
        if not isinstance(answer, httpx.Response):
            return answer
        try:
            with anyio.fail_after(self._seconds):
                if item_id:
                    return native.page(answer, kind, await self._look_up(item))
                songs_or_albums = (await self._look_up(item)).get(kind, [])
                return native.added(answer, kind, songs_or_albums)
        except NotFound:
            return JSONResponse({"error": "MusicBrainz does not have this item"}, 404)
        except (MusicBrainzError, TimeoutError) as error:
            log.warning("MusicBrainz did not answer: %s", str(error) or "it took too long")
            return JSONResponse({"error": "MusicBrainz did not answer"}, 504)

    async def _look_up(self, item: tuple[str, ...]) -> dict:
        look_up = {
            "so": self._musicbrainz.song,
            "al": self._musicbrainz.album,
            "ar": self._musicbrainz.artist,
        }
        return await look_up[item[0]](*item[1:])

    # --- Searching ---

    def _long_enough(self, text: str) -> bool:
        return len(_typed(text)) >= self._min_letters

    async def _search_native(self, request: Request, kind: str, text: str) -> Response:
        answer = await self._upstream.fetch(request)
        if not isinstance(answer, httpx.Response):
            return answer
        own = native.read_list(answer)
        if own is None or (own and not self._always):
            return edited(answer, answer.content)
        # Each open page has its own ID, so two people searching don't stop each other.
        page = request.headers.get("x-nd-client-unique-id", "")
        found = await self._outside(f"web {page}", _typed(text), {kind: self._limits[kind]})
        return native.added(answer, kind, _without(kind, found.get(kind, []), own))

    def _searchable(self, params: dict[str, str]) -> bool:
        first_page = all(params.get(f"{kind}Offset", "0") in {"", "0"} for kind in ORDER)
        return first_page and self._long_enough(params.get("query", ""))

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

        counts = {}
        for kind in ORDER:
            count = params.get(f"{kind}Count", "")
            counts[kind] = min(int(count) if count.isdigit() else 20, self._limits[kind])
        results = await self._outside(params.get("u", ""), _typed(params["query"]), counts)
        for kind, items in results.items():
            found.add(kind, _without(kind, items, found.items(kind)))
        for song in results.get("song", []):
            self._search_results.put((_player(params)[0], song["id"]), song.get("duration", 0))
        return edited(answer, found.body())

    async def _outside(self, user: str, text: str, counts: dict[str, int]) -> dict[str, list]:
        """What MusicBrainz finds in time. A newer search by the same user stops this one."""
        results: dict[str, list] = {}
        previous = self._running.get(user)
        if previous and previous[0] != text:
            previous[1].cancel()
        with anyio.move_on_after(self._seconds) as scope:
            self._running[user] = (text, scope)
            try:
                for kind, count in counts.items():
                    results[kind] = await self._musicbrainz.search(kind, text, count)
            except MusicBrainzError as error:
                log.warning("MusicBrainz search failed: %s", error)
            finally:
                if self._running.get(user, (None, None))[1] is scope:
                    del self._running[user]
        if scope.cancelled_caught and anyio.current_time() >= scope.deadline:
            log.warning("MusicBrainz was too slow: showing what was found in time")
        return results


def _player(params: dict[str, str]) -> tuple[str, str]:
    return params.get("u") or params.get("apiKey", ""), params.get("c", "")


def _announced(endpoint: str, params: dict[str, str]) -> str:
    """The song that the player says it is playing now."""
    if endpoint == "scrobble" and params.get("submission") == "false":
        return params.get("id", "")
    if endpoint == "reportPlayback" and params.get("state") in {"starting", "playing"}:
        return params.get("mediaId", "")
    return ""


def _typed(query: str) -> str:
    return query.strip().strip('"*').strip()


def _without(kind: str, items: list[dict], own: list[dict]) -> list[dict]:
    """The items that the library does not have already."""
    keys = {_key(kind, item) for item in own}
    return [item for item in items if _key(kind, item) not in keys]


def _key(kind: str, item: dict) -> tuple[str, str]:
    name = item.get("title") or item.get("name") or ""
    artist = item.get("artist") or item.get("albumArtist") or ""
    return match_key(name, "" if kind == "artist" else artist)
