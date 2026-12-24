"""Finds music on MusicBrainz and describes it the way a Subsonic server would.

IDs carry everything needed to look an item up again, so they keep working after a restart:

* artist: mb-ar-<artist>
* album:  mb-al-<release group>
* song:   mb-so-<recording>-<release group>
"""

import logging
import re
import time
import unicodedata
from collections import defaultdict

import anyio
import httpx

from .cache import Cache

log = logging.getLogger("placeholder_name.musicbrainz")

_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_ID = re.compile(rf"mb-(?:(ar|al)-({_UUID})|(so)-({_UUID})-({_UUID}))")
_LUCENE = re.compile(r'([+\-&|!(){}\[\]^"~*?:\\/])')
_PAGE = 100
_MAX_ARTIST_PAGES = 3
_MAX_COVER_BYTES = 10_000_000
# MusicBrainz is often busy for everyone at once, and then refuses requests for a moment.
_ATTEMPTS = 10


class MusicBrainzError(Exception):
    """MusicBrainz did not give a usable answer."""


class NotFound(MusicBrainzError):
    """MusicBrainz answered that the item does not exist."""


def parse_id(value: str) -> tuple[str, ...] | None:
    """The kind of item and its MusicBrainz IDs, or None for any other ID."""
    match = _ID.fullmatch(value)
    return tuple(part for part in match.groups() if part) if match else None


def song_id(recording: str, group: str) -> str:
    return f"mb-so-{recording}-{group}"


def match_key(title: str, artist: str) -> tuple[str, str]:
    """Equal for two spellings of the same song or album."""
    return _plain(title), _plain(artist)


