"""Builders for fake modules, releases, registry indexes and GitHub release lists."""

from __future__ import annotations

import hashlib
import io
import json
import textwrap
import zipfile
from dataclasses import dataclass, field
from typing import Any

from fixture_server import Server
from xfc_core import tomlw
from xfc_core.manifest import expected_names, kind_of_id

PLATFORMS = ["linux", "macos", "windows"]


def names(module_id: str) -> tuple[str, str, str]:
    """(kind, repo name, package) of a module id."""
    kind = kind_of_id(module_id)
    assert kind, module_id
    repo, package = expected_names(kind, module_id)  # type: ignore[misc]
    return kind, repo, package


def pyproject(
    module_id: str,
    version: str = "1.0.0",
    *,
    requires: dict[str, str] | None = None,
    dependencies: list[str] | None = None,
    platforms: list[str] | None = None,
    requires_python: str = ">=3.13",
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    kind, repo, package = names(module_id)
    reqs = {} if kind == "core" else {"xfc.core": ">=0"}
    reqs.update(requires or {})
    xfc: dict[str, Any] = {
        "schema": 1,
        "id": module_id,
        "kind": kind,
        "platforms": platforms or PLATFORMS,
        "requires": reqs,
    }
    if kind == "converter":
        xfc["converter"] = {"entry": f"{package}.plugin:Plugin"}
        xfc["conversions"] = [{"from": ["text/x-a"], "to": ["text/x-b"], "cost": 1}]
        xfc["formats"] = [
            {"id": "text/x-a", "extensions": ["a"]},
            {"id": "text/x-b", "extensions": ["b"]},
        ]
    elif kind == "entrypoint":
        name = module_id.split(".", 1)[1]
        xfc["entrypoint"] = {"launcher": f"xfc-{name}", "target": f"{package}.main:run"}
    elif kind == "format":
        name = module_id.split(".", 1)[1]
        xfc["formats"] = [{"id": f"xfc/{name}", "internal": True, "version": 1}]
    if config is not None:
        xfc["config"] = config
    return {
        "project": {
            "name": repo,
            "version": version,
            "description": f"test module {module_id}",
            "requires-python": requires_python,
            "dependencies": dependencies or [],
        },
        "tool": {"xfc": xfc},
    }


CONVERTER_CODE = """
from xfc_core.converter import Converter, Result

class Plugin(Converter):
    def convert(self, job, progress):
        job.output.write_bytes(job.input.read_bytes())
        return Result()
"""

ENTRY_CODE = """
def run(argv):
    print("hello from", __name__, argv)
    return 0
"""


def default_files(module_id: str) -> dict[str, str]:
    kind = kind_of_id(module_id)
    if kind == "converter":
        return {"plugin.py": CONVERTER_CODE}
    if kind == "entrypoint":
        return {"main.py": ENTRY_CODE}
    return {}


def module_zip(
    data: dict[str, Any], files: dict[str, str] | None = None, pylock: str | None = None
) -> bytes:
    """A deterministic module.zip like the release workflow builds."""
    package = data["project"]["name"].replace("-", "_")
    entries = {"pyproject.toml": tomlw.dumps(data), f"src/{package}/__init__.py": ""}
    for name, text in (files or {}).items():
        entries[f"src/{package}/{name}"] = textwrap.dedent(text)
    if pylock is not None:
        entries["pylock.toml"] = pylock
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name in sorted(entries):
            info = zipfile.ZipInfo(name, (2020, 1, 1, 0, 0, 0))
            info.external_attr = 0o644 << 16
            z.writestr(info, entries[name])
    return buf.getvalue()


def manifest_json(data: dict[str, Any], zip_bytes: bytes, tag: str) -> dict[str, Any]:
    p, x = data["project"], data["tool"]["xfc"]
    return {
        "schema": 1,
        "id": x["id"],
        "kind": x["kind"],
        "name": p["name"],
        "version": p["version"],
        "description": p.get("description", ""),
        "requires_python": p.get("requires-python", ""),
        "dependencies": p.get("dependencies", []),
        "license": "MIT",
        "repository": f"XFileConverter/{p['name']}",
        "tag": tag,
        "prerelease": any(s in p["version"] for s in ("a", "b", "rc")),
        "commit": "0" * 40,
        "assets": {
            "module.zip": {"sha256": hashlib.sha256(zip_bytes).hexdigest(), "size": len(zip_bytes)}
        },
        "xfc": x,
    }


@dataclass
class Published:
    id: str
    version: str
    zip: bytes
    manifest: dict[str, Any]
    zip_url: str


@dataclass
class FakeRegistry:
    """A registry index served at ``<server>/<name>/index.json``, plus its release assets."""

    server: Server
    name: str = "official"
    entries: dict[str, dict[str, Any]] = field(default_factory=dict)
    published: list[Published] = field(default_factory=list)
    runtime: dict[str, Any] | None = None  # the index's "runtime" section

    @property
    def index_url(self) -> str:
        return f"{self.server.url}/{self.name}/index.json"

    def publish(
        self,
        module_id: str,
        version: str = "1.0.0",
        *,
        files: dict[str, str] | None = None,
        pylock: str | None = None,
        default: bool = False,
        bad_sha: bool = False,
        **kw: Any,
    ) -> Published:
        kind, repo, _ = names(module_id)
        data = pyproject(module_id, version, **kw)
        zb = module_zip(data, default_files(module_id) | (files or {}), pylock)
        tag = f"v{version}"
        man = manifest_json(data, zb, tag)
        base = f"/{self.name}/dl/{module_id}/{version}"
        self.server.add(f"{base}/module.zip", zb, etag=False)
        self.server.add(f"{base}/xfc-manifest.json", man)
        sha = hashlib.sha256(zb).hexdigest()
        if bad_sha:
            sha = "0" * 64
        entry = self.entries.setdefault(
            module_id,
            {
                "id": module_id,
                "kind": kind,
                "repo": f"XFileConverter/{repo}",
                "description": f"test module {module_id}",
                "tags": [],
                "default": default,
                "platforms": PLATFORMS,
                "maintainers": [],
                "releases": [],
            },
        )
        entry["default"] = entry["default"] or default
        entry["releases"].insert(
            0,
            {
                "version": version,
                "tag": tag,
                "prerelease": man["prerelease"],
                "published_at": "2026-12-11T00:00:00Z",
                "url": f"https://example.invalid/{module_id}/{tag}",
                "assets": {
                    "module.zip": {
                        "url": self.server.url + f"{base}/module.zip",
                        "api_url": None,
                        "size": len(zb),
                        "sha256": sha,
                    },
                    "xfc-manifest.json": {
                        "url": self.server.url + f"{base}/xfc-manifest.json",
                        "api_url": None,
                        "size": 1,
                        "sha256": "1" * 64,
                    },
                },
                "manifest": man,
            },
        )
        pub = Published(module_id, version, zb, man, self.server.url + f"{base}/module.zip")
        self.published.append(pub)
        self.serve()
        return pub

    def serve(self) -> None:
        conversions = []
        for mid, e in self.entries.items():
            x = e["releases"][0]["manifest"]["xfc"]
            for c in x.get("conversions", []):
                conversions.append({"module": mid, "version": e["releases"][0]["version"], **c})
        index = {
            "schema": 1,
            "generated_at": "2026-12-11T00:00:00Z",
            "modules": self.entries,
            "formats": {},
            "conversions": conversions,
        }
        if self.runtime is not None:
            index["runtime"] = self.runtime
        self.server.add(f"/{self.name}/index.json", index)


@dataclass
class FakeGitHub:
    """GitHub's releases API for single-repo sources, served at ``<server>/api``."""

    server: Server
    releases: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    token: str | None = None  # if set, the repo is private

    @property
    def api(self) -> str:
        return self.server.url + "/api"

    def publish(
        self,
        repo: str,
        module_id: str,
        version: str,
        *,
        prerelease: bool = False,
        digest: bool = True,
        **kw: Any,
    ) -> Published:
        data = pyproject(module_id, version, **kw)
        zb = module_zip(data, default_files(module_id))
        tag = f"v{version}"
        man = manifest_json(data, zb, tag)
        auth = f"Bearer {self.token}" if self.token else None
        n = sum(len(v) for v in self.releases.values()) * 10 + 1000
        assets = []
        for i, (name, body) in enumerate(
            (("module.zip", zb), ("xfc-manifest.json", json.dumps(man).encode()))
        ):
            aid = n + i
            # the API URL needs the token (private repo); the public URL works without it
            self.server.add(f"/api/repos/{repo}/releases/assets/{aid}", body, require_auth=auth)
            public = f"/{repo}/releases/download/{tag}/{name}"
            if self.token:
                self.server.add(public, b"", status=404)
            else:
                self.server.add(public, body, etag=False)
            asset = {
                "name": name,
                "size": len(body),
                "url": f"{self.api}/repos/{repo}/releases/assets/{aid}",
                "browser_download_url": self.server.url + public,
            }
            if digest:
                asset["digest"] = "sha256:" + hashlib.sha256(body).hexdigest()
            assets.append(asset)
        self.releases.setdefault(repo, []).insert(
            0,
            {
                "tag_name": tag,
                "draft": False,
                "prerelease": prerelease,
                "html_url": f"https://example.invalid/{repo}/{tag}",
                "published_at": "2026-12-11T00:00:00Z",
                "assets": assets,
            },
        )
        self.server.add(f"/api/repos/{repo}/releases", self.releases[repo], require_auth=auth)
        return Published(module_id, version, zb, man, self.server.url + f"/{repo}/zip")


def wheel(name: str, version: str, code: str = "") -> bytes:
    """A minimal pure-Python wheel: package ``name`` with ``VERSION`` set."""
    import base64

    dist = f"{name}-{version}.dist-info"
    files = {
        f"{name}/__init__.py": f"VERSION = {version!r}\n{code}",
        f"{dist}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        f"{dist}/WHEEL": "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\n"
        "Tag: py3-none-any\n",
    }
    record = ""
    for n, c in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(c.encode()).digest()).rstrip(b"=")
        record += f"{n},sha256={digest.decode()},{len(c.encode())}\n"
    files[f"{dist}/RECORD"] = record + f"{dist}/RECORD,,\n"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n in sorted(files):
            z.writestr(zipfile.ZipInfo(n, (2020, 1, 1, 0, 0, 0)), files[n])
    return buf.getvalue()


def serve_wheel(server: Server, name: str, version: str) -> str:
    """Serve a wheel and return the pylock.toml that installs it."""
    data = wheel(name, version)
    fname = f"{name}-{version}-py3-none-any.whl"
    # like PyPI's file host: wheels are immutable, so uv reuses its cached, unpacked copy
    headers = {"Cache-Control": "max-age=365000000, immutable"}
    server.add(f"/wheels/{fname}", data, etag=False, headers=headers)
    sha = hashlib.sha256(data).hexdigest()
    return (
        'lock-version = "1.0"\ncreated-by = "test"\nrequires-python = ">=3.13"\n\n'
        f'[[packages]]\nname = "{name}"\nversion = "{version}"\n'
        f'wheels = [{{ url = "{server.url}/wheels/{fname}", hashes = {{ sha256 = "{sha}" }} }}]\n'
    )
