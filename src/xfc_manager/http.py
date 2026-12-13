"""A small HTTP client on top of urllib (DESIGN.md §3).

- **Conditional requests:** responses with an ``ETag`` / ``Last-Modified`` are cached in
  ``state/index-cache/``; the next request sends ``If-None-Match`` / ``If-Modified-Since``. A
  ``304`` reuses the cached body and doesn't count against GitHub's rate limit.
- **Offline:** if the network fails and a cached copy exists, that copy is returned, marked
  ``stale``.
- **Tokens** go into an ``Authorization`` header that is dropped when a redirect leaves the
  original host (GitHub sends private assets to a storage host that rejects a second
  credential, and the token must not leak there anyway).
- **Downloads** stream to a ``.part`` file and resume it with a ``Range`` request.
"""

from __future__ import annotations

import email.utils
import hashlib
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from http.client import HTTPException
from pathlib import Path
from typing import Any

from xfc_core.root import atomic_write

from .errors import NetworkError

log = logging.getLogger("xfc.manager")

CHUNK = 1 << 16
Progress = Callable[[int, int | None], None]  # (bytes done, total or None)


@dataclass
class Response:
    url: str
    status: int
    body: bytes
    headers: dict[str, str] = field(default_factory=dict)
    from_cache: bool = False
    stale: bool = False  # the network failed; this is the last cached copy
    fetched_at: float = 0.0  # when the body was last confirmed by the server

    def json(self) -> Any:
        try:
            return json.loads(self.body)
        except ValueError as e:
            raise NetworkError(f"{self.url}: invalid JSON: {e}") from None


class _StripAuthOnRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            old_host = urllib.parse.urlsplit(req.full_url).hostname
            new_host = urllib.parse.urlsplit(new.full_url).hostname
            if old_host != new_host:
                for store in (new.headers, new.unredirected_hdrs):
                    for key in [k for k in store if k.lower() == "authorization"]:
                        del store[key]
        return new


