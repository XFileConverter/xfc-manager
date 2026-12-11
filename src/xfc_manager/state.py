"""``state/installed.json``, read and written by the manager (DESIGN.md §4).

Core reads only each module's ``active`` entry (and the runtime pointer); the manager owns the
rest. Every change is read-modify-write while the manager lock is held, and the file is replaced
atomically, so core never sees a partial file.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime
from typing import Any

from xfc_core.errors import StateError
from xfc_core.lock import FileLock, LockBusy
from xfc_core.root import Root, atomic_write
from xfc_core.state import INSTALLED_SCHEMA

from .errors import BusyError


def now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class VersionRecord:
    version: str
    source: str  # "registry:<name>", "repo:<owner/name>" or "path"
    repo: str | None = None
    tag: str | None = None
    sha256: str | None = None  # of module.zip
    lock: str | None = None  # sha256 of pylock.toml
    installed_at: str | None = None
    activated_at: str | None = None  # when it last became active (crash hint, L7)
    path: str | None = None  # linked checkout, relative to the root

    @property
    def is_link(self) -> bool:
        return self.source == "path"

    def to_json(self) -> dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self) if getattr(self, f.name)}

    @classmethod
    def from_json(cls, data: Any) -> VersionRecord | None:
        if not data:
            return None
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class ModuleState:
    id: str
    active: VersionRecord | None = None
    staged: VersionRecord | None = None
    previous: VersionRecord | None = None
    pinned: str | None = None
    channel: str | None = None  # None = the manager's default channel
    requested: bool = True  # False = installed only because another module needs it

    def to_json(self) -> dict[str, Any]:
        return {
            "active": self.active.to_json() if self.active else None,
            "staged": self.staged.to_json() if self.staged else None,
            "previous": self.previous.to_json() if self.previous else None,
            "pinned": self.pinned,
            "channel": self.channel,
            "requested": self.requested,
        }

    @classmethod
    def from_json(cls, module_id: str, data: dict[str, Any]) -> ModuleState:
        return cls(
            module_id,
            VersionRecord.from_json(data.get("active")),
            VersionRecord.from_json(data.get("staged")),
            VersionRecord.from_json(data.get("previous")),
            data.get("pinned"),
            data.get("channel"),
            bool(data.get("requested", True)),
        )


@dataclass
class InstalledState:
    modules: dict[str, ModuleState] = field(default_factory=dict)
    runtime: str | None = None  # Python version of runtime/python-<version>/
    last_root: str | None = None  # the root's path when the file was last written
    uv: str | None = None  # version of runtime/uv (None: not recorded yet)
    stub: str | None = None  # version of runtime/xfc-launcher.exe (Windows)
    runtime_staged: dict[str, str] = field(default_factory=dict)  # "uv"/"python"/"stub" -> version

    @classmethod
    def load(cls, root: Root) -> InstalledState:
        try:
            data = json.loads(root.installed_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls()
        except (OSError, ValueError) as e:
            raise StateError(f"can't read {root.installed_file}: {e}") from None
        if not isinstance(data, dict) or data.get("schema") != INSTALLED_SCHEMA:
            raise StateError(f"{root.installed_file}: unsupported schema")
        rt = data.get("runtime") or {}
        runtime = rt.get("python")
        try:
            mods = {
                mid: ModuleState.from_json(mid, entry)
                for mid, entry in (data.get("modules") or {}).items()
            }
        except (TypeError, AttributeError) as e:
            raise StateError(f"{root.installed_file}: {e}") from None
        staged = rt.get("staged") or {}
        return cls(
            mods,
            runtime,
            data.get("root"),
            rt.get("uv"),
            rt.get("stub"),
            {str(k): str(v) for k, v in staged.items()} if isinstance(staged, dict) else {},
        )

    def save(self, root: Root) -> None:
        self.last_root = str(root.path)
        data: dict[str, Any] = {"schema": INSTALLED_SCHEMA, "root": self.last_root}
        rt: dict[str, Any] = {}
        for key, value in (("python", self.runtime), ("uv", self.uv), ("stub", self.stub)):
            if value:
                rt[key] = value
        if self.runtime_staged:
            rt["staged"] = dict(self.runtime_staged)
        if rt:
            data["runtime"] = rt
        data["modules"] = {
            mid: self.modules[mid].to_json()
            for mid in sorted(self.modules)
            if self.modules[mid].active or self.modules[mid].staged
        }
        atomic_write(root.installed_file, json.dumps(data, indent=2) + "\n")
        from .launchfile import write_pointer

        write_pointer(root, self)  # the launchers start what installed.json says

    def get(self, module_id: str) -> ModuleState:
        return self.modules.setdefault(module_id, ModuleState(module_id))

    def active(self) -> dict[str, VersionRecord]:
        return {mid: m.active for mid, m in self.modules.items() if m.active}


class ManagerLock:
    """``state/manager.lock``, held for a whole operation. Re-entrant within one object."""

    def __init__(self, root: Root, timeout: float = 10.0) -> None:
        self._lock = FileLock(root.manager_lock)
        self.timeout = timeout
        self._depth = 0

    def __enter__(self) -> ManagerLock:
        if self._depth == 0:
            try:
                self._lock.acquire(timeout=self.timeout)
            except LockBusy:
                raise BusyError(
                    "another module operation is running in this XFileConverter folder; "
                    "try again when it has finished"
                ) from None
        self._depth += 1
        return self

    def __exit__(self, *exc: object) -> None:
        self._depth -= 1
        if self._depth == 0:
            self._lock.release()
