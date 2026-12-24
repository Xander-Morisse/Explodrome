"""Music from a stand-in for MusicBrainz, in the shape its documentation describes."""

import threading
import time
import xml.etree.ElementTree as ET

import pytest
from conftest import serve
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from placeholder_name_proxy.musicbrainz import _query, _words
from placeholder_name_proxy.subsonic import NAMESPACE

LOGIN = {"u": "listener", "t": "token", "s": "salt", "v": "1.16.1", "c": "test", "f": "json"}
SEARCH = LOGIN | {"query": "nothing here"}


def uuid(number: int) -> str:
    return f"00000000-0000-4000-8000-{number:012d}"


ARTIST, GROUP, LIVE_GROUP, SONG, LIVE_SONG, COVER_SONG = (uuid(n) for n in range(1, 7))
CREDIT = [
    {"name": "The Band", "joinphrase": " feat. ", "artist": {"id": ARTIST, "name": "Band"}},
    {"name": "Guest", "artist": {"id": uuid(9), "name": "Guest"}},
]
STUDIO = {
    "id": GROUP,
    "title": "Studio Album",
    "primary-type": "Album",
    "first-release-date": "1997-05-21",
    "artist-credit": CREDIT,
    "count": 9,
}
LIVE = STUDIO | {"id": LIVE_GROUP, "title": "Live Album", "secondary-types": ["Live"], "count": 1}


def _release(group: dict, date: str, status: str = "Official") -> dict:
    return {
        "id": uuid(50),
        "title": group["title"],
        "status": status,
        "date": date,
        "release-group": group,
        "artist-credit": CREDIT,
    }


RECORDINGS = [
    {
        "id": COVER_SONG,
        "score": 100,
        "title": "Nothing Here",
        "length": 200000,
        "artist-credit": [{"name": "Cover Band", "artist": {"id": uuid(8), "name": "Cover Band"}}],
        "releases": [_release(STUDIO, "2010")],
    },
    {
        "id": LIVE_SONG,
        "score": 100,
        "title": "Nothing here",
        "artist-credit": CREDIT,
        "releases": [_release(LIVE, "1999")],
    },
    {
        "id": SONG,
        "score": 100,
        "title": "Nothing Here",
        "length": 261400,
        "artist-credit": CREDIT,
        "releases": [_release(STUDIO, "1997"), _release(STUDIO, "2009"), _release(LIVE, "1999")],
    },
    {"id": uuid(7), "score": 90, "title": "Never released", "artist-credit": CREDIT},
]


class FakeMusicBrainz:
    def __init__(self):
        self.requests: list[tuple[str, dict]] = []
        self.busy = 0
        self.delay = 0.0
        self.url, self.server = serve(
            Starlette(
                routes=[
                    Route("/ws/2/{path:path}", self._answer),
                    Route("/release-group/{group}/{file}", self._cover),
                    Route("/image", lambda _: Response(b"picture", media_type="image/jpeg")),
                ]
            )
        )

    def _answer(self, request: Request) -> Response:
        path, params = request.path_params["path"], dict(request.query_params)
        self.requests.append((path, params))
        time.sleep(self.delay)
        if self.busy:
            self.busy -= 1
            return Response(status_code=503, headers={"retry-after": "0"})
        track = {"position": 2, "title": "Nothing Here", "recording": RECORDINGS[2]}
        media = [{"position": 1, "tracks": [track]}]
        answers = {
            "recording": {"recordings": RECORDINGS},
            "release-group": {"release-groups": [LIVE, STUDIO], "release-group-count": 2},
            "artist": {"artists": [{"id": ARTIST, "name": "The Band", "score": 100}]},
            f"recording/{SONG}": RECORDINGS[2],
            f"artist/{ARTIST}": {"id": ARTIST, "name": "The Band", "sort-name": "Band, The"},
            "release": {
                "releases": [
                    _release(STUDIO, "1996", "Bootleg") | {"media": media * 2},
                    _release(STUDIO, "1997") | {"media": media},
                ]
            },
        }
        if path not in answers:
            return JSONResponse({"error": "Not Found"}, status_code=404)
        return JSONResponse(answers[path])

    def _cover(self, request: Request) -> Response:
        self.requests.append(("cover", request.path_params))
        if request.path_params["group"] != GROUP:
            return Response(status_code=404)
        return RedirectResponse("/image", status_code=307)


@pytest.fixture
def fake():
    server = FakeMusicBrainz()
    yield server
    server.server.should_exit = True


@pytest.fixture
def make(make_proxy, fake):
    def start(**settings):
        defaults = {
            "musicbrainz": "fallback",
            "musicbrainz_url": fake.url,
            "covers_url": fake.url,
            "musicbrainz_requests_per_second": 50,
        }
        return make_proxy(**defaults | settings)

    return start


