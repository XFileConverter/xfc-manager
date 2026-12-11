"""A local HTTP server for the tests: static routes with ETags, Range support, redirects and a
log of every request (method, path, headers)."""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


@dataclass
class Route:
    body: bytes = b""
    status: int = 200
    headers: dict[str, str] = field(default_factory=dict)
    etag: bool = True
    redirect: str | None = None  # Location; status 302
    require_auth: str | None = None  # expected Authorization header, else 404
    fail_times: int = 0  # answer 503 this many times first
    truncate_once: int | None = None  # first answer sends only this many bytes (then closes)


@dataclass
class Logged:
    method: str
    path: str
    headers: dict[str, str]
    status: int


class Server:
    def __init__(self) -> None:
        self.routes: dict[str, Route] = {}
        self.log: list[Logged] = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:  # silence
                pass

            def do_GET(self) -> None:  # noqa: N802
                server._handle(self)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def alt_url(self) -> str:
        """The same server under another host name (for cross-host redirects)."""
        return f"http://localhost:{self.port}"

    def add(self, path: str, body: bytes | str | dict | list = b"", **kw: Any) -> Route:
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
            kw.setdefault("headers", {}).setdefault("Content-Type", "application/json")
        elif isinstance(body, str):
            body = body.encode()
        route = Route(body=body, **kw)
        self.routes[path] = route
        return route

    def requests(self, path: str) -> list[Logged]:
        return [r for r in self.log if r.path == path]

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def _handle(self, h: BaseHTTPRequestHandler) -> None:
        path = h.path.split("?", 1)[0]
        headers = {k.lower(): v for k, v in h.headers.items()}
        route = self.routes.get(path)

        def send(status: int, body: bytes = b"", extra: dict[str, str] | None = None) -> None:
            self.log.append(Logged("GET", path, headers, status))
            h.send_response(status)
            for k, v in (extra or {}).items():
                h.send_header(k, v)
            h.send_header("Content-Length", str(len(body)))
            h.end_headers()
            if body:
                h.wfile.write(body)

        if route is None:
            return send(404, b"not found")
        if route.require_auth is not None and headers.get("authorization") != route.require_auth:
            return send(404, b"not found")
        if route.fail_times > 0:
            route.fail_times -= 1
            return send(503, b"busy")
        if route.redirect:
            return send(302, b"", {"Location": route.redirect})
        extra = dict(route.headers)
        if route.etag:
            tag = '"' + hashlib.sha256(route.body).hexdigest()[:16] + '"'
            extra["ETag"] = tag
            if headers.get("if-none-match") == tag:
                return send(304, b"", {"ETag": tag})
        body = route.body
        status = route.status
        rng = headers.get("range")
        if rng and rng.startswith("bytes=") and status == 200:
            start = int(rng[6:].split("-")[0])
            if start >= len(body):
                return send(416, b"")
            body, status = body[start:], 206
            extra["Content-Range"] = f"bytes {start}-{len(route.body) - 1}/{len(route.body)}"
        if route.truncate_once is not None:
            cut, route.truncate_once = route.truncate_once, None
            self.log.append(Logged("GET", path, headers, status))
            h.send_response(status)
            for k, v in extra.items():
                h.send_header(k, v)
            h.send_header("Content-Length", str(len(body)))
            h.end_headers()
            h.wfile.write(body[:cut])
            h.wfile.flush()
            h.close_connection = True
            return
        send(status, body, extra)
