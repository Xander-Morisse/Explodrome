"""The proxy and a stand-in for Navidrome, both on real ports."""

import http.client
import json
import socket
import threading
import time
import xml.etree.ElementTree as ET
from urllib.parse import parse_qsl

import httpx
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from placeholder_name_proxy.app import create_app
from placeholder_name_proxy.config import Settings
from placeholder_name_proxy.wait_test import NAMESPACE, TONE

LOGIN = {"u": "listener", "t": "token", "s": "salt", "v": "1.16.1", "c": "test"}
SEARCH = LOGIN | {"query": " Wait  Test"}


def _serve(app) -> tuple[str, uvicorn.Server]:
    sock = socket.create_server(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=1))
    threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True).start()
    while not server.started:
        time.sleep(0.01)
    return f"http://127.0.0.1:{sock.getsockname()[1]}", server


async def _navidrome(request: Request) -> Response:
    form = dict(parse_qsl((await request.body()).decode())) if request.method == "POST" else {}
    params = dict(request.query_params) | form
    ok = params.get("t") == "token"
    if request.url.path.startswith("/other-server/"):
        return Response("404 page not found", status_code=404)
    if request.url.path.startswith("/rest/ping"):
        return JSONResponse({"subsonic-response": {"status": "ok" if ok else "failed"}})
    if request.url.path.startswith("/rest/search3"):
        if params.get("f") == "json":
            result = {"song": [{"id": "own", "title": "Own song"}]} if ok else {}
            status = "ok" if ok else "failed"
            return JSONResponse({"subsonic-response": {"status": status, "searchResult3": result}})
        return Response(
            f'<subsonic-response xmlns="{NAMESPACE}" status="ok"><searchResult3>'
            '<song id="own" title="Own song"/></searchResult3></subsonic-response>',
            media_type="application/xml",
        )
    return JSONResponse(
        {
            "method": request.method,
            "path": request.scope["raw_path"].decode(),
            "query": request.scope["query_string"].decode(),
            "headers": dict(request.headers),
            "body": (await request.body()).decode() if not form else form,
        },
        status_code=418,
        headers={"x-from": "navidrome"},
    )


@pytest.fixture(scope="module")
def navidrome():
    app = Starlette(
        routes=[Route("/{p:path}", _navidrome, methods=["GET", "POST", "PUT", "DELETE"])]
    )
    url, server = _serve(app)
    yield url
    server.should_exit = True


@pytest.fixture(scope="module")
def make_proxy(navidrome):
    servers = []

    def make(**settings):
        settings = {"navidrome_url": navidrome, "wait_test_seconds": "1,2"} | settings
        url, server = _serve(create_app(Settings(**settings)))
        servers.append(server)
        return httpx.Client(base_url=url, trust_env=False)

    yield make
    for server in servers:
        server.should_exit = True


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
