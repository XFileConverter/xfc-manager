"""Where modules come from: ``config/sources.toml`` and token references (DESIGN.md §3, M5, M6).

```toml
[[registry]]                      # the official registry is implicit, priority 0
name = "company"
index = "https://example.com/xfc-registry/index.json"
priority = 10
token = "env:ACME_GH_TOKEN"

[[module]]                        # a single repo, no index needed
id = "conv.pillow"
repo = "me/xfc-conv-pillow-fork"
channel = "beta"
token = "keyring:github-me"
```

A token is always a **reference**, never the token itself:

- ``env:NAME``: an environment variable;
- ``file:PATH``: a file (relative to the root, or absolute) holding the token;
- ``keyring:NAME``: the OS keyring (service ``xfc``), if the optional ``keyring`` package is
  importable;
- ``secret:NAME``: ``[tokens] NAME = "…"`` in ``config/secrets.toml`` (mode 0600).
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from xfc_core.manifest import kind_of_id
from xfc_core.root import Root, atomic_write

from .errors import SourceError

log = logging.getLogger("xfc.manager")

OFFICIAL = "official"
OFFICIAL_INDEX = "https://xfileconverter.github.io/xfc-registry/index.json"
CHANNELS = ("stable", "beta")
CORE_IDS = ("xfc.core", "xfc.manager")

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$")
_TOKEN_RE = re.compile(r"^(env|file|keyring|secret):(.+)$")


@dataclass(frozen=True)
class RegistrySource:
    name: str
    index: str
    priority: int = 0
    token: str | None = None

    @property
    def label(self) -> str:
        return f"registry:{self.name}"


@dataclass(frozen=True)
class ModuleSource:
    id: str
    repo: str
    channel: str | None = None
    token: str | None = None
    confirm_core_override: bool = False

    @property
    def label(self) -> str:
        return f"repo:{self.repo}"


@dataclass
class Sources:
    registries: list[RegistrySource] = field(default_factory=list)  # official first, by priority
    modules: list[ModuleSource] = field(default_factory=list)

    @classmethod
    def load(cls, root: Root, official_index: str = OFFICIAL_INDEX) -> Sources:
        path = root.sources_file
        try:
            with path.open("rb") as f:
                data = tomllib.load(f)
        except FileNotFoundError:
            data = {}
        except (OSError, tomllib.TOMLDecodeError) as e:
            raise SourceError(f"can't read {path}: {e}") from None
        unknown = set(data) - {"registry", "module"}
        if unknown:
            raise SourceError(f"{path}: unknown tables {', '.join(sorted(unknown))}")
        registries = [_registry(path, i, e) for i, e in enumerate(data.get("registry", []))]
        modules = [_module(path, i, e) for i, e in enumerate(data.get("module", []))]
        names = [r.name for r in registries]
        if len(set(names)) != len(names):
            raise SourceError(f"{path}: registry names must be unique")
        ids = [m.id for m in modules]
        if len(set(ids)) != len(ids):
            raise SourceError(f"{path}: each module id may appear in only one [[module]]")
        official = RegistrySource(OFFICIAL, official_index, 0, None)
        # stable sort: equal priorities keep the official registry first, then file order
        registries = sorted([official, *registries], key=lambda r: r.priority)
        return cls(registries, modules)

    def custom(self) -> list[RegistrySource]:
        return [r for r in self.registries if r.name != OFFICIAL]

    def save(self, root: Root) -> None:
        lines = [
            "# Module sources of XFileConverter (see xfc-manager's DESIGN.md).",
            "# The official registry is implicit (priority 0).",
        ]
        for r in self.custom():
            lines += ["", "[[registry]]", f"name = {_q(r.name)}", f"index = {_q(r.index)}"]
            lines.append(f"priority = {r.priority}")
            if r.token:
                lines.append(f"token = {_q(r.token)}")
        for m in self.modules:
            lines += ["", "[[module]]", f"id = {_q(m.id)}", f"repo = {_q(m.repo)}"]
            if m.channel:
                lines.append(f"channel = {_q(m.channel)}")
            if m.token:
                lines.append(f"token = {_q(m.token)}")
            if m.confirm_core_override:
                lines.append("confirm_core_override = true")
        atomic_write(root.sources_file, "\n".join(lines) + "\n")

    def add_registry(self, source: RegistrySource) -> None:
        _check_registry(source, "registry")
        if any(r.name == source.name for r in self.registries):
            raise SourceError(f"a registry named {source.name!r} already exists")
        self.registries = sorted([*self.registries, source], key=lambda r: r.priority)

    def add_module(self, source: ModuleSource) -> None:
        _check_module(source, "module")
        if any(m.id == source.id for m in self.modules):
            raise SourceError(f"{source.id} already has a [[module]] source")
        self.modules.append(source)

    def remove(self, name_or_id: str) -> None:
        if name_or_id == OFFICIAL:
            raise SourceError("the official registry can't be removed")
        before = len(self.registries) + len(self.modules)
        self.registries = [r for r in self.registries if r.name != name_or_id]
        self.modules = [m for m in self.modules if m.id != name_or_id]
        if len(self.registries) + len(self.modules) == before:
            raise SourceError(f"no registry or module source named {name_or_id!r}")


def _q(text: str) -> str:
    return json.dumps(text)  # a JSON string is a valid TOML basic string


def _registry(path: Path, i: int, e: Any) -> RegistrySource:
    where = f"{path}: registry #{i + 1}"
    if not isinstance(e, dict):
        raise SourceError(f"{where}: must be a table")
    unknown = set(e) - {"name", "index", "priority", "token"}
    if unknown:
        raise SourceError(f"{where}: unknown keys {', '.join(sorted(unknown))}")
    try:
        src = RegistrySource(e["name"], e["index"], e.get("priority", 10), e.get("token"))
    except KeyError as k:
        raise SourceError(f"{where}: missing {k}") from None
    _check_registry(src, where)
    return src


def _check_registry(src: RegistrySource, where: str) -> None:
    if not isinstance(src.name, str) or not _NAME_RE.match(src.name) or src.name == OFFICIAL:
        raise SourceError(f"{where}: invalid name {src.name!r} (lowercase letters, digits, '-')")
    if not isinstance(src.index, str) or not src.index.startswith(("https://", "http://")):
        raise SourceError(f"{where}: index must be an http(s) URL")
    if not isinstance(src.priority, int) or isinstance(src.priority, bool):
        raise SourceError(f"{where}: priority must be an integer")
    _check_token_ref(src.token, where)


def _module(path: Path, i: int, e: Any) -> ModuleSource:
    where = f"{path}: module #{i + 1}"
    if not isinstance(e, dict):
        raise SourceError(f"{where}: must be a table")
    unknown = set(e) - {"id", "repo", "channel", "token", "confirm_core_override"}
    if unknown:
        raise SourceError(f"{where}: unknown keys {', '.join(sorted(unknown))}")
    try:
        src = ModuleSource(
            e["id"],
            e["repo"],
            e.get("channel"),
            e.get("token"),
            e.get("confirm_core_override", False),
        )
    except KeyError as k:
        raise SourceError(f"{where}: missing {k}") from None
    _check_module(src, where)
    return src


def _check_module(src: ModuleSource, where: str) -> None:
    if not isinstance(src.id, str) or kind_of_id(src.id) is None:
        raise SourceError(f"{where}: invalid module id {src.id!r}")
    if not isinstance(src.repo, str) or not _REPO_RE.match(src.repo):
        raise SourceError(f"{where}: repo must be 'owner/name', got {src.repo!r}")
    if src.channel is not None and src.channel not in CHANNELS:
        raise SourceError(f"{where}: channel must be one of {', '.join(CHANNELS)}")
    if not isinstance(src.confirm_core_override, bool):
        raise SourceError(f"{where}: confirm_core_override must be true or false")
    _check_token_ref(src.token, where)


def _check_token_ref(ref: Any, where: str) -> None:
    if ref is None:
        return
    if not isinstance(ref, str) or not _TOKEN_RE.match(ref):
        raise SourceError(
            f"{where}: token must be a reference (env:NAME, file:PATH, keyring:NAME or "
            "secret:NAME), never the token itself"
        )


# ---- tokens -------------------------------------------------------------------------------


def resolve_token(ref: str | None, root: Root) -> str | None:
    """The token a reference points to. None for no reference; ``SourceError`` if the
    reference can't be resolved (so a misconfigured token never silently means "anonymous")."""
    if not ref:
        return None
    m = _TOKEN_RE.match(ref)
    if not m:
        raise SourceError(f"invalid token reference {ref!r}")
    kind, name = m.groups()
    value: str | None
    if kind == "env":
        value = os.environ.get(name)
        if not value:
            raise SourceError(f"token {ref}: the environment variable {name} is not set")
    elif kind == "file":
        path = root.resolve(name)
        try:
            value = path.read_text(encoding="utf-8").strip()
        except OSError as e:
            raise SourceError(f"token {ref}: can't read {path}: {e}") from None
    elif kind == "keyring":
        try:
            import keyring  # type: ignore[import-not-found]
        except ImportError:
            raise SourceError(
                f"token {ref}: the optional 'keyring' package is not available"
            ) from None
        value = keyring.get_password("xfc", name)
    else:
        value = read_secrets(root).get(name)
    if not value:
        raise SourceError(f"token {ref} is empty or not found")
    return value


def read_secrets(root: Root) -> dict[str, str]:
    path = root.secrets_file
    try:
        if sys.platform != "win32":
            mode = path.stat().st_mode
            if mode & (stat.S_IRWXG | stat.S_IRWXO):
                log.warning("%s is readable by other users; run: chmod 600 %s", path, path)
        with path.open("rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise SourceError(f"can't read {path}: {e}") from None
    tokens = data.get("tokens", {})
    if not isinstance(tokens, dict) or not all(isinstance(v, str) for v in tokens.values()):
        raise SourceError(f"{path}: [tokens] must map names to strings")
    return tokens


def set_secret(root: Root, name: str, value: str | None) -> None:
    """Store (or with ``None`` remove) ``secret:<name>``. The file is written with mode 0600."""
    if not _NAME_RE.match(name):
        raise SourceError(f"invalid secret name {name!r}")
    tokens = read_secrets(root)
    if value is None:
        tokens.pop(name, None)
    else:
        tokens[name] = value
    text = "# Tokens for secret:NAME references. Keep this file private.\n[tokens]\n"
    text += "".join(f"{_q(k)} = {_q(v)}\n" for k, v in sorted(tokens.items()))
    atomic_write(root.secrets_file, text)  # mkstemp creates the file with mode 0600
