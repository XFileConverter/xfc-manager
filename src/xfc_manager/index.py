"""The merged view of every source: which modules exist and which releases they have
(DESIGN.md §3).

- Registry indexes (``index.json`` schema 1) are read in ascending priority. A later registry's
  entry for an id **replaces** the earlier one, except that only the official registry may
  provide ``xfc.core``, ``xfc.manager`` and entry points.
- Then the ``[[module]]`` sources: their releases come from the GitHub releases API. They replace
  the registry entry of the same id; for core, manager and entry points only with
  ``confirm_core_override = true``.

A release's manifest is read lazily: it's embedded in a registry index, but for a GitHub repo it
is a separate asset that is only downloaded when the resolver looks at that release.
"""

from __future__ import annotations

import logging
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from xfc_core.errors import ManifestError, VersionError
from xfc_core.manifest import Manifest, kind_of_id
from xfc_core.root import Root
from xfc_core.versions import Version

from .errors import IntegrityError, NetworkError, SourceError
from .http import Http
from .sources import CORE_IDS, OFFICIAL, ModuleSource, RegistrySource, Sources, resolve_token

log = logging.getLogger("xfc.manager")

INDEX_SCHEMA = 1
GITHUB_API = "https://api.github.com"
REQUIRED_ASSETS = ("module.zip", "xfc-manifest.json")
RELEASES_PER_REPO = 10
MALFORMED = (KeyError, TypeError, ValueError, AttributeError)  # JSON of an unexpected shape
GITHUB_HOSTS = ("github.com", "api.github.com", "objects.githubusercontent.com")


@dataclass(frozen=True)
class Asset:
    name: str
    url: str  # public download URL
    api_url: str | None = None  # GitHub API URL (works for private repos with a token)
    size: int | None = None
    sha256: str | None = None


@dataclass
class Release:
    id: str
    version: Version
    tag: str
    prerelease: bool
    url: str  # release page (changelog)
    source: str  # "registry:<name>" or "repo:<owner/name>"
    repo: str
    assets: dict[str, Asset]
    token_ref: str | None = None
    published_at: str = ""
    _manifest: Manifest | None = None
    _loader: Callable[[], Manifest] | None = field(default=None, repr=False)
    _error: str | None = None

    @property
    def ref(self) -> str:
        return f"{self.id}@{self.version}"

    def manifest(self) -> Manifest:
        """The release's manifest (loaded on first use). Raises ``IntegrityError`` if it can't
        be read or doesn't belong to this release."""
        if self._manifest is None:
            if self._error:
                raise IntegrityError(self._error)
            if self._loader is None:
                raise IntegrityError(f"{self.ref}: no manifest")
            try:
                m = self._loader()
            except (NetworkError, ManifestError, IntegrityError, KeyError, TypeError) as e:
                self._error = f"{self.ref}: can't read its manifest: {e}"
                raise IntegrityError(self._error) from None
            if m.id != self.id or m.version != self.version:
                self._error = f"{self.ref}: its manifest is for {m.ref}"
                raise IntegrityError(self._error)
            self._manifest = m
        return self._manifest

    @property
    def zip(self) -> Asset:
        return self.assets["module.zip"]


@dataclass
class ModuleEntry:
    id: str
    kind: str
    repo: str
    source: str
    description: str = ""
    tags: tuple[str, ...] = ()
    default: bool = False
    platforms: tuple[str, ...] = ()
    deprecated: bool | str = False
    channel: str | None = None  # forced by a [[module]] source
    releases: list[Release] = field(default_factory=list)  # newest first


@dataclass
class RemoteCatalog:
    modules: dict[str, ModuleEntry] = field(default_factory=dict)
    formats: dict[str, Any] = field(default_factory=dict)  # from the registry indexes
    conversions: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    stale: list[str] = field(default_factory=list)  # sources served from the offline cache
    runtime: dict[str, Any] | None = None  # the official registry's runtime components

    def get(self, module_id: str) -> ModuleEntry | None:
        return self.modules.get(module_id)

    def search(self, text: str) -> list[ModuleEntry]:
        t = text.lower()
        return [
            e
            for e in sorted(self.modules.values(), key=lambda e: e.id)
            if t in e.id.lower() or t in e.description.lower() or any(t in g for g in e.tags)
        ]

    def providers(self, source: str, target: str) -> list[str]:
        """Modules whose (latest) conversions include ``source → target`` directly."""
        return sorted(
            {
                c["module"]
                for c in self.conversions
                if source in c.get("from", []) and target in c.get("to", [])
            }
        )


