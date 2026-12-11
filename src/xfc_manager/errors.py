"""Errors raised by the manager. All of them are ``XfcError``s, so entry points can catch one
base class for both core and manager failures."""

from __future__ import annotations

from xfc_core.errors import XfcError


class ManagerError(XfcError):
    """Base class of all manager errors."""


class NetworkError(ManagerError):
    """A request failed and no cached copy could stand in."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class SourceError(ManagerError):
    """sources.toml, secrets or a token reference is invalid."""


class IntegrityError(ManagerError):
    """A download doesn't match its checksum, or a module archive is not what it claims to be."""


class ResolveError(ManagerError):
    """No set of versions satisfies the request."""


class EnvError(ManagerError):
    """uv failed: building a venv or installing the Python runtime."""


class BusyError(ManagerError):
    """Another manager operation holds the lock."""
