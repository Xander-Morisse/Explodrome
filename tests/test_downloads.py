"""Playing a MusicBrainz song, with a stand-in for slskd that "downloads" real audio files."""

import errno
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest
from conftest import serve
from mutagen.flac import FLAC
from mutagen.mp3 import MP3
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from test_musicbrainz import COVER_SONG, GROUP, LOGIN, SONG, FakeMusicBrainz

from placeholder_name_proxy import downloads
from placeholder_name_proxy.matching import Wishes, candidates, queries
from placeholder_name_proxy.wait_test import TONE

ID = f"mb-so-{SONG}-{GROUP}"
# The test song lasts 261 seconds on MusicBrainz, but the audio here is a tone of 10 seconds.
MATCH_ANY_LENGTH = {"slskd_length_tolerance_seconds": 300}
WISHES = Wishes(["flac", "mp3"], 256, 150, False, 5, frozenset({"live", "remix"}))


def _file(name: str, size: int, **details) -> dict:
    return {"filename": name, "size": size, "isLocked": False} | details


def _user(name: str, *files: dict, free: bool = True, speed: int = 1000) -> dict:
    return {
        "username": name,
        "hasFreeUploadSlot": free,
        "uploadSpeed": speed,
        "queueLength": 0,
        "files": list(files),
    }


