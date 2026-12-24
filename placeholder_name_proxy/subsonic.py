"""Reading and writing Subsonic requests and answers, in JSON and XML."""

import json
import xml.etree.ElementTree as ET
from urllib.parse import parse_qsl

from starlette.requests import Request
from starlette.responses import Response

NAMESPACE = "http://subsonic.org/restapi"
# The order the Subsonic schema gives the lists in a search result.
KINDS = ("artist", "album", "song")

ET.register_namespace("", NAMESPACE)


def endpoint_of(request: Request) -> str | None:
    """The Subsonic method that is asked for, such as "search3"."""
    prefix, _, name = request.url.path.rpartition("/")
    return name.removesuffix(".view") if prefix == "/rest" else None


async def read_params(request: Request) -> list[tuple[str, str]]:
    """Parameters from the URL and, for a form POST, from the body."""
    params = list(request.query_params.multi_items())
    if request.headers.get("content-type", "").startswith("application/x-www-form-urlencoded"):
        body = (await request.body()).decode("utf-8", "replace")
        params += parse_qsl(body, keep_blank_values=True)
    return params


def ok(fmt: str, **content) -> Response:
    return _answer(fmt, "ok", content)


def failed(fmt: str, code: int, message: str) -> Response:
    return _answer(fmt, "failed", {"error": {"code": code, "message": message}})


def _answer(fmt: str, status: str, content: dict) -> Response:
    envelope = {"status": status, "version": "1.16.1", "type": "navidrome", "openSubsonic": True}
    if fmt == "json":
        body = json.dumps({"subsonic-response": envelope | content})
        return Response(body, media_type="application/json")
    root = _element("subsonic-response", envelope | content)
    return Response(_xml(root), media_type="application/xml")


class SearchAnswer:
    """Navidrome's answer to search2 or search3, which can be read and added to."""

    def __init__(self, body: bytes, fmt: str, version: str):
        self._key = f"searchResult{version}"
        self._data = self._root = None
        self.ok = False
        if fmt == "json":
            self._data = json.loads(body)
            root = self._data["subsonic-response"]
            self.ok = root.get("status") == "ok"
            self._result = root.setdefault(self._key, {}) if self.ok else {}
        elif fmt == "xml":
            self._root = ET.fromstring(body)
            self.ok = self._root.get("status") == "ok"
            self._result = self._root.find(_tag(self._key))
            if self._result is None and self.ok:
                self._result = ET.SubElement(self._root, _tag(self._key))

    def items(self, kind: str) -> list[dict]:
        if self._root is not None:
            return [dict(element.attrib) for element in self._result.findall(_tag(kind))]
        return self._result.get(kind, [])

    def add(self, kind: str, items: list[dict]) -> None:
        if not items:
            return
        if self._root is None:
            self._result[kind] = [*self._result.get(kind, []), *items]
            return
        self._result.extend(_element(kind, item) for item in items)
        order = [_tag(name) for name in KINDS]
        self._result[:] = sorted(self._result, key=lambda element: order.index(element.tag))

    def body(self) -> bytes:
        return json.dumps(self._data).encode() if self._root is None else _xml(self._root)


def _tag(name: str) -> str:
    return f"{{{NAMESPACE}}}{name}"


def _element(name: str, value) -> ET.Element:
    """Plain values become attributes; dicts and lists become child elements."""
    element = ET.Element(_tag(name))
    if not isinstance(value, dict):
        element.text = _text(value)
        return element
    for key, child in value.items():
        if isinstance(child, dict):
            element.append(_element(key, child))
        elif isinstance(child, list):
            element.extend(_element(key, item) for item in child)
        else:
            element.set(key, _text(child))
    return element


def _text(value) -> str:
    return str(value).lower() if isinstance(value, bool) else str(value)


def _xml(root: ET.Element) -> bytes:
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)
