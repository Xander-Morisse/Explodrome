"""A stand-in for Navidrome, and proxies in front of it, all on real ports."""

import socket
import threading
import time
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
from placeholder_name_proxy.subsonic import NAMESPACE


def serve(app) -> tuple[str, uvicorn.Server]:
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
    if request.url.path in {"/api/song", "/api/album", "/api/artist"}:
        if request.headers.get("x-nd-authorization") != "Bearer good":
            return JSONResponse({"error": "Not authenticated"}, status_code=401)
        ids = {"album_id", "artist_id"} & params.keys()
        nothing = ids or "nothing here" in params.values()
        own = [] if nothing else [{"id": "own", "title": "Own", "name": "Own"}]
        headers = {"x-total-count": str(len(own)), "x-nd-authorization": "Bearer new"}
        return JSONResponse(own, headers=headers)
    if request.url.path.startswith("/rest/search2"):
        return JSONResponse({"subsonic-response": {"status": "ok", "searchResult2": {}}})
    if request.url.path.startswith("/rest/search3"):
        if params.get("query") == "nothing here":
            if params.get("f") == "json":
                return JSONResponse({"subsonic-response": {"status": "ok", "searchResult3": {}}})
            return Response(
                f'<subsonic-response xmlns="{NAMESPACE}" status="ok"><searchResult3/>'
                "</subsonic-response>",
                media_type="application/xml",
            )
        if params.get("f") == "json":
            own = {"id": "own", "title": "Own song", "artist": "Me"}
            result = {"song": [own]} if ok else {}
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
    url, server = serve(app)
    yield url
    server.should_exit = True


@pytest.fixture(scope="module")
def make_proxy(navidrome):
    servers = []

    def make(**settings):
        settings = {
            "navidrome_url": navidrome,
            "wait_test_seconds": "1,2",
            "musicbrainz": "off",
            "slskd_min_free_megabytes": 0,
        } | settings
        url, server = serve(create_app(Settings(**settings)))
        servers.append(server)
        return httpx.Client(base_url=url, trust_env=False)

    yield make
    for server in servers:
        server.should_exit = True