class MusicBrainz:
    def __init__(
        self,
        url: str,
        covers_url: str,
        user_agent: str,
        requests_per_second: float,
        timeout: float,
        cache_hours: float,
        album_types: list[str],
    ):
        self._url = url
        self._covers_url = covers_url
        self._album_types = album_types
        self._gap = 1 / requests_per_second
        self._turn = anyio.Lock()
        self._next_request = 0.0
        self._answers = Cache(2000, cache_hours * 3600)
        self._songs = Cache(5000, cache_hours * 3600)
        self._covers = Cache(200, cache_hours * 3600)
        self._busy: defaultdict[object, anyio.Lock] = defaultdict(anyio.Lock)
        self._client = httpx.AsyncClient(
            timeout=timeout, headers={"user-agent": user_agent}, follow_redirects=True
        )

    async def close(self) -> None:
        await self._client.aclose()

    # --- Searching ---

    async def search(self, kind: str, text: str, count: int) -> list[dict]:
        words = _words(text)
        if not words or count < 1:
            return []
        find = {"song": self._find_songs, "album": self._find_albums, "artist": self._find_artists}
        return (await find[kind](words))[:count]

    async def _find_songs(self, words: list[str]) -> list[dict]:
        query = _query(words, ("recording", "artist", "release"))
        data = await self._get("recording", query=query, limit=_PAGE)
        # The same song is listed once per live version, remaster and so on. Show it once, and
        # put songs that were released most often first: those are nearly always the known ones.
        # Before that comes how well the title and the artist fit what was typed.
        versions = defaultdict(list)
        for recording in data.get("recordings", []):
            if recording.get("releases") and not recording.get("video"):
                key = match_key(recording["title"], _credit(recording))
                versions[key].append(recording)

        def rank(group: list[dict]) -> tuple:
            released = sum(len(recording["releases"]) for recording in group)
            return _fit(group[0], words), released, _score(group[0])

        songs = []
        for group in sorted(versions.values(), key=rank, reverse=True):
            best = max(group, key=lambda r: (_quality(_best_release(r)), len(r["releases"])))
            songs.append(self._song(best, _best_release(best)))
        return songs

    async def _find_albums(self, words: list[str]) -> list[dict]:
        query = _query(words, ("releasegroup", "artist"))
        data = await self._get("release-group", query=query, limit=_PAGE)
        groups = [g for g in data.get("release-groups", []) if self._wanted(g)]
        groups.sort(
            key=lambda g: (
                _fit(g, words),
                not _secondary(g),
                g.get("primary-type") == "Album",
                g.get("count", 0),
            ),
            reverse=True,
        )
        return [_album(group) for group in groups]

    async def _find_artists(self, words: list[str]) -> list[dict]:
        query = _query(words, ("artist", "alias", "sortname"))
        data = await self._get("artist", query=query, limit=25)
        artists = data.get("artists", [])
        artists.sort(key=lambda a: (_exact(a["name"], words), _score(a)), reverse=True)
        return [_artist(artist) for artist in artists]

    # --- Looking one item up ---

    async def song(self, recording_id: str, group_id: str) -> dict:
        if song := self._songs.get((recording_id, group_id)):
            return song
        data = await self._get(
            f"recording/{recording_id}", inc="artist-credits+releases+release-groups"
        )
        releases = [
            r for r in data.get("releases", []) if r.get("release-group", {}).get("id") == group_id
        ]
        if not releases:
            raise NotFound(recording_id)
        return self._song(data, max(releases, key=_quality))

    async def album(self, group_id: str) -> dict:
        """The album with its songs, from its first official release."""
        data = await self._get(
            "release",
            **{"release-group": group_id, "limit": 25},
            inc="recordings+artist-credits+release-groups+media",
        )
        releases = [r for r in data.get("releases", []) if _tracks(r)]
        if not releases:
            raise NotFound(group_id)
        release = min(
            releases, key=lambda r: (r.get("status") != "Official", r.get("date") or "9999")
        )
        group = release["release-group"] | {"artist-credit": release["artist-credit"]}
        songs = []
        for disc, track in _tracks(release):
            recording = track["recording"]
            recording = recording | {
                "title": track.get("title") or recording["title"],
                "length": track.get("length") or recording.get("length"),
                "artist-credit": track.get("artist-credit") or recording.get("artist-credit"),
            }
            place = {"track": track["position"], "discNumber": disc}
            songs.append(self._song(recording, release | {"release-group": group}, place))
        return _album(group) | {
            "songCount": len(songs),
            "duration": sum(song.get("duration", 0) for song in songs),
            "song": songs,
        }

    async def artist(self, artist_id: str) -> dict:
        artist = await self._get(f"artist/{artist_id}")
        groups: list[dict] = []
        for page in range(_MAX_ARTIST_PAGES):
            data = await self._get(
                "release-group",
                artist=artist_id,
                type="|".join(self._album_types),
                inc="artist-credits",
                limit=_PAGE,
                offset=page * _PAGE,
            )
            groups += data.get("release-groups", [])
            if len(groups) >= data.get("release-group-count", 0):
                break
        albums = [_album(g) for g in groups if self._wanted(g) and not _secondary(g)]
        albums.sort(key=lambda album: album.get("year", 0), reverse=True)
        return _artist(artist) | {"albumCount": len(albums), "album": albums}

    async def cover(self, group_id: str, size: int) -> tuple[bytes, str] | None:
        """The front cover and its type, or None when there is none."""
        width = next((w for w in (250, 500) if 0 < size <= w), 1200 if size > 500 else 500)
        key = (group_id, width)
        async with self._busy_with(key):
            cover = self._covers.get(key, default=False)
            if cover is False:
                cover = await self._load_cover(group_id, width)
                self._covers.put(key, cover)
            return cover

    async def _load_cover(self, group_id: str, width: int) -> tuple[bytes, str] | None:
        try:
            answer = await self._client.get(
                f"{self._covers_url}/release-group/{group_id}/front-{width}"
            )
        except httpx.HTTPError as error:
            raise MusicBrainzError(f"cover: {type(error).__name__}") from error
        if answer.status_code == 404:
            return None
        kind = answer.headers.get("content-type", "")
        if not answer.is_success or not kind.startswith("image/"):
            raise MusicBrainzError(f"cover: HTTP {answer.status_code}")
        if len(answer.content) > _MAX_COVER_BYTES:
            return None
        return answer.content, kind

    # --- Talking to MusicBrainz ---

    async def _get(self, path: str, **params) -> dict:
        params["fmt"] = "json"
        key = (path, tuple(sorted(params.items())))
        # Two requests for the same thing at the same time become one.
        async with self._busy_with(key):
            data = self._answers.get(key)
            if data is None:
                data = await self._request(path, params)
                self._answers.put(key, data)
            return data

    async def _request(self, path: str, params: dict) -> dict:
        for attempt in range(1, _ATTEMPTS + 1):
            await self._wait_for_turn()
            try:
                answer = await self._client.get(f"{self._url}/ws/2/{path}", params=params)
            except httpx.HTTPError as error:
                raise MusicBrainzError(type(error).__name__) from error
            if answer.status_code == 404:
                raise NotFound(path)
            if answer.status_code in {429, 503} and attempt < _ATTEMPTS:
                log.debug("MusicBrainz is busy, trying again")
                await anyio.sleep(_seconds(answer.headers.get("retry-after")))
                continue
            if not answer.is_success:
                raise MusicBrainzError(f"HTTP {answer.status_code}")
            try:
                return answer.json()
            except ValueError as error:
                raise MusicBrainzError("the answer is not JSON") from error
        raise AssertionError("unreachable")

    async def _wait_for_turn(self) -> None:
        async with self._turn:
            await anyio.sleep(max(0, self._next_request - time.monotonic()))
            self._next_request = time.monotonic() + self._gap

    def _busy_with(self, key) -> "_KeyLock":
        return _KeyLock(self._busy, key)

    # --- Translating ---

    def _wanted(self, group: dict) -> bool:
        return (group.get("primary-type") or "other").lower() in self._album_types

    def _song(self, recording: dict, release: dict, place: dict | None = None) -> dict:
        group = release["release-group"]
        song = {
            "id": song_id(recording["id"], group["id"]),
            "parent": f"mb-al-{group['id']}",
            "isDir": False,
            "title": recording["title"],
            "album": group.get("title") or release["title"],
            "artist": _credit(recording),
            "albumId": f"mb-al-{group['id']}",
            "coverArt": f"mb-al-{group['id']}",
            "type": "music",
            "mediaType": "song",
            "musicBrainzId": recording["id"],
            "displayArtist": _credit(recording),
            **_artist_ids(recording),
            **(place or {}),
        }
        if year := _year(group.get("first-release-date") or release.get("date")):
            song["year"] = year
        if recording.get("length"):
            song["duration"] = round(recording["length"] / 1000)
        self._songs.put((recording["id"], group["id"]), song)
        return song


