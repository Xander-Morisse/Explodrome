"""The web application: decides which requests the proxy answers itself."""

import contextlib
import logging

import anyio
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .config import Settings
from .native import target_of
from .subsonic import endpoint_of
from .upstream import Upstream
from .wait_test import WaitTest

log = logging.getLogger("placeholder_name")

METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]


def create_app(settings: Settings) -> Starlette:
    upstream = Upstream(settings.navidrome_url, settings.connect_timeout_seconds)
    wait_test = (
        WaitTest(
            upstream, settings.waits, settings.wait_test_query, settings.wait_test_reset_seconds
        )
        if settings.wait_test
        else None
    )

    async def handle(request: Request) -> Response:
        response = None
        if wait_test and (endpoint := endpoint_of(request)):
            response = await wait_test.answer(request, endpoint)
        elif wait_test and (target := target_of(request)):
            response = await wait_test.answer_native(request, *target)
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
