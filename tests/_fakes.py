"""A routing fake transport for the SDK (no network, ever).

Adapted from meshbook-sdk's own tests/_fakes.py. ``Router`` replaces
``meshbook.client._urlopen``, the single seam every SDK request (and the
agent lane's token mint) goes through. Routes match on METHOD and URL path
(query ignored); each replays its responses in order and the last one
sticks. A response is a JSON-able payload, raw ``bytes``, :class:`Resp`
(with headers) or :class:`Err` (raised as ``urllib.error.HTTPError``).
Unrouted requests fail loudly, so a test can never pass by accident on a
call it did not expect.
"""
from __future__ import annotations

import io
import json
import urllib.error
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

MESH = "11111111-1111-1111-1111-111111111111"
MESH2 = "22222222-2222-2222-2222-222222222222"
U1 = "aaaaaaaa-0000-0000-0000-000000000001"
U2 = "aaaaaaaa-0000-0000-0000-000000000002"
T1 = "bbbbbbbb-0000-0000-0000-000000000001"
P1 = "cccccccc-0000-0000-0000-000000000001"
C1 = "dddddddd-0000-0000-0000-000000000001"
E1 = "eeeeeeee-0000-0000-0000-000000000001"
A1 = "ffffffff-0000-0000-0000-000000000001"
CO1 = "99999999-0000-0000-0000-000000000001"
L1 = "88888888-0000-0000-0000-000000000001"
CH1 = "77777777-0000-0000-0000-000000000001"
AT1 = "66666666-0000-0000-0000-000000000001"


@dataclass
class Err:
    status: int
    payload: Any = None
    headers: dict[str, str] = field(default_factory=dict)


class Resp:
    def __init__(self, body: bytes, headers: dict[str, str] | None = None):
        self._body = body
        self.headers = headers or {}

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> Resp:
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False


def ok(data: Any) -> dict[str, Any]:
    return {"ok": True, "data": data}


def ok_list(items: list[Any], total: int | None = None, **extra: Any) -> dict[str, Any]:
    """The 2026-10-19 server's ok_page envelope: TRUE total plus limit AND
    offset (meshbook app/services/responses.py ok_page always sends both).

    0.8.0's fake sent offset without limit, a shape the server never emits,
    and the old listing trusted it on "offset" alone.
    """
    data = {"items": items, "total": len(items) if total is None else total}
    data["offset"] = extra.pop("offset", 0)
    data["limit"] = extra.pop("limit", max(50, len(items)))
    data.update(extra)
    return {"ok": True, "data": data}


def unpaged_list(items: list[Any]) -> dict[str, Any]:
    """The server's ok_list() default for an unpaged route (meshes, channels,
    exports): the whole set as one page, total = pageSize = len(items)."""
    return {"ok": True, "data": {"items": items, "total": len(items), "page": 1,
                                 "pageSize": len(items)}}


def old_ok_list(items: list[Any], page_size: int = 50) -> dict[str, Any]:
    """The pre-2026-10-19 envelope: total was the PAGE LENGTH, no limit/offset."""
    return {"ok": True, "data": {"items": items, "total": len(items), "page": 1,
                                 "pageSize": page_size}}


class Router:
    def __init__(self) -> None:
        self.routes: list[tuple[str, str, list[Any]]] = []
        self.requests: list[Any] = []

    def add(self, method: str, path: str, *responses: Any) -> Router:
        self.routes.insert(0, (method.upper(), path, list(responses) or [ok({})]))
        return self

    def __call__(self, req: Any, timeout: float) -> Resp:
        self.requests.append(req)
        path = urllib.parse.urlsplit(req.get_full_url()).path
        for method, rpath, responses in self.routes:
            if method == req.get_method() and rpath == path:
                resp = responses.pop(0) if len(responses) > 1 else responses[0]
                if isinstance(resp, Err):
                    body = json.dumps(resp.payload if resp.payload is not None else {}).encode()
                    raise urllib.error.HTTPError(
                        req.get_full_url(), resp.status, "err", resp.headers, io.BytesIO(body)
                    )
                if isinstance(resp, Resp):
                    return resp
                if isinstance(resp, bytes):
                    return Resp(resp)
                return Resp(json.dumps(resp).encode())
        raise AssertionError(f"unrouted request: {req.get_method()} {req.get_full_url()}")

    # ── inspection helpers ──
    def calls(self, method: str | None = None, path: str | None = None) -> list[Any]:
        out = []
        for r in self.requests:
            p = urllib.parse.urlsplit(r.get_full_url()).path
            if (method is None or r.get_method() == method) and (path is None or p == path):
                out.append(r)
        return out

    #: The mesh-list read a tool makes AFTER its call to name the mesh in its
    #: answer (meshbook-mcp 0.10.0, critique C-07). ``last``, ``body()`` and
    #: ``query()`` skip it, so they keep meaning "the request the tool made".
    NAMING = ("GET", "/api/meshes")

    @property
    def last(self) -> Any:
        for r in reversed(self.requests):
            if (r.get_method(), urllib.parse.urlsplit(r.get_full_url()).path) != self.NAMING:
                return r
        return self.requests[-1]

    def body(self, req: Any = None) -> Any:
        r = req if req is not None else self.last
        return json.loads(r.data.decode("utf-8"))

    def query(self, req: Any = None) -> dict[str, str]:
        r = req if req is not None else self.last
        return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(r.get_full_url()).query))

    @staticmethod
    def header(req: Any, name: str) -> str | None:
        # urllib.request.Request title-cases header names on the way in.
        return req.get_header(name.capitalize()) or req.headers.get(name)


def meshes_payload(*rows: tuple[str, str]) -> dict[str, Any]:
    return unpaged_list([{"id": i, "name": n, "meshType": "family", "memberRole": "member"}
                         for i, n in rows])