class Http:
    def __init__(
        self,
        cache_dir: Path | None = None,
        *,
        user_agent: str = "xfc-manager",
        timeout: float = 30.0,
        retries: int = 2,
        backoff: float = 0.5,
    ) -> None:
        self.cache_dir = cache_dir
        self.user_agent = user_agent
        self.timeout = timeout
        self.retries = retries
        self.backoff = backoff
        self._opener = urllib.request.build_opener(_StripAuthOnRedirect())

    # ---- requests -----------------------------------------------------------------------

    def _request(
        self, url: str, token: str | None, accept: str | None, extra: dict[str, str] | None = None
    ) -> urllib.request.Request:
        req = urllib.request.Request(url)
        req.add_header("User-Agent", self.user_agent)
        if accept:
            req.add_header("Accept", accept)
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        for k, v in (extra or {}).items():
            req.add_header(k, v)
        return req

    def _open(self, req: urllib.request.Request):  # type: ignore[no-untyped-def]
        """Open with retries on connection errors and 5xx. HTTP errors < 500 are raised at
        once (as ``urllib.error.HTTPError``)."""
        return self._attempt(req, read=False)

    def _fetch(self, req: urllib.request.Request) -> tuple[Any, bytes]:
        """Like ``_open``, and read the whole body in the same retried attempt. Returns the
        (closed) response, for its status and headers, and the body."""
        return self._attempt(req, read=True)

    def _attempt(self, req: urllib.request.Request, read: bool):  # type: ignore[no-untyped-def]
        attempt = 0
        while True:
            try:
                resp = self._opener.open(req, timeout=self.timeout)
                if not read:
                    return resp
                with resp:
                    return resp, resp.read()
            except urllib.error.HTTPError as e:
                if e.code < 500 or attempt >= self.retries:
                    raise
            # OSError covers URLError, timeouts and resets; HTTPException e.g. IncompleteRead
            except (OSError, HTTPException) as e:
                if attempt >= self.retries:
                    raise NetworkError(f"{req.full_url}: {_reason(e)}") from None
            attempt += 1
            time.sleep(self.backoff * attempt)

    def get(
        self,
        url: str,
        *,
        token: str | None = None,
        accept: str | None = None,
        cache: bool = True,
    ) -> Response:
        """GET ``url``. With ``cache``, use and update the conditional-request cache."""
        cached = self._cache_read(url) if cache else None
        extra: dict[str, str] = {}
        if cached is not None:
            meta = cached[1]
            if meta.get("etag"):
                extra["If-None-Match"] = meta["etag"]
            if meta.get("last_modified"):
                extra["If-Modified-Since"] = meta["last_modified"]
        req = self._request(url, token, accept, extra)
        try:
            resp, body = self._fetch(req)
            headers = {k.lower(): v for k, v in resp.headers.items()}
            status = resp.status
        except urllib.error.HTTPError as e:
            if e.code == 304 and cached is not None:
                body, meta = cached
                meta["fetched_at"] = time.time()
                self._cache_write(url, body, meta)
                return Response(url, 200, body, meta.get("headers", {}), True, False, time.time())
            raise _http_error(url, e) from None
        except NetworkError:
            if cached is not None:
                body, meta = cached
                log.warning("offline: using the cached copy of %s", url)
                return Response(
                    url, 200, body, meta.get("headers", {}), True, True, meta.get("fetched_at", 0)
                )
            raise
        if cache and (headers.get("etag") or headers.get("last-modified")):
            keep = {k: headers[k] for k in ("content-type", "link") if k in headers}
            meta = {
                "url": url,
                "etag": headers.get("etag"),
                "last_modified": headers.get("last-modified"),
                "fetched_at": time.time(),
                "headers": keep,
            }
            self._cache_write(url, body, meta)
        return Response(url, status, body, headers, False, False, time.time())

    def download(
        self,
        url: str,
        dest: Path,
        *,
        token: str | None = None,
        accept: str | None = None,
        progress: Progress | None = None,
    ) -> Path:
        """Stream ``url`` to ``dest`` (through ``dest.part``, resumed when it exists)."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        have = part.stat().st_size if part.exists() else 0
        extra = {"Range": f"bytes={have}-"} if have else {}
        req = self._request(url, token, accept, extra)
        try:
            resp = self._open(req)
        except urllib.error.HTTPError as e:
            if e.code == 416 and have:  # the part file is already complete (or bogus)
                part.unlink()
                return self.download(url, dest, token=token, accept=accept, progress=progress)
            raise _http_error(url, e) from None
        with resp:
            if have and resp.status != 206:
                have = 0  # the server ignored the Range header: start over
            length = resp.headers.get("Content-Length")
            total = have + int(length) if length and length.isdigit() else None
            done = have
            try:
                with part.open("ab" if have else "wb") as f:
                    while chunk := resp.read(CHUNK):
                        f.write(chunk)
                        done += len(chunk)
                        if progress:
                            progress(done, total)
            except (OSError, HTTPException) as e:
                raise NetworkError(f"{url}: download interrupted: {_reason(e)}") from None
        if total is not None and done != total:
            raise NetworkError(f"{url}: download incomplete ({done} of {total} bytes)")
        part.replace(dest)
        return dest

    # ---- cache --------------------------------------------------------------------------

    def _cache_paths(self, url: str) -> tuple[Path, Path] | None:
        if self.cache_dir is None:
            return None
        key = hashlib.sha256(url.encode()).hexdigest()[:32]
        return self.cache_dir / f"{key}.body", self.cache_dir / f"{key}.meta.json"

    def _cache_read(self, url: str) -> tuple[bytes, dict[str, Any]] | None:
        paths = self._cache_paths(url)
        if paths is None:
            return None
        try:
            meta = json.loads(paths[1].read_text(encoding="utf-8"))
            body = paths[0].read_bytes()
        except (OSError, ValueError):
            return None
        return (body, meta) if meta.get("url") == url else None

    def _cache_write(self, url: str, body: bytes, meta: dict[str, Any]) -> None:
        paths = self._cache_paths(url)
        if paths is None:
            return
        atomic_write(paths[0], body)
        atomic_write(paths[1], json.dumps(meta, indent=1))

    def cached_age(self, url: str) -> float | None:
        """Seconds since ``url`` was last confirmed by the server (None if never cached)."""
        cached = self._cache_read(url)
        return None if cached is None else max(0.0, time.time() - cached[1].get("fetched_at", 0))


def _reason(e: BaseException) -> str:
    reason = getattr(e, "reason", None)
    return str(reason) if reason is not None else str(e) or type(e).__name__


def _http_error(url: str, e: urllib.error.HTTPError) -> NetworkError:
    msg = f"{url}: HTTP {e.code} {e.reason}"
    if e.code in (403, 429) and e.headers.get("X-RateLimit-Remaining") == "0":
        reset = e.headers.get("X-RateLimit-Reset")
        when = ""
        if reset and reset.isdigit():
            when = " until " + email.utils.formatdate(int(reset), localtime=True)
        msg = (
            f"GitHub rate limit reached{when}. Set a token to raise it: "
            "xfc config set xfc.manager github_token env:XFC_GITHUB_TOKEN"
        )
    elif e.code in (401, 404) and "github" in url:
        msg += " (a private repository needs a token with access to it)"
    return NetworkError(msg, e.code)