class _KeyLock:
    """A lock per key that disappears when nobody uses it."""

    def __init__(self, locks: dict, key):
        self._locks, self._key = locks, key

    async def __aenter__(self):
        self._lock = self._locks[self._key]
        await self._lock.acquire()

    async def __aexit__(self, *_):
        self._lock.release()
        if not self._lock.statistics().tasks_waiting:
            self._locks.pop(self._key, None)


def _album(group: dict) -> dict:
    album = {
        "id": f"mb-al-{group['id']}",
        "name": group["title"],
        "artist": _credit(group),
        "coverArt": f"mb-al-{group['id']}",
        "songCount": 0,
        "duration": 0,
        "created": "1970-01-01T00:00:00Z",
        "musicBrainzId": group["id"],
        "displayArtist": _credit(group),
        **_artist_ids(group),
    }
    if year := _year(group.get("first-release-date")):
        album["year"] = year
    if group.get("primary-type"):
        album["releaseTypes"] = [group["primary-type"], *_secondary(group)]
    return album


def _artist(artist: dict) -> dict:
    return {
        "id": f"mb-ar-{artist['id']}",
        "name": artist["name"],
        "albumCount": 0,
        "musicBrainzId": artist["id"],
        "sortName": artist.get("sort-name") or artist["name"],
    }


def _credit(item: dict) -> str:
    """The artist as printed on the release, such as "A feat. B"."""
    parts = item.get("artist-credit") or []
    return "".join(
        (p.get("name") or p["artist"]["name"]) + (p.get("joinphrase") or "") for p in parts
    )


def _artist_ids(item: dict) -> dict:
    artists = [
        {"id": f"mb-ar-{p['artist']['id']}", "name": p.get("name") or p["artist"]["name"]}
        for p in item.get("artist-credit") or []
    ]
    return {"artistId": artists[0]["id"], "artists": artists} if artists else {}


def _best_release(recording: dict) -> dict:
    return max(recording["releases"], key=_quality)


def _quality(release: dict) -> tuple:
    """Official studio albums first, then the oldest."""
    group = release.get("release-group", {})
    year = _year(release.get("date")) or 9999
    kind = {"Album": 3, "EP": 2, "Single": 1}.get(group.get("primary-type"), 0)
    return release.get("status") == "Official", not _secondary(group), kind, -year


def _secondary(group: dict) -> list[str]:
    return group.get("secondary-types") or []


def _tracks(release: dict) -> list[tuple[int, dict]]:
    return [
        (medium.get("position", 1), track)
        for medium in release.get("media", [])
        for track in medium.get("tracks", [])
        if track.get("recording")
    ]


def _score(item: dict) -> int:
    return int(item.get("score", 0))


def _year(date: str | None) -> int | None:
    return int(date[:4]) if date and date[:4].isdigit() else None


def _seconds(value: str | None) -> float:
    return min(float(value), 5) if value and value.isdigit() else 1


def _plain(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.casefold())
    return "".join(char for char in text if char.isalnum()) or text


def _words(text: str) -> list[str]:
    return [w for w in text.lower().split() if any(char.isalnum() for char in w)]


def _exact(name: str, words: list[str]) -> bool:
    """Whether every word of the name was searched for: "Creep" for "radiohead creep"."""
    typed = {_plain(word) for word in words}
    return all(_plain(word) in typed for word in _words(name))


def _fit(item: dict, words: list[str]) -> int:
    return _exact(item["title"], words) + _exact(_credit(item), words)


def _query(words: list[str], fields: tuple[str, ...]) -> str:
    """Every word must be in one of the fields. The last one may still be unfinished."""
    parts = []
    for index, word in enumerate(words):
        term = _LUCENE.sub(r"\\\1", word)
        forms = [term, f"{term}*"] if index == len(words) - 1 and len(word) > 1 else [term]
        parts.append("(" + " OR ".join(f"{f}:{form}" for f in fields for form in forms) + ")")
    return " AND ".join(parts)
