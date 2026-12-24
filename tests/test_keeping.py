"""Liking a downloaded song, with a stand-in for Navidrome that finds files in the library."""

import json
import time
from urllib.parse import parse_qsl

import pytest
from conftest import serve
from mutagen.flac import FLAC
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from test_downloads import ID, MATCH_ANY_LENGTH, flac, offer, play, slskd  # noqa: F401
from test_musicbrainz import GROUP, LOGIN, SONG, FakeMusicBrainz

from placeholder_name_proxy import keeper
from placeholder_name_proxy.keeper import file_name

OTHER = f"mb-so-{SONG[:-1]}9-{GROUP}"


class FakeNavidrome:
    def __init__(self, library):
        self.library = library
        self.changes: list[tuple[str, dict]] = []
        self.url, self.server = serve(
            Starlette(routes=[Route("/{p:path}", self._answer, methods=["GET", "POST"])])
        )

    def _songs(self) -> list[dict]:
        songs = []
        for path in sorted(self.library.rglob("*.flac")):
            recording = FLAC(path).get("musicbrainz_trackid", [""])[0]
            songs.append({"id": f"real {path.stem}", "musicBrainzId": recording})
        return songs

    async def _answer(self, request: Request) -> Response:
        path = request.url.path.removesuffix(".view")
        if path.startswith("/api/"):
            if request.headers.get("x-nd-authorization") != "Bearer good":
                return Response(status_code=401)
            if request.method == "GET":
                found = [s | {"mbzRecordingID": s["musicBrainzId"]} for s in self._songs()]
                return JSONResponse(found)
            self.changes.append((path, await request.json()))
            return JSONResponse({"added": len(self.changes[-1][1]["ids"])})

        params = dict(request.query_params) | dict(parse_qsl((await request.body()).decode()))
        content: dict = {"status": "ok"}
        if params.get("t") != "token":
            content = {"status": "failed"}
        elif path == "/rest/search3":
            content["searchResult3"] = {"song": self._songs()}
        elif path == "/rest/getSong":
            if params["id"] not in [song["id"] for song in self._songs()]:
                content = {"status": "failed", "error": {"code": 70}}
        elif path not in {"/rest/ping", "/rest/startScan"}:
            self.changes.append((path, {k: v for k, v in params.items() if k not in LOGIN}))
            if path == "/rest/createPlaylist":
                content["playlist"] = {"id": "new list"}
        return JSONResponse({"subsonic-response": content})


@pytest.fixture
def library(tmp_path):
    folder = tmp_path / "music"
    folder.mkdir()
    return folder


@pytest.fixture
def own(library):
    fake = FakeNavidrome(library)
    yield fake
    fake.server.should_exit = True