class FakeSlskd:
    """Answers like slskd 0.26: batches, a busy limit, and files that appear when done."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.audio: dict[str, bytes] = {}
        self.responses: list[dict] = []
        self.states: dict[str, str] = {}
        self.seconds = 0.0
        self.batches = True
        self.busy = 1
        self.searches: list[str] = []
        self.downloads: list[dict] = []
        self.cancelled: list[str] = []
        self.deleted_searches = 0
        self.url, self.server = serve(
            Starlette(
                routes=[
                    Route("/api/v0/application", self._application),
                    Route("/api/v0/searches", self._search, methods=["POST"]),
                    Route("/api/v0/searches/{id}", self._one_search, methods=["GET", "DELETE"]),
                    Route("/api/v0/searches/{id}/responses", self._responses),
                    Route("/api/v0/transfers/downloads/batches", self._batch, methods=["POST"]),
                    Route(
                        "/api/v0/transfers/downloads/{user}", self._user, methods=["GET", "POST"]
                    ),
                    Route(
                        "/api/v0/transfers/downloads/{user}/{id}", self._cancel, methods=["DELETE"]
                    ),
                ]
            )
        )

    async def _application(self, request: Request) -> Response:
        if request.headers.get("x-api-key") != "secret":
            return Response(status_code=401)
        return JSONResponse({"server": {"isLoggedIn": True}})

    async def _search(self, request: Request) -> Response:
        if self.busy:
            self.busy -= 1
            return Response("Only one concurrent operation is permitted", status_code=429)
        self.searches.append((await request.json())["searchText"])
        return JSONResponse({"id": "s1", "state": "InProgress"})

    async def _one_search(self, request: Request) -> Response:
        if request.method == "DELETE":
            self.deleted_searches += 1
            return Response(status_code=204)
        return JSONResponse({"id": "s1", "endedAt": "2026-01-01T00:00:00Z"})

    async def _responses(self, _: Request) -> Response:
        return JSONResponse(self.responses)

    async def _batch(self, request: Request) -> Response:
        if not self.batches:
            return Response(status_code=405)
        body = await request.json()
        self._start(body["username"], body["files"][0])
        return JSONResponse({"batch": {}, "failures": []}, status_code=201)

    def _start(self, user: str, file: dict) -> None:
        self.downloads.append(file | {"username": user, "at": time.monotonic()})

    async def _user(self, request: Request) -> Response:
        user = request.path_params["user"]
        if request.method == "POST":
            self._start(user, (await request.json())[0])
            return JSONResponse({"enqueued": [{}], "failed": []}, status_code=201)
        files = []
        for number, download in enumerate(self.downloads):
            if download["username"] != user:
                continue
            state = self.states.get(user, "Completed, Succeeded")
            if time.monotonic() - download["at"] < self.seconds:
                state = "InProgress"
            elif "Succeeded" in state:
                folder, name = download["filename"].split("\\")[-2:]
                target = self.folder / folder / name
                target.parent.mkdir(exist_ok=True)
                target.write_bytes(self.audio[name])
            files.append(
                {
                    "id": str(number),
                    "filename": download["filename"],
                    "state": state,
                    "bytesTransferred": 0,
                    "requestedAt": f"2026-01-01T00:00:{number:02d}",
                }
            )
        return JSONResponse({"username": user, "directories": [{"files": files}]})

    async def _cancel(self, request: Request) -> Response:
        self.cancelled.append(request.path_params["user"])
        return Response(status_code=204)


@pytest.fixture(scope="session")
def flac(tmp_path_factory) -> bytes:
    if not shutil.which("ffmpeg"):
        pytest.skip("needs ffmpeg")
    path = tmp_path_factory.mktemp("audio") / "a.flac"
    sound = "sine=frequency=440:duration=10"
    command = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", sound, str(path)]
    subprocess.run(command, check=True)
    return path.read_bytes()


@pytest.fixture
def slskd(tmp_path):
    folder = tmp_path / "slskd"
    folder.mkdir()
    fake = FakeSlskd(folder)
    yield fake
    fake.server.should_exit = True


@pytest.fixture
def make(make_proxy, slskd, tmp_path):
    musicbrainz = FakeMusicBrainz()

    def start(**settings):
        defaults = {
            "musicbrainz": "fallback",
            "musicbrainz_url": musicbrainz.url,
            "covers_url": musicbrainz.url,
            "musicbrainz_requests_per_second": 50,
            "slskd_url": slskd.url,
            "slskd_api_key": "secret",
            "slskd_folder": slskd.folder,
            "songs_folder": tmp_path / "songs",
        }
        return make_proxy(**defaults | MATCH_ANY_LENGTH | settings)

    yield start
    musicbrainz.server.should_exit = True


def play(proxy, song: str = ID, **headers):
    return proxy.get("/rest/stream", params=LOGIN | {"id": song}, headers=headers, timeout=30)


def offer(slskd: FakeSlskd, name: str, audio: bytes, user: str = "sharer", **details) -> dict:
    slskd.audio[name] = audio
    path = f"@@music\\The Band\\Studio Album\\{name}"
    return _user(user, _file(path, len(audio), **details))


def test_plays_a_song_that_is_not_in_the_library(make, slskd, flac, tmp_path):
    slskd.responses = [
        offer(slskd, "02 - Nothing Here.mp3", TONE, "mp3 user", bitRate=320),
        offer(slskd, "02 - The Band - Nothing Here.flac", flac, "flac user & co"),
    ]
    proxy = make()
    answer = play(proxy)
    assert (answer.status_code, answer.headers["content-type"]) == (200, "audio/flac")
    assert slskd.searches == ["the band nothing here"]
    assert slskd.deleted_searches == 1

    stored = tmp_path / "songs" / f"{ID}.flac"
    assert stored.read_bytes() == answer.content
    audio = FLAC(stored)
    assert (audio["title"], audio["artist"]) == (["Nothing Here"], ["The Band feat. Guest"])
    assert (audio["musicbrainz_releasegroupid"], audio["date"]) == ([GROUP], ["1997"])
    assert audio.pictures[0].data == b"picture"
    # slskd's own copy and its empty folder are gone.
    assert list(slskd.folder.iterdir()) == []

    # The second time, the song is here already, and the player can skip through it.
    part = play(proxy, range="bytes=100-199")
    assert (part.status_code, part.content) == (206, answer.content[100:200])
    assert len(slskd.downloads) == 1
    details = proxy.get("/rest/getSong", params=LOGIN | {"id": ID}).json()["subsonic-response"]
    assert details["song"]["suffix"] == "flac"
    assert details["song"]["size"] == len(answer.content)


def test_keeps_the_player_waiting_with_padding(make, slskd, monkeypatch, tmp_path):
    monkeypatch.setattr(downloads, "QUIET_SECONDS", 0.3)
    slskd.seconds = 2
    slskd.responses = [offer(slskd, "Nothing Here.mp3", TONE, bitRate=320)]
    proxy = make()
    started = time.monotonic()
    with proxy.stream("GET", "/rest/stream", params=LOGIN | {"id": ID}, timeout=30) as answer:
        assert time.monotonic() - started < 1.5
        body = answer.read()
    stored = (tmp_path / "songs" / f"{ID}.mp3").read_bytes()
    size = sum(byte << shift for byte, shift in zip(body[6:10], (21, 14, 7, 0), strict=True))
    assert body[:3] == b"ID3" and body[10 + size :] == stored
    assert MP3(tmp_path / "songs" / f"{ID}.mp3").tags["TPE1"].text == ["The Band feat. Guest"]


def test_download_goes_on_when_the_player_hangs_up(make, slskd, flac):
    slskd.seconds = 2
    slskd.responses = [offer(slskd, "Nothing Here.flac", flac)]
    proxy = make()
    with pytest.raises(Exception, match="timed out"):
        proxy.get("/rest/stream", params=LOGIN | {"id": ID}, timeout=1)
    # Resonus prepares the next songs by asking for two bytes. That gets an exact answer.
    assert play(proxy, range="bytes=0-1").content == b"fL"
    assert len(slskd.downloads) == 1


def test_tries_the_next_person(make, slskd, flac):
    names = ("offline", "damaged", "stuck", "good")
    slskd.responses = [
        offer(slskd, f"{number} Nothing Here.flac", flac, name) | {"uploadSpeed": 100 - number}
        for number, name in enumerate(names)
    ]
    slskd.audio["1 Nothing Here.flac"] = b"x" * len(flac)
    slskd.states = {"offline": "Completed, Errored", "stuck": "Queued, Remotely"}
    assert play(make(slskd_stall_seconds=1)).status_code == 200
    assert [d["username"] for d in slskd.downloads] == list(names)
    assert slskd.cancelled == ["offline", "stuck"]


def test_a_missing_cover_does_not_matter(make, slskd, flac):
    slskd.responses = [offer(slskd, "Nothing Here.flac", flac)]
    answer = play(make(covers_url="http://127.0.0.1:1"))
    assert answer.headers["content-type"] == "audio/flac"


def test_a_full_disk_leaves_nothing_behind(make, slskd, flac, tmp_path, monkeypatch, caplog):
    def full(source, target):
        Path(target).write_bytes(b"half a song")
        raise OSError(errno.ENOSPC, "No space left on device", str(target))

    monkeypatch.setattr(downloads.shutil, "copyfile", full)
    slskd.responses = [offer(slskd, "Nothing Here.flac", flac)]
    error = play(make()).json()["subsonic-response"]["error"]
    assert error["message"] == "The server's disk is full"
    assert list((tmp_path / "songs").iterdir()) == list(slskd.folder.iterdir()) == []
    assert "DISK FULL: [Errno 28]" in caplog.text and "Traceback" not in caplog.text


def test_downloads_nothing_when_a_disk_is_almost_full(make, slskd, caplog):
    error = play(make(slskd_min_free_megabytes=1e12)).json()["subsonic-response"]["error"]
    assert error["message"] == "The server's disk is full"
    assert slskd.searches == slskd.downloads == []
    assert "SONGS_FOLDER" in caplog.text


def test_older_slskd_without_batches(make, slskd, flac):
    slskd.batches = False
    slskd.responses = [offer(slskd, "Nothing Here.flac", flac)]
    assert play(make()).headers["content-type"] == "audio/flac"


def test_says_why_a_song_does_not_play(make, slskd):
    proxy = make()
    for _ in range(2):  # the second time without a new search
        error = play(proxy).json()["subsonic-response"]["error"]
        assert error["message"] == "Nobody on Soulseek shares this song right now"
    assert len(slskd.searches) == 1
    assert play(make(slskd_url="")).json()["subsonic-response"]["error"]["code"] == 70


def test_needs_a_login(make, slskd):
    answer = make().get("/rest/stream", params=LOGIN | {"id": ID, "t": "wrong"})
    assert answer.json()["subsonic-response"]["error"]["code"] == 40
    assert slskd.searches == []


def test_files_that_were_there_before_stay(make, slskd, flac):
    older = slskd.folder / "mine" / "Nothing Here.flac"
    older.parent.mkdir()
    older.write_bytes(b"mine")
    slskd.responses = [offer(slskd, "Nothing Here.flac", flac)]
    play(make())
    assert older.read_bytes() == b"mine"


def test_two_players_share_one_download(make, slskd, flac):
    slskd.seconds = 1
    slskd.responses = [offer(slskd, "Nothing Here.flac", flac)]
    proxy = make()
    answers = []
    threads = [threading.Thread(target=lambda: answers.append(play(proxy))) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert answers[0].content == answers[1].content != b""
    assert len(slskd.downloads) == 1


def test_songs_are_deleted_some_days_after_the_last_play(make, tmp_path):
    folder = tmp_path / "songs"
    folder.mkdir()
    old, new, other = folder / f"{ID}.flac", folder / f"mb-so-{COVER_SONG}.mp3", folder / "x.flac"
    for path, days in ((old, 3), (new, 1), (other, 9)):
        path.write_bytes(b"x")
        os.utime(path, (time.time() - days * 86400,) * 2)
    make(delete_after_days=2)
    time.sleep(0.3)
    assert (old.exists(), new.exists(), other.exists()) == (False, True, True)


def test_reports_the_connection(make, caplog):
    with caplog.at_level("INFO"):
        make()
        make(slskd_api_key="wrong")
        make(slskd_url="http://127.0.0.1:1")
        time.sleep(0.5)
    for text in ("Connected to slskd", "SLSKD REFUSED THE API KEY", "CANNOT REACH SLSKD"):
        assert text in caplog.text


SONG_ASKED = {
    "title": "Don't Stop (feat. X)",
    "artist": "Beyoncé feat. X",
    "artists": [{"name": "Beyoncé"}, {"name": "X"}],
    "album": "Best",
    "duration": 200,
}


def test_searches_with_and_without_extras():
    assert queries(SONG_ASKED) == ["beyonce dont stop feat x", "beyonce dont stop"]


def test_picks_the_right_file():
    def user(name, file, **options):
        path = f"m\\Beyonce\\Best\\{file.pop('name')}"
        return _user(name, _file(path, file.pop("size", 1000), **file), **options)

    responses = [
        user("mp3", {"name": "Dont Stop.mp3", "bitRate": 320, "length": 201}),
        user("low", {"name": "Dont Stop.mp3", "bitRate": 128, "length": 200}),
        user("slow", {"name": "Don’t Stop.flac", "length": 200}, speed=1),
        user("hires", {"name": "Don't Stop.flac", "length": 200, "bitDepth": 24}),
        user("best", {"name": "01 Don't Stop.flac", "length": 199, "bitDepth": 16}),
        user("busy", {"name": "Don't Stop.flac", "length": 200}, free=False),
        user("live", {"name": "Don't Stop (Live).flac", "length": 200}),
        user("long", {"name": "Don't Stop.flac", "length": 300}),
        user("other", {"name": "Stop.flac", "length": 200}),
        user("huge", {"name": "Don't Stop.flac", "length": 200, "size": 200_000_000}),
    ]
    found = [candidate.username for candidate in candidates(responses, SONG_ASKED, WISHES)]
    assert found == ["best", "slow", "hires", "mp3", "busy"]
    live = SONG_ASKED | {"title": "Don't Stop (Live)"}
    assert "live" in [c.username for c in candidates(responses, live, WISHES)]
