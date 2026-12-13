from __future__ import annotations

import hashlib
import http.client
from pathlib import Path

import pytest
from fixture_server import Server

from xfc_manager.errors import NetworkError
from xfc_manager.http import Http


def client(tmp_path: Path, **kw) -> Http:  # type: ignore[no-untyped-def]
    return Http(tmp_path / "cache", backoff=0.01, **kw)


def test_etag_cache_and_304(server: Server, tmp_path: Path) -> None:
    server.add("/index.json", {"a": 1})
    http = client(tmp_path)
    first = http.get(server.url + "/index.json")
    assert first.json() == {"a": 1} and not first.from_cache
    second = http.get(server.url + "/index.json")
    assert second.json() == {"a": 1} and second.from_cache and not second.stale
    log = server.requests("/index.json")
    assert [r.status for r in log] == [200, 304]
    assert "if-none-match" in log[1].headers
    assert http.cached_age(server.url + "/index.json") < 5
    server.add("/index.json", {"a": 2})  # content changes: new ETag
    assert http.get(server.url + "/index.json").json() == {"a": 2}


def test_offline_uses_stale_cache(server: Server, tmp_path: Path) -> None:
    server.add("/index.json", {"a": 1})
    http = client(tmp_path, retries=0)
    url = server.url + "/index.json"
    http.get(url)
    server.close()
    resp = http.get(url)
    assert resp.stale and resp.json() == {"a": 1}
    with pytest.raises(NetworkError):
        http.get(url, cache=False)


def test_offline_without_cache(tmp_path: Path) -> None:
    with pytest.raises(NetworkError):
        client(tmp_path, retries=0, timeout=2).get("http://127.0.0.1:1/x")


def test_errors_and_retries(server: Server, tmp_path: Path) -> None:
    http = client(tmp_path)
    with pytest.raises(NetworkError) as e:
        http.get(server.url + "/missing")
    assert e.value.status == 404
    server.add("/flaky", "ok", fail_times=2)
    assert http.get(server.url + "/flaky").body == b"ok"
    server.add("/down", "ok", fail_times=5)
    with pytest.raises(NetworkError) as e:
        http.get(server.url + "/down")
    assert e.value.status == 503


def test_rate_limit_message(server: Server, tmp_path: Path) -> None:
    server.add("/api", "", status=403, headers={"X-RateLimit-Remaining": "0"})
    with pytest.raises(NetworkError, match="rate limit"):
        client(tmp_path).get(server.url + "/api")


def test_token_and_cross_host_redirect(server: Server, tmp_path: Path) -> None:
    server.add("/private", "secret", require_auth="Bearer T0KEN")
    http = client(tmp_path)
    with pytest.raises(NetworkError):
        http.get(server.url + "/private")
    assert http.get(server.url + "/private", token="T0KEN").body == b"secret"
    # same host: the token follows the redirect
    server.add("/same", redirect=server.url + "/private")
    assert http.get(server.url + "/same", token="T0KEN").body == b"secret"
    # another host: the token is dropped
    server.add("/storage", "blob")
    server.add("/asset", redirect=server.alt_url + "/storage")
    assert http.get(server.url + "/asset", token="T0KEN", cache=False).body == b"blob"
    assert "authorization" in server.requests("/asset")[0].headers
    assert "authorization" not in server.requests("/storage")[0].headers


def test_download_and_resume(server: Server, tmp_path: Path) -> None:
    data = bytes(range(256)) * 1000
    server.add("/m.zip", data, etag=False, truncate_once=10_000)
    http = client(tmp_path)
    dest = tmp_path / "dl" / "m.zip"
    with pytest.raises(NetworkError, match="incomplete|interrupted"):
        http.download(server.url + "/m.zip", dest)
    part = dest.with_name("m.zip.part")
    assert part.exists() and part.stat().st_size == 10_000
    seen: list[tuple[int, int | None]] = []
    http.download(server.url + "/m.zip", dest, progress=lambda d, t: seen.append((d, t)))
    assert hashlib.sha256(dest.read_bytes()).digest() == hashlib.sha256(data).digest()
    assert not part.exists()
    assert server.requests("/m.zip")[-1].headers["range"] == "bytes=10000-"
    assert seen[-1] == (len(data), len(data))


class _BrokenBody:
    """A response whose body breaks off while it's read."""

    status = 200
    headers = {"Content-Length": "100"}

    def __init__(self, error: BaseException) -> None:
        self.error = error

    def read(self, n: int = -1) -> bytes:
        raise self.error

    def __enter__(self):  # type: ignore[no-untyped-def]
        return self

    def __exit__(self, *exc: object) -> None:
        pass


@pytest.mark.parametrize(
    "error",
    [http.client.IncompleteRead(b"x", 99), TimeoutError("timed out"), ConnectionResetError()],
)
def test_body_read_errors(server: Server, tmp_path: Path, error: BaseException) -> None:
    server.add("/index.json", {"a": 1})
    url = server.url + "/index.json"
    h = client(tmp_path, retries=1)
    h.get(url)
    calls = []

    def broken(req, timeout=None):  # type: ignore[no-untyped-def]
        calls.append(req.full_url)
        return _BrokenBody(error)

    h._opener.open = broken  # type: ignore[method-assign]
    resp = h.get(url)  # retried, then the cached copy
    assert resp.stale and resp.json() == {"a": 1} and len(calls) == 2
    with pytest.raises(NetworkError):
        h.get(url, cache=False)
    with pytest.raises(NetworkError, match="interrupted"):
        h.download(url, tmp_path / "out.bin")
