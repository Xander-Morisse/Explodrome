"""Navidrome's own API, which its web page uses instead of Subsonic to search and browse."""

import json

import httpx
from starlette.requests import Request
from starlette.responses import Response

from .upstream import Upstream, edited

# The name of the search filter for each kind of item.
SEARCH_FILTERS = {"song": "title", "album": "name", "artist": "name"}


def target_of(request: Request) -> tuple[str, str] | None:
    """What a read of songs, albums or artists is about: the kind and, for one item, its ID."""
    parts = request.url.path.strip("/").split("/")
    if request.method != "GET" or parts[0] != "api" or len(parts) not in {2, 3}:
        return None
    return (parts[1], parts[2] if len(parts) == 3 else "") if parts[1] in SEARCH_FILTERS else None


def first_page(request: Request) -> bool:
    return request.query_params.get("_start", "0") in {"", "0"}


async def check_login(request: Request, upstream: Upstream, kind: str) -> httpx.Response | Response:
    """Ask Navidrome for a short list. Its answer when that works, or the error to pass on."""
    answer = await upstream.fetch(request, f"/api/{kind}", "_start=0&_end=1")
    if isinstance(answer, httpx.Response) and not answer.is_success:
        return edited(answer, answer.content)
    return answer


async def one(request: Request, upstream: Upstream, kind: str, item: dict) -> Response:
    """The page of one item."""
    answer = await check_login(request, upstream, kind)
    return page(answer, kind, item) if isinstance(answer, httpx.Response) else answer


def page(answer: httpx.Response, kind: str, item: dict) -> Response:
    response = edited(answer, json.dumps(_CONVERT[kind](item)).encode())
    del response.headers["x-total-count"]
    return response


async def many(request: Request, upstream: Upstream, kind: str, items: list[dict]) -> Response:
    """Navidrome's own list with these items after it."""
    answer = await upstream.fetch(request)
    if not isinstance(answer, httpx.Response):
        return answer
    return added(answer, kind, items)


def added(answer: httpx.Response, kind: str, items: list[dict]) -> Response:
    own = read_list(answer)
    if own is None:
        return edited(answer, answer.content)
    body = json.dumps([*own, *(_CONVERT[kind](item) for item in items)]).encode()
    response = edited(answer, body)
    total = answer.headers.get("x-total-count", "")
    count = int(total) if total.isdigit() else len(own)
    response.headers["x-total-count"] = str(count + len(items))
    return response


def read_list(answer: httpx.Response) -> list[dict] | None:
    """The items in Navidrome's answer, or None when it is an error."""
    if not answer.is_success:
        return None
    try:
        items = answer.json()
    except ValueError:
        return None
    return items if isinstance(items, list) else None


# --- From the Subsonic description of an item to Navidrome's own ---


def _song(item: dict) -> dict:
    artist, artist_id = item.get("artist", ""), item.get("artistId", "")
    return {
        "id": item["id"],
        "title": item["title"],
        "album": item.get("album", ""),
        "albumId": item.get("albumId", ""),
        "artist": artist,
        "artistId": artist_id,
        "albumArtist": artist,
        "albumArtistId": artist_id,
        "participants": _participants(artist, artist_id),
        "trackNumber": item.get("track", 0),
        "discNumber": item.get("discNumber", 0),
        "year": item.get("year", 0),
        "duration": item.get("duration", 0),
        "size": item.get("size", 0),
        "suffix": item.get("suffix", ""),
        "bitRate": item.get("bitRate", 0),
        "genre": "",
        "lyrics": "[]",
        "path": "",
        "compilation": False,
        "missing": False,
    }


def _album(item: dict) -> dict:
    artist, artist_id = item.get("artist", ""), item.get("artistId", "")
    year = item.get("year", 0)
    return {
        "id": item["id"],
        "name": item["name"],
        "albumArtist": artist,
        "albumArtistId": artist_id,
        "participants": _participants(artist, artist_id),
        "songCount": item.get("songCount", 0),
        "duration": item.get("duration", 0),
        "size": 0,
        "minYear": year,
        "maxYear": year,
        "discs": {},
        "genre": "",
        "genres": None,
        "compilation": False,
        "missing": False,
    }


def _artist(item: dict) -> dict:
    albums, songs = item.get("albumCount", 0), item.get("songCount", 0)
    counts = {"albumCount": albums, "songCount": songs, "size": 0}
    return {
        "id": item["id"],
        "name": item["name"],
        "stats": {"albumartist": counts, "artist": counts, "maincredit": counts},
        **counts,
        "missing": False,
    }


def _participants(name: str, artist_id: str) -> dict:
    people = [{"id": artist_id, "name": name, "missing": False}]
    return {"albumartist": people, "artist": people}


_CONVERT = {"song": _song, "album": _album, "artist": _artist}
