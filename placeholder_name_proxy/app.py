"""The web application: decides which requests the proxy answers itself."""

import contextlib
import json
import logging
import xml.etree.ElementTree as ET

import anyio
import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .config import Settings
from .upstream import Upstream, edited, subsonic_params
from .wait_test import NAMESPACE, WaitTest, xml_attributes

log = logging.getLogger("placeholder_name")

METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]


def create_app(settings: Settings) -> Starlette:
    upstream = Upstream(settings.navidrome_url, settings.connect_timeout_seconds)
    wait_test = (
        WaitTest(settings.waits, settings.wait_test_query, settings.wait_test_reset_seconds)
        if settings.wait_test
        else None
    )

    async def handle(request: Request) -> Response:
        if wait_test and (endpoint := _endpoint(request)):
            response = await _wait_test_answer(request, endpoint, upstream, wait_test)
            if response is not None:
                return response
        return await upstream.forward(request)

    async def health(_: Request) -> Response:
        return JSONResponse({"status": "ok"})

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette):
        if wait_test:
            log.info('Wait test is on: search for "%s" in your player', settings.wait_test_query)
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(upstream.report_connection)
            yield
            tasks.cancel_scope.cancel()
        await upstream.close()

    return Starlette(
        routes=[
            Route("/placeholder-name/health", health),
            Route("/{path:path}", handle, methods=METHODS),
        ],
        lifespan=lifespan,
    )


def _endpoint(request: Request) -> str | None:
    """The Subsonic method that is asked for, such as "search3"."""
    prefix, _, name = request.url.path.rpartition("/")
    return name.removesuffix(".view") if prefix == "/rest" else None


async def _wait_test_answer(
    request: Request, endpoint: str, upstream: Upstream, wait_test: WaitTest
) -> Response | None:
    """The proxy's own answer, or None when the request is Navidrome's to answer."""
    params = await subsonic_params(request)
    fmt = params.get("f", "xml")

    if endpoint == "search3" and wait_test.matches(params.get("query", "")):
        answer = await upstream.fetch(request)
        if not isinstance(answer, httpx.Response):
            return answer
        body = wait_test.add_to_search(answer.content, fmt) if answer.is_success else None
        return edited(answer, answer.content if body is None else body)

    song_id = params.get("id", "")
    if endpoint not in {"stream", "download", "getSong", "scrobble"} or not wait_test.owns(song_id):
        return None
    if not await upstream.login_ok(params):
        return _subsonic(fmt, error=(40, "Wrong username or password"))
    if endpoint in {"stream", "download"}:
        return await wait_test.stream(request, song_id)
    if endpoint == "getSong":
        return _subsonic(fmt, song=wait_test.song(song_id))
    return _subsonic(fmt)  # scrobble: nothing to record for a test song


def _subsonic(
    fmt: str, *, song: dict | None = None, error: tuple[int, str] | None = None
) -> Response:
    envelope = {
        "status": "failed" if error else "ok",
        "version": "1.16.1",
        "type": "navidrome",
        "openSubsonic": True,
    }
    children: dict[str, dict] = {}
    if song:
        children["song"] = song
    if error:
        children["error"] = {"code": error[0], "message": error[1]}
    if fmt == "json":
        body = json.dumps({"subsonic-response": envelope | children})
        return Response(body, media_type="application/json")
    root = ET.Element("subsonic-response", {"xmlns": NAMESPACE, **xml_attributes(envelope)})
    for name, values in children.items():
        ET.SubElement(root, name, xml_attributes(values))
    body = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    return Response(body, media_type="application/xml")
