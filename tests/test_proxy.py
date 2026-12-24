"""Passing requests on, and the wait test."""

import http.client
import json
import time
import xml.etree.ElementTree as ET

import httpx
import pytest

from placeholder_name_proxy.config import Settings
from placeholder_name_proxy.subsonic import NAMESPACE
from placeholder_name_proxy.wait_test import TONE

LOGIN = {"u": "listener", "t": "token", "s": "salt", "v": "1.16.1", "c": "test"}
SEARCH = LOGIN | {"query": " Wait  Test"}


@pytest.fixture(scope="module")
def proxy(make_proxy):
    return make_proxy(wait_test=True, wait_test_reset_seconds=0)


def test_forwards_requests_unchanged(proxy, navidrome):
    answer = proxy.put(
        "/api/a%2Fb%20c?x=1&x=2&q=%C3%A9", content=b"hello", headers={"remote-user": "admin"}
    )
    seen = answer.json()
    assert answer.status_code == 418
    assert answer.headers["x-from"] == "navidrome"
    assert (seen["method"], seen["path"]) == ("PUT", "/api/a%2Fb%20c")
    assert (seen["query"], seen["body"]) == ("x=1&x=2&q=%C3%A9", "hello")
    assert seen["headers"]["host"] == navidrome.removeprefix("http://")
    assert seen["headers"]["x-forwarded-host"] == proxy.base_url.netloc.decode()
    assert seen["headers"]["x-forwarded-proto"] == "http"
    assert "remote-user" not in seen["headers"]


def test_adds_no_headers_of_its_own(proxy):
    connection = http.client.HTTPConnection(proxy.base_url.host, proxy.base_url.port)
    connection.putrequest("GET", "/x", skip_accept_encoding=True)
    connection.endheaders()
    assert set(json.loads(connection.getresponse().read())["headers"]) == {
        "host",
        "x-forwarded-host",
        "x-forwarded-proto",
    }


def test_form_post_still_reaches_navidrome(proxy):
    seen = proxy.post("/rest/star.view", data=LOGIN | {"id": "abc"}).json()
    assert seen["body"]["id"] == "abc"


def test_search_adds_test_songs_after_own_music(proxy):
    data = proxy.get("/rest/search3.view", params=SEARCH | {"f": "json"}).json()
    songs = data["subsonic-response"]["searchResult3"]["song"]
    assert songs[0]["id"] == "own"
    assert [s["title"] for s in songs[1:4]] == [
        "Wait 1s (silent)",
        "Wait 1s (headers)",
        "Wait 1s (trickle)",
    ]
    assert len(songs) == 7

    root = ET.fromstring(proxy.get("/rest/search3", params=SEARCH).content)
    assert len(root.findall(f"{{{NAMESPACE}}}searchResult3/{{{NAMESPACE}}}song")) == 7


def test_every_kind_of_subsonic_search_and_page_has_the_test_songs(proxy):
    def ask(endpoint, **params):
        answer = proxy.get(f"/rest/{endpoint}", params=LOGIN | {"f": "json"} | params).json()
        return answer["subsonic-response"]

    found = ask("search2", query="wait test*", artistCount=0)["searchResult2"]
    assert (len(found["song"]), len(found["album"]), "artist" in found) == (6, 1, False)
    assert "song" not in ask("search2", query="wait test", songOffset=20)["searchResult2"]

    album = ask("getAlbum", id=found["song"][0]["albumId"])["album"]
    assert (album["id"], album["song"]) == (found["album"][0]["id"], found["song"])
    artist = ask("getArtist", id=album["artistId"])["artist"]
    assert artist["album"][0]["id"] == album["id"]
    assert ask("getMusicDirectory", id=artist["id"])["directory"]["child"][0]["id"] == album["id"]
    assert ask("getMusicDirectory", id=album["id"])["directory"]["child"] == found["song"]
    assert ask("star", id=found["song"][0]["id"])["status"] == "ok"
    assert ask("getAlbumInfo", id=album["id"])["error"]["code"] == 70