@pytest.fixture
def proxy(make_proxy, slskd, flac, own, library, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(keeper, "_LOOK_EVERY_SECONDS", 0.1)
    musicbrainz = FakeMusicBrainz()
    slskd.responses = [offer(slskd, "Nothing Here.flac", flac)]
    yield lambda: make_proxy(
        navidrome_url=own.url,
        musicbrainz="fallback",
        musicbrainz_url=musicbrainz.url,
        covers_url=musicbrainz.url,
        musicbrainz_requests_per_second=50,
        slskd_url=slskd.url,
        slskd_api_key="secret",
        slskd_folder=slskd.folder,
        data_folder=tmp_path / "songs",
        music_folder="/somewhere",
        library_folder=library,
        **MATCH_ANY_LENGTH,
    )
    musicbrainz.server.should_exit = True


def ask(proxy, endpoint: str, **params) -> dict:
    answer = proxy.get(f"/rest/{endpoint}.view", params=LOGIN | params)
    return answer.json()["subsonic-response"]


def wait_for(condition) -> None:
    for _ in range(100):
        if condition():
            return
        time.sleep(0.05)
    raise AssertionError("it did not happen in time")


def test_like_copies_the_song_and_reaches_navidrome(proxy, own, library, slskd):  # noqa: F811
    client = proxy()
    played = play(client).content
    assert ask(client, "star", id=ID)["status"] == "ok"
    wait_for(lambda: own.changes)
    kept = library / "The Band" / "Studio Album" / "02 Nothing Here.flac"
    assert own.changes == [("/rest/star", {"id": "real 02 Nothing Here"})]
    assert list(library.rglob("*.*")) == [kept]
    audio = FLAC(kept)
    assert (audio["title"], audio["artist"]) == (["Nothing Here"], ["The Band feat. Guest"])
    assert (audio["musicbrainz_releasegroupid"], audio["date"]) == ([GROUP], ["1997"])
    assert (audio["tracknumber"], audio.pictures[0].data) == (["2"], b"picture")
    assert len(slskd.downloads) == 1
    # slskd's file is still there, unchanged.
    assert [path.read_bytes() for path in slskd.folder.rglob("*.flac")] == [played]

    # From now on the old ID means the real song, also after a restart.
    own.changes.clear()
    client = proxy()
    assert ask(client, "scrobble", id=ID)["status"] == "ok"
    assert own.changes == [("/rest/scrobble", {"id": "real 02 Nothing Here"})]

    # Taken out of the library: the song can be downloaded again.
    kept.unlink()
    assert len(play(client).content) == len(played)


def test_like_without_playing_downloads_first(proxy, own, library, slskd):  # noqa: F811
    slskd.seconds = 0.5
    client = proxy()
    ask(client, "star", id=ID)
    assert "starred" in ask(client, "getSong", id=ID)["song"]
    wait_for(lambda: own.changes)
    assert len(list(library.rglob("*.flac"))) == 1


def test_unlike_in_time_keeps_it_out_of_the_library(proxy, own, library, slskd, tmp_path):  # noqa: F811
    slskd.seconds = 0.5
    client = proxy()
    ask(client, "star", id=ID)
    ask(client, "unstar", id=ID)
    wait_for(lambda: (tmp_path / "songs" / "downloads.json").exists())
    time.sleep(0.3)
    assert list(library.iterdir()) == own.changes == []


def test_playlists(proxy, own):
    client = proxy()
    ask(client, "createPlaylist", name="List", songId=[ID, "own"])
    ask(client, "updatePlaylist", playlistId="old list", songIdToAdd=ID)
    wait_for(lambda: len(own.changes) == 4)
    real = "real 02 Nothing Here"
    assert own.changes == [
        ("/rest/createPlaylist", {"name": "List", "songId": "own"}),
        ("/rest/updatePlaylist", {"playlistId": "old list"}),
        ("/rest/updatePlaylist", {"playlistId": "new list", "songIdToAdd": real}),
        ("/rest/updatePlaylist", {"playlistId": "old list", "songIdToAdd": real}),
    ]


def test_playlist_on_the_web_page(proxy, own):
    client = proxy()
    path, body = "/api/playlist/p1/tracks", json.dumps({"ids": ["own", ID]})
    assert client.post(path, content=body).status_code == 403
    headers = {"x-nd-authorization": "Bearer good"}
    assert client.post(path, content=body, headers=headers).json() == {"added": 2}
    wait_for(lambda: len(own.changes) == 2)
    assert own.changes == [(path, {"ids": ["own"]}), (path, {"ids": ["real 02 Nothing Here"]})]


def test_needs_a_login_and_only_keeps_songs(proxy, own, slskd):  # noqa: F811
    client = proxy()
    assert ask(client, "star", id=ID, t="wrong")["error"]["code"] == 40
    assert ask(client, "star", albumId=f"mb-al-{GROUP}")["status"] == "failed"
    time.sleep(0.2)
    assert slskd.searches == own.changes == []


def test_file_names_are_safe():
    song = {"title": "../What?", "artist": "AC/DC", "album": "...", "track": 3}
    assert file_name("{artist}/{album}/{track} {title}", song) == "AC_DC/Unknown/03 .._What_"
    assert file_name("{album} ({year})/{track} {title}", {"title": "é" * 300, "artist": "A"})
    long = file_name("{title}", {"title": "é" * 300, "artist": "A"})
    assert len(long.encode()) <= 200
