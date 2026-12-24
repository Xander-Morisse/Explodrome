"""Forwards requests to Navidrome without changing them."""

import logging
from urllib.parse import parse_qsl

import anyio
import httpx
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response, StreamingResponse

log = logging.getLogger("placeholder_name.upstream")

# Headers that belong to one connection and must not be passed on (RFC 9110, 7.6.1).
HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
# Navidrome can be set up to trust this header from a proxy, so a client may not send its own.
UNTRUSTED = {"remote-user"}


class Upstream:
    def __init__(self, base_url: str, connect_timeout: float):
        self._url_text = base_url
        self._base = httpx.URL(base_url)
        # No read timeout: Navidrome's event stream and long songs can be quiet for a while.
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(None, connect=connect_timeout),
            limits=httpx.Limits(max_connections=None, max_keepalive_connections=20),
            trust_env=False,
        )
        # Send only what the player sent: httpx would add its own Accept-Encoding and more.
        self._client.headers.clear()

    async def report_connection(self) -> None:
        """Log whether Navidrome can be reached, and keep trying until it can."""
        reported = None
        while (problem := await self._problem()) is not None:
            if problem != reported:
                log.error("%s Trying again every 10 seconds.", problem)
                reported = problem
            await anyio.sleep(10)
        log.info("Connected to Navidrome at %s", self._url_text)

    async def _problem(self) -> str | None:
        """What is wrong with the connection, or None when a music server answers."""
        try:
            answer = await self._client.get(self._url(b"/rest/ping.view", b"f=json"), timeout=10)
        except httpx.TransportError as error:
            return (
                f"CANNOT REACH NAVIDROME at {self._url_text} ({error or type(error).__name__}). "
                "Check NAVIDROME_URL. If Navidrome runs in Docker, put both on one Docker "
                "network: see the README."
            )
        try:
            # Without a login this is an error, but one that only a music server gives.
            answer.json()["subsonic-response"]["status"]
        except (ValueError, KeyError, TypeError):
            return (
                f"NOT A MUSIC SERVER: something else answers at {self._url_text} "
                f"(HTTP {answer.status_code}). Point NAVIDROME_URL at Navidrome itself."
            )
        return None

    async def close(self) -> None:
        await self._client.aclose()

    def _url(self, raw_path: bytes, query: bytes) -> httpx.URL:
        path = self._base.raw_path.rstrip(b"/") + raw_path
        return self._base.copy_with(raw_path=path + (b"?" + query if query else b""))

    def _build(self, request: Request, *, plain: bool = False) -> httpx.Request:
        dropped = HOP_BY_HOP | UNTRUSTED | _connection_tokens(request.headers.get("connection", ""))
        dropped = dropped | {"host"}
        if plain:
            dropped = dropped | {"accept-encoding"}
        headers = [(k, v) for k, v in request.headers.raw if k.decode("latin-1") not in dropped]
        if plain:
            headers.append((b"accept-encoding", b"identity"))
        # A reverse proxy in front of Navidrome needs its own host name to find it. Navidrome uses
        # the forwarded values to make links that work for the player.
        for name, value in (
            ("x-forwarded-host", request.headers.get("host", "")),
            ("x-forwarded-proto", request.url.scheme),
        ):
            if value and name not in request.headers:
                headers.append((name.encode(), value.encode("latin-1")))
        has_body = "content-length" in request.headers or "transfer-encoding" in request.headers
        raw_path = request.scope.get("raw_path") or request.url.path.encode()
        return self._client.build_request(
            request.method,
            self._url(raw_path, request.scope["query_string"]),
            headers=headers,
            content=request.stream() if has_body else None,
        )

    async def forward(self, request: Request) -> Response:
        """Relay the request and stream the answer back."""
        try:
            answer = await self._client.send(self._build(request), stream=True)
        except httpx.TransportError as error:
            return _unreachable(error)

        async def body():
            try:
                async for chunk in answer.aiter_raw():
                    yield chunk
            finally:
                # The client may have hung up, which cancels this task: still close cleanly.
                with anyio.CancelScope(shield=True):
                    await answer.aclose()

        response = StreamingResponse(body(), status_code=answer.status_code)
        response.raw_headers = _response_headers(answer)
        return response

    async def fetch(self, request: Request) -> httpx.Response | Response:
        """Relay the request and return the whole, uncompressed answer so it can be edited."""
        try:
            return await self._client.send(self._build(request, plain=True))
        except httpx.TransportError as error:
            return _unreachable(error)

    async def login_ok(self, params: dict[str, str]) -> bool:
        """Whether Navidrome accepts the Subsonic login in these parameters."""
        login = {k: params[k] for k in ("u", "p", "t", "s", "apiKey") if k in params}
        login |= {
            "v": params.get("v", "1.16.1"),
            "c": params.get("c", "placeholder-name-proxy"),
            "f": "json",
        }
        try:
            # POST keeps the login out of Navidrome's request log.
            answer = await self._client.post(self._url(b"/rest/ping.view", b""), data=login)
            return answer.json()["subsonic-response"]["status"] == "ok"
        except (httpx.TransportError, ValueError, KeyError, TypeError):
            return False


async def subsonic_params(request: Request) -> dict[str, str]:
    """Parameters from the URL and, for a form POST, from the body."""
    params = dict(request.query_params)
    if request.headers.get("content-type", "").startswith("application/x-www-form-urlencoded"):
        body = (await request.body()).decode("utf-8", "replace")
        params |= dict(parse_qsl(body, keep_blank_values=True))
    return params


def edited(answer: httpx.Response, body: bytes) -> Response:
    """Navidrome's answer with another body."""
    response = Response(body, status_code=answer.status_code)
    kept = [(k, v) for k, v in _response_headers(answer) if k not in (b"content-length", b"etag")]
    response.raw_headers = [*kept, (b"content-length", str(len(body)).encode())]
    return response


def _response_headers(answer: httpx.Response) -> list[tuple[bytes, bytes]]:
    dropped = HOP_BY_HOP | _connection_tokens(answer.headers.get("connection", ""))
    return [
        (k.lower(), v) for k, v in answer.headers.raw if k.decode("latin-1").lower() not in dropped
    ]


def _connection_tokens(value: str) -> set[str]:
    return {token.strip().lower() for token in value.split(",") if token.strip()}


def _unreachable(error: Exception) -> Response:
    # The error text has no URL in it, so no login details end up in the log.
    log.error("Navidrome did not answer: %s %s", type(error).__name__, error)
    return PlainTextResponse(
        "The proxy is running, but it cannot reach Navidrome.\n"
        'Run "docker compose logs proxy" on the server to see why.\n',
        status_code=502,
    )