def get(proxy, endpoint: str, **params) -> dict:
    return proxy.get(f"/rest/{endpoint}.view", params=LOGIN | params).json()["subsonic-response"]


def test_search_shows_musicbrainz_when_the_library_has_nothing(make):
    result = make().get("/rest/search3", params=SEARCH).json()["subsonic-response"]
    songs = result["searchResult3"]["song"]
    # One entry per song: the studio version, before a cover that was released less often.
    assert [s["id"] for s in songs] == [
        f"mb-so-{SONG}-{GROUP}",
        f"mb-so-{COVER_SONG}-{GROUP}",
    ]
    assert songs[0]["artist"] == "The Band feat. Guest"
    assert (songs[0]["album"], songs[0]["year"], songs[0]["duration"]) == (
        "Studio Album",
        1997,
        261,
    )
    assert [a["name"] for a in result["searchResult3"]["album"]] == ["Studio Album", "Live Album"]
    assert result["searchResult3"]["artist"][0]["id"] == f"mb-ar-{ARTIST}"


def test_search_in_xml(make):
    answer = make().get("/rest/search3", params=SEARCH | {"f": "xml"})
    result = ET.fromstring(answer.content)[0]
    kinds = [element.tag.removeprefix(f"{{{NAMESPACE}}}") for element in result]
    assert kinds == ["artist", "album", "album", "song", "song"]
    assert result[3].get("isDir") == "false"
    assert result[3][0].get("name") == "The Band"


def test_own_music_keeps_musicbrainz_out(make, fake):
    songs = get(make(), "search3", query="own song")["searchResult3"]["song"]
    assert [s["id"] for s in songs] == ["own"]
    assert fake.requests == []


def test_always_mode_adds_after_own_music_without_doubles(make, monkeypatch):
    own = RECORDINGS[2] | {"title": "Own Song", "artist-credit": [{"name": "me"} | CREDIT[1]]}
    monkeypatch.setitem(RECORDINGS[2], "title", "Other")
    monkeypatch.setattr("test_musicbrainz.RECORDINGS", [own, RECORDINGS[2]])
    songs = get(make(musicbrainz="always"), "search3", query="own song")["searchResult3"]["song"]
    assert [s["id"] for s in songs][0] == "own"
    assert "Own Song" not in [s["title"] for s in songs]


def test_limits_and_counts(make, fake):
    proxy = make(musicbrainz_songs=1, musicbrainz_albums=0)
    result = get(proxy, "search3", query="nothing here", artistCount=0)["searchResult3"]
    assert {kind: len(items) for kind, items in result.items()} == {"song": 1}
    assert [path for path, _ in fake.requests] == ["recording"]


def test_empty_short_and_later_pages_only_use_the_library(make, fake):
    proxy = make(musicbrainz="always")
    for params in ({"query": '""'}, {"query": "x"}, {"query": "nothing here", "songOffset": 20}):
        get(proxy, "search3", **params)
    assert fake.requests == []


def test_album_song_and_artist_pages(make):
    proxy = make()
    album = get(proxy, "getAlbum", id=f"mb-al-{GROUP}")["album"]
    assert (album["name"], album["songCount"], album["duration"]) == ("Studio Album", 1, 261)
    assert (album["song"][0]["track"], album["song"][0]["discNumber"]) == (2, 1)
    song = get(proxy, "getSong", id=f"mb-so-{SONG}-{GROUP}")["song"]
    assert song["title"] == "Nothing Here"
    artist = get(proxy, "getArtist", id=f"mb-ar-{ARTIST}")["artist"]
    assert [a["name"] for a in artist["album"]] == ["Studio Album"]


def test_song_id_works_without_a_search_first(make):
    song = get(make(), "getSong", id=f"mb-so-{SONG}-{GROUP}")["song"]
    assert (song["title"], song["album"]) == ("Nothing Here", "Studio Album")


def test_covers_are_fetched_once(make, fake):
    proxy = make()
    params = LOGIN | {"id": f"mb-so-{SONG}-{GROUP}", "size": 300}
    for _ in range(2):
        cover = proxy.get("/rest/getCoverArt", params=params)
        assert (cover.content, cover.headers["content-type"]) == (b"picture", "image/jpeg")
    assert [params["file"] for _, params in fake.requests] == ["front-500"]
    assert get(proxy, "getCoverArt", id=f"mb-al-{LIVE_GROUP}")["error"]["code"] == 70