def test_web_page_search_and_pages_have_the_test_songs(proxy):
    def ask(path, token="good", **params):
        headers = {"x-nd-authorization": f"Bearer {token}"}
        return proxy.get(f"/api/{path}", params=params, headers=headers)

    songs = ask("song", title="wait test", _start=0, _end=15)
    assert [song["id"] for song in songs.json()][:1] == ["own"]
    assert (len(songs.json()), songs.headers["x-total-count"]) == (7, "7")
    assert songs.headers["x-nd-authorization"] == "Bearer new"
    assert len(ask("song", title="wait test", _start=15).json()) == 1
    assert len(ask("song", title="creep").json()) == 1

    album = ask("album", name="Wait Test").json()[1]
    assert ask(f"album/{album['id']}").json() == album
    assert ask("song", album_id=album["id"]).json() == songs.json()[1:]
    artist = ask("artist", name="wait test").json()[1]
    assert ask(f"artist/{artist['id']}").json() == artist
    assert ask("album", artist_id=artist["id"]).json()[1] == album

    for path, params in (("song", {"title": "wait test"}), (f"album/{album['id']}", {})):
        answer = ask(path, token="bad", **params)
        assert (answer.status_code, "wait" in answer.text) == (401, False)


def test_normal_search_and_failed_login_get_no_test_songs(proxy):
    normal = proxy.get("/rest/search3", params=SEARCH | {"query": "creep", "f": "json"})
    assert len(normal.json()["subsonic-response"]["searchResult3"]["song"]) == 1
    failed = proxy.get("/rest/search3", params=SEARCH | {"t": "wrong", "f": "json"})
    assert "placeholder-name-wait" not in failed.text


def test_test_song_needs_a_login(proxy):
    params = LOGIN | {"id": "placeholder-name-wait-silent-1", "t": "wrong", "f": "json"}
    answer = proxy.get("/rest/stream", params=params)
    assert answer.json()["subsonic-response"]["error"]["code"] == 40


def test_song_details(proxy):
    params = LOGIN | {"id": "placeholder-name-wait-silent-1", "f": "json"}
    data = proxy.get("/rest/getSong.view", params=params).json()["subsonic-response"]
    assert data["song"]["title"] == "Wait 1s (silent)"


@pytest.mark.parametrize("mode", ["silent", "headers", "trickle"])
def test_song_starts_late_and_is_complete(proxy, mode):
    started = time.monotonic()
    params = LOGIN | {"id": f"placeholder-name-wait-{mode}-2"}
    with proxy.stream("GET", "/rest/stream", params=params) as answer:
        headers_after = time.monotonic() - started
        body = answer.read()
    assert 1.9 < time.monotonic() - started < 3.5
    assert (headers_after > 1.9) == (mode == "silent")
    assert len(body) == int(answer.headers["content-length"])
    assert body.endswith(TONE)
    if mode == "trickle":
        size = sum(byte << shift for byte, shift in zip(body[6:10], (21, 14, 7, 0), strict=True))
        assert body[:3] == b"ID3" and body[10 + size :] == TONE


def test_retry_joins_the_running_wait_and_gets_its_range(make_proxy, caplog):
    proxy = make_proxy(wait_test=True)
    params = LOGIN | {"id": "placeholder-name-wait-silent-2"}
    started = time.monotonic()
    with pytest.raises(httpx.ReadTimeout):
        proxy.get("/rest/stream", params=params, timeout=1)
    answer = proxy.get("/rest/stream", params=params, headers={"range": "bytes=0-1"})
    assert time.monotonic() - started < 3
    assert (answer.status_code, answer.content) == (206, TONE[:2])
    assert "PLAYER GAVE UP" in caplog.text


def test_wait_test_can_be_turned_off(make_proxy):
    answer = make_proxy(wait_test=False).get("/rest/search3", params=SEARCH | {"f": "json"})
    assert "placeholder-name-wait" not in json.dumps(answer.json())


def test_says_so_when_navidrome_is_down(make_proxy, caplog):
    answer = make_proxy(navidrome_url="http://127.0.0.1:1").get("/")
    assert (answer.status_code, "cannot reach Navidrome" in answer.text) == (502, True)
    assert "CANNOT REACH NAVIDROME at http://127.0.0.1:1" in caplog.text


def test_reports_the_connection_at_startup(make_proxy, navidrome, caplog):
    with caplog.at_level("INFO"):
        make_proxy()
        time.sleep(0.3)
    assert f"Connected to Navidrome at {navidrome}" in caplog.text


def test_notices_that_another_server_answers(make_proxy, navidrome, caplog):
    with caplog.at_level("INFO"):
        make_proxy(navidrome_url=f"{navidrome}/other-server")
        time.sleep(0.3)
    assert "NOT A MUSIC SERVER" in caplog.text and "HTTP 404" in caplog.text
    assert "Connected to" not in caplog.text


def test_rejects_wrong_settings():
    with pytest.raises(ValueError):
        Settings(wait_test_seconds="5,soon")