def _protected(module_id: str, kind: str) -> bool:
    return module_id in CORE_IDS or kind == "entrypoint"


def _is_github(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host in GITHUB_HOSTS or host.endswith(".githubusercontent.com")


def load_catalog(
    sources: Sources,
    http: Http,
    root: Root,
    *,
    github_api: str = GITHUB_API,
    default_token: str | None = None,
) -> RemoteCatalog:
    """``default_token`` is used for GitHub requests of sources that name no token."""
    cat = RemoteCatalog()
    ok = 0
    for reg in sources.registries:
        try:
            _load_registry(cat, reg, http, root, default_token)
            ok += 1
        except (NetworkError, SourceError) as e:
            cat.warnings.append(f"registry {reg.name}: {e}")
        except MALFORMED as e:  # one broken source must not break every command
            cat.warnings.append(f"registry {reg.name}: malformed index: {e!r}")
    for mod in sources.modules:
        try:
            _load_module_source(cat, mod, http, root, github_api, default_token)
            ok += 1
        except (NetworkError, SourceError) as e:
            cat.warnings.append(f"{mod.id} from {mod.repo}: {e}")
        except MALFORMED as e:
            cat.warnings.append(f"{mod.id} from {mod.repo}: unexpected answer: {e!r}")
    if ok == 0:
        raise NetworkError("no module source could be read: " + "; ".join(cat.warnings))
    return cat


def _load_registry(
    cat: RemoteCatalog, reg: RegistrySource, http: Http, root: Root, default: str | None
) -> None:
    token = resolve_token(reg.token, root) or (default if _is_github(reg.index) else None)
    resp = http.get(reg.index, token=token, accept="application/json")
    if resp.stale:
        cat.stale.append(reg.label)
    data = resp.json()
    if not isinstance(data, dict):
        raise SourceError(f"{reg.index}: not a registry index (a JSON {type(data).__name__})")
    if data.get("schema") != INDEX_SCHEMA:
        raise SourceError(f"{reg.index}: unsupported index schema {data.get('schema')!r}")
    modules = data.get("modules") or {}
    if not isinstance(modules, dict):
        raise SourceError(f"{reg.index}: 'modules' is not an object")
    for module_id, raw in sorted(modules.items()):
        try:
            if not isinstance(raw, dict):
                raise TypeError(f"a JSON {type(raw).__name__}, not an object")
            entry = _entry_from_index(module_id, raw, reg)
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            cat.warnings.append(f"registry {reg.name}: bad entry {module_id}: {e}")
            continue
        old = cat.modules.get(module_id)
        # checked even when no earlier registry has the id (the official index may be down)
        kinds = {entry.kind, old.kind if old else "", kind_of_id(module_id) or ""}
        if reg.name != OFFICIAL and any(_protected(module_id, k) for k in kinds):
            cat.warnings.append(
                f"registry {reg.name} may not provide {module_id} (only the official registry, "
                "or a [[module]] source with confirm_core_override = true)"
            )
            continue
        cat.modules[module_id] = entry
    if reg.name == OFFICIAL and isinstance(data.get("runtime"), dict):
        cat.runtime = data["runtime"]
    formats = data.get("formats")
    if isinstance(formats, dict):
        for fid, f in formats.items():
            cat.formats.setdefault(fid, f)
    conversions = data.get("conversions")
    if isinstance(conversions, list):
        cat.conversions += [c for c in conversions if isinstance(c, dict)]


def _entry_from_index(module_id: str, raw: dict[str, Any], reg: RegistrySource) -> ModuleEntry:
    entry = ModuleEntry(
        id=module_id,
        kind=raw["kind"],
        repo=raw["repo"],
        source=reg.label,
        description=raw.get("description", ""),
        tags=tuple(raw.get("tags", ())),
        default=bool(raw.get("default", False)),
        platforms=tuple(raw.get("platforms", ())),
        deprecated=raw.get("deprecated", False),
    )
    for rel in raw.get("releases", []):
        try:
            version = Version.parse(rel["version"])
            assets = {
                name: Asset(name, a["url"], a.get("api_url"), a.get("size"), a.get("sha256"))
                for name, a in rel["assets"].items()
            }
        except (KeyError, TypeError, AttributeError, VersionError):
            continue
        if any(n not in assets for n in REQUIRED_ASSETS) or not assets["module.zip"].sha256:
            continue
        data = rel.get("manifest")
        entry.releases.append(
            Release(
                id=module_id,
                version=version,
                tag=rel.get("tag", f"v{version}"),
                prerelease=bool(rel.get("prerelease", version.is_prerelease)),
                url=rel.get("url", ""),
                source=reg.label,
                repo=entry.repo,
                assets=assets,
                token_ref=reg.token,
                published_at=rel.get("published_at", ""),
                _loader=(lambda d=data: Manifest.from_json(d)) if data else None,
            )
        )
    entry.releases.sort(key=lambda r: r.version, reverse=True)
    return entry


def _load_module_source(
    cat: RemoteCatalog, mod: ModuleSource, http: Http, root: Root, api: str, default: str | None
) -> None:
    old = cat.modules.get(mod.id)
    kind = old.kind if old else (kind_of_id(mod.id) or "")
    if _protected(mod.id, kind) and not mod.confirm_core_override:
        cat.warnings.append(
            f"[[module]] source for {mod.id} ignored: replacing {kind or mod.id} modules needs "
            "confirm_core_override = true"
        )
        return
    token = resolve_token(mod.token, root) or default
    url = f"{api.rstrip('/')}/repos/{mod.repo}/releases?per_page={RELEASES_PER_REPO}"
    resp = http.get(url, token=token, accept="application/vnd.github+json")
    if resp.stale:
        cat.stale.append(mod.label)
    releases = resp.json()
    if not isinstance(releases, list):
        raise SourceError(f"{url}: unexpected answer")
    entry = ModuleEntry(
        id=mod.id,
        kind=kind,
        repo=mod.repo,
        source=mod.label,
        description=old.description if old else "",
        tags=old.tags if old else (),
        default=old.default if old else False,
        platforms=old.platforms if old else (),
        channel=mod.channel,
    )
    for rel in releases:
        try:
            r = _release_from_github(mod, rel, http, token)
        except MALFORMED as e:
            cat.warnings.append(f"{mod.id} from {mod.repo}: skipped a malformed release: {e!r}")
            continue
        if r is not None:
            entry.releases.append(r)
    entry.releases.sort(key=lambda r: r.version, reverse=True)
    cat.modules[mod.id] = entry


def _release_from_github(
    mod: ModuleSource, rel: dict[str, Any], http: Http, token: str | None
) -> Release | None:
    if not isinstance(rel, dict) or rel.get("draft"):
        return None
    tag = str(rel.get("tag_name", ""))
    try:
        version = Version.parse(tag[1:] if tag.startswith("v") else tag)
    except VersionError:
        return None
    assets: dict[str, Asset] = {}
    for a in rel.get("assets", []):
        digest = a.get("digest") or ""
        sha = digest[7:] if digest.startswith("sha256:") else None
        assets[a["name"]] = Asset(
            a["name"], a["browser_download_url"], a.get("url"), a.get("size"), sha
        )
    if any(n not in assets for n in REQUIRED_ASSETS):
        return None
    release = Release(
        id=mod.id,
        version=version,
        tag=tag,
        prerelease=bool(rel.get("prerelease")),
        url=rel.get("html_url", ""),
        source=mod.label,
        repo=mod.repo,
        assets=assets,
        token_ref=mod.token,
        published_at=rel.get("published_at", ""),
    )

    def load() -> Manifest:
        asset = assets["xfc-manifest.json"]
        if token and asset.api_url:
            data = http.get(asset.api_url, token=token, accept="application/octet-stream").json()
        else:
            data = http.get(asset.url).json()
        manifest = Manifest.from_json(data)
        # the zip's checksum: the API's digest, cross-checked with the manifest's own record
        listed = (data.get("assets") or {}).get("module.zip", {}).get("sha256")
        zip_asset = assets["module.zip"]
        if zip_asset.sha256 and listed and zip_asset.sha256 != listed:
            raise IntegrityError(f"{release.ref}: module.zip checksums disagree")
        if not zip_asset.sha256:
            if not listed:
                raise IntegrityError(f"{release.ref}: no checksum for module.zip")
            assets["module.zip"] = Asset(
                zip_asset.name, zip_asset.url, zip_asset.api_url, zip_asset.size, listed
            )
        return manifest

    release._loader = load
    return release