def test_navidrome_never_sees_outside_ids(make):
    proxy = make()
    song = f"mb-so-{SONG}-{GROUP}"
    for endpoint, params in (
        ("stream", {"id": song}),
        ("star", {"id": ["own", song]}),
        ("updatePlaylist", {"playlistId": "1", "songIdToAdd": ["own", song]}),
    ):
        assert get(proxy, endpoint, **params)["error"]["code"] == 70
    assert get(proxy, "scrobble", id=song)["status"] == "ok"
    assert get(proxy, "getArtistInfo2", id=f"mb-ar-{ARTIST}")["artistInfo2"] == {}


def test_outside_items_need_a_login(make, fake):
    answer = get(make(), "getAlbum", id=f"mb-al-{GROUP}", t="wrong")
    assert answer["error"]["code"] == 40
    assert fake.requests == []


def test_asks_again_when_musicbrainz_is_busy(make, fake):
    fake.busy = 5
    assert get(make(), "getAlbum", id=f"mb-al-{GROUP}")["status"] == "ok"


def test_unknown_item(make):
    assert get(make(), "getArtist", id=f"mb-ar-{uuid(99)}")["error"]["code"] == 70


def test_search_survives_a_musicbrainz_failure(make):
    proxy = make(musicbrainz_url="http://127.0.0.1:1")
    assert get(proxy, "search3", query="nothing here")["status"] == "ok"


def test_slow_musicbrainz_does_not_hold_up_the_search(make, fake):
    fake.delay = 2
    started = time.monotonic()
    get(make(musicbrainz_timeout_seconds=0.5), "search3", query="nothing here")
    assert time.monotonic() - started < 1.5


def test_slow_album_page_gives_an_error_in_time(make, fake):
    fake.delay = 2
    started = time.monotonic()
    answer = get(make(musicbrainz_timeout_seconds=0.5), "getAlbum", id=f"mb-al-{GROUP}")
    assert (answer["status"], time.monotonic() - started < 1.5) == ("failed", True)


def test_newer_search_stops_the_older_one(make, fake):
    proxy = make(musicbrainz="always")
    fake.delay = 0.6
    old = threading.Thread(target=get, args=(proxy, "search3"), kwargs={"query": "first"})
    old.start()
    time.sleep(0.2)
    get(proxy, "search3", query="second")
    old.join()
    asked = [params["query"].split(")")[0] for _, params in fake.requests]
    assert sum("first" in query for query in asked) == 1
    assert sum("second" in query for query in asked) == 3


def test_requests_are_spread_out(make):
    started = time.monotonic()
    get(make(musicbrainz_requests_per_second=5), "search3", query="nothing here")
    assert time.monotonic() - started > 0.4


def test_query_is_escaped_and_the_last_word_may_be_unfinished():
    query = _query(_words("AC/DC - Hells be"), ("recording", "artist"))
    assert query == (
        r"(recording:ac\/dc OR artist:ac\/dc) AND (recording:hells OR artist:hells)"
        " AND (recording:be OR recording:be* OR artist:be OR artist:be*)"
    )


def test_web_page_search_and_pages_show_musicbrainz(make, fake):
    proxy = make()

    def ask(path, token="good", **params):
        headers = {"x-nd-authorization": f"Bearer {token}"}
        return proxy.get(f"/api/{path}", params=params, headers=headers)

    # Without a login, with own music, or with a filter such as favourites: only Navidrome.
    assert ask("song", token="bad", title="nothing here").status_code == 401
    assert ask(f"album/mb-al-{GROUP}", token="bad").status_code == 401
    assert [s["id"] for s in ask("song", title="own").json()] == ["own"]
    assert ask("song", title="nothing here", starred="true").json() == []
    assert ask("song", title="nothing here", _start=15).json() == []
    assert fake.requests == []

    songs = ask("song", title="nothing here", _start=0, _end=15, _sort="title")
    assert songs.headers["x-total-count"] == "2"
    song = songs.json()[0]
    assert (song["id"], song["artist"]) == (f"mb-so-{SONG}-{GROUP}", "The Band feat. Guest")

    album = ask("album", name="nothing here").json()[0]
    assert album["id"] == song["albumId"] == f"mb-al-{GROUP}"
    assert ask(f"album/{album['id']}").json()["songCount"] == 1
    assert [s["id"] for s in ask("song", album_id=album["id"]).json()] == [song["id"]]

    artist = ask("artist", name="nothing here").json()[0]
    assert ask(f"artist/{artist['id']}").json()["name"] == "The Band"
    assert [a["id"] for a in ask("album", artist_id=artist["id"]).json()] == [album["id"]]
    assert ask(f"album/mb-al-{LIVE_SONG}x").status_code == 418  # not ours, so Navidrome's

    for cover in (f"mf-{song['id']}", f"al-{album['id']}_0"):
        assert proxy.get("/rest/getCoverArt", params=LOGIN | {"id": cover}).content == b"picture"
